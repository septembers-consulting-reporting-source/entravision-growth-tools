"""Negative keyword changes proposed from Search Term Analysis.

Round 75. The plan shape, the destination read and the impact estimate come
from Codex's inline actions packet, which got three things right that my own
round 74 did not: the change goes through the existing manage-change approval
gate rather than a new write path, an account level destination is refused
outright, and the impact is measured against the DESTINATION's own search
terms over thirty days, walking every campaign attached to a list. My round 74
blast radius only counted inside the one ad group the query came from, which
understates a list destination badly. Theirs is the better scope and this uses
it.

What their packet did not carry, and this does, is any grounding. Their
validator checked text length, match type and a numeric id; nothing looked at
what the negative would do to the business. So the impact answer here also
says whether Google is already blocking the query, and whether the negative
overlaps a phrase the account itself listed as valuable.

Nothing here writes. Every application goes through manage_actions.change with
its signed approval, its actor recheck and its revalidation.

Round 132 (L36): the change comes from a follow up and goes back to it. The
editor sends the search term follow up it was opened from (origin, a checked
pointer); prepare keeps it in the approval document when the destination can
touch that query, and says so when it cannot (the change is then followed as
its own Manage change). The impact estimate a person read is kept on the
approval as the change's before. The impact answer also carries the last
measured negative in the same destination, and two reads serve the
Optimization tab: the follow ups of its rows, and one write traced both ways.
"""
import datetime
import hashlib
import json
import math
import os
import re

try:
    from . import optimization_negatives as negatives
except ImportError:
    import optimization_negatives as negatives

ESTIMATES = 'negative_estimates'
ESTIMATE_HOURS = 2
# Round 142 (Codex, part 4): a batch is a durable index of prepared items,
# not a second writer. Each item keeps its own approval and write
# (manage_actions.change); the batch records which were prepared, applied,
# failed or unknown, so a double click, a replay or a second worker never
# writes twice, and an unknown result is read back before any retry.
BATCHES = 'negative_batches'
BATCH_ITEMS = 200
_BATCH_ID = re.compile(r'[0-9a-f]{16,40}')
FINAL = ('applied',)
BUSY = ('preparing', 'prepared', 'sending', 'unknown')


def batch_id(value):
    b = str(value or '').strip().lower()
    if not _BATCH_ID.fullmatch(b):
        raise ValueError('A batch id from the editor is required.')
    return b


def item_digest(slug, actor, customer, plan, estimate_at):
    """What an item is bound to: the tenant, the person, the account, the
    exact change (destination, normalized text, match). The impact read is
    versioned on the item; refreshing evidence never creates a new operation."""
    body = {'slug': slug, 'actor': actor, 'customer': str(customer or ''),
            'plan': dict(plan, text=' '.join(str(plan.get('text') or '').lower().split()))}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:32]


# Round 147 (Jefe's rule, "two clean reads", kept; Codex's round 142c
# review C01 is held for his decision). When Google's answer to a negative
# write is lost, the change can be reviewed again after two complete account
# reads that do not show it: the first at least ABSENT_WAIT after the send,
# the second at least ABSENT_GAP after the first.
#
# What this does and does not prove (Codex's point, taken in the wording):
# the send deadline is checked just before the writer runs and cannot cancel
# a request already on its way, and Cloud Run's 15 minute response limit does
# not stop the handler. What limits a late send from our side is the writer:
# after the deadline check it refreshes its sign in (a request that gives up
# after 30 seconds without an answer, src/auth.py) and then sends one request
# that gives up after 60 seconds without an answer (src/write/manage.py).
# Those limit how long the portal waits; they do not limit when Google applies
# a request it already received. Two clean reads, the first twenty minutes
# after the send, therefore make a late landing very unlikely, not impossible. So "absent" means
# reviewable by a person, never "it did not land": prepare refuses a negative
# already in the account, and nothing is ever resent from here.
SEND_WINDOW = datetime.timedelta(minutes=5)
REQUEST_LIMIT = datetime.timedelta(minutes=15)  # scripts/deploy.sh: sept-portal --timeout 900 (a response limit)
ABSENT_WAIT = SEND_WINDOW + REQUEST_LIMIT
ABSENT_GAP = datetime.timedelta(minutes=10)
# A registry entry whose batch item was never written: the preparer stopped
# before any approval could exist (the item is written first). After this
# grace it can be taken over; the old preparer then finds it no longer owns
# the operation and makes no approval.
ORPHAN_GRACE = datetime.timedelta(minutes=2)
# Round 148 (T148O): 'withdrawn' is a person's own "Stop this change" on
# an unconfirmed or absent item; nothing is ever sent again on its own.
# Review TR-148O-1 / SR-148O-1: stopping records the decision and never
# frees the change sooner. A withdrawn item is reviewable only when the
# release rule holds for it (absent_state: two complete clean reads,
# ABSENT_WAIT then ABSENT_GAP), exactly as an unknown one (releasable()).
REVIEWABLE = ('failed', 'refused', 'not_ready', 'absent', 'released')
# Round 148 (T148O, Jefe: "check if it worked immediately"). After an item
# became absent, was withdrawn or was released, the Brain's pass keeps
# reading it for WATCH_DAYS, at most once per WATCH_GAP, because a request
# whose answer was lost can still land late. If it appears, the item is
# 'landed_late' and a follow up says so; nothing is removed on its own.
WATCH_DAYS = datetime.timedelta(days=7)
WATCH_GAP = datetime.timedelta(minutes=10)
WATCHED = ('absent', 'withdrawn', 'released')
# The Brain's scheduled pass, which runs sweep_readbacks (scripts/deploy.sh,
# AUTOPILOT_SCHED "50 6-22/2 * * *", America/Los_Angeles). A test reads
# deploy.sh so these cannot drift apart silently.
PASS_MINUTE = 50
PASS_HOURS = tuple(range(6, 23, 2))
PASS_ZONE = 'America/Los_Angeles'
# Round 142c (Codex, round 142b remaining 5): a preparation that stalled
# (its worker died between claiming the item and recording its approval)
# is taken over after this grace. Safe because an approval is applied only
# through its batch item, which must record that exact approval, and a
# preparation that no longer owns the item cannot record one; any approval
# the stalled worker made can never be applied (generic Manage refuses batch
# approvals, Codex R142-I03).
PREPARE_GRACE = datetime.timedelta(minutes=2)


def stalled_preparation(item, now=None):
    if item.get('state') != 'preparing':
        return False
    at = _when(item.get('preparing_at'))
    if at is None:
        return True   # written before round 142c; no live preparation is that old
    return (now or _utcnow()) - at >= PREPARE_GRACE


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _when(value):
    try:
        t = datetime.datetime.fromisoformat(str(value or ''))
    except ValueError:
        return None
    return t if t.tzinfo else None


def absent_state(item, now=None):
    """'absent' after two complete reads that do not show the negative, the
    first ABSENT_WAIT after the send and ABSENT_GAP apart; reads dated in the
    future never count. Absent means reviewable by a person (Jefe's rule),
    not proof that Google never applied the lost request."""
    now = now or _utcnow()
    sent = _when(item.get('sending_at'))
    reads = sorted(t for t in (_when(x) for x in item.get('absent_reads') or []) if t)
    if sent is None:
        return ''
    after = [t for t in reads if sent <= t <= now and t - sent >= ABSENT_WAIT]
    if len(after) >= 2 and after[-1] - after[0] >= ABSENT_GAP:
        return 'absent'
    return ''


def claim_operation(db, slug, customer, plan, bid, digest, gone=None, now=None):
    """One unresolved operation across editor batches and actors.

    The registry points to the owning batch. An item that failed, was
    refused, was not ready, was read absent twice (Jefe's rule) or was released by someone with setup access
    may be reviewed in a new batch. An applied one may be added again only
    when `gone()` (a fresh complete read of the account) shows it was
    removed since. A registry entry whose batch item was never written is
    taken over after ORPHAN_GRACE (no approval can exist without the item).
    Anything else blocks.
    """
    now = now or _utcnow()
    key = item_digest(slug, '', customer, plan, None)
    col = db.collection('clients').document(slug)
    ref = col.collection('negative_operations').document(key)
    owner = {'batch': bid, 'item': digest}
    for _ in range(8):
        snap = ref.get()
        held = (snap.to_dict() or {}) if snap.exists else None
        if held and {k: held.get(k) for k in owner} == owner:
            return
        if held:
            old = col.collection(BATCHES).document(held['batch']).get()
            item = ((old.to_dict() or {}).get('items') or {}).get(held['item']) if old.exists else None
            state = (item or {}).get('state')
            at = _when(held.get('at'))
            orphan = (item is None and held.get('phase') != 'active' and at is not None
                      and now - at >= ORPHAN_GRACE)
            if state == 'withdrawn' and not releasable(item, now):
                raise ValueError(withdrawn_why(item, now))
            if not (releasable(item, now) or orphan or (state in ('applied', 'landed_late') and gone is not None
                                                        and gone())):
                raise ValueError('This change already belongs to another review. Resolve that review before retrying.')
        owner_doc = dict(owner, at=now.isoformat(timespec='seconds'), phase='claimed')
        try:
            if snap.exists:
                ref.update(owner_doc, option=db.write_option(last_update_time=snap.update_time))
            else:
                ref.create(owner_doc)
            return
        except Exception as exc:
            if type(exc).__name__ not in ('AlreadyExists', 'Conflict', 'FailedPrecondition', 'Aborted', 'Exists'):
                raise
    raise ValueError('Another review is claiming this change. Reload its status.')


def owns_operation(db, slug, customer, plan, bid, digest):
    """Verify ownership and activate its fence before issuing an approval.
    An orphan takeover may have moved ownership since the initial claim."""
    key = item_digest(slug, '', customer, plan, None)
    ref = db.collection('clients').document(slug).collection('negative_operations').document(key)
    for _ in range(8):
        snap = ref.get()
        held = (snap.to_dict() or {}) if snap.exists else {}
        if held.get('batch') != bid or held.get('item') != digest:
            return False
        try:
            # Fence a takeover that read the registry before this batch item
            # appeared. A read-only ownership check leaves that writer's CAS valid.
            ref.update({'phase': 'active'}, option=db.write_option(last_update_time=snap.update_time))
            return True
        except Exception as exc:
            if type(exc).__name__ not in ('AlreadyExists', 'Conflict', 'FailedPrecondition', 'Aborted', 'Exists'):
                raise
    raise ValueError('Operation ownership kept changing; no approval was prepared.')


