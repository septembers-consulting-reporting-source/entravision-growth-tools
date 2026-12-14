"""Every Microsoft Ads write must land (round 240, risk R3, dormant): the
scheduled pass that settles Microsoft Manage watches.

msads_change.apply sends an approved change call by call. A call whose
answer the rule could not settle at once is left PENDING (or FAILED and
still watched for a late landing) in msads_land_watch, one doc per target,
and a PENDING watch holds its target: prepare refuses a new plan touching
it. The Brain's scheduled run (autopilot.run_msads_land) settles them here
through msads_land.settle:

  PENDING   read again once per call (every target of a call shares one
            read). Present: APPLIED, the watches released. Proven absent
            inside the resend window: sent once more only when
            msads_change.send_ready(client), the write controls are on and
            the guards pass right before it leaves, under the same once ever
            claim apply uses (msads_change._resend_claim); otherwise nothing
            is sent and the rule fails it loud. Unreadable past six hours:
            FAILED with one alert.
  FAILED    with a reason in msads_land.WATCH_REASONS, read again for seven
            days after the failure (WATCH_FOR, as the Google and Meta
            passes). One that has since landed is APPLIED with recovered_at
            and a recovery alert. Nothing is ever resent from FAILED.
  APPLIED   final, never read.

Safety:
  - Nothing is read or sent when the client's Microsoft account is not the
    approval's customer and the call's own account. A PENDING one past its
    six hours is then failed with the account fix, without a read.
  - The approval's land record is saved with a guarded update (only if the
    approval has not changed since this pass read it), so a concurrent
    writer is never overwritten; a watch doc is changed only while it still
    names this approval and call, with the same guard.
  - A watch whose approval or call is missing, another client's or not well
    formed is left as it is and counted; nothing is ever deleted.
  - One write_log row per state change (msads_change._audit_row), one alert
    per failure (the outbox id is the client and run, the same as apply's,
    and the record keeps alerted), one recovery alert.
  - Each call fails alone, counted by its error type name only; the pass
    never raises. At most LIMIT calls a run, least recently read first, and
    none started after deadline_s.
  - At most SCAN_CAP watch docs are looked at a run, in document id order
    from a cursor kept per client in msads_land_watch_cursor (the doc id
    where the last capped run stopped). A run that reaches the end goes
    around to the start and stops where it began; a run that hits the cap
    saves where it stopped, and one that sees every doc clears it, so
    bounded runs reach every watch (Codex C240-1). A cursor that cannot be
    read, names another client or holds a "/" starts at the beginning, one
    the store refuses mid scan is cleared (cursor_reset) and the scan starts
    again from the beginning, one that cannot be saved is counted, and none
    stops the pass. A capped scan adds 1 to deferred. Due calls in the
    window that LIMIT or the deadline leave out wait about one lap (watch
    docs / SCAN_CAP runs), a bounded wait. A state filter on the query
    would shorten laps; it needs an index check first and is not done.
  - A call with a PENDING watch and no land record (apply stopped after the
    send and before saving the approval, still SENDING) is rebuilt from its
    watch past REBUILD_AFTER, together with every other such call of the
    approval in the same save, so none is stranded once the status moves
    on (Codex C240-2). A rebuilt record is never resent.
  - Each watch is compared with its land record on every read, so a watch
    update that failed once is repaired by the next pass (Codex C240-3).
Tests use fakes only.
"""
from __future__ import annotations

import datetime as dt
import re
import time

try:
    import msads_change as C
    import msads_land as L
except ImportError:  # pragma: no cover - package layout
    from portal import msads_change as C
    from portal import msads_land as L

