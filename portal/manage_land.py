"""Every write must land, slice 2 (round 218): Google Manage changes that are
not negatives (Jefe, Oct 9 2026, decisions Confirmed item 8).

Round 212 wrote the rule (write_land: read the object where it lives, resend
once only after a read proves it absent, then Failed with one alert and the
fix). This module wires that rule to a Manage approval whose answer was lost:

  reader     the account's own read, under the client's account only
             (studio_host._gads_search: it refuses a client that may not
             read the whole account)
  resender   the same writer, switches and write_log as the first send
             (writer.execute with validate_only False and the approval's
             run id). A refusal by Google or by September's switches is
             write_land.Refused; any other error is a lost answer, and
             write_land reads again
  claimer    the resend's atomic claim: a document created under the
             approval's id in write_land_claims. Create refuses an id that
             exists, so two passes, a redelivered task or a crash after the
             claim can never send it twice
  record     what the approval keeps (status APPLIED, FAILED or UNKNOWN for
             PENDING, and the land record), its closing write_log row, the
             watch entry the Brain's pass settles (round 219) and the
             resend block reads, and on FAILED the alert

Negatives keep their own reread and release rule (negative_review). Nothing
here sends anything except through `resender`. Tests use fakes only.
"""
from __future__ import annotations

import datetime as dt
import hashlib

try:
    import write_land as W
except ImportError:  # pragma: no cover - package layout
    from portal import write_land as W

APPROVALS = "manage_change_approvals"
CLAIMS = "write_land_claims"
WATCH = "land_watch"           # clients/{slug}/land_watch/{approval id}
LATE_WINDOW = dt.timedelta(days=7)
STATUS = {W.APPLIED: "APPLIED", W.FAILED: "FAILED", W.PENDING: "UNKNOWN"}
SUPERSEDED, VOID = "SUPERSEDED", "VOID"   # watch states that never block and are never read
SIGN_IN_FIX = W.FIX["unreadable"]


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def _exists(exc) -> bool:
    return (type(exc).__name__ in ("Exists", "AlreadyExists", "Conflict")
            or getattr(exc, "code", None) == 409)


# ------------------------------------------------------------------ the three callables

def reader(search, client):
    """read(query) -> rows, camelCase, under the client's account only."""
    return lambda query: search(client, query) or []


def resender(writer, client, plan, actor, run_id, note=None):
    """resend() -> the resource names Google returned. `note` (a dict) is
    told when a refusal was September's sign in rather than Google's
    answer, so the fix says to reconnect rather than to fix what Google said."""
    def resend():
        try:
            result = writer.execute(client, plan, actor, validate_only=False, run_id=run_id) or {}
        except writer.guards.WriteRefused as exc:
            raise W.Refused(str(exc), "september") from exc
        except writer.GoogleRefused as exc:
            by = getattr(exc, "by", "google") or "google"
            sentence = str(getattr(exc, "sentence", "") or "").strip() or "Google refused the change."
            if by != "google" and isinstance(note, dict):
                note["sign_in"] = True
            raise W.Refused(sentence, "google") from exc
        return [str(n) for n in (result.get("resourceNames") or []) if n]
    return resend


def claimer(db, approval_id: str, run_id: str, now: dt.datetime):
    """claim() -> True for exactly one caller per approval, ever."""
    def claim():
        try:
            db.collection(CLAIMS).document(str(approval_id)).create(
                {"run_id": str(run_id)[:120], "at": _iso(now)})
            return True
        except Exception as exc:  # noqa: BLE001
            if _exists(exc):
                return False
            raise   # write_land: an unclaimed resend never runs
    return claim


# ------------------------------------------------------------------ the watch (resend block and the Brain's list)

def plan_digest(plan) -> str:
    try:
        import lost_answers as LA
    except ImportError:  # pragma: no cover
        from portal import lost_answers as LA
    return LA.plan_digest(plan)


def watch_ref(db, slug: str, approval_id: str):
    return db.collection("clients").document(str(slug)).collection(WATCH).document(str(approval_id))


