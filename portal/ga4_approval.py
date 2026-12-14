"""Durable, single-use approval for one GA4 resource and exact connection.

An uncertain write stays blocked. This module never retries a remote write.
All callers must already have checked tenant membership, setup access and CSRF.
"""
import hashlib
import hmac
import secrets
import time

try:
    import atomic_store as AS
except ImportError:
    from portal import atomic_store as AS

PENDING = ('SENDING', 'UNKNOWN', 'APPLIED_UNREAD')


def reference(db, slug, resource):
    key = hashlib.sha256(resource.encode()).hexdigest()
    return db.collection('clients').document(slug).collection('ga4_counting_approvals').document(key)


BUSY = 'Someone else is reviewing this change right now. Try again in a few minutes.'


def issue(db, slug, actor, connection, plan, now=None, exclusive=False):
    """exclusive (round 270): never replace another person's unexpired
    READY approval for the same resource; raise ValueError(BUSY) instead."""
    now = time.time() if now is None else now
    token = secrets.token_urlsafe(32)
    body = dict(actor=actor, connection=connection, plan=plan,
                token_hash=hashlib.sha256(token.encode()).hexdigest(), expires=now + 600, state='READY',
                result=None, sent_at=None, settled_at=None)
    def update(held):
        if (held or {}).get('state') in PENDING:
            raise ValueError('An earlier GA4 change is still unconfirmed. Reconcile it before preparing another.')
        if (exclusive and (held or {}).get('state') == 'READY' and held.get('actor') != actor
                and held.get('expires', 0) > now):
            raise ValueError(BUSY)
        return body, token
    return AS.change(reference(db, slug, plan['resource']), update)


def claim(db, slug, actor, connection, plan, token, now=None):
    now = time.time() if now is None else now
    digest = hashlib.sha256(str(token or '').encode()).hexdigest()
    def update(held):
        held = held or {}
        if (held.get('state') != 'READY' or held.get('expires', 0) <= now
                or held.get('actor') != actor or held.get('connection') != connection
                or not hmac.compare_digest(held.get('token_hash', ''), digest)):
            raise ValueError('This approval expired, changed, or was already used. Open a fresh preview.')
        if held.get('plan') != plan:
            raise ValueError('GA4 changed since the preview. Open a fresh preview before approving.')
        return dict(held, state='SENDING', sent_at=now), digest
    return AS.change(reference(db, slug, plan['resource']), update)


def pending_plan(db, slug, resource):
    """Round 271: the plan of an unconfirmed change on this resource, or
    None. Reads only; for saying which kind of change is pending."""
    held = reference(db, slug, resource).get().to_dict() or {}
    return held.get('plan') if held.get('state') in PENDING else None


def settle(db, slug, resource, digest, result):
    def update(held):
        if not held or held.get('token_hash') != digest or held.get('state') != 'SENDING':
            raise ValueError('This request no longer owns the GA4 change.')
        state = str(result.get('state') or 'unknown').upper()
        return dict(held, state=state, result=result, settled_at=time.time()), None
    return AS.change(reference(db, slug, resource), update)


def reconcile(db, slug, resource, observed, match=None):
    """A later authenticated read may confirm the exact resource's state.

    Absence or the old value never proves that an in-flight write cannot land.
    Observation confirms the current setting, not causation or performance.
    """
    def update(held):
        if not held or held.get('state') not in PENDING:
            return None, False
        if match is not None:
            # Round 271 (default off): the caller says whether the read shows
            # the approved change, for a plan that is not a counting method.
            if observed.get('name') != resource or not match(held['plan'], observed):
                return None, False
            return dict(held, state='APPLIED', settled_at=time.time(),
                        result={'state': 'applied', 'basis': 'later resource read',
                                'read': held['plan'].get('after')}), True
        if observed.get('name') != resource or observed.get('method') != held['plan']['after']:
            return None, False
        return dict(held, state='APPLIED', settled_at=time.time(),
                    result={'state': 'applied', 'basis': 'later resource read', 'read': observed['method']}), True
    return AS.change(reference(db, slug, resource), update)