def ready_why(estimate, plan, scope_now):
    """Why a change is not ready to prepare, or ''. A valid, recent,
    uncapped impact read of this exact change, whose destination scope has
    not changed since (a list attached to another campaign invalidates it)."""
    if not estimate:
        return ('Read its impact first: no recent impact read of this exact change by you is on record, so it was '
                'not prepared.')
    if estimate.get('capped'):
        return 'Its impact read was capped, so the effect is not known in full and it was not prepared.'
    if estimate.get('cost') is None or estimate.get('conversions') is None:
        return 'Its impact read could not count every blocked query, so it was not prepared.'
    held = estimate.get('scope')
    if scope_now is None:
        return 'Where this change applies could not be read again, so it was not prepared.'
    if held is None or held != scope_now:
        return ('The campaigns this list is attached to changed since its impact was read. Read the impact again.')
    return ''


CONVERTED_WHY = ('The queries this negative would have blocked converted in the window it was read over. Confirm '
                 'that you want to block them too, then prepare it again. Nothing was prepared.')


def confirmed(value):
    """Round 1012 (connectors review O3): a second confirmation is only an
    explicit yes (true, "1", "true", "yes"); anything else is no."""
    return value is True or (isinstance(value, str) and value.strip().lower() in ('1', 'true', 'yes'))


def conversions_why(estimate, confirm):
    """Round 1012 (connectors review O3, Jefe Nov 30): the server asks for a
    second confirmation (confirm_conversions) when the impact read shows the
    negative would have blocked queries that converted. The browser warning
    alone was not a gate. Returns the reason, or ''."""
    try:
        conv = float((estimate or {}).get('conversions') or 0)
    except (TypeError, ValueError):
        conv = 0.0
    if conv > 0 and not confirmed(confirm):
        return CONVERTED_WHY
    return ''


# Round 1026 (circles audit Dec 5, rank 3): a negative prepared from Manage
# gets the same second confirmation, read fresh from the account at prepare.
MANAGE_CONVERTED_WHY = ('Search terms this negative would block converted in the last 30 days. Nothing was '
                        'prepared. Choose Block them anyway to prepare it with those terms, or cancel.')
MANAGE_CONVERSION_ROWS = 5000


MANAGE_DESTINATION = {'exclude-term': 'adGroupId', 'exclude-campaign-term': 'campaignId', 'add-negative': 'listId'}


def manage_conversions(search, client, plan):
    """Round 1026 (circles audit Dec 5, rank 3): (conversions, examples) of
    the search terms a Manage negative would block at its own destination
    (its ad group, its campaign, or the campaigns its list is attached to
    now), over the last 30 days, matched with negatives.blocks as the impact
    read matches them. Only ids read as digits go into the query; the term
    text never does. Raises when anything cannot be read in full: a failed
    read, too many campaigns or rows, or a count that is not a number."""
    # Review B1: only the destination the writer uses for this action is read
    # (src/write/manage.py picks it by action), so a stray ad group id on a
    # list negative can never point the check at a quieter place.
    dest = MANAGE_DESTINATION.get(str((plan or {}).get('action') or ''))
    if not dest:
        raise ValueError('The destination of this negative could not be read, so nothing was prepared.')
    scope = prospective_scope(search, client, {dest: (plan or {}).get(dest)})
    if scope is None:
        raise RuntimeError('the destination of this negative could not be read')
    groups, campaigns = scope.get('ad_group_ids') or [], scope.get('campaign_ids') or []
    if len(campaigns) > 50:
        raise ValueError('This list is attached to more than fifty campaigns, so whether the queries it would '
                         'block converted was not counted. Nothing was prepared.')
    ids = groups or campaigns
    if not ids:
        return 0.0, []
    if not all(str(i).isascii() and str(i).isdigit() for i in ids):
        raise ValueError('The destination of this negative could not be read, so nothing was prepared.')
    where = (f'ad_group.id = {ids[0]}' if groups else f"campaign.id IN ({', '.join(str(i) for i in ids)})")
    rows = search(client, 'SELECT search_term_view.search_term, metrics.conversions FROM search_term_view '
                          f'WHERE segments.date DURING LAST_30_DAYS AND {where} AND metrics.conversions > 0 '
                          f'LIMIT {MANAGE_CONVERSION_ROWS + 1}')
    if len(rows) > MANAGE_CONVERSION_ROWS:
        raise ValueError('Too many converting search terms to check here, so nothing was prepared. Use the '
                         'negative review on the Optimization tab.')
    found = [{'term': (r.get('searchTermView') or {}).get('searchTerm'),
              'conversions': (r.get('metrics') or {}).get('conversions')} for r in rows]
    found = [r for r in found if negatives.blocks(plan.get('text'), plan.get('matchType'), r['term'])]
    total = impact_total(found, 'conversions')
    if total is None:
        raise RuntimeError('a conversion count could not be read')
    return float(total), [r['term'] for r in found[:3]]


def manage_conversions_why(search, client, plan, confirm):
    """Round 1026 (circles audit Dec 5, rank 3): MANAGE_CONVERTED_WHY when the
    terms this Manage negative would block converted and confirm is not an
    explicit yes, else ''. A failed read raises (the caller refuses)."""
    conv, _examples = manage_conversions(search, client, plan)
    return MANAGE_CONVERTED_WHY if conv > 0 and not confirmed(confirm) else ''


def releasable(item, now=None):
    """Whether a person may review this change again: a reviewable state,
    or a withdrawn one for which the release rule holds."""
    item = item or {}
    if item.get('state') == 'withdrawn':
        # absent_at is stamped by the read at which the rule held, the same
        # moment an unknown item would have become 'absent'.
        return bool(item.get('absent_at')) or absent_state(item, now) == 'absent'
    return item.get('state') in REVIEWABLE


def waiting(item, now=None):
    """Whether the release rule is still being waited on: an unconfirmed
    item, or a withdrawn one not yet read clean twice. Both are read by the
    Brain's pass on the same rule."""
    return stuck(item, now) or (item.get('state') == 'withdrawn' and not releasable(item, now))


def withdrawn_why(item, now=None):
    """The plain sentence for a re-prepare refused while a withdrawn
    change still waits on the release rule."""
    now = now or _utcnow()
    when = said(next_check(item, now))
    return ('You stopped this change, but Google never answered the request that was sent, so it may still arrive. '
            'It can be prepared again after two clean reads of the account at least ten minutes apart, the first '
            'twenty minutes after the send. ' + (f'September checks the account again on its scheduled pass at '
                                                  f'about {when}.' if when else
                                                  'September checks the account again on its next scheduled pass.'))


def negative_key(slug, customer, plan):
    """One negative in one place: the destination, the normalized text and
    the match type, whatever else a plan carries."""
    core = {k: plan.get(k) for k in ('action', 'listId', 'campaignId', 'adGroupId', 'text', 'matchType')
            if plan.get(k) is not None}
    return item_digest(slug, '', customer, core, None)


def note_applied(db, slug, customer, plan, approval_id, at):
    """Review TR-148O-3: a negative September applied (Google's receipt, or
    a read back proving it was absent before the send) is kept on record by
    the negative, so a late landing watch on the same negative can tell this
    deliberate addition from the lost request landing late. Never raises."""
    try:
        (db.collection('clients').document(slug).collection('negative_writes')
         .document(negative_key(slug, customer, plan))
         .set({'approval': str(approval_id or ''), 'at': at.isoformat(timespec='seconds'),
               'plan': {k: plan.get(k) for k in ('action', 'listId', 'campaignId', 'adGroupId', 'text',
                                                 'matchType')}}))
    except Exception:  # noqa: BLE001 - the watch then words its alert with both causes
        pass


def added_since(db, slug, customer, item, start):
    """Whether September applied this same negative through another
    approval at or after `start` (the watch's start)."""
    if start is None:
        return False
    snap = (db.collection('clients').document(slug).collection('negative_writes')
            .document(negative_key(slug, customer, item.get('plan') or {})).get())
    held = (snap.to_dict() or {}) if snap.exists else {}
    at = _when(held.get('at'))
    return bool(at and at >= start and held.get('approval') and held.get('approval') != item.get('approval'))


def read_back_words(before):
    """What a read back that found the negative says (review TR-148O-2):
    applied only when the negative was proven absent before the send."""
    if before is False:
        return 'Applied, confirmed by reading the account.'
    if before is True:
        return ('The account shows this negative, and it was already there before this change was sent, so this '
                'change did not add it.')
    return ('The account shows this negative. It could not be checked before the send, so it may have been there '
            'already; it is recorded as seen in the account, not as this change\'s result.')


def close_row(run_id, slug, customer, actor, status, approval_id, names, preexisting, operations=None, note=''):
    """Review SR-148O-4: one closing write log row whenever a read settles
    a lost write, so the log never ends at UNKNOWN while the approval says
    otherwise. APPLIED (read back, the negative proven absent before the
    send), OBSERVED (in the account, not attributable), ABSENT (the release
    rule held) or OBSERVED (late: it appeared after). Never raises."""
    try:
        from src.write import audit
        audit.record(run_id=str(run_id or '')[:120], client_slug=slug, customer_id=str(customer or ''),
                     action='manage_campaign', status=status, budget_micros=0,
                     resource_names=list(names or []),
                     payload={'operations': operations, 'basis': 'read back', 'approval': str(approval_id or ''),
                              'preexisting': preexisting},
                     message=(note or {'APPLIED': 'confirmed by reading the account',
                                       'OBSERVED': 'seen in the account by a read back, not attributable to this '
                                                   'request',
                                       'ABSENT': 'not in the account on two clean reads; it can be reviewed again'}
                              .get(status, status))[:500], actor=actor or 'read back')
    except Exception:  # noqa: BLE001 - an audit failure never masks the result
        pass


MANAGE_KEYS = ('action', 'listId', 'campaignId', 'adGroupId', 'text', 'matchType')


def core_plan(plan):
    """A negative as the review batch writes it (plans()): the action, its
    destination, the text and the match type, ids as text."""
    return {k: (str(plan.get(k)) if k in ('listId', 'campaignId', 'adGroupId') else plan.get(k))
            for k in MANAGE_KEYS if plan.get(k) not in (None, '')}


def adopt_lost(db, slug, held, approval_id, actor, customer, sent_at, first_read, now=None):
    """Round 149 (lost answers): a plain Manage negative whose answer was
    lost, and that its immediate read did not find, joins the review's own
    reread and release rule as a batch of one: the Brain's pass reads it on
    the same counted reads (absent_state), a found negative settles the
    Manage approval through reconcile_readback, two clean reads mark it
    absent with a closing ABSENT row, and while it waits the same negative
    is refused by the review (claim_operation, through the operation
    registry) and by Manage (lost_why). Returns (batch id, item digest).
    Raises on a store failure; the caller says so."""
    now = now or _utcnow()
    plan = core_plan(held.get('plan') or {})
    bid = str(approval_id or '')[:32]
    digest = item_digest(slug, actor, customer, plan, None)
    stamp = now.isoformat(timespec='seconds')
    item = {'plan': plan, 'state': 'unknown', 'actor': actor, 'customer': str(customer or ''),
            'approval': str(approval_id or ''), 'preexisting': held.get('preexisting'),
            'sending_at': sent_at.isoformat(timespec='seconds'), 'first_read': first_read, 'source': 'manage',
            'checked_at': stamp, 'absent_reads': [stamp] if (first_read or {}).get('coverage') == 'complete' else []}

    def put(items):
        if (items.get(digest) or {}).get('state') not in (None, 'unknown'):
            return items.get(digest)
        items[digest] = item
        return None
    batch_update(db.collection('clients').document(slug).collection(BATCHES).document(bid), put, db=db)
    key = item_digest(slug, '', customer, plan, None)
    db.collection('clients').document(slug).collection('negative_operations').document(key).set(
        {'batch': bid, 'item': digest, 'at': stamp, 'phase': 'active', 'source': 'manage'})
    return bid, digest