def watch_entry(rec: dict, *, approval_id: str, run_id: str, plan, resources, now, customer=None) -> dict:
    """One small document per lost answer: enough to block the same change
    while it is PENDING and for the Brain's pass to find the approval."""
    state = (rec or {}).get("state") or W.PENDING
    entry = {"approval": str(approval_id), "run_id": str(run_id)[:120], "state": state,
             "plan_digest": plan_digest(plan or {}), "resources": [str(r) for r in resources or []][:20],
             "action": str((plan or {}).get("action") or "")[:40], "sent_at": (rec or {}).get("sent_at"),
             "updated_at": _iso(now), "customer": str(customer or "")[:20]}
    if (rec or {}).get("fail_after"):
        entry["fail_after"] = rec["fail_after"]
    if state in (W.APPLIED, W.FAILED):
        # Terminal write state and unfinished local effects are separate facts.
        # The pass may finish these effects without reading or sending again.
        entry["hook_pending"] = state == W.APPLIED
        entry["alert_pending"] = (state == W.FAILED and not (rec or {}).get("alerted")) or bool(
            state == W.APPLIED and (rec or {}).get("recovered_at") and (rec or {}).get("alerted"))
    if state == W.FAILED:
        # A FAILED change is read again for LATE_WINDOW to catch a late landing.
        entry["watch_until"] = _iso(now + LATE_WINDOW)
    return entry


def effects_pending(entry: dict) -> bool:
    return bool(entry.get("alert_pending") or entry.get("hook_pending"))


def acknowledge_effect(db, slug: str, approval_id: str, effect: str, state: str) -> None:
    """Clear only this state's completed effect; a racing recovery keeps its own work."""
    if effect not in ("alert", "hook"):
        raise ValueError("Unknown landing effect")
    ref = watch_ref(db, slug, approval_id)
    snap = ref.get()
    entry = snap.to_dict() or {}
    if entry.get("state") != state or not entry.get(effect + "_pending"):
        return
    stamp = getattr(snap, "update_time", None)
    option_of = getattr(db, "write_option", None)
    kwargs = {"option": option_of(last_update_time=stamp)} if stamp is not None and callable(option_of) else {}
    ref.update({effect + "_pending": False}, **kwargs)


def scan(db, slug: str, plan, resources) -> tuple:
    """One read of the watch (review T218-7): (the PENDING entry for the
    same plan or any of the same resources, or None; the run ids the watch
    speaks for, APPLIED, FAILED or SUPERSEDED, whose closing row may still be
    on its way to the warehouse). A FAILED or APPLIED entry never blocks
    (spec item 5). Raises when the watch cannot be read; the caller refuses
    (fail closed)."""
    digest = plan_digest(plan or {})
    mine = {str(r) for r in resources or []}
    found, known = None, set()
    for snap in db.collection("clients").document(str(slug)).collection(WATCH).stream():
        d = snap.to_dict() or {}
        if d.get("state") == W.PENDING:
            if found is None and (d.get("plan_digest") == digest or (mine and mine & set(d.get("resources") or []))):
                found = d
        elif d.get("state") in (W.APPLIED, W.FAILED, SUPERSEDED) and d.get("run_id"):
            known.add(str(d["run_id"]))
    return found, known


def blocking(db, slug: str, plan, resources) -> dict | None:
    return scan(db, slug, plan, resources)[0]


def known_runs(db, slug: str) -> set:
    return scan(db, slug, {}, [])[1]


def why_waiting(entry: dict) -> str:
    run = str((entry or {}).get("run_id") or "")
    return (f"An earlier send of this change ({'run ' + run[:14] if run else 'its run'}) got no answer from Google, "
            "so it may already be in the account. The scheduled pass reads the account again, sends "
            "it once more only if a read proves it absent, and marks it Failed with an alert if it has not landed "
            "within six hours. It can be prepared again once that read settles it.")


# ------------------------------------------------------------------ what the approval keeps

def what(plan) -> str:
    """The alert's name for the change: the action only, never a person."""
    action = str((plan or {}).get("action") or "change").replace("-", " ")[:60]
    return f"A Google Ads change through Manage ({action})"


def close_status(state: str) -> str:
    return {W.APPLIED: "APPLIED", W.FAILED: "FAILED"}.get(state, "")


