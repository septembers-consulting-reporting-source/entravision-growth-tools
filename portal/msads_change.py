"""Microsoft Ads Manage changes: approval, single use claim, guarded send and
landing (round 234, M2f, risk R3, dormant; plan
claude/september-reporting-msads-m2-plan-2026-10-10.md).

manage_actions.change routes a value with platform "msads" here. The shape is
Google's (manage_actions.change): prepare compiles the plan, runs every guard
dry, reads every object the plan changes and keeps an approval for ten
minutes; apply takes that approval once, claims every target, and sends call
by call. Every call passes src/write/guards.check with dry_run False right
before it leaves, is read back through msads_land.land (resend once and only
what is absent, then fail loud), and gets one write_log row.

Dormant: SEND_READY is False, so apply refuses before any guard, claim, read
or send, except for the test account (round 274, send_ready: Septembers
Enterprise, 151829094, fenced again by the guards). The page shows write
controls only when controls_on(client).

A change the rule leaves PENDING (or FAILED and still watched for a late
landing) is written to msads_land_watch per target; prepare refuses a new
plan touching a PENDING target. The scheduled pass settles those watches
(round 240, msads_land_pass.settle_client through msads_land.settle, from
autopilot.run_msads_land): it reads each call again, and an APPLIED or a
FAILED watch that is no longer watched releases its targets.

Round 239 (Codex C234-1): apply reads every update target again inside the
claim, right before its send, and refuses a value changed since the review.
Microsoft has no conditional write, so a change made in the second between
that read and the send can still be overwritten; the window is that short,
not closed.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import secrets
import time

# Round 273: Microsoft's REST pages settle the verbs and the bodies
# (src/write/msads_manage.py). Jefe turns this on after the first call on the
# test account confirms them. While False, apply refuses before any network,
# any guard or any claim.
SEND_READY = False
LOG = logging.getLogger(__name__)

NOT_READY = "Microsoft changes are not turned on yet. Nothing was sent."
APPROVALS = "manage_change_approvals"
WATCH = "msads_land_watch"
RESEND_CLAIMS = "msads_resend_claims"
TTL = 600


def _land():
    try: import msads_land
    except ImportError: from portal import msads_land
    return msads_land


def _lost():
    try: import lost_answers
    except ImportError: from portal import lost_answers
    return lost_answers


def _api():
    from src import msads_api
    return msads_api


def _mm():
    from src.write import msads_manage
    return msads_manage


def _guards():
    from src.write import guards
    return guards


def _audit():
    from src.write import audit
    return audit


def _utc():
    return dt.datetime.now(dt.timezone.utc)


def _sha(text: str) -> str:
    return hashlib.sha256(str(text).encode()).hexdigest()


def _denied(h, status, message, **facts):
    exc = h.StudioDenied(status, message)
    for k, v in facts.items():
        setattr(exc, k, v)
    return exc


def send_ready(client) -> bool:
    """Round 274 (docket M1): sending is ready for this client when the code
    switch is on, or when the client's connected account is the test account
    (Septembers Enterprise, 151829094). The guards fence every send to that
    account again, and refuse anything set Active there."""
    return SEND_READY is True or _mm().is_test_account(account_of(client))


def controls_on(client) -> bool:
    """Whether the page shows Microsoft write controls: sending ready for this
    client, the service switch and both client opt ins, by the guards'
    truthy rule."""
    from src import config
    g = _guards()
    c = client or {}
    return bool(send_ready(c) and config.WRITE_ENABLED and g._truthy(c.get("write_enabled"))
                and g._truthy(c.get("msads_write_enabled")))


def account_of(client) -> str:
    """The client's Microsoft account id in its plain form, or ""."""
    raw = _api().digits((client or {}).get("msads_account_id"))
    try:
        return _mm()._id(raw, "account id") if raw else ""
    except ValueError:
        return ""


# ------------------------------------------------------------------ targets

def targets(call) -> list:
    """What one call changes, as stable keys: each object and field it
    updates, each negative it adds (by entity, match and text) and each
    negative it removes (by entity and id)."""
    rb = (call or {}).get("read_back") or {}
    entity = rb.get("entity")
    if entity in ("EntityNegativeKeyword", "SharedListNegative"):
        # Round 283: a list's items are held by the list (List:<id>).
        where = (f"List:{rb.get('list_id')}" if entity == "SharedListNegative"
                 else f"{rb.get('entity_type')}:{rb.get('entity_id')}")
        if "expect_absent_ids" in rb:
            return [f"{where}:negid:{i}" for i in rb.get("expect_absent_ids") or []]
        return [f"{where}:neg:{str(n.get('match')).lower()}:{' '.join(str(n.get('text')).split()).lower()}"
                for n in rb.get("expect_present") or [] if isinstance(n, dict)]
    return [f"{entity}:{i}" for i in rb.get("ids") or []]


def claim_keys(account, calls) -> list:
    out = []
    for c in calls or []:
        for t in targets(c):
            key = f"msads:{account}:{t}"
            if key not in out:
                out.append(key)
    return out


def _holds(watch) -> bool:
    """A watch that holds its target: PENDING only. Recheck of round 234: a
    FAILED change tells the person to prepare it again, so a FAILED watch
    never holds its target (that held it for ever, as nothing clears it).
    A late landing of the failed send cannot double a negative: an add is
    read again right before it goes (review T4), and an update sets a value."""
    L = _land()
    return (watch or {}).get("state") == L.PENDING