def lost_why(db, slug, customer, plan, now=None):
    """Why this negative may not be prepared again now, or '': the
    operation registry names an item (a review batch's, or a Manage batch
    of one) whose answer was lost and that still waits on the release
    rule. An unreadable registry refuses too."""
    now = now or _utcnow()
    try:
        col = db.collection('clients').document(slug)
        snap = col.collection('negative_operations').document(item_digest(slug, '', customer, core_plan(plan),
                                                                          None)).get()
        held = (snap.to_dict() or {}) if snap.exists else {}
        if not held.get('batch'):
            return ''
        b = col.collection(BATCHES).document(str(held['batch'])).get()
        item = ((b.to_dict() or {}).get('items') or {}).get(str(held.get('item'))) if b.exists else None
    except Exception as exc:  # noqa: BLE001
        return (f'The record of earlier negatives could not be read ({type(exc).__name__}), so it is not known '
                'whether an earlier one whose answer was lost is still unconfirmed. Nothing was prepared.')
    if not item or not waiting(item, now):
        return ''
    if item.get('state') == 'withdrawn':
        return withdrawn_why(item, now)
    when = said(next_check(item, now))
    return ('An earlier request for this negative got no answer from Google, so it may still arrive. It can be '
            'prepared again after two clean reads of the account at least ten minutes apart, the first twenty '
            'minutes after the send' + (f'; the scheduled pass reads it again at about {when}.'
                                        if when else '; the next scheduled pass reads it again.'))


def stuck(item, now=None):
    """Unconfirmed: Google's answer was lost, or a send never finished
    (a worker that died mid write leaves 'sending' behind; after ten
    minutes it is read back like any unknown)."""
    if item.get('state') == 'unknown':
        return True
    if item.get('state') != 'sending':
        return False
    try:
        at = datetime.datetime.fromisoformat(str(item.get('sending_at') or ''))
    except ValueError:
        return True
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return now - at > datetime.timedelta(minutes=10)


def reconcile_readback(db, host, slug, bid, digest, held, now):
    """A read back that found the negative settles the original Manage
    approval (UNKNOWN to APPLIED, basis read back) and records it on its
    follow up, so the approval, the follow up and the write trace see one
    outcome, never a second write. Idempotent: an approval already settled by
    a read back retries only the follow up hook (Codex R142b-B08), and the
    item is marked followup_at once that succeeded, so the Brain's sweep
    stops retrying it. A negative that may have been there before the
    request (preexisting is not False) is observed, never recorded as this
    request's result."""
    aid = held.get('approval')
    if not aid:
        # Round 147 (Codex C02, disputed in part): an item read back without
        # an approval has nothing to settle and can never gain one (an item
        # is only sent through its approval). Retrying it every pass would
        # change nothing, so it is marked, visibly, as having no follow up.
        _mark_followup(db, slug, bid, digest, now, 'no approval')
        return True
    ref = db.collection('manage_change_approvals').document(aid)
    snap = ref.get()
    doc = (snap.to_dict() or {}) if snap.exists else {}
    # Round 147 review (TR-9, SR-10, SR-15): every approval state ends in one
    # visible marker, so nothing is retried silently on every pass, and an
    # approval of another client is never settled or recorded here.
    if not snap.exists:
        _mark_followup(db, slug, bid, digest, now, 'approval missing')
        return True
    if doc.get('slug') not in (None, slug):
        _mark_followup(db, slug, bid, digest, now, 'approval of another client')
        return True
    if doc.get('status') in ('UNKNOWN', 'SENDING'):
        names = [n for n in [held.get('readback_resource')] if n]
        ref.update({'status': 'APPLIED', 'reconciled': {'basis': 'read back', 'at': now.isoformat(timespec='seconds'),
                    'preexisting': held.get('preexisting'), 'resource_names': names}},
                   option=db.write_option(last_update_time=snap.update_time))
        # Review SR-148O-4: the write log closes with this settlement.
        ours = held.get('preexisting') is False
        close_row('ap_' + str(aid)[:20], slug, held.get('customer') or doc.get('customer'), held.get('actor'),
                  'APPLIED' if ours else 'OBSERVED', aid, names, held.get('preexisting'), doc.get('operations'))
        if ours:
            note_applied(db, slug, held.get('customer') or doc.get('customer'), held.get('plan') or {}, aid, now)
    elif doc.get('status') == 'APPLIED' and (doc.get('reconciled') or {}).get('basis') != 'read back':
        # Google's own answer settled it and the writer's hook ran then.
        _mark_followup(db, slug, bid, digest, now, 'settled by receipt')
        return True
    elif doc.get('status') != 'APPLIED':
        _mark_followup(db, slug, bid, digest, now, f"approval {str(doc.get('status') or 'unknown').lower()}")
        return True
    followup = 'observed'
    if held.get('preexisting') is False:
        _loops, hooks, _s, _st = _engine()
        outcome = {}
        saved = hooks.from_manage(host, slug, held.get('actor') or '', doc,
                                  {'status': 'APPLIED (read back)', 'resourceNames': []}, aid, db=db,
                                  outcome=outcome)
        # Round 147 (Codex's round 142c review C02): the hook never raises and
        # answers None when the loop did not take the change. Kept in the
        # outbox (replayed, idempotent by run id) or refused (kept for a
        # person) is durable; only a change both stores lost is tried again.
        followup = 'saved' if saved is not None else (outcome.get('state') or 'lost')
        if followup == 'lost':
            return False
    _mark_followup(db, slug, bid, digest, now, followup)
    return True


def _mark_followup(db, slug, bid, digest, now, followup):
    batch_update(db.collection('clients').document(slug).collection(BATCHES).document(bid),
                 lambda items: items.__setitem__(digest, dict(items.get(digest) or {},
                                                              followup_at=now.isoformat(timespec='seconds'),
                                                              followup=followup))
                 if (items.get(digest) or {}).get('state') == 'applied' else None, db=db)


def sweep_readbacks(db, host, slug, now, limit=200, search=None):
    """Round 142c (Codex, round 142b remaining 3): the Brain's pass retries
    every read back that found its negative but whose approval or follow up
    was not settled (a store or hook failure the read back swallowed).
    Returns {"settled": n, "errors": n}.

    Round 148 (T148O): with `search` (the pass's own Google Ads reads), it
    also reads the account for every unconfirmed item due its next counted
    read (absent_state's rule, unchanged) and for every item that became
    absent, was withdrawn or was released in the last WATCH_DAYS (a late
    landing becomes 'landed_late' with one follow up), at most `limit` reads
    a pass, oldest checked first. A late landing whose follow up failed is
    tried again here without another read. Nothing is ever sent."""
    out = {"settled": 0, "errors": 0}
    col = db.collection('clients').document(slug).collection(BATCHES)
    pending = []
    for snap in col.stream():
        body = snap.to_dict() or {}
        due = [(digest, item) for digest, item in (body.get('items') or {}).items()
               if item.get('state') == 'applied' and item.get('observed') == 'read back'
               and not item.get('followup_at')]
        if due:
            pending.append((body.get('repair_attempted_at') or '', str(snap.id), due))
    for _, bid, due in sorted(pending)[:max(0, limit)]:
        # A failed item goes to the back of the next pass, rather than using
        # the first 200 slots on every pass forever. This preserves item CAS.
        try:
            col.document(bid).update({'repair_attempted_at': now.isoformat(timespec='microseconds')})
        except Exception:
            out['errors'] += 1
            continue  # One refused batch must not stop other recoveries.
        for digest, item in due:
            try:
                if reconcile_readback(db, host, slug, bid, digest, item, now):
                    out["settled"] += 1
            except Exception:  # noqa: BLE001 - tried again on the next pass
                out["errors"] += 1
    if search is not None:
        for snap in col.stream():
            for digest, item in ((snap.to_dict() or {}).get('items') or {}).items():
                if item.get('state') == 'landed_late' and not item.get('alerted_at'):
                    try:
                        _settle_late(db, slug, str(snap.id), digest, now)
                    except Exception:  # noqa: BLE001 - tried again on the next pass
                        out["errors"] += 1
        got = _reads(db, host, slug, now, search, limit)
        out["errors"] += got.pop('errors', 0)
        out.update(got)
    return out


def batch_update(ref, fn, tries=8, db=None):
    """Apply fn(items) under the store's own version check (the
    write_option precondition manage_actions uses); fn returns the value to
    hand back and may raise to refuse. A conflict reads again and reapplies
    only this change."""
    for _ in range(tries):
        snap = ref.get()
        doc = dict((snap.to_dict() or {}) if snap.exists else {})
        items = {k: dict(v) for k, v in (doc.get('items') or {}).items()}
        out = fn(items)
        if len(items) > BATCH_ITEMS:
            raise ValueError('This batch is full. Start a new review.')
        doc['items'] = items
        doc['updated_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')
        try:
            if not snap.exists:
                ref.create(doc)
            else:
                ref.update(doc, option=db.write_option(last_update_time=snap.update_time))
            return out
        except Exception as exc:
            if type(exc).__name__ not in ('AlreadyExists', 'Conflict', 'FailedPrecondition', 'Aborted', 'Exists'):
                raise
    raise RuntimeError('The batch kept changing; review again.')



def _number(v):
    """Round 134 (seen live: "Their clicks unknown" on a term with 9 clicks):
    Google returns 64 bit counts such as metrics.clicks as text, so a number
    written as text is still a number; anything else is not."""
    if isinstance(v, str) and re.fullmatch(r"-?\d+(\.\d+)?", v.strip()):
        return float(v)
    return v


def impact_total(rows, key):
    """The sum of one metric over the blocked rows, or None when any row's
    value cannot be read as a number (unknown, never a zero)."""
    values = [_number(r.get(key)) for r in rows]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
        return None
    out = sum(values)
    return int(out) if key == "clicks" and float(out).is_integer() else out


def _engine():
    try:
        from . import loops, loop_hooks, loop_search, loop_setup
    except ImportError:
        import loops, loop_hooks, loop_search, loop_setup
    return loops, loop_hooks, loop_search, loop_setup