def record(db, *, slug: str, client: dict, actor: str, held: dict, approval_id: str, run_id: str, ref, rec: dict,
           now: dt.datetime, previous: str = "", close_row=None) -> dict:
    """Saves the land record on the approval, its closing write_log row when
    the state changed to APPLIED or FAILED, its watch entry, and on FAILED
    the alert (one per failure; a recovery message when a told failure later
    lands). Returns what was written: {'status', 'closed', 'alerts'}.

    Round 218 corrections (review T218-1, T218-2, T218-6): the order is the
    approval first (a pass that lost the race to another raises here and
    writes nothing more), then the closing row, then the watch entry, and
    the alerts last. `previous` is the watch entry's state, so a crash after
    the approval and before the watch is finished by the next pass: the
    closing row and the hook are written then, never lost. An alert that
    could not be queued leaves `alerted` unset, and the pass queues it again."""
    state = rec.get("state") or W.PENDING
    status = STATUS.get(state, "UNKNOWN")
    plan = held.get("plan") or {}
    ops = held.get("operations")
    names = [str(n) for n in rec.get("names") or []] or _targets(ops)
    update = {"status": status, "land": rec}
    if state == W.FAILED:
        update["why"] = str(rec.get("why") or "")[:300]
        update["fix"] = rec.get("fix") or W.FIX["absent"]
    elif state == W.APPLIED:
        # A recovery clears the failure's words, so no page shows a stale fix.
        update["why"] = ""
        update["fix"] = ""
    ref.update(update)
    closed = ""
    status_row = close_status(state)
    if status_row and previous != state and close_row is not None:
        note = ("confirmed by reading the account" + (" after one resend" if rec.get("resent") else "")
                if state == W.APPLIED else f"failed: {rec.get('why') or ''} {rec.get('fix') or ''}".strip())
        close_row(run_id, (client or {}).get("client_slug", "") or slug, str(held.get("customer") or ""), actor,
                  status_row, approval_id, names, None, ops, note=note)
        closed = status_row
    watch_ref(db, slug, approval_id).set(watch_entry(rec, approval_id=approval_id, run_id=run_id, plan=plan,
                                                     resources=_targets(ops), now=now,
                                                     customer=held.get("customer")))
    alerts = alert(db, slug=slug, run_id=run_id, plan=plan, rec=rec, ref=ref)
    acknowledge_effect(db, slug, approval_id, "alert", state)
    return {"status": status, "closed": closed, "alerts": alerts}


def alert(db, *, slug: str, run_id: str, plan, rec: dict, ref=None) -> int:
    """Queues what this record calls for (a failure alert, or a recovery
    after a told failure) and saves `alerted` on the approval. Returns how
    many alerts were new. Raises when the outbox refuses, so the caller (or
    the next pass) tries again; the alert id makes a repeat harmless."""
    state = rec.get("state")
    if not (state == W.FAILED or (state == W.APPLIED and rec.get("recovered_at"))):
        return 0
    was = bool(rec.get("alerted"))
    n = W.queue_alerts(db, rec, slug=slug, run_id=run_id, what=what(plan))
    if ref is not None and rec.get("alerted") and not was:
        ref.update({"land": rec})
    return n


def pending_first(db, *, slug: str, approval_id: str, run_id: str, held: dict, sent_at, now) -> None:
    """Review T218-1 and S218-5: the watch entry is written PENDING before
    the first read, so a crash or a failed store write after it still
    leaves the change watched (and blocking) for the pass to settle."""
    rec = {"state": W.PENDING, "sent_at": _iso(sent_at or now)}
    watch_ref(db, slug, approval_id).set(watch_entry(rec, approval_id=approval_id, run_id=run_id,
                                                     plan=held.get("plan") or {},
                                                     resources=_targets(held.get("operations")), now=now,
                                                     customer=held.get("customer")))


def supersede(db, slug: str, plan, resources, approval_id: str, now) -> int:
    """Review T218-4: a later approval of the same change landed, so an
    earlier FAILED one is no longer watched for a late landing (its
    "recovery" would be the later change, told as the old one). Returns how
    many were ended."""
    digest = plan_digest(plan or {})
    mine = {str(r) for r in resources or []}
    n = 0
    for snap in db.collection("clients").document(str(slug)).collection(WATCH).stream():
        d = snap.to_dict() or {}
        if d.get("state") != W.FAILED or d.get("approval") == str(approval_id):
            continue
        if d.get("plan_digest") == digest or (mine and mine & set(d.get("resources") or [])):
            watch_ref(db, slug, d.get("approval")).update(
                {"state": SUPERSEDED, "superseded_by": str(approval_id), "updated_at": _iso(now)})
            n += 1
    return n