def lost_why(db, slug, account, calls) -> str:
    """Why this plan may not be prepared now, or "": a target an earlier
    Microsoft change still holds. A watch that cannot be read refuses (fail
    closed). There is no fallback to the approval docs: every send writes its
    PENDING watches first and refuses to go when it cannot (pending first),
    so no sent change is ever without its watch."""
    for key in claim_keys(account, calls):
        try:
            snap = db.collection(WATCH).document(_sha(f"{slug}:{key}")).get()
            held = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
        except Exception as exc:  # noqa: BLE001
            # Round 241: the kind of failure goes to the log, never the sentence.
            LOG.warning("msads watch read failed: slug=%s error=%s", slug, type(exc).__name__)
            return ("The record of earlier Microsoft changes could not be read. Nothing was sent; try again "
                    "shortly.")
        if _holds(held):
            return ("An earlier Microsoft change to the same object is not confirmed yet, so this one is not "
                    "prepared. The account is read again before it can go.")
    return ""


def _watch(db, slug, account, call, rec, docid, seq, *, strict=False) -> int:
    """Write this call's watch for every target with the record's state
    (PENDING before the send; the land state after it, so APPLIED clears
    it). strict: a write that fails raises (pending first refuses the send)."""
    n, done = 0, []
    for key in claim_keys(account, [call]):
        try:
            db.collection(WATCH).document(_sha(f"{slug}:{key}")).set(
                {"slug": slug, "target": key, "approval": docid, "seq": seq, "state": rec.get("state"),
                 "reason": rec.get("reason") or "", "at": _utc().isoformat(timespec="seconds")})
            n += 1
            done.append(key)
        except Exception:  # noqa: BLE001 - after the send a PENDING watch stays (fail closed)
            if strict:
                # Codex C234-2: nothing is sent, so the holds this attempt
                # already wrote are released. One that cannot be released
                # stays PENDING (fail closed): it holds its target until the
                # scheduled pass (msads_land_pass) reads the call again.
                for k in done:
                    try:
                        db.collection(WATCH).document(_sha(f"{slug}:{k}")).set(
                            {"slug": slug, "target": k, "approval": docid, "seq": seq, "state": "NOT_SENT",
                             "reason": "not recorded, not sent", "at": _utc().isoformat(timespec="seconds")})
                    except Exception:  # noqa: BLE001
                        pass
                raise
    return n


# ------------------------------------------------------------------ Microsoft, injectable

SIGN_IN = ("Microsoft did not accept the sign in. Reconnect the Microsoft sign in on Connections, then prepare the "
           "change again.")
REDIRECT = "Microsoft answered with a redirect, so nothing was sent again."


def _reader(client):
    """read(read_back) -> Microsoft's raw answer. Tests replace this. Its
    timeouts are msads_api.call's own, inside the interactive budget."""
    api = _api()
    slug = (client or {}).get("client_slug") or ""
    token, provider = api.access_token(slug, client=client)
    customer = api.identity(client).customer_id
    return _land().api_reader(api.call, token, provider, customer)


def _nested(answer) -> list:
    """Round 273: the errors in NestedPartialErrors, where Add and Delete
    negatives report them (a list of BatchErrorCollection, one per entity,
    each with its own BatchErrors). A null or empty entry is no error."""
    out = []
    for c in (answer or {}).get("NestedPartialErrors") or [] if isinstance(answer, dict) else []:
        if not isinstance(c, dict):
            continue
        inner = [e for e in c.get("BatchErrors") or [] if isinstance(e, dict)]
        if inner:
            out += inner
        elif c.get("Code") not in (None, "", 0, "0") or c.get("ErrorCode") or c.get("Message"):
            out.append(c)
    return out


def _sentence(answer) -> str:
    errs = _api()._errors_in(answer) + _nested(answer)
    if not errs:
        return ""
    e = errs[0]
    return str(e.get("Message") or e.get("ErrorCode") or "Microsoft refused part of the change.")[:300]


def _partly_refused(answer) -> bool:
    """Microsoft answered, and said part of the call was not applied."""
    return isinstance(answer, dict) and bool(answer.get("PartialErrors") or _nested(answer))


def _unfilled(ops) -> list:
    """The stored operations as compile_operations makes them: a removal's
    match type and text, which prepare fills from its read, taken off."""
    import copy
    out = copy.deepcopy(ops)
    for call in out if isinstance(out, list) else []:
        if isinstance(call, dict) and call.get("operation") == "UpdateConversionGoals":
            # Round 285: a goal's Type, which prepare fills from its read.
            for g in (call.get("body") or {}).get("ConversionGoals") or []:
                if isinstance(g, dict):
                    g.pop("Type", None)
        if isinstance(call, dict) and call.get("operation") == "DeleteNegativeKeywordsFromEntities":
            for g in (call.get("body") or {}).get("EntityNegativeKeywords") or []:
                for n in (g or {}).get("NegativeKeywords") or []:
                    if isinstance(n, dict):
                        n.pop("MatchType", None)
                        n.pop("Text", None)
    return out