def agency_viewer(slug):
    """Whether the signed in viewer is the agency (loop_routes.agency, which
    the app exposes as _loop_agency). A search term follow up is the
    agency's own work and never shown to a client's own sign in. The studio
    host carries no such check, so the app's is used; a host without one
    (a test harness) is the agency's."""
    import sys
    for name in ('app', 'portal.app'):
        fn = getattr(sys.modules.get(name), '_loop_agency', None)
        if callable(fn):
            try:
                return bool(fn(slug))
            except Exception:
                return False
    return True


def plan_key(plan):
    """The stored estimate's id: the exact change it was read for."""
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()[:32]


def prospective_scope(search, client, plan):
    """What the change will touch, derived on the server before approval:
    the ad group, the campaign, or the campaigns a list is attached to now
    (read the way the impact reads them). None when it cannot be read."""
    if plan.get('adGroupId'):
        return {'ad_group_ids': [str(plan['adGroupId'])]}
    if plan.get('campaignId'):
        return {'campaign_ids': [str(plan['campaignId'])]}
    if plan.get('listId'):
        try:
            rows = search(client, 'SELECT campaign.id FROM campaign_shared_set '
                                  f"WHERE shared_set.id = {int(plan['listId'])} "
                                  "AND campaign_shared_set.status = 'ENABLED' LIMIT 51", timeout=(4, 20))
        except Exception:
            return None
        return {'campaign_ids': sorted({str((r.get('campaign') or {}).get('id') or '') for r in rows} - {''})}
    return None


def checked_origin(db, slug, search, client, where, plan):
    """(origin, note): the follow up this change came from, kept only when
    this destination can touch that query. A search term follow up on
    record whose campaigns or ad groups share nothing with the destination
    is dropped, and the note says the change is followed on its own."""
    if not where:
        return None, ''
    loops, _hooks, _search, _setup = _engine()
    if where.get('kind') != 'search_term':
        return None, 'A negative is followed from its search term, so this pointer was not kept.'
    try:
        held = loops.get(db, slug, loops.loop_id(slug, where['kind'], where['key']))
    except Exception:
        held = None
    if not held:
        return where, ''
    scope = prospective_scope(search, client, plan)
    if scope is None:
        return where, ''
    if len(scope.get('campaign_ids') or []) > 50:
        # A list on more than fifty campaigns is not measured (the impact
        # refuses to count it too); its follow up would otherwise measure it
        # with the search term's own measurement.
        return None, ('This list is attached to more than fifty campaigns, so the change is followed as its own '
                      'Manage change and not measured.')
    why = loops.scope_conflict(held.get('scope') or {}, scope)
    if why:
        return None, why + ' It is followed as its own Manage change.'
    return where, ''

MAX_TERMS = 20
MAX_DESTINATIONS = 10
DESTINATION_CAP = 1000


def plans(value):
    """One flat change per (term, destination), refused rather than guessed."""
    rows = value.get('rows')
    destinations = value.get('destinations')
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_TERMS:
        raise ValueError(f'Select 1 to {MAX_TERMS} terms.')
    if not isinstance(destinations, list) or not 1 <= len(destinations) <= MAX_DESTINATIONS:
        raise ValueError(f'Select 1 to {MAX_DESTINATIONS} destinations.')
    result, seen = [], set()
    for row in rows:
        word, kind = row.get('text'), row.get('matchType')
        if not isinstance(word, str) or not word.strip() or len(word) > 80:
            raise ValueError('A negative keyword is 1 to 80 characters.')
        if kind not in ('EXACT', 'PHRASE', 'BROAD'):
            raise ValueError('Choose a match type.')
        for dest in destinations:
            level, key = dest.get('type'), str(dest.get('id', ''))
            if level not in ('list', 'campaign', 'adgroup'):
                # No account level destination is offered anywhere in this
                # flow. One mistake there is the whole account.
                raise ValueError('Applying to the whole account is not supported here.')
            if not re.fullmatch(r'[0-9]{1,20}', key):
                raise ValueError('That destination id is not a Google id.')
            unique = (word.strip(), kind, level, key)
            if unique in seen:
                continue
            seen.add(unique)
            action, field = {'list': ('add-negative', 'listId'),
                             'campaign': ('exclude-campaign-term', 'campaignId'),
                             'adgroup': ('exclude-term', 'adGroupId')}[level]
            result.append({'action': action, field: key,
                           'text': word.strip(), 'matchType': kind})
    return result


def protections(text, context):
    """What the account itself said should not be blocked.

    Not a refusal. A person may know something the saved context does not, and
    this flow ends in a human approval either way. It is said out loud before
    the change is prepared rather than discovered afterwards.
    """
    run = negatives.tokens(text)
    found = []
    for field in negatives.PROTECTED_FIELDS:
        for entry in re.split(r'[\n;,]', str(context.get(field) or '')):
            entry = entry.strip()
            if not entry:
                continue
            got = negatives.tokens(entry)
            if negatives._contains_run(got, run) or negatives._contains_run(run, got):
                found.append(
                    f'"{text}" overlaps "{entry}", which this account listed '
                    f'under {field}. Blocking it would also block that.')
    return found



# ------------------------------------------------ the levels that can block
AD_GROUP_CAP = 2000
CAMPAIGN_CAP = 2000
LIST_CAP = 5000
SET_CAP = 100

def existing_negatives(search, client, plan):
    """Every negative that could block a query at this destination.

    Round 76, from Codex: the earlier version read only the level the
    change was aimed at, so an ad group check missed the campaign above it
    and the lists attached to that campaign, and a query blocked higher up
    came back as not blocked. It also counted removed criteria and ignored
    its own row limits, so a truncated read looked like a complete one.

    Now every applicable level is read, removed criteria are excluded, and
    the answer carries whether it is complete. Returns (negatives, state)
    where state is 'complete', 'truncated' or 'failed'. Truncated and
    failed are both unknown to the caller, because a read that stopped
    early cannot prove nothing blocks a query.

    Reading these does not authorise writing one. There is no account
    level destination anywhere in this flow, and account level
    restrictions are not readable through these resources at all, which is
    itself a reason the answer is never stated as exhaustive.
    """
    held, truncated = [], False
    campaign = plan.get('campaignId')
    try:
        if 'adGroupId' in plan:
            rows = search(
                client, 'SELECT ad_group_criterion.keyword.text, '
                'ad_group_criterion.keyword.match_type, ad_group_criterion.resource_name, campaign.id '
                'FROM ad_group_criterion '
                f"WHERE ad_group.id = {plan['adGroupId']} "
                "AND ad_group_criterion.negative = TRUE "
                "AND ad_group_criterion.type = 'KEYWORD' "
                "AND ad_group_criterion.status != 'REMOVED' "
                f'LIMIT {AD_GROUP_CAP}', timeout=(4, 20))
            truncated |= len(rows) >= AD_GROUP_CAP
            for row in rows:
                word = (row.get('adGroupCriterion') or {}).get('keyword') or {}
                held.append({'text': word.get('text'),
                             'matchType': word.get('matchType'),
                             'level': 'ad group',
                             'resourceName': (row.get('adGroupCriterion') or {}).get('resourceName')})
                campaign = campaign or str((row.get('campaign') or {}).get('id') or '')

        sets = []
        if 'listId' in plan:
            sets = [str(plan['listId'])]
        elif campaign and str(campaign).isdigit():
            rows = search(
                client, 'SELECT campaign_criterion.keyword.text, '
                'campaign_criterion.keyword.match_type, campaign_criterion.resource_name FROM campaign_criterion '
                f'WHERE campaign.id = {campaign} '
                "AND campaign_criterion.negative = TRUE "
                "AND campaign_criterion.type = 'KEYWORD' "
                "AND campaign_criterion.status != 'REMOVED' "
                f'LIMIT {CAMPAIGN_CAP}', timeout=(4, 20))
            truncated |= len(rows) >= CAMPAIGN_CAP
            for row in rows:
                word = (row.get('campaignCriterion') or {}).get('keyword') or {}
                held.append({'text': word.get('text'),
                             'matchType': word.get('matchType'),
                             'level': 'campaign',
                             'resourceName': (row.get('campaignCriterion') or {}).get('resourceName')})
            links = search(
                client, 'SELECT shared_set.id FROM campaign_shared_set '
                f'WHERE campaign.id = {campaign} '
                "AND campaign_shared_set.status = 'ENABLED' "
                f'LIMIT {SET_CAP}', timeout=(4, 20))
            truncated |= len(links) >= SET_CAP
            sets = [str((r.get('sharedSet') or {}).get('id') or '')
                    for r in links]
        sets = [x for x in sets if x.isdigit()]
        if sets:
            rows = search(
                client, 'SELECT shared_set.name, shared_criterion.keyword.text, '
                'shared_criterion.keyword.match_type, shared_criterion.resource_name FROM shared_criterion '
                f"WHERE shared_set.id IN ({','.join(sets)}) "
                f'LIMIT {LIST_CAP}', timeout=(4, 20))
            truncated |= len(rows) >= LIST_CAP
            for row in rows:
                word = (row.get('sharedCriterion') or {}).get('keyword') or {}
                held.append({'text': word.get('text'),
                             'matchType': word.get('matchType'),
                             'level': 'list',
                             'list': (row.get('sharedSet') or {}).get('name'),
                             'resourceName': (row.get('sharedCriterion') or {}).get('resourceName')})
    except Exception:
        return [], 'failed'
    return ([n for n in held if n.get('text')],
            'truncated' if truncated else 'complete')



def find_negative(search, client, plan):
    """(the matching negative or None, coverage) at the plan's own level:
    the same reads prepare and the read back make (existing_negatives),
    with the resource name of what was found."""
    found, coverage = existing_negatives(search, client, plan)
    level = {'add-negative': 'list', 'exclude-campaign-term': 'campaign', 'exclude-term': 'ad group'}.get(
        plan.get('action'))
    for n in found:
        if (str(n.get('text') or '').lower() == str(plan.get('text') or '').lower()
                and n.get('matchType') == plan.get('matchType') and n.get('level') == level):
            return n, coverage
    return None, coverage


def _pacific():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(PASS_ZONE)
    except Exception:  # noqa: BLE001 - said in UTC instead
        return None


def next_pass(at):
    """The first scheduled Brain pass at or after `at` (UTC), or `at`
    itself when the zone cannot be read (then it is said as a time after
    which September checks, never as a pass)."""
    zone = _pacific()
    if zone is None or at is None:
        return at
    local = at.astimezone(zone)
    for days in range(0, 3):
        day = (local + datetime.timedelta(days=days)).date()
        for hour in PASS_HOURS:
            slot = datetime.datetime(day.year, day.month, day.day, hour, PASS_MINUTE, tzinfo=zone)
            if slot >= local:
                return slot.astimezone(datetime.timezone.utc)
    return at


def said(at):
    """A time as a person reads it: "4:50 PM Pacific time on Oct 4"."""
    if at is None:
        return ''
    zone = _pacific()
    if zone is None:
        t = at.astimezone(datetime.timezone.utc)
        return f"{t.strftime('%I:%M %p').lstrip('0')} UTC on {t.strftime('%b')} {t.day}"
    t = at.astimezone(zone)
    return f"{t.strftime('%I:%M %p').lstrip('0')} Pacific time on {t.strftime('%b')} {t.day}"


