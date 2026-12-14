"""Every write must land, slice 2 (round 219): the scheduled pass that
settles a Google Manage change whose answer was lost (spec item 3).

Round 218 (manage_land) runs the rule at once and, when the read cannot
tell, leaves the approval PENDING with a watch entry at
clients/{slug}/land_watch/{approval id}. A change marked FAILED is watched
for seven days (watch_until) to catch a late landing. This pass, on the
Brain's scheduled run only (autopilot.run_land), reads each one again
through write_land.settle:

  PENDING   there: APPLIED, its closing row and the follow up hook once.
            Proven absent: sent once more, only inside write_land, after
            that read and under manage_land.claimer's atomic claim, then
            read again. Still absent, refused, or unreadable past six hours:
            FAILED, its closing row and one alert with the fix.
  FAILED    read again until watch_until. A change that has since landed
            is APPLIED with recovered_at, its closing row, the hook once and
            a recovery alert. Nothing is ever resent from FAILED.
  APPLIED   final, never read; unfinished alerts and hooks are retried locally.

This module never calls the writer itself: the resend is write_land's, and
the claim makes two passes, a redelivered task or a crash after the claim
send it at most once. Each entry fails alone and the pass never raises.

Round 219 corrections (review of rounds 218 and 219):
  T218-2  the state passed to manage_land.record as `previous` is the watch
          entry's, so a crash after the approval was saved and before its
          watch is finished here (closing row and hook), never lost
  T218-3  an entry the pass can never settle (missing approval, another
          client's, malformed, or a run id that is not the approval's) is
          voided; one whose client's Google Ads account changed is failed
          with the account fix once its six hours are past, without a read
  S218-3  each entry is settled under the same target claims as a send
          (lost_answers.claim), so a person's send of the same change and
          the pass never overlap; a busy target waits for the next pass
  S218-4  no targets check runs here (verify None: it needs the live host);
          manage_land.run_land compiles the plan again before any resend and
          sends nothing when it no longer matches what was approved
  T218-8  a time budget (deadline_s): entries not started are deferred
Tests use fakes only.
"""
from __future__ import annotations

import datetime as dt
import re
import time

try:
    import manage_land as ML
except ImportError:  # pragma: no cover - package layout
    from portal import manage_land as ML

W = ML.W
_APPROVAL = re.compile(r"[0-9a-f]{64}")
COUNTS = ("read", "applied", "failed", "recovered", "pending", "alerts", "deferred")
_clock = time.monotonic


def _parse(value):
    return W._parse(value)


def _due(entry: dict, now: dt.datetime) -> bool:
    """Pending reads, failed late watches, and durable unfinished effects.
    Applied effects may run again, but never read or resend the account."""
    state = entry.get("state")
    if state in (W.APPLIED, W.FAILED) and ML.effects_pending(entry):
        return True
    if state == W.PENDING:
        return True
    if state == W.FAILED:
        until = _parse(entry.get("watch_until"))
        return until is not None and until > now
    return False


def _order(item) -> tuple:
    """PENDING first, so a change that lands is told as the approval whose
    answer was lost, and an earlier FAILED one of the same change is then
    superseded rather than told as recovered; oldest updated first within."""
    return (item[1].get("state") != W.PENDING, str(item[1].get("updated_at") or ""))


def _account(client) -> str:
    return re.sub(r"\D", "", str((client or {}).get("gads_customer_id") or ""))


def _err(out, name):
    out["errors"][name] = out["errors"].get(name, 0) + 1


def _guarded(db, ref, snap):
    """The approval's ref whose first update is made only if the approval has
    not changed since this pass read it (another pass or the request itself
    settled it first). Later updates (the alert flag) follow that one. A
    store without preconditions gets the plain ref."""
    stamp = getattr(snap, "update_time", None)
    option_of = getattr(db, "write_option", None)
    if stamp is None or not callable(option_of):
        return ref
    option = option_of(last_update_time=stamp)

    class _Once:
        used = False

        def update(self, body):
            if self.used:
                return ref.update(body)
            self.used = True
            return ref.update(body, option=option)
    return _Once()


def _previous(held: dict, entry: dict) -> dict:
    """The land record to settle. Missing (the request could not keep it):
    rebuilt from the watch entry, so the six hour rule still runs. The claim,
    not this record, is what keeps a resend single."""
    rec = held.get("land")
    if isinstance(rec, dict) and rec.get("state"):
        return rec
    sent = _parse(entry.get("sent_at")) or _parse(entry.get("updated_at"))
    out = {"state": entry.get("state") or W.PENDING, "resent": False, "names": []}
    if sent is not None:
        out["sent_at"] = ML._iso(sent)
        out["fail_after"] = ML._iso(sent + W.FAIL_AFTER)
    return out