def _sender(client):
    """send(call) -> Microsoft's answer. Never follows a redirect. A 3xx, a
    401 or 403, and any other 4xx but 408 and 429 raise msads_land.Refused
    (nothing was applied); a 408, 429, 5xx or a broken answer is a lost
    answer (it raises something else). Tests replace this."""
    import json
    import requests
    api = _api()
    L = _land()
    slug = (client or {}).get("client_slug") or ""
    token, provider = api.access_token(slug, client=client)
    customer = api.identity(client).customer_id

    def send(call):
        try:
            timeout = (min(5.0, api._timeout(5)), api._timeout(30))
        except Exception as exc:  # noqa: BLE001 - out of time before anything left
            raise L.Refused("Microsoft could not be asked in time, so nothing was sent.", "september") from exc
        resp = requests.request(call["method"], L.CAMPAIGN_HOST + call["url_path"],
                                headers=api.headers(token, provider, customer, call["account_id"]),
                                json=call["body"], timeout=timeout, allow_redirects=False)
        code = int(resp.status_code)
        text = getattr(resp, "text", "") or ""
        if 300 <= code < 400:
            raise L.Refused(REDIRECT, "september")
        if code in (401, 403):
            raise L.Refused(SIGN_IN, "september")
        if 400 <= code < 500 and code not in (408, 429):
            try:
                body = json.loads(text) if text else None
            except ValueError:
                body = None
            raise L.Refused(_sentence(body) or f"Microsoft refused the change (HTTP {code}).", "msads")
        if code >= 400:
            raise api.classify(code, text)
        data = json.loads(text) if text else {}
        if not isinstance(data, dict):
            raise api.MsadsError("the answer could not be read as JSON", status=code)
        return data
    return send


# ------------------------------------------------------------------ prepare

def change(host, h, slug, actor, client, value):
    if not (value or {}).get("approval"):
        return prepare(host, h, slug, actor, client, value or {})
    return apply(host, h, slug, actor, client, value)


def _sentence_case(text: str) -> str:
    """Round 241: a compile refusal is shown to a person as it is; it starts
    with a capital and ends with a full stop."""
    t = " ".join(str(text or "").split())
    if not t:
        return "This change could not be read."
    t = t[0].upper() + t[1:]
    return t if t.endswith((".", "?", "!")) else t + "."


# Round 295 (review R295-S1): Microsoft's live conversion goal states,
# compared case insensitively after trimming. Anything else is refused.
GOAL_LIVE = ("active", "paused", "inactive")


def goal_status(fields) -> str:
    """The goal's Status as Microsoft showed it, trimmed, or ""."""
    return str((fields or {}).get("Status") or "").strip()


def _check(ok, error, attempted=True):
    return {"compile": {"ok": True}, "msadsCheck": {"ok": ok, "attempted": attempted, "error": error}}