def counted_reads(item):
    """The absent reads absent_state counts: at or after ABSENT_WAIT from
    the send. A read inside that wait (the immediate one) is kept but
    never counted."""
    sent = _when(item.get('sending_at'))
    if sent is None:
        return []
    return sorted(t for t in (_when(x) for x in item.get('absent_reads') or [])
                  if t and t >= sent and t - sent >= ABSENT_WAIT)


def read_due(item, now):
    """When the next counted read of an unconfirmed item may happen (the
    existing rule), or None when the item is not waiting on one."""
    if not waiting(item, now) and item.get('state') != 'sending':
        return None
    sent = _when(item.get('sending_at'))
    if sent is None:
        return None
    reads = [t for t in counted_reads(item) if t <= now]
    return sent + ABSENT_WAIT if not reads else reads[-1] + ABSENT_GAP


def watch_from(item):
    """When the late landing watch started: the moment the item became
    absent, was withdrawn or was released."""
    state = item.get('state')
    if state == 'absent':
        return _when(item.get('absent_at')) or (counted_reads(item) or [None])[-1]
    if state == 'withdrawn':
        return _when((item.get('withdrawn') or {}).get('at'))
    if state == 'released':
        return _when((item.get('released') or {}).get('at'))
    return None


def watch_due(item, now):
    """Whether the late landing watch reads this item on this pass: within
    WATCH_DAYS of the start, at most once per WATCH_GAP."""
    start = watch_from(item)
    if item.get('state') not in WATCHED or start is None or now - start > WATCH_DAYS or now < start \
            or item.get('watch_ended'):
        return False
    last = _when(item.get('watch_read_at'))
    return last is None or now - last >= WATCH_GAP


def check_due(item, now):
    """Whether an unconfirmed (or withdrawn, still waiting) item is due its
    next counted read."""
    due = read_due(item, now)
    return due is not None and now >= due and waiting(item, now)


def next_check(item, now):
    """The pass at which September reads this item again on its own."""
    due = read_due(item, now)
    if due is None:
        return None
    return next_pass(max(due, now))


def _where(plan):
    if plan.get('listId'):
        return 'the negative list'
    if plan.get('campaignId'):
        return 'the campaign'
    return 'the ad group'


def removal_how(plan):
    """How a person reviews a removal. A removal is a change like any
    other: it goes through approval, and September never removes on its
    own."""
    if plan.get('action') == 'add-negative':
        return ('To take it out, open this negative list in Manage and prepare its removal; it goes through '
                'approval like any change.')
    return ('Manage has no removal for a campaign or ad group negative yet, so review it in Google Ads. '
            'September never removes it on its own.')


def words(item, now=None):
    """What the batch screen says for an item's state (T148O)."""
    now = now or _utcnow()
    state = item.get('state')
    plan = item.get('plan') or {}
    if state == 'refused':
        why = str(item.get('error') or item.get('why') or '').strip()
        if item.get('refused_by') == 'google':
            return f'Google refused this change, so nothing was applied. Google said: {why}'
        if item.get('refused_by') == 'september':
            return why or 'September could not sign in to Google Ads, so nothing was sent.'
        return f'Not applied: {why}' if why else 'Not applied.'
    if state == 'applied':
        if item.get('observed') == 'read back':
            return read_back_words(item.get('preexisting'))
        return 'Applied to the account.'
    if stuck(item, now) or state == 'sending':
        nxt = next_check(item, now)
        when = said(nxt)
        first = item.get('first_read') or {}
        seen = ('the account does not show the change yet' if first.get('coverage') == 'complete' or
                item.get('absent_reads') else
                'the account could not be read in full just now' if first else
                'September has not seen the change in the account yet')
        return (f'Waiting: Google did not answer, and {seen}. It may still arrive, so it is never sent again. '
                + (f'September checks the account again automatically on its scheduled pass at about {when}. '
                   if when else 'September checks the account again automatically on its next scheduled pass. ')
                + 'After two clean reads at least ten minutes apart, the first twenty minutes after the send, it '
                  'can be reviewed again. You can stop this change at any time.')
    if state == 'withdrawn':
        if waiting(item, now):
            return 'Withdrawn. September will not send this change again. ' + withdrawn_why(item, now)
        return ('Withdrawn, and not in the account on two clean reads, so it can be reviewed again. For seven '
                'days September keeps reading the account and tells you if this negative appears.')
    if state == 'absent':
        return ('Not in the account on two clean reads, so it can be reviewed again. For seven days September keeps '
                'reading the account and tells you if the change appears after all.')
    if state == 'released':
        return ('Released after a check in Google Ads. It can be reviewed again. For seven days September keeps '
                'reading the account and tells you if the change appears after all.')
    if state == 'landed_late':
        return (f'This negative is now in the account at {_where(plan)}. It may be the lost request landing late, '
                f'or someone added it in Google Ads. {removal_how(plan)}')
    if state == 'failed':
        return 'Not applied: ' + str(item.get('error') or 'refused before it was sent.')
    if state == 'not_ready':
        return str(item.get('why') or 'Not ready.')
    if state == 'prepared':
        return 'Google validated this change. Awaiting your approval.'
    if state == 'preparing':
        return 'Being prepared.'
    return ''


def _alert_late(db, slug, bid, digest, item, now):
    """One follow up (manage_change, keyed by the item) saying a change that
    was not confirmed has now appeared in Google Ads, with how to review a
    removal. Idempotent: an existing follow up is left as it is. True when
    the follow up is on record."""
    loops, _hooks, _s, _st = _engine()
    plan = item.get('plan') or {}
    key = 'late-' + str(digest).replace('~', '-')[:40]
    name = str((item.get('landed') or {}).get('resource') or '')
    # Review TR-148O-3: September cannot tell a late landing from someone
    # adding the same negative in Google Ads, so both are named; a deliberate
    # addition through September ends the watch before this (added_since).
    sentence = (f'This negative is now in the account: "{plan.get("text")}" '
                f'({str(plan.get("matchType") or "").lower()} match) at {_where(plan)}. It may be the lost request '
                f'landing late, or someone added it in Google Ads. {removal_how(plan)}')
    scope = ({'ad_group_ids': [str(plan['adGroupId'])]} if plan.get('adGroupId') else
             {'campaign_ids': [str(plan['campaignId'])]} if plan.get('campaignId') else {})
    sighting = {'kind': 'manage_change', 'key': key, 'read': 'complete', 'severity': 'high',
                'title': 'A negative that was not confirmed is now in the account',
                'sentence': sentence[:600],
                'lines': [f'Seen in the account {said(now)}', f'Earlier state: {item.get("landed", {}).get("from")}']
                + ([f'Resource: {name}'] if name else []),
                'facts': {'batch': bid, 'item': digest, 'action': plan.get('action'), 'resource': name},
                'premise': {'landed_late': digest}, 'scope': scope}
    lid = loops.loop_id(slug, 'manage_change', key)
    loops.mutate(db, slug, lid, lambda rec: None if rec else loops.sight(None, slug, sighting, now))
    return True


def _settle_late(db, slug, bid, digest, now):
    """The follow up for a late landing, once; the item records it."""
    snap = db.collection('clients').document(slug).collection(BATCHES).document(bid).get()
    item = (((snap.to_dict() or {}).get('items') or {}).get(digest) or {}) if snap.exists else {}
    if item.get('state') != 'landed_late' or item.get('alerted_at'):
        return False
    _alert_late(db, slug, bid, digest, item, now)
    batch_update(db.collection('clients').document(slug).collection(BATCHES).document(bid),
                 lambda items: items.__setitem__(digest, dict(items[digest], alerted_at=now.isoformat(
                     timespec='seconds'))) if (items.get(digest) or {}).get('state') == 'landed_late' else None,
                 db=db)
    return True


def record_read(db, slug, bid, digest, now, there, coverage, name='', immediate=False):
    """One read of an item, applied under the batch's version check. There:
    an unconfirmed item becomes applied (observed, read back); a watched
    one becomes landed_late. Not there on a complete read: an unconfirmed
    item keeps the read (absent_state decides whether it counts); a watched
    one records when it was read. Returns the item's state after it."""
    out = {}
    stamp = now.isoformat(timespec='seconds')

    def mark(items):
        cur = items.get(digest) or {}
        if not cur:
            return
        if stuck(cur, now) or cur.get('state') == 'sending':
            if there:
                items[digest] = dict(cur, state='applied', readback=stamp, observed='read back',
                                     readback_resource=name)
            elif coverage == 'complete':
                reads = list(cur.get('absent_reads') or []) + [stamp]
                nxt = dict(cur, absent_reads=reads[-6:], checked_at=stamp)
                if absent_state(nxt, now):
                    nxt['state'] = 'absent'
                    nxt['absent_at'] = stamp
                items[digest] = nxt
            else:
                items[digest] = dict(cur, checked_at=stamp)
            if immediate:
                items[digest]['first_read'] = {'at': stamp, 'found': bool(there), 'coverage': coverage}
        elif cur.get('state') in WATCHED:
            if there and cur.get('watch_ended'):
                items[digest] = dict(cur, checked_at=stamp)
            elif there:
                items[digest] = dict(cur, state='landed_late', landed={'at': stamp, 'from': cur.get('state'),
                                                                       'resource': name})
            elif coverage == 'complete':
                nxt = dict(cur, watch_read_at=stamp)
                if waiting(cur, now):
                    # A withdrawn change still waits on the release rule:
                    # this clean read counts toward it exactly as for an
                    # unknown one (review TR-148O-1).
                    nxt['absent_reads'] = (list(cur.get('absent_reads') or []) + [stamp])[-6:]
                    if absent_state(nxt, now):
                        nxt['absent_at'] = stamp
                items[digest] = nxt
            else:
                items[digest] = dict(cur, checked_at=stamp)
        out['state'] = items[digest].get('state')
        out['item'] = dict(items[digest])
    batch_update(db.collection('clients').document(slug).collection(BATCHES).document(bid), mark, db=db)
    return out


def close_transition(slug, before, after):
    """The closing write log row for what a read changed (SR-148O-4):
    absent when the release rule held, observed when an unconfirmed change
    appeared after all. A read that settles an approval to APPLIED writes
    its row in reconcile_readback."""
    aid = after.get('approval') or before.get('approval')
    if not aid:
        return
    became = after.get('state')
    released = (became == 'absent' and before.get('state') != 'absent') or (
        became == 'withdrawn' and after.get('absent_at') and not before.get('absent_at'))
    if released:
        close_row('ap_' + str(aid)[:20], slug, after.get('customer'), after.get('actor'), 'ABSENT', aid, [],
                  after.get('preexisting'))
    elif became == 'landed_late' and before.get('state') != 'landed_late':
        name = (after.get('landed') or {}).get('resource')
        close_row('ap_' + str(aid)[:20], slug, after.get('customer'), after.get('actor'), 'OBSERVED', aid,
                  [name] if name else [], after.get('preexisting'),
                  note='this negative appeared in the account after the lost request was not confirmed; it may be '
                       'that request landing late, or someone added it in Google Ads')