def _fail_after(entry: dict):
    """When a watched change that cannot be read is given up: the entry's
    own fail_after, else six hours after the send, else after its update."""
    t = _parse(entry.get("fail_after"))
    if t is not None:
        return t
    for key in ("sent_at", "updated_at"):
        t = _parse(entry.get(key))
        if t is not None:
            return t + W.FAIL_AFTER
    return None


def _services(host):
    """Round 791 (survey round 6, patch 2): the host object this pass asks for the
    loop hook and the closing log row. A caller's host that is a HostServices
    (StudioHost is) answers; otherwise the default host, built from the same
    functions this module imported before."""
    try:
        import cm_host as CH
    except ImportError:  # pragma: no cover
        from portal import cm_host as CH
    return host if isinstance(host, CH.HostServices) else CH.default_host()


def _hook(host, slug, actor, held, rec, approval_id, names, now, db):
    try:
        stamp = now.isoformat(timespec="seconds")
        got = [str(n) for n in rec.get("names") or []] or list(names)
        result = {"status": "APPLIED", "resourceNames": got, "basis": rec.get("basis") or "read back",
                  "readAt": stamp, "resent": bool(rec.get("resent")),
                  "confirmed": "Applied, confirmed by reading the account."}
        outcome = {}
        saved = _services(host).loop_from_manage(host, slug, actor, held, result, approval_id, db=db, now=now,
                                                  outcome=outcome)
        # from_manage intentionally swallows store errors. Its outcome tells
        # us whether the loop or its own durable outbox actually kept it.
        if outcome.get("state") not in ("saved", "kept", "refused") and saved is None:
            return None
        return result
    except Exception:  # noqa: BLE001 - the change landed; a lost hook is not a lost write
        return None


def _finish_effects(db, slug, approval_id, run_id, ref, held, entry, now, host, out):
    """Retry terminal local effects only. Never read or resend an ad account."""
    rec = held.get("land") or {}
    state = rec.get("state")
    if state != entry.get("state"):
        return
    if entry.get("alert_pending"):
        out["alerts"] += int(ML.alert(db, slug=slug, run_id=run_id, plan=held.get("plan") or {},
                                      rec=rec, ref=ref) or 0)
        ML.acknowledge_effect(db, slug, approval_id, "alert", state)
    if state == W.APPLIED and entry.get("hook_pending"):
        targets = ML._targets(held.get("operations"))
        result = _hook(host, slug, held.get("actor"), held, rec, approval_id, targets, now, db)
        if result is not None:
            ref.update({"result": result, "reconciled": {"basis": result["basis"], "at": result["readAt"],
                                                        "immediate": False,
                                                        "resource_names": result["resourceNames"]}})
            ML.supersede(db, slug, held.get("plan") or {}, targets, approval_id, now)
            ML.acknowledge_effect(db, slug, approval_id, "hook", state)


def _modules():
    try:
        import lost_answers as LA, manage_actions as MA
    except ImportError:  # pragma: no cover
        from portal import lost_answers as LA, manage_actions as MA
    return LA, MA


def _one(db, slug, client, doc_id, entry, now, *, search, writer, host, out):
    LA, MA = _modules()
    close_row = _services(host).close_row   # round 791: from the host object
    approval_id = str(entry.get("approval") or "")
    if (not _APPROVAL.fullmatch(approval_id) or doc_id != approval_id
            or str(entry.get("run_id") or "") != ML.run_id_of(approval_id)):
        ML.void(db, slug, doc_id, "bad_entry", now)
        _err(out, "bad_entry")
        return
    run_id = ML.run_id_of(approval_id)
    now_entry = ML.watch_ref(db, slug, approval_id).get()
    entry = (now_entry.to_dict() or {}) if getattr(now_entry, "exists", False) else {}
    if not _due(entry, now):
        return   # settled or superseded earlier in this pass
    ref = db.collection(ML.APPROVALS).document(approval_id)
    snap = ref.get()
    held = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    if not held:
        ML.void(db, slug, approval_id, "missing", now)
        _err(out, "missing")
        return
    if held.get("slug") != slug:
        ML.void(db, slug, approval_id, "other_client", now)
        _err(out, "other_client")
        return
    was = entry.get("state")
    if was in (W.APPLIED, W.FAILED) and ML.effects_pending(entry):
        _finish_effects(db, slug, approval_id, run_id, ref, held, entry, now, host, out)
        return
    if str(held.get("customer") or "") != _account(client):
        # The client's Google Ads account changed (or is gone) since the
        # send: it is never read or resent under another account. A PENDING
        # one is failed with the account fix once its six hours are past.
        limit = _fail_after(entry)
        if was == W.PENDING and limit is not None and now >= limit:
            out["alerts"] += int(ML.fail_unreachable(db, slug=slug, approval_id=approval_id, run_id=run_id,
                                                     held=held, entry=entry, now=now,
                                                     ref=_guarded(db, ref, snap), close_row=close_row) or 0)
            out["failed"] += 1
        else:
            _err(out, "account_changed")
        return
    if search is None:
        _err(out, "no_search")
        return
    plan, ops = held.get("plan") or {}, held.get("operations")
    # The target's claim is taken only when this pass could resend (PENDING,
    # not resent, inside the resend window), so a pass killed mid way can
    # leave a claim behind only in that short window.
    first = _previous(held, entry)
    may_send = was == W.PENDING and not first.get("resent") and not W._too_late(first, ops or [], now)
    taken, busy = (LA.claim(db, slug, MA.claim_keys(plan, ops), run_id, "land pass", now=now)
                   if may_send else ([], ""))
    if busy:
        _err(out, "busy")
        return
    try:
        _settle(db, slug, client, approval_id, run_id, ref, snap, held, entry, was, now,
                search=search, writer=writer, host=host, out=out, close_row=close_row)
    finally:
        LA.release(db, slug, taken, run_id)