def prepare(host, h, slug, actor, client, value):
    L, MM, G = _land(), _mm(), _guards()
    if not controls_on(client):
        # Review S1: nothing is read and no approval is kept while sending is off.
        return {"compile": {"ok": False, "error": "Microsoft changes are not turned on yet. Nothing was prepared."},
                "msadsCheck": {"ok": False, "attempted": False}}
    account = account_of(client)
    if not account:
        return {"compile": {"ok": False, "error": "This client has no Microsoft Ads account connected."}}
    plan = value.get("plan")
    try:
        calls = MM.compile_operations(account, plan)
    except ValueError as exc:
        return {"compile": {"ok": False, "error": _sentence_case(str(exc))}}
    except (TypeError, OverflowError):
        return {"compile": {"ok": False, "error": "An amount or id in this change is not usable."}}
    try:
        for call in calls:
            G.check(L.write_request(client, call, dry_run=True))
    except G.WriteRefused as exc:
        return _check(False, str(exc), attempted=False)
    except ValueError as exc:
        return {"compile": {"ok": False, "error": _sentence_case(str(exc))}}
    # Every object the plan changes, read now: it must be readable, not all
    # there already, and a budget never goes to a campaign on a shared budget.
    before, present = {}, 0
    try:
        with _api().interactive():
            read = _reader(client)
            lists = sorted({c["read_back"]["list_id"] for c in calls
                            if c["read_back"].get("entity") == "SharedListNegative"})
            if lists:
                # Review R283-S2: the list id comes from the page; it must be
                # one of this account's own negative keyword lists.
                try:
                    have = L.list_ids(read({"entity": "NegativeKeywordLists", "account_id": account,
                                            "url_path": L.READ_PATH["NegativeKeywordLists"]}))
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("msads prepare list read failed: slug=%s error=%s", slug, type(exc).__name__)
                    have = None
                if have is None:
                    return _check(False, "Microsoft could not show this account's negative keyword lists just "
                                         "now. Nothing was prepared; try again shortly.")
                if any(lid not in have for lid in lists):
                    return _check(False, "That list is not one of this account's negative keyword lists, so "
                                         "nothing was prepared.")
            for call in calls:
                try:
                    raw = read(call["read_back"])
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("msads prepare read failed: slug=%s error=%s", slug, type(exc).__name__)
                    return _check(False, "Microsoft could not show what this change touches just now. Nothing "
                                         "was prepared; try again shortly.")
                if call.get("operation") == "UpdateConversionGoals":
                    # Round 285: each goal carries the derived Type Microsoft
                    # shows for it. A goal shared from the manager account
                    # (Scope Customer) also counts for other accounts, an
                    # auto goal is Microsoft's own, and an app install goal
                    # has no counting: none of them is changed from here.
                    # Round 295: nor is a goal Microsoft shows as Deleted.
                    have = L.goal_fields(call["read_back"], raw) or {}
                    for g in call["body"]["ConversionGoals"]:
                        f = have.get(str(g["Id"]))
                        if not f:
                            return _check(False, "Microsoft did not show every conversion goal this change touches, "
                                                 "so it is not prepared.")
                        # Review R290-T1 and R295-S1 (round 295): only a live
                        # goal (Active, Paused, InActive) is prepared; a
                        # deleted goal, any other status and a status not
                        # shown are refused here too, not only by the page.
                        status = goal_status(f)
                        if not status:
                            return _check(False, "Microsoft did not show this goal's status, so it is not prepared.")
                        if status.lower() == "deleted":
                            return _check(False, f"Conversion goal {g['Id']} is deleted in Microsoft Ads, so its "
                                                 "counting is not changed. Nothing was prepared.")
                        if status.lower() not in GOAL_LIVE:
                            return _check(False, f"Conversion goal {g['Id']} is not live in Microsoft Ads, so its "
                                                 "counting is not changed. Nothing was prepared.")
                        if f["Scope"].lower() != "account":
                            return _check(False, f"Conversion goal {g['Id']} is shared from the manager account, so "
                                                 "its counting is changed in Microsoft Advertising, not here.")
                        if f["IsAutoGoal"] is True or str(f["IsAutoGoal"]).lower() == "true":
                            return _check(False, f"Conversion goal {g['Id']} is one Microsoft set up on its own, so "
                                                 "its counting is not changed here.")
                        if f["Type"] not in L.GOAL_TYPES_COUNTABLE:
                            return _check(False, f"Conversion goal {g['Id']} has no counting to change.")
                        g["Type"] = f["Type"]
                got = L.judge(call, raw)
                if got["state"] not in (L.PRESENT, L.ABSENT):
                    return _check(False, "Microsoft could not show every object this change touches, so it is "
                                         "not prepared. " + str(got.get("why") or ""))
                rb = call["read_back"]
                # Review R283-T1/S1: an add with part already there, or a
                # removal with an id not there now, is refused: a removal
                # sends only ids Microsoft shows on the entity or list.
                if rb.get("entity") in L.NEGATIVES and any(e["state"] == L.PRESENT for e in got["each"]):
                    return _check(False, "Already in the account: part of this negative change is there now. "
                                         "Remove it from the plan and prepare again.")
                if call.get("operation") == "DeleteNegativeKeywordsFromEntities":
                    # Round 273: each removal carries the match type and text
                    # Microsoft shows for it now, as its delete example does.
                    have = L.removal_fields(rb, raw) or {}
                    negs = call["body"]["EntityNegativeKeywords"][0]["NegativeKeywords"]
                    if any(str(n.get("Id")) not in have for n in negs):
                        return _check(False, "Microsoft did not show an exact or phrase match type and a text for "
                                             "every negative this change removes, so it is not prepared.")
                    for n in negs:
                        n.update(have[str(n["Id"])])
                if got["state"] == L.PRESENT:
                    present += 1
                if rb.get("entity") == "Campaign" and any("DailyBudget" in v for v in (rb.get("expect") or {}).values()):
                    for obj in raw.get("Campaigns") or []:
                        if isinstance(obj, dict) and obj.get("BudgetId") not in (None, "", 0, "0"):
                            return _check(False, f"Campaign {obj.get('Id')} uses a shared budget, so its daily "
                                                 "budget is changed on the shared budget in Microsoft Advertising, "
                                                 "not here.")
                if rb.get("entity") in ("Campaign", "AdGroup", "Keyword", "ConversionGoal"):
                    before[str(call["seq"])] = {e["key"]: dict(e.get("seen") or {}) for e in got["each"]
                                                if e.get("seen")}
    except Exception as exc:  # noqa: BLE001 - the sign in or identity could not be read
        LOG.warning("msads prepare failed: slug=%s error=%s", slug, type(exc).__name__)
        return _check(False, "Microsoft could not be reached to check this change. Nothing was prepared; try "
                             "again shortly.")
    if calls and present == len(calls):
        return _check(False, "Already in the account: Microsoft shows every part of this change now.")
    waiting = lost_why(h._db(), slug, account, calls)
    if waiting:
        return dict(_check(False, waiting), outcome="waiting")
    token = secrets.token_urlsafe(32)
    h._db().collection(APPROVALS).document(_sha(token)).create({
        "platform": "msads", "slug": slug, "actor": actor, "customer": account, "plan": plan,
        "operations": calls, "before": before, "expires": time.time() + TTL, "status": "READY"})
    return {"compile": {"ok": True}, "msadsCheck": {"ok": True, "attempted": True}, "approval": token,
            "plan": plan, "platform": "msads", "review": review_lines(calls, before), "message": READY}


# Round 241: the review step's words come from here, never the page's script.
READY = ("Microsoft checked this change and nothing has been sent. Apply it within ten minutes, or choose "
         "Review change again.")
