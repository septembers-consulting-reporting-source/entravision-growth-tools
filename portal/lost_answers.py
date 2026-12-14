"""Lost answers (round 149, the circles audit's plan rank 2).

Round 148 read a negative back at once when Google's answer to the real send
was lost. Every other write still ended at UNKNOWN in write_log with nothing
reading it again, although the readers existed (read_budget,
read_bid_modifier, read_manage). This module hands those readers the change,
the way meta_manage_api.record_item does for Meta Manage:

  mark(change)      a change whose answer was lost carries delivery
                    "unknown" and the write_log row it settles (action and
                    customer), and is recorded on its follow up like an
                    applied one. Only the readback can say what happened;
                    nothing measures it until a read shows it.
  pending(...)      while such a change is not settled, the same change is
                    refused before anything is sent: never a second write on
                    a lost one. It fails closed (round 149 corrections, Jefe
                    Oct 4: a lost answer is never resent automatically, and
                    the block never traps a person forever; since round 218
                    a Manage change that is not a negative is sent once
                    more by manage_land, only after a read proves it
                    absent):
                      - on a follow up: pending or uncertain (the scheduled
                        pass reads it back, UNCERTAIN_ATTEMPTS reads) or
                        unverified (waiting on a person);
                      - in the change outbox: still being recorded, or stuck
                        or refused (never read back: waiting on a person);
                      - in write_log only (the follow up store and the
                        outbox both failed): an UNKNOWN row for the same
                        action, target and value with no settling row
                        (APPLIED, ABSENT, OBSERVED or FAILED, SETTLED_ROWS)
                        under its run id (waiting on a person);
                      - any of these stores unreadable: refused.
  claim(...)        the check and the send are one step: a claim document
                    with a deterministic id per target is created before the
                    check and removed after the outcome is known, so two
                    quick clicks cannot both send.
  answer(...)       the visible way out: a person who checked the account
                    says the change is there (APPLIED by person) or not
                    there (ABSENT by person). Recorded with who and when; the
                    block lifts, and after "not there" a fresh send goes
                    through the normal approval.
  closing rows      a closing write_log row (APPLIED or ABSENT read back,
                    UNVERIFIED after the read limit, APPLIED or ABSENT by a
                    person) is first marked on the change in the same compare
                    and set that settles it (change["closings"]), then
                    written under an idempotent row id, then marked written.
                    The Brain's sweep writes any marked row still unwritten,
                    so a crash between the two never leaves the log at
                    UNKNOWN.

Nothing here sends anything, and nothing is ever sent again from here. A
Manage change that is not a negative is sent once more by manage_land, only
after a read proves it absent (round 218).
Plain Manage negatives do not use the follow up path: they join the negative
review's own reread and two clean reads release rule (negative_review, a
batch of one written by manage_actions._unknown).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json

# Round 783: what a host passed to this module must offer. It is checked by
# its members, not its class, so a fake host need not import cm_host; every
# cm_host.HostServices (StudioHost too) has them all. Round 858 (survey round
# 6, patch 4): the follow up engine (loops) and pmax_host's forget_lost_try
# also come from the host, so this module imports nothing from the host side.
HOST_NEEDS = ("write_log", "read_write_log", "write_refusal", "loops", "forget_lost_try")


def _lo(host=None):
    """Round 858: the follow up engine module, from the host the caller passed
    or the default one (cm_host.HostServices.loops, the same loops module this
    module imported before)."""
    return _host(host).loops()


def __getattr__(name):
    """Round 858: `lost_answers.LO` still names the loops module (read from the
    default host when asked), for callers and tests that reach it that way.
    Nothing is imported until it is asked for. The functions here call _lo(),
    never this name, so patch the module it returns (patch.object(LA.LO, ...)),
    not lost_answers.LO itself."""
    if name == "LO":
        return _lo()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _host(host=None):
    """Round 783 (survey round 6, patch 1): the host object the caller
    passed (cm_host.HostServices: write_log, read_write_log), or the default
    one, built from the same functions this module imported before. Nothing
    here imports src any more. A passed host that lacks a member in
    HOST_NEEDS is refused with TypeError before anything is read or sent."""
    if host is not None:
        missing = [name for name in HOST_NEEDS if not callable(getattr(host, name, None))]
        if missing:
            raise TypeError("the host object lacks " + ", ".join(missing)
                            + " (cm_host.HostServices has them all)")
        return host
    try:
        import cm_host as _cm_host
    except ImportError:  # pragma: no cover - package layout
        from portal import cm_host as _cm_host
    return _cm_host.default_host()


UNSETTLED = ("pending", "uncertain", "unverified")
READING = ("pending", "uncertain")
CLOSING = {"verified": "APPLIED", "mismatch": "ABSENT", "unverified": "UNVERIFIED"}
# write_log statuses that settle an UNKNOWN row under the same run id.
# UNVERIFIED closes the log's story for the reads, never the block.
SETTLED_ROWS = ("APPLIED", "ABSENT", "OBSERVED", "FAILED")  # round 218: FAILED settles a run
OUTBOX = "loop_change_outbox"
NEVER_READ = ("stuck", "refused")
CLAIMS = "write_claims"
CLAIM_TTL = dt.timedelta(minutes=15)


class WriteUnknown(RuntimeError):
    """The platform's answer to a real send was lost (a timeout, a broken
    connection, an answer without the acknowledgement). The change may or may
    not be in the account: it is read back and never sent again from here; a
    Manage change that is not a negative is sent once more by manage_land,
    only after a read proves it absent (round 218)."""
    outcome = "unknown"


class PlatformRefused(RuntimeError):
    """The platform answered the real send and refused it, in its own words
    (round 148 rule): nothing was applied, nothing is blocked."""
    outcome = "refused"

    def __init__(self, sentence: str, platform: str = "meta"):
        super().__init__(sentence)
        self.sentence, self.platform = str(sentence or "")[:500], platform


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _iso(t) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def plan_digest(plan) -> str:
    try:
        text = json.dumps(plan or {}, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = str(plan)
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def mark(change: dict, *, action: str, customer_id: str, person: str = "") -> dict:
    """The change (a dict for loop_hooks.record_change) as a lost answer:
    after.delivery "unknown", the write_log row it settles, and an unknown
    platform answer. `person`: the change cannot be read back at all (a
    create has no name until the platform answers; an edited ad and a
    conversion action's counting have no readback), so it goes straight to
    a person's check instead of reads that cannot settle it; the reason is
    kept. Returns the same dict."""
    after = dict(change.get("after") or {})
    after["delivery"] = "unknown"
    after["write_log"] = {"action": str(action or "")[:60], "customer_id": str(customer_id or "")[:60]}
    if person:
        after["person_check"] = str(person)[:300]
    change["after"] = after
    receipt = dict(change.get("receipt") or {})
    receipt["platform_answer"] = "unknown"
    change["receipt"] = receipt
    return change


def is_unknown(change) -> bool:
    return isinstance(change, dict) and (change.get("after") or {}).get("delivery") == "unknown"


def _state(change) -> str:
    return ((change.get("readback") or {}).get("state") or "pending") if isinstance(change, dict) else ""


def unsettled(change) -> bool:
    """A lost change no read and no person has settled."""
    return is_unknown(change) and _state(change) in UNSETTLED


def needs_person(change) -> bool:
    """A lost change that only a person can settle now: the read limit was
    reached, or it cannot be read back at all."""
    return is_unknown(change) and _state(change) == "unverified"


def where_to_answer(slug: str, run_id: str) -> str:
    return f"/c/{slug}/lost/{run_id}"


# ------------------------------------------------------------------ the write_log fallback

def log_body(payload) -> str:
    """A canonical digest of what a write sends: Google's mutate operations
    (googleAds:mutate or a customer update, validateOnly and partialFailure
    left out) or a Meta field change (execution options left out). Two
    writes with the same digest change the same target to the same value."""
    p = payload
    if isinstance(p, str):
        try:
            p = json.loads(p)
        except ValueError:
            return hashlib.sha256(p.encode()).hexdigest()[:32]
    if isinstance(p, dict) and "mutateOperations" in p:
        p = p.get("mutateOperations") or []
    elif isinstance(p, dict) and "operation" in p and "validateOnly" in p:
        p = [{"customerOperation": p.get("operation")}]
    elif isinstance(p, dict) and "operations" in p and len(p) == 1:
        p = p.get("operations") or []
    elif isinstance(p, dict):
        p = {k: v for k, v in p.items() if k not in ("execution_options", "validateOnly", "partialFailure")}
    return hashlib.sha256(json.dumps(p, sort_keys=True, default=str).encode()).hexdigest()[:32]


def _bq_rows(slug: str, action: str = "", customer_id: str = "", run_id: str = "") -> list:
    """write_log rows that can settle or keep open a lost write: every row
    under the run ids that have an UNKNOWN row for this action and customer
    (or under this run id), plus the rows the warehouse could not take yet
    (kept in write_audit_outbox, replayed by the Brain). Raises when either
    cannot be read: an unread log is never read as "nothing lost". Round
    783: the read itself is the default host's read_write_log (unchanged)."""
    return _host().read_write_log(slug, action=action, customer_id=customer_id, run_id=run_id)


# The reader of write_log: (slug, action=, customer_id=, run_id=) -> rows.
# Tests hand in their own; the portal uses the warehouse. Round 783: a host
# object passed to a function here reads with its own read_write_log; with
# none, this module reader is used, as before. A passed host therefore
# bypasses this module seam, the one tests/fixtures/write_log_fake.py
# patches: the first round whose callers pass a host must patch
# cm_host.HostServices.read_write_log (or hand in a host with its own) in
# the suites that rely on that fixture.
read_write_log = _bq_rows


def _reader(host):
    return read_write_log if host is None else _host(host).read_write_log


def _checked(host):
    """A passed host, refused at once (TypeError) when it lacks a member,
    before any try block below can mistake that for a failed read; None
    stays None (the module reader and the default host, as before)."""
    return None if host is None else _host(host)


def _with(host) -> dict:
    """The host keyword for a call to another function here: only when a
    host was passed, so a caller (or a test double) that predates round 783
    is called exactly as before."""
    return {} if host is None else {"host": host}


# Round 565 (review R563-N1): a Performance Max custom audience and the
# Audience that wraps it are two sends under one run id. The custom
# audience's APPLIED row settles the run for open_runs, so the wrap's own
# lost answer never reached a person. For these actions a run's UNKNOWN row
# stays open until a row of the same action settles it.
SHARED_RUN_ACTIONS = ("pmax_audience_from_custom",)


def open_shared(rows) -> list:
    """(run id, action) of UNKNOWN rows under a SHARED_RUN_ACTIONS action
    with no settling row of the same run and action."""
    settled = {(str(r.get("run_id") or ""), str(r.get("action") or "")) for r in rows or []
               if str(r.get("status") or "") in SETTLED_ROWS}
    out = []
    for r in rows or []:
        key = (str(r.get("run_id") or ""), str(r.get("action") or ""))
        if (key[0] and key[1] in SHARED_RUN_ACTIONS and str(r.get("status") or "") == "UNKNOWN"
                and key not in settled and key not in out):
            out.append(key)
    return out


def open_runs(rows, *, action: str = "", customer_id: str = "", body: str = "") -> list:
    """Run ids whose UNKNOWN row (for this action, customer and body when
    given) has no row under the same run id that settles it."""
    settled = {str(r.get("run_id") or "") for r in rows or [] if str(r.get("status") or "") in SETTLED_ROWS}
    out = []
    for r in rows or []:
        rid = str(r.get("run_id") or "")
        if not rid or rid in settled or rid in out or str(r.get("status") or "") != "UNKNOWN":
            continue
        if action and str(r.get("action") or "") != action:
            continue
        if customer_id and str(r.get("customer_id") or "") != customer_id:
            continue
        if body and log_body(r.get("payload") or "{}") != body:
            continue
        out.append(rid)
    return out


# ------------------------------------------------------------------ the block

def pending(db, slug: str, kind: str, match, log: tuple | None = None, also_known=(), *, host=None) -> str:
    """Why the same change may not be sent now, or "". `match(change)` says
    a recorded change is the same change; `log` = (write_log action,
    customer id, what the write would send) for the write_log fallback.
    Every store that could hold an unsettled lost answer is read; one that
    cannot be read refuses, because a resend over an unread record could
    double a write that landed."""
    host = _checked(host)
    known = {str(r) for r in also_known or () if r}   # round 218: runs the land watch settled
    try:
        for rec in _lo(host).list_loops(db, slug):
            for c in rec.get("changes") or []:
                if not isinstance(c, dict):
                    continue
                if c.get("kind") == kind and unsettled(c) and match(c):
                    return why_waiting(slug, c, **_with(host))
                if is_unknown(c) and c.get("run_id"):
                    known.add(str(c["run_id"]))
        # Round 218 corrections (review S218-3): a Manage change the land rule
        # keeps PENDING (manage_land's watch) holds every write door that
        # targets the same thing, as its follow up record did before: the
        # pacing budget door reads it as a Google budget change.
        for snap in db.collection("clients").document(slug).collection("land_watch").stream():
            d = snap.to_dict() or {}
            if d.get("state") != "PENDING":
                continue
            res = [str(r) for r in d.get("resources") or []]
            c = {"kind": "budget" if d.get("action") == "set-budget" else "manage", "run_id": d.get("run_id"),
                 "scope": {"platform": "gads", "resource": res[0] if res else ""},
                 "receipt": {"resource_names": res}, "after": {"plan_digest": d.get("plan_digest")}}
            if c["kind"] == kind and match(c):
                try:
                    import manage_land as ML
                except ImportError:  # pragma: no cover
                    from portal import manage_land as ML
                return ML.why_waiting(d)
        for snap in db.collection("clients").document(slug).collection(OUTBOX).stream():
            d = snap.to_dict() or {}
            c = d.get("change")
            if not isinstance(c, dict):
                continue
            if d.get("state") == "answered":
                known.add(str(c.get("run_id") or ""))
                continue
            if c.get("kind") == kind and unsettled(c) and match(c):
                return why_waiting(slug, c, outbox=str(d.get("state") or "kept"), **_with(host))
    except Exception as exc:  # noqa: BLE001
        return (f"The record of earlier changes could not be read ({type(exc).__name__}), so it is not known "
                "whether an earlier change whose answer was lost is still unsettled. Nothing was sent; try again shortly.")
    return log_why(slug, log, known, **_with(host)) if log else ""


def log_why(slug: str, log: tuple, known=(), *, host=None) -> str:
    """The write_log fallback alone: an UNKNOWN row for the same action,
    customer and body (log = (action, customer id, what the write would
    send)) with no settling row under its run id. It holds when the follow
    up store and the outbox both failed. An unreadable log refuses. `known`:
    run ids a follow up or a person already settled (their closing row may
    still be on its way to the warehouse), which the record speaks for."""
    host = _checked(host)
    action, customer, payload = log
    try:
        rows = _reader(host)(slug, action=str(action), customer_id=str(customer))
        runs = [r for r in open_runs(rows, action=str(action), customer_id=str(customer), body=log_body(payload))
                if r not in set(known or ())]
    except Exception as exc:  # noqa: BLE001
        return (f"The write log could not be read ({type(exc).__name__}), so it is not known whether an earlier "
                "send of this change got no answer. Nothing was sent; try again shortly.")
    if runs:
        return why_person(slug, runs[-1], "its record could not be kept on a follow up (only the write log "
                                          "holds it), so no scheduled read will settle it")
    return ""


def why_waiting(slug: str, change: dict, outbox: str = "", *, host=None) -> str:
    """Why this lost change holds a resend back, in words. Round 858 (review
    B858-1): the read count comes from the host the caller passed, else the
    default host's follow up engine."""
    run = str(change.get("run_id") or "")
    if outbox in NEVER_READ:
        return why_person(slug, run, "its record could not be added to its follow up, so no scheduled read "
                                     "will settle it")
    if needs_person(change):
        rb = change.get("readback") or {}
        reason = str((change.get("after") or {}).get("person_check") or "") or (
            f"the account could not confirm it after {int(rb.get('attempts') or 0)} reads")
        return why_person(slug, run, reason)
    head = (f"An earlier change to this ({'run ' + run[:14] if run else 'its run'}) got no answer from the platform, "
            "so it may already be in the account. ")
    if outbox:
        return head + ("It is still being recorded: the next scheduled pass records it and reads it back, and "
                       "nothing is sent again until a read settles it.")
    return head + ("The scheduled pass reads it back (up to "
                   f"{_lo(host).UNCERTAIN_ATTEMPTS} reads) and nothing is sent again until a read settles it.")


def why_person(slug: str, run: str, reason: str) -> str:
    return (f"An earlier change to this ({'run ' + run[:14] if run else 'its run'}) got no answer from the platform, "
            f"and {reason}. It may already be in the account, so nothing is sent again until a person checks the "
            f"account and answers at {where_to_answer(slug, run)} (\"I checked the account\").")


# ------------------------------------------------------------------ the claim (check and send as one step)

def _claim_id(slug: str, key: str) -> str:
    return hashlib.sha256(f"{slug}|{key}".encode()).hexdigest()[:40]


def _claims(db, slug):
    return db.collection("clients").document(slug).collection(CLAIMS)


def claim(db, slug: str, keys, run_id: str, actor: str, now=None) -> tuple:
    """Reserve the targets of one send before its resend check runs: a
    document per target with a deterministic id, created (never
    overwritten), so of two quick clicks one holds the claim and the other
    is refused. Returns (ids taken, "") or ([], why). A claim older than
    CLAIM_TTL that is still there means its send never finished (or its
    release failed): the outcome is unknown, so it keeps refusing until a
    person checks the account. A store that cannot take the claim refuses
    (nothing is sent without one)."""
    now = now or _now()
    taken = []
    for key in sorted({str(k) for k in keys or [] if k}):
        cid = _claim_id(slug, key)
        ref = _claims(db, slug).document(cid)
        try:
            ref.create({"key": key[:300], "run_id": str(run_id)[:120], "by": str(actor or "")[:160],
                        "at": _iso(now)})
            taken.append(cid)
            continue
        except Exception as exc:  # noqa: BLE001 - held, or the store is down
            why = _held_why(slug, ref, now, exc)
        release(db, slug, taken, run_id)
        return [], why
    return taken, ""


def _held_why(slug, ref, now, exc) -> str:
    try:
        snap = ref.get()
        held = (snap.to_dict() or {}) if getattr(snap, "exists", False) else None
    except Exception as again:  # noqa: BLE001
        held, exc = None, again
    if held is None:
        return (f"The send could not be reserved ({type(exc).__name__}), so nothing was sent. Try again shortly.")
    at = _lo()._when(held.get("at"))  # noqa: SLF001
    run = str(held.get("run_id") or "")
    if at is not None and now - at < CLAIM_TTL:
        return ("A send of this change is already in progress"
                + (f" (started by {held.get('by')})" if held.get("by") else "")
                + ", so this one was not sent. Wait for its answer before trying again.")
    return why_person(slug, run, "that send never finished, so it is not known whether it reached the account")


def release(db, slug: str, ids, run_id: str) -> None:
    """Remove this send's claims (only its own: a claim another run holds is
    left). Never raises: a claim that could not be removed refuses later
    sends until a person checks the account (fail closed)."""
    for cid in ids or []:
        try:
            ref = _claims(db, slug).document(cid)
            snap = ref.get()
            if getattr(snap, "exists", False) and str((snap.to_dict() or {}).get("run_id") or "") == str(run_id):
                ref.delete()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ closing rows

def _log_of(change: dict) -> tuple:
    """(write_log action, customer id) of the row a settlement closes."""
    after, scope = change.get("after") or {}, change.get("scope") or {}
    held = after.get("write_log") or {}
    if held.get("action"):
        return str(held["action"]), str(held.get("customer_id") or scope.get("account") or "")
    kind, plat = change.get("kind"), str(scope.get("platform") or "")
    if kind == "meta":
        fields = set(after.get("fields") or [])
        # Round 370: the same names Meta Manage writes (meta_manage.write_action).
        if fields & {"daily_budget", "lifetime_budget"}:
            action = "meta_manage_budget"
        elif "end_time" in fields:
            action = "meta_manage_end_time"
        elif fields & {"bid_amount", "bid_constraints", "roas_average_floor"}:
            action = "meta_manage_bid"   # round 381
        else:
            action = "meta_manage_status" if "status" in fields else "meta_manage_name"
        return (action, "act_" + str(scope.get("account") or ""))
    if kind == "budget" and plat == "meta":
        return "set_meta_budget", str(scope.get("campaign_id") or "")
    if kind == "bid_modifier":
        return "bid_modifiers", str(scope.get("account") or "")
    return "manage_campaign", str(scope.get("account") or "")


def row_id(slug: str, run_id: str, status: str) -> str:
    return "close_" + hashlib.sha256(f"{slug}|{run_id}|{status}".encode()).hexdigest()[:40]


def closing(change: dict, status: str, *, basis: str, by: str, now, why: str = "") -> dict:
    """Mark the closing row a settlement owes on the change (written False),
    inside the same compare and set that settles it."""
    marks = dict(change.get("closings") or {})
    if status not in marks:
        marks[status] = {"basis": basis, "by": str(by or "")[:160], "at": _iso(now), "why": str(why or "")[:300],
                         "written": False}
    change["closings"] = marks
    return change


def _write_row(slug: str, change: dict, status: str, mark: dict, *, host=None) -> bool:
    host = _host(host)
    action, customer = _log_of(change)
    rb = change.get("readback") or {}
    run = str(change.get("run_id") or "")[:120]
    basis = mark.get("basis") or "read back"
    names = list((change.get("receipt") or {}).get("resource_names") or []) if status == "APPLIED" else []
    if basis == "person":
        words = {"APPLIED": f"a person checked the account and the change is there ({mark.get('by')}, {mark.get('at')})",
                 "ABSENT": f"a person checked the account and the change is not there ({mark.get('by')}, "
                           f"{mark.get('at')}); it may be prepared again"}.get(status, status)
    else:
        words = {"APPLIED": "confirmed by reading the account",
                 "ABSENT": "not in the account when read back; the change whose answer was lost did not land, so "
                           "it may be prepared again",
                 "UNVERIFIED": "could not be confirmed by reading the account; it stays blocked until a person "
                               "checks the account"}.get(status, status)
    host.write_log(run_id=run, client_slug=slug, customer_id=customer, action=action, status=status,
                   budget_micros=0, resource_names=names,
                   payload={"basis": basis, "change_id": change.get("id"), "observed": rb.get("observed"),
                            "checked_by": mark.get("by") if basis == "person" else None,
                            "checked_at": mark.get("at") if basis == "person" else None},
                   message=(words + (f": {mark['why']}" if mark.get("why") else ""))[:500],
                   actor=(mark.get("by") or "a person") if basis == "person" else "read back",
                   row_id=row_id(slug, run, status))
    return True


def settle_row(slug: str, change: dict, state: str, why: str = "", *, host=None) -> bool:
    """The closing write_log row for a lost change a read settled: APPLIED
    (verified by reading the account), ABSENT (the account does not show
    it) or UNVERIFIED (the read limit was reached; still blocked). Same run
    id as the UNKNOWN row, idempotent row id. Never raises; False when
    nothing was written."""
    host = _checked(host)
    status = CLOSING.get(state)
    if not status or not is_unknown(change):
        return False
    try:
        return _write_row(slug, change, status, {"basis": "read back", "why": why}, **_with(host))
    except Exception:  # noqa: BLE001 - an audit failure never masks the settlement
        return False


def flush(db, slug: str, lid: str, rec: dict | None = None, *, host=None) -> tuple:
    """Write every closing row marked on this loop's changes and not yet
    written, then mark them written (compare and set). Returns (the record
    as held, [(change id, status)] written). The row id is idempotent, so a
    crash after the row and before the mark writes the same row again."""
    host = _checked(host)
    lo = _lo(host)
    rec = rec if rec is not None else lo.get(db, slug, lid)
    done = []
    for c in (rec or {}).get("changes") or []:
        for status, m in sorted((c.get("closings") or {}).items()):
            if isinstance(m, dict) and not m.get("written"):
                try:
                    if _write_row(slug, c, status, m, **_with(host)):
                        done.append((c.get("id"), status))
                except Exception:  # noqa: BLE001 - written on the next sweep
                    pass
    if not done:
        return rec, []

    def mark_written(h):
        if not h:
            return None
        changed = False
        for cid, status in done:
            c = lo.find_change(h, cid)
            m = ((c or {}).get("closings") or {}).get(status)
            if isinstance(m, dict) and not m.get("written"):
                m["written"] = True
                changed = True
        return h if changed else None
    try:
        rec = lo.mutate(db, slug, lid, mark_written) or rec
    except Exception:  # noqa: BLE001 - written again next sweep, under the same row id
        pass
    return rec, done


def sweep_closings(db, slug: str, held: dict, out: dict, *, host=None) -> None:
    """The Brain's pass: any closing row marked on a settled record and not
    written (the process stopped between the settlement and the row) is
    written now."""
    host = _checked(host)
    for lid, rec in list(held.items()):
        if not any(isinstance(m, dict) and not m.get("written")
                   for c in (rec or {}).get("changes") or [] for m in (c.get("closings") or {}).values()):
            continue
        try:
            held[lid], done = flush(db, slug, lid, rec, **_with(host))
            out["closed_rows"] = int(out.get("closed_rows") or 0) + len(done)
        except Exception as exc:  # noqa: BLE001
            out.setdefault("errors", {})[f"closings:{lid}"] = type(exc).__name__


# ------------------------------------------------------------------ the person's check (the way out)

def lookup(db, slug: str, run_id: str, *, host=None) -> dict:
    """What holds this run id back, for the person's check page:
    {"source": "loop" | "outbox" | "write_log" | "claim" | "", "can_answer",
    "reading", "change", "lid", "rows", "claims", "settled"}. Raises when a
    store cannot be read."""
    host = _checked(host)
    out = {"source": "", "can_answer": False, "reading": False, "change": None, "lid": "", "rows": [],
           "claims": [], "settled": ""}
    for rec in _lo(host).list_loops(db, slug):
        for c in rec.get("changes") or []:
            if isinstance(c, dict) and str(c.get("run_id") or "") == run_id and is_unknown(c):
                out.update(source="loop", change=c, lid=rec.get("id") or "")
                if needs_person(c):
                    out["can_answer"] = True
                elif _state(c) in READING:
                    out["reading"] = True
                else:
                    out["settled"] = (c.get("person_check") or {}).get("answer") or _state(c)
                break
        if out["source"]:
            break
    if not out["source"]:
        for snap in db.collection("clients").document(slug).collection(OUTBOX).stream():
            d = snap.to_dict() or {}
            c = d.get("change") or {}
            if str(c.get("run_id") or "") == run_id and is_unknown(c):
                out.update(source="outbox", change=c, lid=snap.id)
                if d.get("state") == "answered":
                    out["settled"] = (d.get("person_check") or {}).get("answer") or "answered"
                elif d.get("state") in NEVER_READ:
                    out["can_answer"] = True
                else:
                    out["reading"] = True
                break
    for snap in _claims(db, slug).stream():
        d = snap.to_dict() or {}
        if str(d.get("run_id") or "") == run_id:
            out["claims"].append(snap.id)
    try:
        rows = _reader(host)(slug, run_id=run_id)
    except Exception:  # noqa: BLE001 - a follow up or outbox record speaks for itself
        if not out["source"]:
            raise
        rows = []
    out["rows"] = [r for r in rows if str(r.get("run_id") or "") == run_id]
    if not out["source"]:
        if open_runs(out["rows"]) or open_shared(out["rows"]):
            out.update(source="write_log", can_answer=True)
        elif out["claims"]:
            out.update(source="claim", can_answer=True)
        elif any(str(r.get("status") or "") in SETTLED_ROWS for r in out["rows"]):
            out["settled"] = "settled"
    return out


def person_checked(rec: dict, change_id: str, present: bool, by: str, now, *, host=None) -> dict | None:
    """A person checked the account for a lost change only a person can
    settle: there (verified by a person: measured from its day, as a read
    would) or not there (absent: nothing measured, a fresh send is allowed
    through the normal approval). Who and when are kept on the change and in
    the loop's history; the closing row is marked for flush. Round 858: the
    follow up engine comes from the host the caller passed, else the default."""
    import copy
    lo = _lo(host)
    out = copy.deepcopy(rec)
    c = lo.find_change(out, change_id)
    if not c or not needs_person(c):
        return None
    stamp = _iso(now)
    answer = "there" if present else "not there"
    rb, m = dict(c.get("readback") or {}), dict(c.get("measurement") or {})
    if rb.get("observed") is not None and "observed_at" not in rb:
        # Round 476 (review R476-1): an older observation keeps its own time
        # (last_at, then at, else unknown) before `at` moves to this check, so
        # a person's check never makes it read as fresh.
        rb["observed_at"] = rb.get("last_at") or rb.get("at") or None
    rb.update(state="verified" if present else "mismatch", at=stamp, next_at=None, basis="person", by=by,
              why=f"{by} checked the account: the change is {answer}.")
    a = dict(out.get("action") or {})
    mine = not a.get("change_id") or a.get("change_id") == change_id
    if present:
        m = lo._schedule(m, c["applied_day"], lo._tz((c.get("scope") or {}).get("timezone")))  # noqa: SLF001
        if mine and a:
            a["state"] = "delivered"
    else:
        m.update(state="cancelled", next_at=None, why="A person checked the account and the change is not there, "
                                                      "so nothing is measured.")
        if mine and a:
            a["state"] = "unverified"
    c["readback"], c["measurement"] = rb, m
    c["person_check"] = {"answer": answer, "by": str(by or "")[:160], "at": stamp}
    closing(c, "APPLIED" if present else "ABSENT", basis="person", by=by, now=now)
    if a:
        out["action"] = a
    lo._hist(out, now, f"checked the account: the change whose answer was lost is {answer}", by)  # noqa: SLF001
    out["updated_at"] = stamp
    return out


def _forget_audience_note(db, slug: str, run_id: str, rows, present: bool, *, host=None) -> None:
    """Round 563 (review R557-N2): a Performance Max audience create a
    person answered leaves its note of lost tries, so no later read back
    closes it a second time; "there" keeps the note's read first mark.
    Best effort: the person's row is written. Round 858: through the host
    (cm_host.HostServices.forget_lost_try, pmax_host's own function)."""
    try:
        _host(host).forget_lost_try(db, slug, rows, run_id, present)
    except Exception:  # noqa: BLE001
        pass


def answer(db, slug: str, run_id: str, present: bool, by: str, now=None, *, host=None) -> str:
    """The person's check. Settles whatever holds this run id back (its
    follow up change, its outbox entry, its open write_log row, its stale
    claim), writes the closing row (APPLIED or ABSENT by person, with who
    and when) and removes the claim. Returns what to say; raises
    ValueError when there is nothing for a person to answer."""
    host = _checked(host)
    now = now or _now()
    got = lookup(db, slug, run_id, **_with(host))
    if not got["can_answer"]:
        if got["reading"]:
            raise ValueError("The scheduled pass is still reading this change back; the check opens if the reads "
                             "cannot settle it.")
        if got["settled"]:
            raise ValueError("This change is already settled.")
        raise ValueError("There is no change waiting on a person's check under this run.")
    word = "there" if present else "not there"
    status = "APPLIED" if present else "ABSENT"
    if got["source"] == "loop":
        cid = got["change"].get("id")
        rec = _lo(host).mutate(db, slug, got["lid"],
                               lambda h: person_checked(h, cid, present, by, now, **_with(host)) if h else None)
        flush(db, slug, got["lid"], rec, **_with(host))
    else:
        if got["source"] == "outbox":
            change = dict(got["change"])
            ref = db.collection("clients").document(slug).collection(OUTBOX).document(got["lid"])
            snap = ref.get()
            d = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
            ref.set(dict(d, state="answered", person_check={"answer": word, "by": by, "at": _iso(now)}))
        else:
            # Round 565: the open row (a wrap whose custom audience landed
            # is the run's one UNKNOWN row still open).
            shared = open_shared(got["rows"])
            row = next((r for r in got["rows"] if str(r.get("status") or "") == "UNKNOWN"
                        and (not shared or (str(r.get("run_id") or ""), str(r.get("action") or "")) in shared)),
                       None)
            change = None if row is None else {"run_id": run_id, "after": {"delivery": "unknown", "write_log": {
                "action": str(row.get("action") or ""), "customer_id": str(row.get("customer_id") or "")}}}
        if change is not None:
            _write_row(slug, change, status, {"basis": "person", "by": by, "at": _iso(now)}, **_with(host))
        if got["source"] == "write_log":
            _forget_audience_note(db, slug, run_id, got["rows"], present, **_with(host))
    release(db, slug, got["claims"], run_id)
    if present:
        return (f"Recorded: you checked the account and the change is there ({by}). Nothing is sent again; the "
                "block on it is lifted.")
    return (f"Recorded: you checked the account and the change is not there ({by}). The block is lifted, so the "
            "change can be prepared again through the normal approval.")