W = L.W
WATCH_FOR = dt.timedelta(days=7)
LIMIT = 25
# A watch with no land record for its call (apply stopped after the send and
# before saving the approval) is rebuilt from the watch only once apply can
# no longer be running: well past the approval's own ten minutes.
REBUILD_AFTER = dt.timedelta(minutes=15)
# Review N4: at most this many watch docs are looked at in one run.
SCAN_CAP = 500
# Codex C240-1: where a capped scan stopped, one small doc per client.
CURSOR = C.WATCH + "_cursor"
COUNTS = ("read", "applied", "failed", "recovered", "pending", "alerts", "resent", "deferred")
_APPROVAL = re.compile(r"[0-9a-f]{64}")
_clock = time.monotonic


def _err(out, name):
    out["errors"][name] = out["errors"].get(name, 0) + 1


def _seq(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _until(rec, at):
    failed = W._parse((rec or {}).get("failed_at")) or W._parse(at)
    return failed + WATCH_FOR if failed is not None else None


def _due(watch, now) -> bool:
    """PENDING; FAILED with a watch reason inside its seven days; FAILED
    inside its seven days whose alert is not known to be out (review N2, as
    meta_land_pass._alert_due: such a one is never read, only alerted)."""
    state = watch.get("state")
    if state == L.PENDING:
        return True
    if state == L.FAILED and (watch.get("reason") in L.WATCH_REASONS or watch.get("alerted") is not True):
        until = _until(None, watch.get("at"))
        return until is not None and now < until
    return False


def _cursor_ref(db, slug):
    return db.collection(CURSOR).document(C._sha(f"cursor:{slug}"))


def _load_cursor(db, slug, out) -> str:
    """The watch doc id the last capped run stopped at, or "" (start)."""
    try:
        snap = _cursor_ref(db, slug).get()
        d = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    except Exception as exc:  # noqa: BLE001 - a cursor that cannot be read starts at the beginning
        _err(out, "cursor_read_" + type(exc).__name__)
        return ""
    after = d.get("after")
    # A "/" would make the store read the id as a path and refuse the query.
    ok = isinstance(after, str) and 0 < len(after) <= 200 and "/" not in after
    return after if ok and d.get("slug") == slug else ""


def _save_cursor(db, slug, after, now, out):
    try:
        _cursor_ref(db, slug).set({"slug": slug, "after": after, "at": W._iso(now)})
    except Exception as exc:  # noqa: BLE001 - the next run starts from the old cursor
        _err(out, "cursor_save_" + type(exc).__name__)


def _query(base, after, n):
    """Watch docs in document id order after `after`, at most n, or None
    when the store cannot be asked that way."""
    try:
        q = base.order_by("__name__")
        if after:
            q = q.start_after({"__name__": after})
        return q.limit(n)
    except AttributeError:
        return None


def _lap(base, after, n):
    q = _query(base, after, n)
    if q is not None:
        return q.stream()
    # A store without ordered queries (the test fakes): the same order here.
    snaps = sorted(base.stream(), key=lambda s: str(getattr(s, "id", "") or ""))
    return (s for s in snaps if str(getattr(s, "id", "") or "") > after)


def _watches(db, slug, out, now) -> list:
    """This client's watch docs as (snap, data). A store with a filter is
    asked for this client only; every doc is checked again here. At most
    SCAN_CAP docs are looked at (review N4), in document id order from the
    client's cursor and around to the start again (Codex C240-1), so a run
    that hits the cap leaves the cursor where it stopped and later runs reach
    every watch."""
    coll = db.collection(C.WATCH)
    try:
        base = coll.where("slug", "==", slug)
    except AttributeError:
        base = coll
    after = _load_cursor(db, slug, out)
    try:
        found, capped, last = _scan(base, slug, after)
    except _BadCursor as exc:
        # A cursor the store refuses would stop this client's pass every
        # run: it is cleared and the scan starts again from the beginning.
        _err(out, "cursor_reset_" + type(exc.__cause__).__name__)
        _save_cursor(db, slug, "", now, out)
        after = ""
        found, capped, last = _scan(base, slug, after)
    if capped:
        out["deferred"] += 1
        _err(out, "scan_capped")
    new = last if capped else ""
    if new != after:
        _save_cursor(db, slug, new, now, out)
    return found


class _BadCursor(Exception):
    """A lap that started from a saved cursor could not be read."""


def _guarded_lap(base, start, n):
    try:
        yield from _lap(base, start, n)
    except Exception as exc:  # noqa: BLE001 - only a lap from a cursor is retried
        if start:
            raise _BadCursor() from exc
        raise


def _scan(base, slug, after):
    """(found, capped, last id looked at) for one bounded run from `after`."""
    laps = [after, ""] if after else [""]
    found, seen, last, capped = [], 0, after, False
    for lap, start in enumerate(laps):
        for snap in _guarded_lap(base, start, SCAN_CAP - seen + 1):
            sid = str(getattr(snap, "id", "") or "")
            if lap and sid >= after:
                break   # around to where this run began
            if seen >= SCAN_CAP:
                capped = True
                break
            seen, last = seen + 1, sid
            d = snap.to_dict() or {}
            if d.get("slug") == slug:
                found.append((snap, d))
        if capped:
            break
    return found, capped, last


def _status(lands, ops):
    """Review N3: the approval's status from every land, as _send: APPLIED
    when all applied, FAILED when any failed, PENDING when any pending,
    otherwise None (left as it is)."""
    states = [r.get("state") if isinstance(r, dict) else None for r in lands]
    if states and len(states) == len(ops) and all(x == L.APPLIED for x in states):
        return "APPLIED"
    if L.FAILED in states:
        return "FAILED"
    if L.PENDING in states:
        return "PENDING"
    return None


def _same_plan(account, held) -> bool:
    """Review B3: the stored calls are still what the plan compiles to, as
    msads_change.apply checks before it sends."""
    ops = held.get("operations")
    try:
        # Review R285-T2/S1: compared as apply compares, with the fields
        # prepare fills from its read taken off (a removal's match type and
        # text since round 273, a goal's Type since round 285); the filled
        # call is still checked whole by write_request before any resend.
        return isinstance(ops, list) and C._mm().compile_operations(account, held.get("plan")) == C._unfilled(ops)
    except (ValueError, TypeError, OverflowError):
        return False


def _guarded_update(db, ref, snap, body):
    """Raises when the doc changed since `snap` was read."""
    stamp = getattr(snap, "update_time", None)
    option_of = getattr(db, "write_option", None)
    if stamp is None or not callable(option_of):
        return ref.update(body)
    return ref.update(body, option=option_of(last_update_time=stamp))


def _rebuilt(at, call, seq):
    """A land record from a watch, when apply stopped before saving one.
    Review B1: a watch is written before the send, so it does not prove a
    send; a rebuilt record is never resent (rebuilt True)."""
    return {"state": L.PENDING, "resent": False, "sent_at": W._iso(at), "fail_after": W._iso(at + L.FAIL_AFTER),
            "operation": str(call.get("operation") or "")[:60], "account_id": str(call.get("account_id") or "")[:20],
            "seq": seq, "rebuilt": True}


def _rebuild(db, slug, held, docid, ops, lands, now, out):
    """{seq: rebuilt record} for every call of the approval with no land
    record and a PENDING watch, or None. Codex C240-2: all of them in one
    save, before the approval's status changes from SENDING (the only proof
    that apply stopped mid send), so rebuilding one call never strands the
    others. Nothing is rebuilt while any such watch is younger than
    REBUILD_AFTER or cannot be read."""
    if held.get("status") != "SENDING":
        return None
    have = {r.get("seq") for r in lands if isinstance(r, dict)}
    built = {}
    for j, call in enumerate(ops):
        if j in have or not isinstance(call, dict) or call.get("seq", j) != j:
            continue
        ats = []
        for key in C.claim_keys(str(call.get("account_id") or held.get("customer") or ""), [call]):
            try:
                snap = db.collection(C.WATCH).document(C._sha(f"{slug}:{key}")).get()
                d = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
            except Exception as exc:  # noqa: BLE001 - rebuild nothing this run
                _err(out, "rebuild_" + type(exc).__name__)
                return None
            if d.get("approval") == docid and d.get("seq") == j and d.get("state") == L.PENDING:
                at = W._parse(d.get("at"))
                if at is None or now - at < REBUILD_AFTER:
                    return None   # apply may still be running, or a sibling would be left behind
                ats.append(at)
        if ats:
            built[j] = _rebuilt(min(ats), call, j)
    return built


def _resender(db, client, docid, seq, sender, out):
    """(resend, claim) when a resend may go, else (None, None). The sender
    is built only when a resend is about to leave."""
    if not (C.send_ready(client) and C.controls_on(client)):
        return None, None
    G = C._guards()
    built = {}

    def resend(part):
        try:
            G.check(L.write_request(client, part, dry_run=False))
        except (G.WriteRefused, ValueError) as exc:
            raise L.Refused(str(exc), "september") from exc
        if "send" not in built:
            built["send"] = sender(client)
        out["resent"] += 1
        got = built["send"](part)
        if C._partly_refused(got):   # review R273-1: NestedPartialErrors too
            raise L.Refused(C._sentence(got) or "Microsoft refused part of the change.")
        return got
    return resend, C._resend_claim(db, docid, seq)


def _save_alert(db, ref, seq, rec, out):
    """Review N1: the alert flags of this land only, merged into the
    approval as it is now, under its update_time guard."""
    try:
        snap = ref.get()
        held = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
        lands = held.get("lands")
        if not isinstance(lands, list):
            raise ValueError("no lands")
        lands = [dict(r) if isinstance(r, dict) else r for r in lands]
        idx = next((i for i, r in enumerate(lands) if isinstance(r, dict) and r.get("seq") == seq), None)
        if idx is None:
            raise ValueError("no land")
        for key in ("alerted", "recovery_told", "alert_error"):
            if key in rec:
                lands[idx][key] = rec[key]
            else:
                lands[idx].pop(key, None)
        _guarded_update(db, ref, snap, {"lands": lands})
    except Exception as exc:  # noqa: BLE001 - the alert id keeps it single anyway
        _err(out, "alert_save_" + type(exc).__name__)


def _alert(db, slug, run_id, what, rec, out):
    """The failure alert once, and the recovery alert once (owed whenever
    the failure alert is in the outbox, as the Meta pass). The record keeps
    alerted and recovery_told, so a later run never queues them again."""
    try:
        if rec.get("recovered_at") and not rec.get("alerted"):
            snap = db.collection(W.OUTBOX).document(W.alert_id(slug, run_id) + ".failed").get()
            if getattr(snap, "exists", False):
                rec["alerted"] = True
        out["alerts"] += int(L.queue_alerts(db, rec, slug=slug, run_id=run_id, what=what) or 0)
        if rec.get("recovered_at"):
            rec["recovery_told"] = True
        rec.pop("alert_error", None)
    except Exception as exc:  # noqa: BLE001 - said on the record, due again on the next read
        rec["alert_error"] = type(exc).__name__
        _err(out, "alert_" + type(exc).__name__)


def _one(db, slug, client, docid, seq, group, now, *, reader, sender, out):
    first_snap, first = group[0]
    ref = db.collection(C.APPROVALS).document(docid)
    snap = ref.get()
    held = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    if not held:
        _err(out, "missing")
        return
    if held.get("slug") != slug or held.get("platform") != "msads":
        _err(out, "other_client")
        return
    ops = held.get("operations")
    call = ops[seq] if isinstance(ops, list) and seq < len(ops) else None
    if not isinstance(call, dict) or call.get("seq", seq) != seq or L.problem(call):
        _err(out, "bad_call")
        return
    lands = held.get("lands")
    lands = [dict(r) if isinstance(r, dict) else r for r in lands] if isinstance(lands, list) else []
    idx = next((i for i, r in enumerate(lands) if isinstance(r, dict) and r.get("seq") == seq), None)
    if idx is None:
        built = _rebuild(db, slug, held, docid, ops, lands, now, out) or {}
        if seq not in built:
            _err(out, "no_land")
            return
        prev = built.pop(seq)
        lands += [built[j] for j in sorted(built)]   # saved with this call's record, never resent
    else:
        prev = lands[idx]
    was = prev.get("state")
    run_id = "ap_" + docid[:20]
    what = f"Microsoft {call.get('operation')}"
    until = _until(prev, first.get("at")) if was == L.FAILED else None
    final = was in (L.APPLIED, "REFUSED", "NOT_SENT") or (
        was == L.FAILED and (prev.get("reason") not in L.WATCH_REASONS or until is None or now >= until))
    if final:
        # The approval already says this call is final (apply stopped after
        # saving it and before its watches, or a watch release failed, review
        # B2): the watches follow, no read. A failure whose alert is not out
        # yet is alerted now (review N2).
        if was == L.FAILED and not prev.get("alerted") and until is not None and now < until:
            rec = dict(prev)
            _alert(db, slug, run_id, what, rec, out)
            _save_alert(db, ref, seq, rec, out)
            prev = rec
        _watch_back(db, slug, str(held.get("customer") or ""), call, prev, docid, seq, group, now, out)
        return
    if was != L.PENDING and was != L.FAILED:
        _err(out, "not_watched")
        return
    account = C.account_of(client)
    before = (held.get("before") or {}).get(str(seq))
    if not account or account != held.get("customer") or account != call.get("account_id"):
        # Never read or sent under another account. A PENDING one past its
        # six hours is failed with the account fix, without a read.
        limit = W._parse(prev.get("fail_after"))
        if was == L.PENDING and limit is not None and now >= limit:
            rec = L._fail(dict(prev), "msads_account", "The client's Microsoft account changed since the send, so "
                                                       "the change was not read.", now)
        else:
            _err(out, "account_changed")
            return
    else:
        resend = claim = None
        if was == L.PENDING and not prev.get("resent") and not prev.get("rebuilt"):
            if _same_plan(account, held):
                resend, claim = _resender(db, client, docid, seq, sender, out)
            else:
                _err(out, "plan_changed")
        try:
            read = reader(client)
        except Exception as exc:  # noqa: BLE001 - a reader that cannot be built is a read that cannot tell
            _err(out, "no_reader_" + type(exc).__name__)
            name = type(exc).__name__

            def read(_rb, _name=name):
                raise RuntimeError(_name)
        out["read"] += 1
        with C._api().interactive():
            rec = L.settle(prev, read, call, now=now, resend=resend, claim=claim, before=before)
    rec["seq"] = seq
    state = rec.get("state")
    if idx is None:
        lands.append(rec)
        idx = len(lands) - 1
    else:
        lands[idx] = rec
    body = {"lands": lands}
    status = _status(lands, ops)
    if status:
        body["status"] = status
    # Guarded: a concurrent writer (apply, another pass) wins, nothing more is written.
    _guarded_update(db, ref, snap, body)
    alerted = rec.get("alerted")
    if state != was:
        status = C._audit_status(rec)
        C._audit_row(slug, account or str(held.get("customer") or ""), held.get("actor") or "", run_id, call, rec,
                     status, f"{what}: {status.lower()} (scheduled read)"
                     + (f" ({rec.get('why')})" if rec.get("why") else ""))
        if state == L.APPLIED:
            out["applied"] += 1
            out["recovered"] += int(bool(rec.get("recovered_at")))
        elif state == L.FAILED:
            out["failed"] += 1
    else:
        out["pending"] += int(state == L.PENDING)
    if (state == L.FAILED and not rec.get("alerted")) or (rec.get("recovered_at") and not rec.get("recovery_told")):
        _alert(db, slug, run_id, what, rec, out)
        if rec.get("alerted") != alerted or rec.get("recovery_told") or rec.get("alert_error"):
            _save_alert(db, ref, seq, rec, out)
    _watch_back(db, slug, account or str(held.get("customer") or ""), call, rec, docid, seq, group, now, out)


def _watch_back(db, slug, account, call, rec, docid, seq, group, now, out):
    """Every target of the call: the land state (APPLIED, or FAILED and not
    watched, releases the hold) and when it was read. Codex C240-3: each
    watch is compared with the land record on its own, so one whose update
    failed in an earlier run is repaired even when the approval did not
    change in this one. Only a watch that still names this approval and call
    is changed, and only if it has not changed since it was read."""
    snaps = {getattr(s, "id", None): (s, d) for s, d in group}
    stamp = W._iso(now)
    keys = C.claim_keys(str(call.get("account_id") or account), [call])
    for key in keys:
        doc_id = C._sha(f"{slug}:{key}")
        ref = db.collection(C.WATCH).document(doc_id)
        snap, d = snaps.get(doc_id, (None, None))
        try:
            if snap is None:
                snap = ref.get()
                d = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
                if d.get("approval") != docid or d.get("seq") != seq:
                    continue
            body = {"read_at": stamp}
            changed = d.get("state") != rec.get("state") or (d.get("reason") or "") != (rec.get("reason") or "")
            if changed:
                body.update({"state": rec.get("state"), "reason": rec.get("reason") or "", "at": stamp})
            if rec.get("state") == L.FAILED:
                body["alerted"] = bool(rec.get("alerted"))
            _guarded_update(db, ref, snap, body)
        except Exception as exc:  # noqa: BLE001 - a PENDING watch that stays holds (fail closed)
            _err(out, "watch_" + type(exc).__name__)


def _order(item):
    group = item[1]
    d = group[0][1]
    return (str(d.get("read_at") or ""), d.get("state") != L.PENDING, str(d.get("at") or ""))


def settle_client(db, slug, client, now, *, reader=None, sender=None, limit=LIMIT, deadline_s=60) -> dict:
    """Settles this client's watched Microsoft Manage calls, one read per
    call, least recently read first, at most `limit` calls, starting none
    after `deadline_s` seconds (calls over the cap or not started are
    counted in deferred). `reader(client)` is
    msads_change._reader by default and `sender(client)` msads_change._sender
    (used only for a resend, and only while send_ready and the controls are
    on). Returns {read, applied, failed, recovered, pending, alerts, resent,
    deferred, errors}; errors are reasons or error type names. Never raises."""
    out = {k: 0 for k in COUNTS}
    out["errors"] = {}
    started = _clock()
    try:
        reader = reader or C._reader
        sender = sender or C._sender
        groups = {}
        for snap, d in _watches(db, slug, out, now):
            if not _due(d, now):
                continue
            docid, seq = str(d.get("approval") or ""), _seq(d.get("seq"))
            if not _APPROVAL.fullmatch(docid) or seq is None:
                _err(out, "bad_entry")
                continue
            groups.setdefault((docid, seq), []).append((snap, d))
        items = sorted(groups.items(), key=_order)
    except Exception as exc:  # noqa: BLE001
        _err(out, type(exc).__name__)
        return out
    batch = items[:max(0, int(limit or 0))]
    out["deferred"] += len(items) - len(batch)
    for i, ((docid, seq), group) in enumerate(batch):
        if _clock() - started > deadline_s:
            out["deferred"] += len(batch) - i
            break
        try:
            _one(db, slug, client, docid, seq, group, now, reader=reader, sender=sender, out=out)
        except Exception as exc:  # noqa: BLE001 - each call fails alone
            _err(out, type(exc).__name__)
    return out