def _reads(db, host, slug, now, search, limit):
    """The Brain's own reads (T148O): an unconfirmed item due its next
    counted read, and a watched item within its seven days. Oldest checked
    first, at most `limit` reads a pass, one account read per destination."""
    out = {'read': 0, 'applied': 0, 'absent': 0, 'landed_late': 0, 'errors': 0}
    if search is None or host is None:
        return out
    try:
        client = host._client_row(slug) or {}
    except Exception:  # noqa: BLE001
        return dict(out, errors=1)
    try:
        try:
            import studio_host as sh
        except ImportError:  # pragma: no cover - package layout
            from portal import studio_host as sh
        customer = str(sh._account_id(client))
    except Exception:  # noqa: BLE001 - no account, no reads
        return dict(out, errors=1)
    col = db.collection('clients').document(slug).collection(BATCHES)
    due = []
    for snap in col.stream():
        for digest, item in ((snap.to_dict() or {}).get('items') or {}).items():
            if item.get('customer') not in (None, customer):
                continue  # read only in the account it was sent to
            if check_due(item, now) or watch_due(item, now):
                due.append((str(item.get('checked_at') or item.get('watch_read_at') or ''), str(snap.id), digest,
                            item))
    cache = {}
    for _, bid, digest, item in sorted(due)[:max(0, limit)]:
        plan = item.get('plan') or {}
        if item.get('state') in WATCHED and not item.get('watch_ended') and \
                added_since(db, slug, customer, item, watch_from(item)):
            # Review TR-148O-1 and 3: September applied this same negative
            # again through another approval (its own receipt or a read back
            # that proved it absent first), so the negative appearing now is
            # that addition, not the original landing late. Preparing again
            # alone never ends the watch. Said on the item.
            try:
                batch_update(col.document(bid), lambda items, d=digest: items.__setitem__(d, dict(
                    items[d], watch_ended='added again by a later approval'))
                    if (items.get(d) or {}).get('state') in WATCHED else None, db=db)
            except Exception:  # noqa: BLE001 - checked again next pass
                out['errors'] += 1
            if not waiting(item, now):
                continue
            # A withdrawn change still waiting keeps its counted reads for
            # the release rule; it is never reported as landing late now.
            item = dict(item, watch_ended='added again by a later approval')
        where = json.dumps({k: plan.get(k) for k in ('action', 'listId', 'campaignId', 'adGroupId')},
                           sort_keys=True)
        try:
            if where not in cache:
                cache[where] = existing_negatives(search, client, plan)
            found, coverage = cache[where]
            level = {'add-negative': 'list', 'exclude-campaign-term': 'campaign',
                     'exclude-term': 'ad group'}.get(plan.get('action'))
            hit = next((n for n in found if str(n.get('text') or '').lower() == str(plan.get('text') or '').lower()
                        and n.get('matchType') == plan.get('matchType') and n.get('level') == level), None)
            got = record_read(db, slug, bid, digest, now, hit is not None, coverage,
                              name=str((hit or {}).get('resourceName') or ''))
            out['read'] += 1
            close_transition(slug, item, got.get('item') or {})
            state = got.get('state')
            if state == 'applied':
                out['applied'] += 1
                reconcile_readback(db, host, slug, bid, digest, got.get('item') or item, now)
            elif state == 'absent' and item.get('state') != 'absent':
                out['absent'] += 1
            elif state == 'landed_late' and item.get('state') != 'landed_late':
                out['landed_late'] += 1
                _settle_late(db, slug, bid, digest, now)
        except Exception:  # noqa: BLE001 - read again on the next pass
            out['errors'] += 1
    return out