CONFIRMED = "Applied, confirmed by reading the account. Reload the page to see it."
_NOUN = {"Campaign": "Campaign", "AdGroup": "Ad group", "Keyword": "Keyword", "ConversionGoal": "Conversion goal"}
_FIELD = {"Status": "status", "DailyBudget": "daily budget", "Bid.Amount": "bid", "CountType": "counting"}


def _shown(field, v) -> str:
    if v is None or v == "":
        return "unknown"
    if field == "CountType":
        # Round 285: in the words Google's counting uses.
        return {"all": "every conversion", "unique": "one per click"}.get(str(v).strip().lower(), str(v))
    if field in ("DailyBudget", "Bid.Amount"):
        try:
            return f"{float(v):,.2f}"
        except (TypeError, ValueError):
            return str(v)
    return str(v)


def review_lines(calls, before=None) -> list:
    """What the change does, one plain line per object: its value now (read
    from Microsoft at prepare) and after; a negative added or removed."""
    out, before = [], before or {}
    for call in calls or []:
        rb = call.get("read_back") or {}
        entity = rb.get("entity")
        if entity == "EntityNegativeKeyword":
            where = f"{_NOUN.get(rb.get('entity_type'), 'Entity')} {rb.get('entity_id')}"
            for n in rb.get("expect_present") or []:
                out.append(f"{where}: add the negative keyword \u201c{n.get('text')}\u201d, "
                           f"{str(n.get('match')).lower()} match.")
            for i in rb.get("expect_absent_ids") or []:
                out.append(f"{where}: remove negative keyword {i}.")
            continue
        if entity == "SharedListNegative":
            # Round 283: a list reaches every campaign it is attached to.
            where = f"Negative keyword list {rb.get('list_id')}"
            for n in rb.get("expect_present") or []:
                out.append(f"{where}: add the negative keyword \u201c{n.get('text')}\u201d, "
                           f"{str(n.get('match')).lower()} match. It applies to every campaign using this list.")
            for i in rb.get("expect_absent_ids") or []:
                out.append(f"{where}: remove negative keyword {i}. Every campaign using this list stops "
                           "blocking it.")
            continue
        seen = before.get(str(call.get("seq"))) or {}
        for oid, fields in (rb.get("expect") or {}).items():
            for f, want in fields.items():
                now = (seen.get(oid) or seen.get(str(oid)) or {}).get(f)
                if now is None or now == "":
                    # Round 241 review: said plainly when Microsoft did not show it.
                    out.append(f"{_NOUN.get(entity, entity)} {oid}: {_FIELD.get(f, f)} becomes {_shown(f, want)}; "
                               "its value now was not shown.")
                else:
                    out.append(f"{_NOUN.get(entity, entity)} {oid}: {_FIELD.get(f, f)} {_shown(f, now)} now, "
                               f"{_shown(f, want)} after.")
    return out


# ------------------------------------------------------------------ apply

def _resend_claim(db, docid, seq):
    def claim():
        try:
            db.collection(RESEND_CLAIMS).document(_sha(f"{docid}:{seq}")).create(
                {"approval": docid, "seq": seq, "at": _utc().isoformat(timespec="seconds")})
            return True
        except Exception:  # noqa: BLE001 - held elsewhere, or no store: never resent
            return False
    return claim


def _audit_row(slug, account, actor, run_id, call, rec, status, message):
    try:
        _audit().record(run_id=run_id, client_slug=slug, customer_id=account, action=_mm().ACTION,
                        status=status,
                        payload={"operation": call.get("operation"), "seq": call.get("seq"),
                                 "land": {"state": rec.get("state"), "reason": rec.get("reason"),
                                          "resent": bool(rec.get("resent"))},
                                 **({"alert_error": rec["alert_error"]} if rec.get("alert_error") else {})},
                        message=str(message or "")[:500], actor=actor)
    except Exception:  # noqa: BLE001 - an audit failure never masks the write
        pass


def _save(ref, data) -> bool:
    """An approval update on a refusal or failure path: a store error never
    escapes as a server error (the watches and audit rows keep the facts)."""
    try:
        ref.update(data)
        return True
    except Exception:  # noqa: BLE001
        return False


def _audit_status(rec) -> str:
    L = _land()
    state = rec.get("state")
    if state == L.APPLIED:
        return "APPLIED"
    if state == L.PENDING:
        return "PENDING"
    if rec.get("reason") in ("msads_refused", "september"):
        return "REFUSED"
    return "FAILED"