def void(db, slug: str, approval_id: str, reason: str, now) -> None:
    """A watch entry the pass can never settle (its approval is missing,
    belongs to another client, or is malformed): it stops blocking and is
    never read again. Nothing is sent and nothing is concluded."""
    watch_ref(db, slug, approval_id).update({"state": VOID, "void_reason": str(reason)[:40],
                                             "updated_at": _iso(now)})


def fail_unreachable(db, *, slug: str, approval_id: str, run_id: str, held: dict, entry: dict, now,
                     ref=None, close_row=None) -> int:
    """Review T218-3: the client's Google Ads account changed while the
    change was PENDING, so it can never be read or resent here. Past its
    six hours it is FAILED with the account fix, its closing row and one
    alert; nothing is read or sent. Returns the alerts queued."""
    rec = dict(held.get("land") or {}) if isinstance(held.get("land"), dict) else {}
    rec.update({"state": W.FAILED, "reason": "account", "why": "The client's Google Ads account changed before "
                "the change could be confirmed.", "fix": W.FIX["account"], "failed_at": _iso(now)})
    plan = held.get("plan") or {}
    if ref is not None:
        ref.update({"status": "FAILED", "land": rec, "why": rec["why"], "fix": rec["fix"]})
    if close_row is not None:
        close_row(run_id, slug, str(held.get("customer") or ""), held.get("actor"), "FAILED", approval_id,
                  _targets(held.get("operations")), None, held.get("operations"),
                  note=f"failed: {rec['why']} {rec['fix']}")
    entry = dict(entry or {})
    entry.update({"state": W.FAILED, "updated_at": _iso(now), "watch_until": _iso(now),
                  "alert_pending": not rec.get("alerted"), "hook_pending": False})
    watch_ref(db, slug, approval_id).set(entry)
    n = alert(db, slug=slug, run_id=run_id, plan=plan, rec=rec, ref=ref)
    acknowledge_effect(db, slug, approval_id, "alert", W.FAILED)
    return n


def _targets(ops) -> list:
    out = []
    for op in ops or []:
        for body in (op or {}).values():
            if not isinstance(body, dict):
                continue
            if isinstance(body.get("update"), dict) and body["update"].get("resourceName"):
                out.append(str(body["update"]["resourceName"]))
            elif isinstance(body.get("remove"), str) and body["remove"]:
                out.append(body["remove"])
    return out


def run_land(*, db, search, writer, client, held, approval_id, run_id, actor, now, sent_at=None,
             previous_rec=None, verify=None) -> dict:
    """The rule for one approval: land() right after the lost answer, or
    settle() on the Brain's pass when `previous_rec` is given. Returns the
    new record. A refusal that was September's sign in gets the reconnect fix.

    Review S218-4: before a resend the plan is compiled again and compared
    with the approved operations (the reads checked those), and `verify`
    (the targets check, when given) runs; any difference is FAILED with
    nothing sent."""
    note = {}
    customer = str(held.get("customer") or "")
    ops = held.get("operations") or []
    plan = held.get("plan") or {}
    read = reader(search, client)
    send = resender(writer, client, plan, actor, run_id, note)

    def resend():
        try:
            same = writer.compile_operations(customer, plan) == ops
        except Exception:  # noqa: BLE001
            same = False
        if not same:
            raise W.Refused("The approved change no longer compiles to what was approved, so it was not sent again.",
                            "changed")
        if verify is not None:
            try:
                verify(plan)
            except ValueError as exc:
                raise W.Refused(f"Not sent again: {exc}", "changed") from exc
        return send()
    claim = claimer(db, approval_id, run_id, now)
    # Round 1014 review: a new ad (create-ad) is told from an earlier one by
    # the ad group's highest ad id the approval recorded before the send.
    # Passed only when recorded, so a change without one reads as before.
    more = {"floors": held["ad_floor"]} if isinstance(held.get("ad_floor"), dict) else {}
    if previous_rec is None:
        rec = W.land(read, customer, ops, resend=resend, claim=claim, now=now, sent_at=sent_at, **more)
    else:
        rec = W.settle(previous_rec, read, customer, ops, now=now, resend=resend, claim=claim, **more)
    if note.get("sign_in") and rec.get("state") == W.FAILED and rec.get("reason") == "refused":
        rec["fix"] = SIGN_IN_FIX
    return rec


def run_id_of(approval_id: str) -> str:
    return "ap_" + str(approval_id)[:20]


def approval_id_of(token: str) -> str:
    return hashlib.sha256(str(token).encode()).hexdigest()