def make_blueprint(host):
    from flask import Blueprint, request, jsonify
    try:
        from . import studio_host as sh, manage_actions, optimization_context as contexts
    except ImportError:
        import studio_host as sh, manage_actions, optimization_context as contexts
    bp = Blueprint('negative_review', __name__)

    def auth(slug, write=False):
        actor = host.authorize(slug, write=write)
        if write:
            host.verify_csrf(request)
        return actor

    @bp.errorhandler(ValueError)
    def bad(exc):
        return jsonify(error=str(exc)), 400

    def body():
        if request.content_length and request.content_length > 100000:
            raise ValueError('Request too large.')
        value = request.get_json(silent=True)
        if not isinstance(value, dict):
            raise ValueError('JSON object required.')
        return value

    @bp.get('/<slug>/optimize/negative-destinations')
    def destinations(slug):
        auth(slug)
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        queries = {
            'campaign': ("SELECT campaign.id, campaign.name FROM campaign "
                         "WHERE campaign.status != 'REMOVED' LIMIT 1000", 'campaign'),
            'adgroup': ("SELECT ad_group.id, ad_group.name, campaign.name FROM ad_group "
                        "WHERE ad_group.status != 'REMOVED' "
                        "AND campaign.status != 'REMOVED' LIMIT 1000", 'adGroup'),
            'list': ("SELECT shared_set.id, shared_set.name FROM shared_set "
                     "WHERE shared_set.type = 'NEGATIVE_KEYWORDS' "
                     "AND shared_set.status = 'ENABLED' LIMIT 1000", 'sharedSet')}
        output = []
        for level, (query, key) in queries.items():
            rows = sh._gads_search(client, query, timeout=(4, 20))
            if len(rows) >= DESTINATION_CAP:
                raise ValueError('The destination list reached its limit, so it '
                                 'is not complete. Narrow the account selection '
                                 'before continuing.')
            output.extend({'type': level, 'id': str(r[key]['id']),
                           'name': r[key].get('name', ''),
                           'campaign': (r.get('campaign') or {}).get('name', '')}
                          for r in rows)
        return jsonify(items=output)

    def existing_negatives_here(client, plan):
        return existing_negatives(sh._gads_search, client, plan)

    def exact_negative(client, plan):
        """(whether this exact negative is at this destination, coverage)."""
        found, coverage = find_negative(sh._gads_search, client, plan)
        return found is not None, coverage

    @bp.post('/<slug>/optimize/negative-impact')
    def impact(slug):
        actor = auth(slug, True)
        selected = plans(body())
        if len(selected) != 1:
            raise ValueError('Inspect one change at a time.')
        plan = selected[0]
        client = host._client_row(slug)
        if not client:
            raise ValueError('This client is not on record.')
        if 'listId' in plan:
            linked = sh._gads_search(
                client, 'SELECT campaign.id FROM campaign_shared_set '
                f"WHERE shared_set.id = {plan['listId']} "
                "AND campaign_shared_set.status = 'ENABLED' LIMIT 51",
                timeout=(4, 20))
            if len(linked) > 50:
                return jsonify(state='unavailable', scope=plan,
                               reason='This list is attached to more than fifty '
                                      'campaigns, so the effect was not counted. '
                                      'Inspect a narrower scope.')
            scopes = [{'campaignId': str(r['campaign']['id'])} for r in linked]
        else:
            scopes = [{k: plan[k] for k in ('campaignId', 'adGroupId') if k in plan}]

        rows, capped = [], False
        for scope in scopes:
            data = host.manage_view(slug, actor, 'searchterms',
                                    {'scope': scope, 'dateRange': 'LAST_30_DAYS',
                                     'columns': ['cost', 'clicks', 'conversions']})
            if data.get('state') != 'complete':
                return jsonify(state='unavailable', scope=plan,
                               reason='The search term report for this '
                                      'destination could not be read, so the '
                                      'effect is unknown rather than none.')
            rows.extend(data.get('rows') or [])
            capped |= bool(data.get('capped'))

        found = [r for r in rows
                 if negatives.blocks(plan['text'], plan['matchType'], r.get('term'))]

        def total(key):
            return impact_total(found, key)

        held, coverage = existing_negatives_here(client, plan)
        already = [n for n in held
                   if negatives.blocks(n.get('text'), n.get('matchType'), plan['text'])]
        try:
            context = (contexts.read(sh._db(), slug) or {}).get('context') or {}
        except Exception:
            context = {}
        # Round 132 (L36): what the person read is kept, so the approval
        # prepared next carries it as the change's before; and the last
        # measured negative in this same destination is shown beside it.
        estimate = {'terms': len(found), 'cost': total('cost'), 'clicks': total('clicks'),
                    'conversions': total('conversions'), 'capped': capped, 'window': 'LAST_30_DAYS',
                    'examples': [r.get('term') for r in found[:3]], 'actor': actor,
                    'at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
                    'plan': plan, 'read_id': hashlib.sha256(os.urandom(16)).hexdigest()[:16],
                    # Round 142: the scope it was read over, checked again at
                    # prepare and at apply.
                    'scope': ({'ad_group_ids': [str(plan['adGroupId'])]} if plan.get('adGroupId') else
                              {'campaign_ids': sorted({s['campaignId'] for s in scopes})}),
                    'customer': sh._account_id(client)}
        try:
            (sh._db().collection('clients').document(slug).collection(ESTIMATES)
             .document(plan_key(plan)).set(estimate))
        except Exception:
            pass
        try:
            last = _engine()[2].last_measured(sh._db(), slug, plan) if agency_viewer(slug) else None
        except Exception:
            last = None
        return jsonify(
            lastMeasured=last,
            state='estimated', terms=len(found), cost=total('cost'),
            clicks=total('clicks'), conversions=total('conversions'),
            examples=found[:10], capped=capped, scope=plan,
            blocked=already[:5],
            # A hit is a hit whatever the coverage was. A miss only means
            # 'not blocked' when every applicable level was read to the end.
            blockedState=('already_blocked' if already else
                          'not_blocked' if coverage == 'complete' else 'unknown'),
            blockedCoverage=coverage,
            blockedScope='Read at the ad group, its campaign and the lists '
                         'attached to that campaign. Account level '
                         'restrictions are not readable here, so this is never '
                         'an exhaustive answer.',
            protected=protections(plan['text'], context),
            note='Counted from the queries this destination actually returned '
                 'over the last thirty days. A negative applies to every future '
                 'query, so this is what it would have blocked, not what it '
                 'will block. Queries Google did not return are not counted.')

    def estimate_for(slug, actor, plan):
        """The impact this person read for this exact change, when it is
        recent; None otherwise (the before is then absent, never guessed)."""
        try:
            snap = (sh._db().collection('clients').document(slug).collection(ESTIMATES)
                    .document(plan_key(plan)).get())
            held = (snap.to_dict() or {}) if snap.exists else {}
            at = datetime.datetime.fromisoformat(str(held.get('at') or ''))
        except Exception:
            return None
        if at.tzinfo is None:
            return None
        age = datetime.datetime.now(datetime.timezone.utc) - at
        client = host._client_row(slug) or {}
        if (held.get('actor') != actor or held.get('plan') != plan
                or held.get('customer') != sh._account_id(client)
                or age < datetime.timedelta(0) or age > datetime.timedelta(hours=ESTIMATE_HOURS)):
            return None
        return {k: held.get(k) for k in ('terms', 'cost', 'clicks', 'conversions', 'capped', 'window', 'examples',
                                         'at', 'scope', 'read_id')}

    def batch_ref(slug, bid):
        return sh._db().collection('clients').document(slug).collection(BATCHES).document(bid)

    @bp.post('/<slug>/optimize/negative-prepare')
    def prepare(slug):
        actor = auth(slug, True)
        value = body()
        client = host._client_row(slug) or {}
        _loops, hooks, _search, _setup = _engine()
        # Round 132 (L36): the follow up the editor was opened from. Only a
        # pointer: the scope is derived again here and at apply.
        where = hooks.origin(value.get('origin'))
        bid = batch_id(value.get('batchId'))
        bref = batch_ref(slug, bid)
        customer = str(sh._account_id(client))
        output = []
        for plan in plans(value):
            # Round 142 (Codex): readiness is decided here, on the server,
            # not by a disabled button: no recent, uncapped impact read of
            # this exact change by this person, no approval.
            before = estimate_for(slug, actor, plan)
            why = ready_why(before, plan, prospective_scope(sh._gads_search, client, plan))
            if not why:
                why = conversions_why(before, value.get('confirm_conversions'))
            digest = item_digest(slug, actor, customer, plan, (before or {}).get('read_id'))

            preexisting = None
            if not why:
                # Round 142b (Codex R142 remaining 4): a negative already in
                # the account is never prepared again, so a later read that
                # finds it can be counted as this request's.
                there, coverage = exact_negative(client, plan)
                preexisting = True if there else (False if coverage == 'complete' else None)
                if there:
                    why = 'This exact negative is already in the account at this destination, so nothing is prepared.'
            if not why:
                try:
                    claim_operation(sh._db(), slug, customer, plan, bid, digest,
                                    gone=lambda p=preexisting: p is False)
                except ValueError as exc:
                    output.append({'plan': plan, 'item': digest, 'state': 'refused', 'error': str(exc)})
                    continue
            attempt = hashlib.sha256(os.urandom(16)).hexdigest()

            def claim(items, plan=plan, digest=digest, why=why):
                held = items.get(digest) or {}
                if held.get('state') == 'withdrawn' and not releasable(held):
                    # Review TR-148O-1: stopped, but the release rule has not
                    # held yet, so it is not prepared again.
                    return held
                if held.get('state') in WATCHED + ('landed_late',):
                    # Preparing the same change again never ends the late
                    # landing watch of the request that was lost: that item
                    # is kept under its own key and read for its seven days.
                    n = 1 + sum(1 for k in items if str(k).startswith(digest + '~'))
                    items[f'{digest}~{n}'] = dict(held, archived_from=digest)
                if held.get('state') in FINAL + BUSY:
                    # An expired READY approval cannot be sent by Manage. Only
                    # that provably unused case can release a prepared item.
                    expired = False
                    if held.get('state') == 'prepared' and held.get('approval'):
                        a = sh._db().collection('manage_change_approvals').document(held['approval']).get()
                        approval = (a.to_dict() or {}) if a.exists else {}
                        expired = (approval.get('status') == 'READY' and
                                   approval.get('expires', float('inf')) < datetime.datetime.now(datetime.timezone.utc).timestamp())
                    if not expired and not stalled_preparation(held):
                        return held
                items[digest] = {'plan': plan, 'state': 'not_ready' if why else 'preparing', 'why': why,
                                 'actor': actor, 'customer': customer, 'attempt': attempt, 'estimate_at': (before or {}).get('at'),
                                 'estimate_id': (before or {}).get('read_id'), 'preexisting': preexisting,
                                 'preparing_at': _utcnow().isoformat(timespec='seconds')}
                return None
            try:
                held = batch_update(bref, claim, db=sh._db())
            except ValueError as exc:
                output.append({'plan': plan, 'item': digest, 'state': 'refused', 'error': str(exc)})
                continue
            if held:
                # A replay of an item already applied or still unconfirmed:
                # nothing is prepared again.
                output.append({'plan': plan, 'item': digest, 'state': held.get('state'),
                               'error': {'preparing': 'This change is being prepared. Wait for that request to finish.',
                                         'prepared': 'Already prepared. Use the existing approval; it has not been replaced.',
                                         'applied': 'Already applied in this batch.',
                                         'sending': 'This change is being applied now.',
                                         'unknown': 'This change is unconfirmed: read it back before trying it '
                                                    'again.',
                                         'withdrawn': withdrawn_why(held)}.get(held.get('state'), '')})
                continue
            if why:
                output.append({'plan': plan, 'item': digest, 'state': 'not_ready', 'error': why,
                               **({'confirm': 'conversions'} if why == CONVERTED_WHY else {})})
                continue
            if not owns_operation(sh._db(), slug, customer, plan, bid, digest):
                # Taken over after this preparer stalled: no approval is made.
                def lost(items, digest=digest, attempt=attempt):
                    if (items.get(digest) or {}).get('attempt') == attempt:
                        items[digest] = dict(items[digest], state='refused', why='Another review took this change over.')
                batch_update(bref, lost, db=sh._db())
                output.append({'plan': plan, 'item': digest, 'state': 'refused',
                               'error': 'Another review took this change over. Reload its status.'})
                continue
            origin, note = checked_origin(sh._db(), slug, sh._gads_search, client, where, plan)
            try:
                result = manage_actions.change(host, slug, actor, {'plan': plan, 'origin': origin},
                                               negative_batch={'batch': bid, 'item': digest},
                                               preexisting=preexisting)
            except Exception as exc:
                result = {'error': host._read_error(exc)}
            state = 'prepared' if result.get('approval') else 'refused'
            approval_id = (hashlib.sha256(str(result['approval']).encode()).hexdigest()
                           if result.get('approval') else '')

            def settle(items, digest=digest, state=state, approval_id=approval_id, result=result):
                current = items.get(digest) or {}
                if current.get('state') != 'preparing' or current.get('attempt') != attempt:
                    raise ValueError('This preparation no longer owns the item.')
                items[digest] = dict(items.get(digest) or {}, state=state, approval=approval_id,
                                     error=str(result.get('error') or (result.get('compile') or {}).get('error')
                                               or (result.get('googleValidate') or {}).get('error') or '')[:300])
            try:
                batch_update(bref, settle, db=sh._db())
            except Exception:  # noqa: BLE001 - the approval stands; apply then refuses it and says why
                pass
            result = dict(result, item=digest, state=state)
            if result.get('approval'):
                before = estimate_for(slug, actor, plan)
                if before:
                    try:
                        (sh._db().collection('manage_change_approvals')
                         .document(hashlib.sha256(str(result['approval']).encode()).hexdigest())
                         .update({'before': {'estimate': before}}))
                    except Exception:
                        pass
            output.append({'plan': plan, **result, 'origin': origin, 'originNote': note})
        return jsonify(items=output, batchId=bid)

    @bp.get('/<slug>/optimize/negative-batch/<bid>')
    def batch_read(slug, bid):
        """Each item's own state: applied, failed, unknown, prepared or
        never attempted. Only the person's own items."""
        actor = auth(slug)
        snap = batch_ref(slug, batch_id(bid)).get()
        items = ((snap.to_dict() or {}).get('items') or {}) if snap.exists else {}
        now = _utcnow()

        def shown(v):
            out = {x: v.get(x) for x in ('plan', 'state', 'error', 'readback', 'followup')}
            nxt = next_check(v, now)
            # Round 148 (T148O): what the screen says for each state, and
            # when September reads an unconfirmed change again.
            out.update(words=words(v, now), nextCheck=nxt.isoformat(timespec='seconds') if nxt else None,
                       canStop=bool(stuck(v, now) or v.get('state') == 'absent'))
            return out
        return jsonify(batchId=bid, items={k: shown(v) for k, v in items.items() if v.get('actor') == actor})

    @bp.post('/<slug>/optimize/negative-readback')
    def readback(slug):
        """An unconfirmed item read back from the account. There: applied
        (said as observed, and as this request's only when the negative was
        not there before it was prepared). Not there on a complete read: the
        read is kept; two of them, the first ABSENT_WAIT after the send and
        ABSENT_GAP apart, mark it absent: reviewable again by a person
        (Jefe's rule). Never resent from here."""
        actor = auth(slug, True)
        value = body()
        bid = batch_id(value.get('batchId'))
        digest = str(value.get('item') or '')[:40]
        bref = batch_ref(slug, bid)
        snap = bref.get()
        held = (((snap.to_dict() or {}).get('items') or {}).get(digest) or {}) if snap.exists else {}
        withdrawn = held.get('state') == 'withdrawn' and waiting(held)
        if held.get('actor') != actor or not (stuck(held) or withdrawn
                                              or (held.get('state') == 'applied' and held.get('readback'))):
            raise ValueError('Only an unconfirmed change of yours is read back.')
        plan = held['plan']
        client = host._client_row(slug) or {}
        if held.get('customer') != str(sh._account_id(client)):
            raise ValueError('The connected account changed. Read back this change in its original account.')
        found, coverage = find_negative(sh._gads_search, client, plan)
        there = found is not None
        name = str((found or {}).get('resourceName') or '')
        if not there and coverage != 'complete':
            return jsonify(item=digest, state=held.get('state') if withdrawn else 'unknown',
                           reason='The account could not be read in full, so it is still unconfirmed.')
        now = _utcnow()
        if withdrawn:
            # Review TR-148O-1: a stopped change is read on the same rule;
            # found, it is told as possibly landing late (never applied).
            got = record_read(sh._db(), slug, bid, digest, now, there, coverage, name=name)
            after = got.get('item') or {}
            close_transition(slug, held, after)
            if after.get('state') == 'landed_late':
                try:
                    _settle_late(sh._db(), slug, bid, digest, now)
                except Exception:
                    pass  # the Brain's pass says it (sweep_readbacks)
            return jsonify(item=digest, state=after.get('state'), reason=words(after, now))
        out = {}

        def mark(items):
            cur = items.get(digest) or {}
            if cur.get('state') == 'applied' and cur.get('readback'):
                out['state'] = 'applied'
                out['item'] = dict(cur)
                return
            if not stuck(cur):
                raise ValueError('This change was settled by another read.')
            if there:
                items[digest] = dict(cur, state='applied', readback=now.isoformat(timespec='seconds'),
                                     observed='read back', readback_resource=name)
                out['state'] = 'applied'
                out['item'] = dict(items[digest])
                return
            reads = list(cur.get('absent_reads') or []) + [now.isoformat(timespec='seconds')]
            nxt = dict(cur, absent_reads=reads[-6:])
            if absent_state(nxt, now):
                nxt['state'] = 'absent'
                nxt['absent_at'] = now.isoformat(timespec='seconds')
            items[digest] = nxt
            out['state'] = nxt.get('state')
            out['item'] = dict(nxt)
        batch_update(bref, mark, db=sh._db())
        if out.get('state') == 'applied':
            try:
                reconcile_readback(sh._db(), host, slug, bid, digest, out.get('item') or held, now)
            except Exception:
                pass  # the Brain's pass retries it (sweep_readbacks)
            return jsonify(item=digest, state='applied', reason=read_back_words(held.get('preexisting')))
        close_transition(slug, held, out.get('item') or {})
        if out.get('state') == 'absent':
            return jsonify(item=digest, state='absent',
                           reason='Not in the account on two complete reads at least ten minutes apart, the first twenty '
                                  'minutes after the send, so this change can be reviewed again. This does not prove '
                                  'Google never applied the lost request; if it shows up later, preparing finds the '
                                  'negative already in the account.')
        return jsonify(item=digest, state='unknown',
                       reason='Not in the account on this read. It can be reviewed again after two complete reads at '
                              'least ten minutes apart, the first twenty minutes after the send, or released by '
                              'someone with setup access who checked Google Ads. Do not resend it.')

    @bp.post('/<slug>/optimize/negative-release')
    def release(slug):
        """Someone with setup access (an agency owner, admin or manager; the
        access matrix's setup capability) releases a stuck change with a written reason,
        after checking Google Ads. Logged on the item; nothing is sent."""
        actor = host.authorize(slug, write=True, cap='setup')
        host.verify_csrf(request)
        value = body()
        bid = batch_id(value.get('batchId'))
        digest = str(value.get('item') or '')[:40]
        why = ' '.join(str(value.get('why') or '').split())[:300]
        if len(why) < 10:
            raise ValueError('Say what you checked in Google Ads before releasing this change.')
        now = _utcnow()

        def mark(items):
            cur = items.get(digest) or {}
            if not waiting(cur, now):
                raise ValueError('Only an unconfirmed change can be released.')
            items[digest] = dict(cur, state='released', released={'by': actor, 'at': now.isoformat(timespec='seconds'),
                                                                  'why': why})
        batch_update(batch_ref(slug, bid), mark, db=sh._db())
        return jsonify(item=digest, state='released',
                       reason='Released. It can be reviewed again; if it later appears in the account, it is '
                              'recorded as observed, never as a result.')

    @bp.post('/<slug>/optimize/negative-withdraw')
    def withdraw(slug):
        """Round 148 (T148O): the person changed their mind. Their own
        unconfirmed or absent change becomes 'withdrawn': it can be reviewed
        again, nothing is ever sent again on its own, and for WATCH_DAYS the
        Brain's pass keeps reading the account in case the lost request
        landed after all. Idempotent: a second stop answers the same."""
        actor = auth(slug, True)
        value = body()
        bid = batch_id(value.get('batchId'))
        digest = str(value.get('item') or '')[:40]
        now = _utcnow()

        def mark(items):
            cur = items.get(digest) or {}
            if cur.get('actor') != actor:
                raise ValueError('Only a change of yours can be stopped.')
            if cur.get('state') == 'withdrawn':
                return dict(cur)
            if not (stuck(cur, now) or cur.get('state') == 'absent'):
                raise ValueError('Only a change whose result is not confirmed can be stopped.')
            items[digest] = dict(cur, state='withdrawn', withdrawn={'by': actor, 'at': now.isoformat(timespec='seconds'),
                                                                    'from': cur.get('state')})
            return dict(items[digest])
        item = batch_update(batch_ref(slug, bid), mark, db=sh._db())
        if item.get('approval'):
            try:
                (sh._db().collection('manage_change_approvals').document(item['approval'])
                 .update({'withdrawn': item.get('withdrawn')}))
            except Exception:  # noqa: BLE001 - the item is what decides; nothing is sent either way
                pass
        return jsonify(item=digest, state='withdrawn', reason=words(item, now))

    @bp.get('/<slug>/optimize/follow-ups')
    def follow_ups(slug):
        """The search term and keyword follow ups of this client's rows:
        state, the drawer, the last measured result."""
        auth(slug)
        if not agency_viewer(slug):
            return jsonify(state='agency only', items={})
        try:
            items = _engine()[2].follow_ups(sh._db(), slug)
        except Exception:
            return jsonify(state='unavailable', items={})
        return jsonify(state='complete', items=items)

    @bp.get('/<slug>/optimize/trace')
    def trace(slug):
        """One write both ways: a write_log row's run id to its follow up,
        approval, readback and result, or a follow up to its writes."""
        from flask import request as req
        auth(slug)
        run_id = str(req.args.get('run') or '')[:120]
        loop_id = str(req.args.get('loop') or '')[:64]
        if not run_id and not loop_id:
            raise ValueError('Name a run id or a follow up.')
        if not agency_viewer(slug):
            return jsonify(state='agency only', items=[])
        return jsonify(_engine()[3].trace(sh._db(), slug, run_id=run_id, loop_id=loop_id))

    @bp.post('/<slug>/optimize/negative-apply')
    def apply(slug):
        """The approved change, sent through the existing gate and nothing else.

        manage_actions.change rechecks the actor, the client, the customer id,
        the expiry, the single use, and revalidates the exact operation against
        Google immediately before sending.
        """
        actor = auth(slug, True)
        value = body()
        token = value.get('approval')
        if not token:
            raise ValueError('An approval from the review step is required.')
        bid = batch_id(value.get('batchId'))
        digest = str(value.get('item') or '')[:40]
        bref = batch_ref(slug, bid)
        approval_id = hashlib.sha256(str(token).encode()).hexdigest()

        sent_at = _utcnow()

        def take(items):
            held = items.get(digest) or {}
            if held.get('actor') != actor or held.get('approval') != approval_id:
                raise ValueError('This approval is not an item of this batch.')
            if held.get('state') != 'prepared':
                raise ValueError({'applied': 'Already applied.', 'sending': 'Already being applied.',
                                  'unknown': 'Unconfirmed: read it back before trying again.'}.get(
                    held.get('state'), 'This item is not prepared.'))
            items[digest] = dict(held, state='sending', sending_at=sent_at.isoformat(timespec='seconds'))
            return held
        held = batch_update(bref, take, db=sh._db())
        # Expiry, policy and scope again at apply (Codex): the impact read
        # must still be recent and its destination unchanged.
        client = host._client_row(slug) or {}
        before = estimate_for(slug, actor, held['plan'])
        why = ready_why(before, held['plan'], prospective_scope(sh._gads_search, client, held['plan']))
        if not why and (before or {}).get('read_id') != held.get('estimate_id'):
            why = 'The impact was read again since this was prepared. Review it again.'
        if why:
            batch_update(bref, lambda items: items.__setitem__(digest, dict(items[digest], state='not_ready',
                                                                            why=why)), db=sh._db())
            raise ValueError(why)
        try:
            # The send deadline (SEND_WINDOW) refuses a stalled send; it cannot cancel one already on its way.
            result = manage_actions.change(host, slug, actor, {'approval': token},
                                           negative_batch={'batch': bid, 'item': digest},
                                           send_by=(sent_at + SEND_WINDOW).timestamp())
        except Exception as exc:
            code = getattr(exc, 'status', None) or getattr(exc, 'code', None)
            outcome = getattr(exc, 'outcome', None)
            if outcome == 'refused':
                # Round 148 (T148O): Google refused the real send. Nothing
                # was applied, so the item is reviewable at once with
                # Google's own sentence, and never waits on absent reads.
                sentence = str(getattr(exc, 'google', '') or exc)[:300]
                by = getattr(exc, 'refused_by', 'google') or 'google'
                try:
                    batch_update(bref, lambda items: items.__setitem__(
                        digest, dict(items[digest], state='refused', refused_by=by, error=sentence,
                                     refused_at=_utcnow().isoformat(timespec='seconds'))), db=sh._db())
                except Exception:
                    pass
                item = dict(held, state='refused', refused_by=by, error=sentence)
                return jsonify(state='refused', item=digest, error=words(item), reason=words(item)), 422
            state = 'failed' if outcome != 'unknown' and code in (400, 403, 404, 409, 422) else 'unknown'
            try:
                batch_update(bref, lambda items: items.__setitem__(
                    digest, dict(items[digest], state=state, error=str(exc)[:300])), db=sh._db())
            except Exception:
                pass
            if state != 'unknown':
                raise
            # Round 148 (T148O): the read September made in the same
            # request is kept with its time. It is inside ABSENT_WAIT, so
            # absent_state never counts it: the release rule is unchanged.
            first = getattr(exc, 'first_read', None) or {}
            at = _when(first.get('at'))
            if at is not None and not first.get('found'):
                try:
                    record_read(sh._db(), slug, bid, digest, at, False, first.get('coverage'), immediate=True)
                except Exception:
                    pass
            snap = bref.get()
            item = (((snap.to_dict() or {}).get('items') or {}).get(digest) or {}) if snap.exists else {}
            now = _utcnow()
            nxt = next_check(item, now)
            return jsonify(state='unknown', item=digest, error=words(item, now), reason=words(item, now),
                           nextCheck=nxt.isoformat(timespec='seconds') if nxt else None, canStop=True), 502
        if (result or {}).get('basis') == 'read back':
            # Round 148 (T148O): Google's answer was lost and the read made
            # in the same request found the negative. The item is applied as
            # observed by that read; reconcile_readback runs the follow up
            # hook once (it is idempotent, and the Brain's pass retries it).
            now = _utcnow()
            try:
                record_read(sh._db(), slug, bid, digest, now, True, 'complete',
                            name=str((result.get('resourceNames') or [''])[0]), immediate=True)
            except Exception:
                pass
            snap = bref.get()
            item = (((snap.to_dict() or {}).get('items') or {}).get(digest) or {}) if snap.exists else {}
            if item.get('state') == 'applied':
                try:
                    reconcile_readback(sh._db(), host, slug, bid, digest, item, now)
                except Exception:
                    pass  # the Brain's pass retries it (sweep_readbacks)
            return jsonify(state='APPLIED', result=result, reason=words(item or {'state': 'applied',
                                                                                  'observed': 'read back',
                                                                                  'preexisting': held.get(
                                                                                      'preexisting')}, now))
        try:
            batch_update(bref, lambda items: items.__setitem__(digest, dict(items[digest], state='applied')),
                         db=sh._db())
        except Exception:
            pass
        # Round 76, from Codex: "require an explicit APPLIED receipt instead of
        # treating any HTTP 200 as success." The approval is single use and the
        # gate marks it APPLIED only after Google confirmed the mutation, so
        # the receipt says so in its own field rather than leaving the caller
        # to read a status code as an outcome.
        return jsonify(state='APPLIED', result=result)

    return bp