def apply(host, h, slug, actor, client, value):
    L, MM, G = _land(), _mm(), _guards()
    token = value.get("approval")
    db = h._db()
    docid = _sha(token)
    ref = db.collection(APPROVALS).document(docid)
    run_id = "ap_" + docid[:20]
    snap = ref.get()
    held = (snap.to_dict() or {}) if snap.exists else {}
    if held.get("slug") != slug or held.get("actor") != actor:
        raise h.StudioDenied(403, "Approval does not belong to this person and client.")
    if held.get("platform") != "msads":
        raise h.StudioDenied(409, "This approval is not a Microsoft change.")
    if held.get("status") != "READY" or held.get("expires", 0) < time.time():
        raise h.StudioDenied(409, "Approval expired or was already used. Reload the list before preparing "
                                  "another change.")
    account = account_of(client)
    if not account or held.get("customer") != account:
        raise h.StudioDenied(409, "The connected account changed.")
    ops = held.get("operations")
    try:
        same = MM.compile_operations(account, held.get("plan")) == _unfilled(ops)
    except (ValueError, TypeError, OverflowError):
        same = False
    if not same or not isinstance(ops, list) or not ops:
        raise h.StudioDenied(409, "Compiled change differs from the approval.")
    for call in ops:
        why = L.problem(call, filled=True)
        if why:
            raise h.StudioDenied(409, f"This approval cannot be sent: {why}.")
    if not send_ready(client):
        raise _denied(h, 409, NOT_READY, outcome="refused", refused_by="september")
    LA = _lost()
    taken, busy = LA.claim(db, slug, claim_keys(account, ops), run_id, actor)
    if busy:
        raise _denied(h, 409, busy, outcome="waiting")
    try:
        return _send(h, db, slug, actor, client, account, held, docid, ref, snap, run_id)
    finally:
        if taken:
            LA.release(db, slug, taken, run_id)


CHANGED = ("The account changed after this change was reviewed, so it was not sent. Reload the list and prepare "
           "the change again.")
UNSEEN = "Microsoft could not show what this change touches just now, so it was not sent. Try again shortly."
AGAIN = "This approval has no earlier values to compare, so it was not sent. Prepare the change again."


def _changed_since(call, read, before) -> str:
    """"" when every target of an update call still shows the approved
    earlier value or already the value sent; otherwise why it may not go."""
    L = _land()
    if not isinstance(before, dict) or not before:
        return AGAIN   # review R239-4: fail closed, with the true reason
    try:
        got = L.judge(call, read(call["read_back"]), before)
    except Exception:  # noqa: BLE001 - unreadable refuses (fail closed)
        return UNSEEN
    each = got.get("each") or []
    if not each or any(e.get("state") == L.UNREADABLE for e in each):
        return UNSEEN
    if all(e.get("state") == L.PRESENT or (e.get("state") == L.ABSENT and not e.get("unproven")) for e in each):
        return ""
    return CHANGED


TAKEN = "Microsoft took the change; it is not showing yet. It is read again before anything else can change it."
LOW_TIME = 10.0   # seconds of the interactive budget a call needs to be sent and read back


def _parts(lands, total) -> str:
    """Codex C234-3: what happened to each part, from its own state. Only a
    part that never left is called not sent."""
    L = _land()
    n = {k: sum(1 for r in lands if r.get("state") in v) for k, v in (
        ("applied", (L.APPLIED,)), ("pending", (L.PENDING,)), ("failed", (L.FAILED,)),
        ("unsent", ("NOT_SENT", "REFUSED")))}
    out = [f"{n['applied']} of {total} parts were applied"]
    if n["pending"]:
        out.append(f"{n['pending']} {'was' if n['pending'] == 1 else 'were'} sent and not confirmed yet")
    if n["failed"]:
        out.append(f"{n['failed']} failed")
    if n["unsent"]:
        out.append(f"{n['unsent']} {'was' if n['unsent'] == 1 else 'were'} not sent")
    return " " + "; ".join(out) + "."


def _base_rec(call, now):
    L = _land()
    return {"state": L.PENDING, "resent": False, "sent_at": now.isoformat(timespec="seconds"),
            "operation": str(call.get("operation") or "")[:60], "account_id": str(call.get("account_id") or "")[:20]}