def _settle(db, slug, client, approval_id, run_id, ref, snap, held, entry, was, now, *, search, writer, host,
            out, close_row):
    prev = _previous(held, entry)
    actor = held.get("actor")
    out["read"] += 1
    rec = ML.run_land(db=db, search=search, writer=writer, client=client, held=held, approval_id=approval_id,
                      run_id=run_id, actor=actor, now=now, previous_rec=prev, verify=None)
    state = rec.get("state")
    guarded = _guarded(db, ref, snap)
    plan = held.get("plan") or {}
    if state == W.FAILED and was == W.FAILED:
        # Still failed: keep the reads, never a second closing row, and the
        # late landing watch keeps its first deadline. An alert that was not
        # queued before is queued now.
        guarded.update({"land": rec})
        ML.watch_ref(db, slug, approval_id).update({"updated_at": ML._iso(now)})
        if not rec.get("alerted"):
            out["alerts"] += int(ML.alert(db, slug=slug, run_id=run_id, plan=plan, rec=rec, ref=guarded) or 0)
        return
    wrote = ML.record(db, slug=slug, client=client, actor=actor, held=held, approval_id=approval_id, run_id=run_id,
                      ref=guarded, rec=rec, now=now, previous=was or "", close_row=close_row)
    out["alerts"] += int(wrote.get("alerts") or 0)
    if state == W.APPLIED and was != W.APPLIED:
        out["applied"] += 1
        if rec.get("recovered_at"):
            out["recovered"] += 1
        fresh = ML.watch_ref(db, slug, approval_id).get().to_dict() or {}
        _finish_effects(db, slug, approval_id, run_id, ref, dict(held, land=rec), fresh, now, host, out)
    elif state == W.FAILED:
        out["failed"] += 1
    elif state == W.PENDING:
        out["pending"] += 1


def settle_client(db, slug, client, now, *, search, writer=None, host=None, limit=50, deadline_s=60) -> dict:
    """Settles this client's watched approvals, oldest updated first, at most
    `limit`, starting none after `deadline_s` seconds (those are counted in
    deferred). Returns {read, applied, failed, recovered, pending, alerts,
    deferred, errors}; errors counts each skipped or failed entry by its
    reason or error type. With no search nothing is read, but the void and
    account rules still apply. Never raises."""
    out = {k: 0 for k in COUNTS}
    out["errors"] = {}
    started = _clock()
    try:
        if writer is None:
            from src.write import manage as writer
        entries = []
        for snap in db.collection("clients").document(str(slug)).collection(ML.WATCH).stream():
            d = snap.to_dict() or {}
            if _due(d, now):
                entries.append((str(snap.id), d))
        entries.sort(key=_order)
    except Exception as exc:  # noqa: BLE001
        _err(out, type(exc).__name__)
        return out
    batch = entries[:max(0, int(limit or 0))]
    for i, (doc_id, entry) in enumerate(batch):
        if _clock() - started > deadline_s:
            out["deferred"] = len(batch) - i
            break
        try:
            _one(db, slug, client, doc_id, entry, now, search=search, writer=writer, host=host, out=out)
        except Exception as exc:  # noqa: BLE001 - each entry fails alone
            _err(out, type(exc).__name__)
    return out
