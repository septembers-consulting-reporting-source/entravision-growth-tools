"""Every write must land, slice 3b (round 222): the scheduled pass that
settles a Meta Manage status or name edit whose answer was lost.

Round 221 (meta_manage_api.apply, write_land.land_meta) reads the object at
once. Apply now writes a PENDING watch entry at
clients/{slug}/meta_land_watch/{key}, key = sha256(plan nonce | object id),
before that read (start), and saves the rule's verdict on it after its own
write_log row and alert (finish). An entry still PENDING, or FAILED in a way
a later read could overturn (meta_absent, meta_late, meta_unreadable), is
the pass's to settle. This pass is the only settler of such an item: the
follow up's node read (loop_meta._read_node) takes its verdict and writes no
closing row of its own (review R222-2).
The Brain's scheduled run (autopilot.run_meta_land) reads each one again
through write_land.settle_meta:

  PENDING   there: APPLIED, its closing write_log row. Proven absent inside
            the ten minute window and never resent: sent once more, under
            the same once ever claim the request used (meta_manage_api.
            meta_claimer), then read again. Absent after a resend or past
            the window, a third value, a refused first send, or unreadable
            for six hours: FAILED, its closing row and one alert with the fix.
  FAILED    read again for seven days (watch_until) when the reason allows a
            late landing. One that has since landed is APPLIED with
            recovered_at, its closing row and a recovery alert. Nothing is
            ever resent from FAILED.
  APPLIED   final, never read.

The read goes only to the plan's own ad account, and only while it is still
the client's Meta account and the account fence allows it; a client whose
account changed has its PENDING edit failed with the account fix after six
hours, without a read. Each entry fails alone and the pass never raises.
Round 222 review corrections:
  R222-1  apply saves the entry after the alert is queued, and a recovery
          alert is owed whenever the failure alert exists in the outbox
  R222-2  one settler (above); closing rows carry an idempotent row id
  R222-3  a Meta reader that cannot be built is a read that cannot tell
  R222-4  a failure whose alert was not queued is due again, alert only
  R222-5  a refused first send keeps first_refused when the rule raised
  R222-6  a verdict is saved with closed False, then its row, then closed
  R222-7  a FAILED edit whose object a newer plan has since been sent to is
          SUPERSEDED, never recovered; the entry exists before the read
Tests use fakes only.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import time
from types import SimpleNamespace

try:
    import write_land as W
except ImportError:  # pragma: no cover - package layout
    from portal import write_land as W

WATCH = "meta_land_watch"
PLANS = "meta_manage_plans"
LATEST = "meta_land_latest"
WATCH_FOR = dt.timedelta(days=7)
COUNTS = ("read", "applied", "failed", "recovered", "pending", "alerts", "deferred")
_NONCE = re.compile(r"[A-Za-z0-9_-]{20,80}")
_ID = re.compile(r"[0-9]{1,30}")
_KEY = re.compile(r"[0-9a-f]{40}")
_clock = time.monotonic


def _api():
    try:
        import meta_manage_api as api
    except ImportError:  # pragma: no cover
        from portal import meta_manage_api as api
    return api


def watch_key(nonce, item_id) -> str:
    return hashlib.sha256((str(nonce) + "|" + str(item_id)).encode()).hexdigest()[:40]


def watch_ref(db, slug, key):
    return db.collection("clients").document(str(slug)).collection(WATCH).document(key)


def watched(rec) -> bool:
    """A FAILED record a later read could still overturn."""
    return (rec or {}).get("state") == W.FAILED and rec.get("reason") in W.META_WATCH_REASONS


def _watch_until(rec, now) -> str:
    failed = W._parse((rec or {}).get("failed_at")) or now
    return W._iso(failed + WATCH_FOR)


def row_id(slug, nonce, item_id, status) -> str:
    """The closing write_log row's id for one plan, object and status, the
    same from apply and from the pass, so a row written twice is one row."""
    return "land_" + hashlib.sha256(f"{slug}|{nonce}|{item_id}|{status}".encode()).hexdigest()[:40]


def _ok(nonce, item_id) -> bool:
    return bool(_NONCE.fullmatch(str(nonce or ""))) and bool(_ID.fullmatch(str(item_id or "")))


def _put(ref, body):
    """Create, or update the entry already there."""
    try:
        ref.create(body)
    except Exception as exc:  # noqa: BLE001
        if not W._exists_error(exc) and "exists" not in str(exc):
            raise
        ref.update(body)


def latest_ref(db, slug, item_id):
    return db.collection("clients").document(str(slug)).collection(LATEST).document(str(item_id))


def sending(db, slug, nonce, item_id, now) -> bool:
    """Apply, just before an edit is sent: the newest plan sent to this
    object. A FAILED watch of an older plan is superseded, never recovered,
    once a newer plan has been sent to the same object. Never raises."""
    try:
        if not _ok(nonce, item_id):
            return False
        _put(latest_ref(db, slug, item_id), {"nonce": str(nonce), "at": W._iso(now)})
        return True
    except Exception:  # noqa: BLE001 - the edit is still sent and audited
        return False


def start(db, slug, nonce, item_id, *, now, sent_at, first_refused="") -> bool:
    """Apply, right after a send whose answer was lost and before the rule
    reads: a PENDING entry, so a worker stopped in between still leaves the
    change for the pass (review R222-7). Never raises."""
    try:
        if not _ok(nonce, item_id):
            return False
        sent = sent_at or now
        land = {"state": W.PENDING, "resent": False, "names": [], "sent_at": W._iso(sent),
                "fail_after": W._iso(sent + W.FAIL_AFTER)}
        if first_refused:
            land["first_refused"] = str(first_refused)[:300]
        ref = watch_ref(db, slug, watch_key(nonce, item_id))
        try:
            ref.create({"nonce": str(nonce), "item": str(item_id), "state": W.PENDING, "land": land,
                        "sent_at": land["sent_at"], "updated_at": W._iso(now)})
        except Exception as exc:  # noqa: BLE001 - one entry per plan and object
            if not W._exists_error(exc) and "exists" not in str(exc):
                raise
            return False
        return True
    except Exception:  # noqa: BLE001
        return False


def finish(db, slug, nonce, item_id, rec, *, now, sent_at=None) -> bool:
    """Apply, after its write_log row and alert: the rule's verdict on the
    entry. APPLIED and FAILED are closed (apply wrote their row); PENDING is
    the pass's. A record that lost its times (the rule raised, R221-3) gets
    them from the send. Only an entry still PENDING and never read by a pass
    is changed. Never raises."""
    try:
        now = now or dt.datetime.now(dt.timezone.utc)
        if not _ok(nonce, item_id) or not isinstance(rec, dict):
            return False
        ref = watch_ref(db, slug, watch_key(nonce, item_id))
        snap = ref.get()
        entry = (snap.to_dict() or {}) if getattr(snap, "exists", False) else None
        if entry is None or entry.get("state") != W.PENDING or entry.get("read_by_pass"):
            return False
        rec = dict(rec)
        held = entry.get("land") or {}
        for key in ("sent_at", "fail_after", "first_refused"):
            if key not in rec and key in held:
                rec[key] = held[key]
        sent = W._parse(rec.get("sent_at")) or sent_at or now
        rec.setdefault("sent_at", W._iso(sent))
        rec.setdefault("fail_after", W._iso(sent + W.FAIL_AFTER))
        rec.setdefault("resent", False)
        body = {"state": rec.get("state") or W.PENDING, "land": rec, "updated_at": W._iso(now)}
        if body["state"] in (W.APPLIED, W.FAILED):
            body["closed"] = True
        if body["state"] == W.FAILED:
            body["watch_until"] = _watch_until(rec, now)
        _guarded(db, ref, snap)(body)
        return True
    except Exception:  # noqa: BLE001
        return False


def settled(db, slug, run_id, entity) -> str:
    """The verdict on one plan and object: APPLIED or FAILED once settled,
    else "" (so the follow up keeps blocking a second prepare while the edit
    may still land). Never raises."""
    state = (verdict(db, slug, run_id, entity) or {}).get("state")
    return state if state in (W.APPLIED, W.FAILED) else ""


def verdict(db, slug, run_id, entity):
    """The watch entry for one plan and object ({state, why}), or None when
    there is none (an older change, from before round 222). A store that
    cannot be read gives {"state": "UNREAD"}, never None, so a read error
    never hands the item back to a second settler (recheck R222-2).
    Never raises."""
    if db is None or not _ok(run_id, entity):
        return None
    try:
        snap = watch_ref(db, slug, watch_key(run_id, entity)).get()
        d = (snap.to_dict() or {}) if getattr(snap, "exists", False) else None
        if d is None:
            return None
        land = d.get("land") or {}
        return {"state": d.get("state"), "why": str(land.get("why") or "")[:300], "reason": land.get("reason"),
                "fail_after": land.get("fail_after")}
    except Exception:  # noqa: BLE001
        return {"state": "UNREAD", "why": "", "reason": None}


def _alert_due(entry, now) -> bool:
    """Unfinished local notifications, independent of account read watches."""
    land = entry.get("land") or {}
    if entry.get("state") == W.APPLIED and land.get("recovered_at"):
        return not land.get("recovery_told")
    failed = W._parse(land.get("failed_at"))
    return (entry.get("state") == W.FAILED and not land.get("alerted") and failed is not None
            and now - failed < WATCH_FOR)


def _read_due(entry, now) -> bool:
    if entry.get("state") == W.PENDING:
        return True
    if entry.get("state") == W.FAILED and (entry.get("land") or {}).get("reason") in W.META_WATCH_REASONS:
        until = W._parse(entry.get("watch_until"))
        return until is not None and until > now
    return False


def _due(entry, now) -> bool:
    """PENDING; a verdict whose row is not written yet (closed False); a
    failure or recovery whose alert is not out; a FAILED one inside its late
    landing watch. Applied alert retries never read the ad account."""
    if entry.get("state") in (W.APPLIED, W.FAILED) and entry.get("closed") is False:
        return True
    return _alert_due(entry, now) or _read_due(entry, now)


def _order(item):
    return (item[1].get("state") != W.PENDING, str(item[1].get("updated_at") or ""))


def _err(out, name):
    out["errors"][name] = out["errors"].get(name, 0) + 1


def _void(ref, why, now, state="VOID"):
    try:
        ref.update({"state": state, "void": why, "updated_at": W._iso(now)})
    except Exception:  # noqa: BLE001
        pass


def _guarded(db, ref, snap):
    """The entry's first update is made only if it has not changed since it
    was read (another pass, or apply, settled it first). Later updates of
    the same pass follow that one."""
    stamp = getattr(snap, "update_time", None)
    option_of = getattr(db, "write_option", None)
    if stamp is None or not callable(option_of):
        return ref.update
    option = option_of(last_update_time=stamp)
    return lambda body: ref.update(body, option=option)


def _account(client) -> str:
    try:
        return _api().core.account(client or {})
    except Exception:  # noqa: BLE001 - no Meta account
        return ""


def _what(item) -> str:
    return "A Meta Ads change through Meta Manage (" + "|".join(sorted((item or {}).get("change") or {})) + ")"


def _close(db, slug, nonce, plan, item, rec, now):
    """The closing write_log row (idempotent row id) and the plan's result
    for this object."""
    api = _api()
    state = "applied" if rec.get("state") == W.APPLIED else "failed"
    error = "" if state == "applied" else (str(rec.get("why") or "") + " " + str(rec.get("fix") or "")).strip()
    api.audit_item(slug, plan.get("actor") or "", dict(plan, nonce=nonce), item, state, error, land=rec,
                   row_id=row_id(slug, nonce, item["id"], state.upper()))
    try:
        pref = db.collection("clients").document(str(slug)).collection(PLANS).document(nonce)
        results = list(plan.get("results") or [])
        row = dict(id=str(item["id"]), state=state, change=item.get("change"), land=rec, settled_at=W._iso(now))
        if state == "applied":
            row["basis"] = rec.get("basis") or "read back"
        else:
            row["error"] = error
        if any(str(r.get("id")) == str(item["id"]) for r in results):
            results = [row if str(r.get("id")) == str(item["id"]) else r for r in results]
        else:
            results.append(row)
        body = {"results": results}
        items = plan.get("items") or []
        if items and len(results) == len(items) and all(r.get("state") == "applied" for r in results):
            body["state"] = "complete"
        pref.update(body)
    except Exception:  # noqa: BLE001 - the entry and the audit row hold the verdict
        pass


def _plan(db, slug, nonce, item_id):
    psnap = db.collection("clients").document(str(slug)).collection(PLANS).document(nonce).get()
    plan = (psnap.to_dict() or {}) if getattr(psnap, "exists", False) else {}
    item = next((i for i in plan.get("items") or [] if isinstance(i, dict) and str(i.get("id")) == item_id), None)
    return plan, item


def _newer(db, slug, nonce, item_id) -> bool:
    """Whether another plan was sent. An unreadable marker defers settlement.

    Let the entry's error handler record a store failure; absence of evidence
    must never be treated as proof that this old send may recover.
    """
    snap = latest_ref(db, slug, item_id).get()
    d = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    return bool(d.get("nonce")) and str(d.get("nonce")) != str(nonce)


def _one(db, slug, client, doc_id, now, *, graph, writer, out):
    api = _api()
    ref = watch_ref(db, slug, doc_id)
    snap = ref.get()
    entry = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    if not _due(entry, now):
        return   # settled earlier in this pass
    nonce, item_id = str(entry.get("nonce") or ""), str(entry.get("item") or "")
    if not _ok(nonce, item_id) or doc_id != watch_key(nonce, item_id):
        _void(ref, "bad_entry", now)
        _err(out, "bad_entry")
        return
    plan, item = _plan(db, slug, nonce, item_id)
    if not plan or item is None:
        _void(ref, "missing", now)
        _err(out, "missing")
        return
    was = entry.get("state")
    prev = dict(entry.get("land") or {}, state=was)
    update = _guarded(db, ref, snap)
    if was in (W.APPLIED, W.FAILED) and entry.get("closed") is False:
        # Review R222-6: a pass stopped after saving the verdict; its row
        # (same row id) and its alert are written now.
        _finish_close(db, slug, nonce, plan, item, prev, was, now, update=update, ref=ref, out=out)
        return
    if _alert_due(entry, now) or not _read_due(entry, now):
        out["alerts"] += _alert(db, slug, nonce, item, prev, ref, out)
        return
    if was == W.FAILED and _newer(db, slug, nonce, item_id):
        # Check the marker before constructing any account reader. A failed
        # marker read raises and leaves this entry due for the next pass.
        update({"state": "SUPERSEDED", "updated_at": W._iso(now)})
        return
    account = str(plan.get("account") or "")
    if not account or account != _account(client):
        if was == W.PENDING and _past(prev, now):
            rec = W._fail(prev, "meta_account", "The client's Meta ad account changed since the send, so the "
                                                "change was not read.", now)
            _record(db, slug, nonce, plan, item, rec, was, now, update=update, ref=ref, out=out)
        else:
            _err(out, "account_changed")
        return
    try:
        from loop_meta import fence
    except ImportError:  # pragma: no cover
        from portal.loop_meta import fence
    call, why = None, ""
    try:
        why = fence(client, account)
        if not why:
            if graph is None:
                why = "no_graph"
            else:
                call = graph(client)
    except Exception as exc:  # noqa: BLE001 - review R222-3: a reader that cannot be built cannot tell
        why = "no_reader_" + type(exc).__name__
    if call is None:
        _err(out, why if why in ("no_graph",) or why.startswith("no_reader_") else "fenced")
        if was == W.PENDING and _past(prev, now):
            rec = W._fail(prev, "meta_unreadable", "Meta could not be read for this ad account for six hours.", now)
            _record(db, slug, nonce, plan, item, rec, was, now, update=update, ref=ref, out=out)
        return
    change, before = item.get("change") or {}, item.get("before") or {}

    def read():
        return W.check_meta_node(call, account, item_id, change, before)
    resend = claim = None
    if was == W.PENDING and not prev.get("resent") and not prev.get("first_refused"):
        try:
            sender = SimpleNamespace(graph=writer(client), account=account)
            resend = api.meta_resender(sender, client, item)
            claim = api.meta_claimer(db, nonce, item_id, now)
        except Exception as exc:  # noqa: BLE001 - no writer: never resent
            _err(out, "no_writer_" + type(exc).__name__)
    out["read"] += 1
    rec = W.settle_meta(prev, read, now=now, resend=resend, claim=claim)
    _record(db, slug, nonce, plan, item, rec, was, now, update=update, ref=ref, out=out)


def _past(prev, now) -> bool:
    limit = W._parse(prev.get("fail_after"))
    if limit is None:
        sent = W._parse(prev.get("sent_at"))
        limit = sent + W.FAIL_AFTER if sent is not None else None
    return limit is not None and now >= limit


def _record(db, slug, nonce, plan, item, rec, was, now, *, update, ref, out):
    state = rec.get("state")
    body = {"state": state, "land": rec, "updated_at": W._iso(now), "read_by_pass": True}
    if state == W.FAILED and was != W.FAILED:
        body["watch_until"] = _watch_until(rec, now)
    if state != was:
        body["closed"] = False
    update(body)   # raises when another pass settled it first: nothing more is written
    if state == was:
        if state == W.FAILED and not rec.get("alerted"):
            out["alerts"] += _alert(db, slug, nonce, item, rec, ref, out)
        out["pending"] += int(state == W.PENDING)
        return
    if state == W.APPLIED:
        out["applied"] += 1
        out["recovered"] += int(bool(rec.get("recovered_at")))
    elif state == W.FAILED:
        out["failed"] += 1
    _finish_close(db, slug, nonce, plan, item, rec, state, now, update=ref.update, ref=ref, out=out)


def _finish_close(db, slug, nonce, plan, item, rec, state, now, *, update, ref, out):
    """The closing row, then the alert, then closed True (review R222-6)."""
    if state == W.PENDING:
        return
    _close(db, slug, nonce, plan, item, rec, now)
    if state == W.FAILED or rec.get("recovered_at"):
        out["alerts"] += _alert(db, slug, nonce, item, rec, None, out)
    update({"closed": True, "land": rec, "updated_at": W._iso(now)})


def _alert(db, slug, nonce, item, rec, ref, out) -> int:
    """One alert per failure (and its recovery), keyed by client and plan.
    Review R222-1: a recovery is owed whenever the failure alert is in the
    outbox, whatever the saved record says. The alerted flag is saved on the
    entry (by the caller when ref is None)."""
    try:
        if rec.get("recovered_at") and not rec.get("alerted"):
            base = W.alert_id(slug, nonce)
            snap = db.collection(W.OUTBOX).document(base + ".failed").get()
            if getattr(snap, "exists", False):
                rec["alerted"] = True
        new = W.queue_alerts(db, rec, slug=slug, run_id=nonce, what=_what(item))
        if rec.get("recovered_at"):
            # Zero means already queued (or no failure was ever told), not
            # an error. Persist this only after the outbox check succeeded.
            rec["recovery_told"] = True
    except Exception as exc:  # noqa: BLE001 - review R222-4: due again on the next pass
        _err(out, "alert_" + type(exc).__name__)
        return 0
    if ref is not None:
        try:
            ref.update({"land": rec})
        except Exception:  # noqa: BLE001
            pass
    return new


def _writer(client):
    return _api().Graph(client)


def settle_client(db, slug, client, now, *, graph, writer=None, limit=50, deadline_s=60) -> dict:
    """Settles this client's watched Meta Manage edits, PENDING first then
    oldest updated, at most `limit`, starting none after `deadline_s`
    seconds (counted in deferred). `graph(client)` is the read; `writer
    (client)` the Graph a resend goes through (meta_manage_api.Graph by
    default, under meta_manage_api.gate). Returns {read, applied, failed,
    recovered, pending, alerts, deferred, errors}. Never raises."""
    out = {k: 0 for k in COUNTS}
    out["errors"] = {}
    started = _clock()
    try:
        writer = writer or _writer
        entries = []
        for snap in db.collection("clients").document(str(slug)).collection(WATCH).stream():
            d = snap.to_dict() or {}
            if _due(d, now):
                entries.append((str(snap.id), d))
        entries.sort(key=_order)
    except Exception as exc:  # noqa: BLE001
        _err(out, type(exc).__name__)
        return out
    batch = entries[:max(0, int(limit or 0))]
    for i, (doc_id, _entry) in enumerate(batch):
        if _clock() - started > deadline_s:
            out["deferred"] = len(batch) - i
            break
        if not _KEY.fullmatch(doc_id):
            _err(out, "bad_entry")
            continue
        try:
            _one(db, slug, client, doc_id, now, graph=graph, writer=writer, out=out)
        except Exception as exc:  # noqa: BLE001 - each entry fails alone
            _err(out, type(exc).__name__)
    return out