def _send(h, db, slug, actor, client, account, held, docid, ref, snap, run_id):
    L, G, api = _land(), _guards(), _api()
    ops = held["operations"]
    waiting = lost_why(db, slug, account, ops)
    if waiting:
        raise _denied(h, 409, waiting, outcome="waiting")
    # Review T1/S6: the sign in is read before the approval is taken, so a
    # sign in that cannot be read leaves it READY (the claims are released
    # by apply's finally).
    try:
        send, read = _sender(client), _reader(client)
    except Exception as exc:  # noqa: BLE001 - never the token's words
        raise _denied(h, 503, "Microsoft sign in could not be read. Nothing was sent.", outcome="refused",
                      refused_by="september") from exc
    try:
        ref.update({"status": "SENDING"}, option=db.write_option(last_update_time=snap.update_time))
    except Exception as exc:
        raise h.StudioDenied(409, "Approval expired or was already used. Reload the list before preparing "
                                  "another change.") from exc
    before_all = held.get("before") or {}
    lands, final, stop, answered, alert_error = [], None, None, False, False
    with api.interactive():
        for i, call in enumerate(ops):
            seq = call.get("seq", i)
            what = f"Microsoft {call.get('operation')}"
            left = api._remaining()
            if left is not None and left < LOW_TIME:
                stop = (503, "Microsoft could not be asked in time.")
                break
            try:
                G.check(L.write_request(client, call, dry_run=False))
            except (G.WriteRefused, ValueError) as exc:
                rec = {"state": "REFUSED", "why": str(exc)[:300], "seq": seq}
                lands.append(rec)
                _audit_row(slug, account, actor, run_id, call, rec, "REFUSED", f"{what}: refused ({exc})")
                stop = (403, str(exc))
                break
            rb = call["read_back"]
            if rb.get("entity") in L._LIST:
                # Codex C234-1: read the targets again inside the claim, right
                # before the send. A value someone changed after the review
                # (neither the approved earlier value nor the one sent) is
                # never overwritten: the change goes back for another review.
                why = _changed_since(call, read, before_all.get(str(seq)))
                if why:
                    rec = {"state": "REFUSED", "why": why, "seq": seq}
                    lands.append(rec)
                    _audit_row(slug, account, actor, run_id, call, rec, "REFUSED", f"{what}: refused ({why})")
                    stop = (409, why)
                    break
            if call.get("operation") == "UpdateConversionGoals":
                # Round 285: the Type each goal carries is the one Microsoft
                # shows for it now, and it is still the account's own.
                try:
                    have = L.goal_fields(rb, read(rb))
                except Exception:  # noqa: BLE001
                    have = None
                why = UNSEEN if have is None else ""
                for g in call["body"]["ConversionGoals"] if not why else []:
                    f = have.get(str(g.get("Id"))) or {}
                    # Review R295-T1/S1: a goal deleted (or no longer live)
                    # since the review is not sent, nor one whose status
                    # Microsoft does not show now.
                    status = goal_status(f)
                    if not status:
                        why = "Microsoft did not show this goal's status, so nothing was sent."
                        break
                    if status.lower() not in GOAL_LIVE:
                        why = (f"Conversion goal {g.get('Id')} is no longer live in Microsoft Ads, so nothing was "
                               "sent.")
                        break
                    if f.get("Type") != g.get("Type") or str(f.get("Scope") or "").lower() != "account" \
                            or f.get("IsAutoGoal") is True or str(f.get("IsAutoGoal")).lower() == "true":
                        why = CHANGED
                        break
                if why:
                    rec = {"state": "REFUSED", "why": why, "seq": seq}
                    lands.append(rec)
                    _audit_row(slug, account, actor, run_id, call, rec, "REFUSED", f"{what}: refused ({why})")
                    stop = (409, why)
                    break
            if rb.get("entity") in L.NEGATIVES:
                # Review T4: read the entity again inside the claim, right
                # before the send: an add never doubles a negative, and a
                # removal already done is not sent.
                raw = None
                try:
                    raw = read(rb)
                    got = L.judge(call, raw)
                except Exception:  # noqa: BLE001
                    got = {"state": L.UNREADABLE, "each": []}
                if "expect_present" in rb and not (got["each"] and all(e["state"] == L.ABSENT for e in got["each"])):
                    already = any(e["state"] == L.PRESENT for e in got["each"])
                    why = ("Already in the account: part of this negative change is there now." if already else
                           ("Microsoft could not show this list's negatives just now."
                            if rb.get("entity") == "SharedListNegative" else
                            "Microsoft could not show this entity's negatives just now."))
                    rec = {"state": "REFUSED", "why": why, "seq": seq}
                    lands.append(rec)
                    _audit_row(slug, account, actor, run_id, call, rec, "REFUSED", f"{what}: refused ({why})")
                    stop = (409, why)
                    break
                if "expect_absent_ids" in rb and got["state"] != L.PRESENT \
                        and rb.get("entity") == "EntityNegativeKeyword":
                    # Review R273-2: the match type and text a removal carries
                    # are the ones Microsoft shows now for each negative still
                    # there, or it does not go.
                    have = L.removal_fields(rb, raw) if isinstance(raw, dict) else None
                    shown = {k[0] for k in L._entity_negatives(rb, raw) or []} if have is not None else set()
                    negs = call["body"]["EntityNegativeKeywords"][0]["NegativeKeywords"]
                    if have is None or any(str(n.get("Id")) in shown and have.get(str(n.get("Id"))) !=
                                           {"MatchType": n.get("MatchType"), "Text": n.get("Text")} for n in negs):
                        why = UNSEEN if have is None else CHANGED
                        rec = {"state": "REFUSED", "why": why, "seq": seq}
                        lands.append(rec)
                        _audit_row(slug, account, actor, run_id, call, rec, "REFUSED", f"{what}: refused ({why})")
                        stop = (409, why)
                        break
                if "expect_absent_ids" in rb and got["state"] not in (L.PRESENT, L.ABSENT):
                    # Round 283: a list removal goes only when the list was
                    # read whole just now (its ids are all a delete carries).
                    rec = {"state": "REFUSED", "why": UNSEEN, "seq": seq}
                    lands.append(rec)
                    _audit_row(slug, account, actor, run_id, call, rec, "REFUSED", f"{what}: refused ({UNSEEN})")
                    stop = (409, UNSEEN)
                    break
                if "expect_absent_ids" in rb and rb.get("entity") == "SharedListNegative" \
                        and got["state"] == L.ABSENT and any(e["state"] == L.PRESENT for e in got["each"]):
                    # Review R283-T1: part of the removal is gone since the
                    # review; the ids are never sent as reviewed.
                    rec = {"state": "REFUSED", "why": CHANGED, "seq": seq}
                    lands.append(rec)
                    _audit_row(slug, account, actor, run_id, call, rec, "REFUSED", f"{what}: refused ({CHANGED})")
                    stop = (409, CHANGED)
                    break
                if "expect_absent_ids" in rb and got["state"] == L.PRESENT:
                    rec = dict(_base_rec(call, _utc()), seq=seq)
                    rec = L.W._apply(rec, "already gone before the send", _utc())
                    _audit_row(slug, account, actor, run_id, call, rec, "APPLIED", f"{what}: already gone")
                    _watch(db, slug, account, call, rec, docid, seq)
                    lands.append(rec)
                    continue
            # Review R239-1: the reads above spent part of the budget. A send
            # without time left for its answer and read back does not go.
            left = api._remaining()
            if left is not None and left < LOW_TIME:
                stop = (503, "Microsoft could not be asked in time.")
                break
            # Review T3/S5: pending first. The watch holds every target before
            # anything leaves; a watch that cannot be written stops the send.
            try:
                _watch(db, slug, account, call, {"state": L.PENDING}, docid, seq, strict=True)
            except Exception:  # noqa: BLE001
                rec = {"state": "REFUSED", "why": "the change could not be recorded before sending", "seq": seq}
                lands.append(rec)
                _audit_row(slug, account, actor, run_id, call, rec, "REFUSED", f"{what}: not recorded, not sent")
                stop = (503, "The change could not be recorded before sending, so it was not sent.")
                break
            sent_at = _utc()
            refused, by, answered = "", "", False
            try:
                answer = send(call)
                answered = True
                if _partly_refused(answer):
                    refused, by = _sentence(answer) or "Microsoft refused part of the change.", "msads"
            except L.Refused as exc:
                refused, by = exc.sentence or "Microsoft refused the change.", exc.by
            except Exception:  # noqa: BLE001 - a lost answer: the rule reads the account
                pass

            def resend(part):
                try:
                    G.check(L.write_request(client, part, dry_run=False))
                except (G.WriteRefused, ValueError) as exc:
                    raise L.Refused(str(exc), "september") from exc
                got = send(part)
                if _partly_refused(got):
                    raise L.Refused(_sentence(got) or "Microsoft refused part of the change.")
                return got

            if by == "september":
                # Review T7: refused by September's own side before Microsoft
                # applied anything: FAILED, never read as Microsoft's, never resent.
                rec = L._fail(_base_rec(call, sent_at), "september", refused, _utc())
                if refused == SIGN_IN:
                    rec["fix"] = L.FIX["msads_unreadable"]
                elif refused != NOT_READY and "switch" not in refused.lower() and "enabled" not in refused:
                    rec["fix"] = "Nothing was applied. Prepare the change again in a minute."
            else:
                rec = L.land(read, call, resend=resend, claim=_resend_claim(db, docid, seq), now=_utc(),
                             sent_at=sent_at, before=before_all.get(str(seq)), refused=refused)
            rec["seq"] = seq
            if rec.get("state") == L.FAILED:
                try:
                    L.queue_alerts(db, rec, slug=slug, run_id=run_id, what=what)
                except Exception as exc:  # noqa: BLE001 - review S7: said, never silent
                    rec["alert_error"] = type(exc).__name__
                    alert_error = True
            status = _audit_status(rec)
            _audit_row(slug, account, actor, run_id, call, rec, status,
                       f"{what}: {status.lower()}" + (f" ({rec.get('why')})" if rec.get("why") else ""))
            _watch(db, slug, account, call, rec, docid, seq)
            lands.append(rec)
            if rec.get("state") != L.APPLIED:
                final = rec
                break
    lands += [{"seq": c.get("seq", j), "state": "NOT_SENT"} for j, c in enumerate(ops) if j >= len(lands)]
    done = sum(1 for r in lands if r.get("state") == L.APPLIED)
    part = _parts(lands, len(ops)) if done and done < len(ops) else ""
    facts = {"lands": lands, **({"alertError": True} if alert_error else {})}
    if stop is not None:
        _save(ref, {"status": "FAILED" if done else "REFUSED", "why": stop[1][:300], "lands": lands})
        lead = "" if done else "Nothing was sent. "
        raise _denied(h, stop[0], f"{lead}{stop[1]}{part}", outcome="refused", refused_by="september", **facts)
    status = "APPLIED" if final is None else ("FAILED" if final.get("state") == L.FAILED else "PENDING")
    _save(ref, {"status": status, "lands": lands})
    if status == "APPLIED":
        return {"status": "APPLIED", "platform": "msads", "calls": len(lands),
                "resent": any(r.get("resent") for r in lands), "lands": lands,
                "confirmed": CONFIRMED}
    rest = part or (" The rest was not sent." if any(r.get("state") == "NOT_SENT" for r in lands) else "")
    if status == "FAILED":
        why = str(final.get("why") or "The change is not in the account.")
        fix = str(final.get("fix") or "")
        raise _denied(h, 422, f"Failed. {why} {fix}".strip() + rest, outcome="failed", fix=fix,
                      resent=bool(final.get("resent")), **facts)
    if answered and not final.get("resend_answer"):
        raise _denied(h, 502, TAKEN + rest, outcome="unknown", **facts)
    raise _denied(h, 502, "Microsoft did not answer, and the account could not confirm the change yet. It may "
                          "still arrive, so do not send it again. The same change is refused until a read settles "
                          "it." + rest, outcome="unknown", **facts)
