"""Meta Create campaign, the send and settle routes (round 400, decisions
Oct 17 2026 section 9, Meta round D2). Off unless the client setting
meta_create_send is on; owners and admins only.

  POST /c/<slug>/meta/create/send    {planId, confirm: true}
       The stored plan is claimed once in a transaction, then sent in order:
       the campaign, the ad set with the campaign's id, each ad with the ad
       set's id. Before each step the client row and its ad account are read
       again and the send setting is checked again. Each step is checked by
       Meta first (validate_only, with the real parent id), then created,
       then read back. Every object is created paused. A refusal or a lost
       answer stops everything; nothing is ever sent again inside the same
       request.
  POST /c/<slug>/meta/create/settle  {planId}
       After a lost answer: a full read (every page, archived and deleted
       included) of the objects under the right parent settles the open step
       with the round 399 rules. "It did not land" lets that one step be
       sent again once, by the same person, through send; anything else
       stops for a person.

Each step gets a write_log row (src/write/audit.record, never raises).
The rules themselves are in meta_create_flow (round 399); this file only
moves the plan between them and Meta.
"""
import re
import secrets
import time

try:
    from . import meta_create as C, meta_create_flow as F, meta_manage as core, meta_manage_api as api, studio_host as sh
except ImportError:
    import meta_create as C, meta_create_flow as F, meta_manage as core, meta_manage_api as api, studio_host as sh

PLAN_ID = re.compile(r"[A-Za-z0-9_-]{20,80}")
CURSOR = re.compile(r"[A-Za-z0-9_=-]{1,400}")
PAGE_LIMIT = 200
MAX_PAGES = 50                # 10,000 objects under one parent; more stops for a person
STALE_SENDING = 960           # longer than the portal request timeout (900s, review R400-B1)
SEND_BUDGET = 840             # no create starts this long after the claim (review R400 recheck)
LOST_WAIT = 120               # "not made" is never decided sooner after a lost answer (review R400-B3)
RESUME_TTL = 600              # after settling, the same person has ten minutes to continue
ALL_STATUSES = ["ACTIVE", "PAUSED", "DELETED", "ARCHIVED", "PENDING_REVIEW", "DISAPPROVED", "PREAPPROVED",
                "PENDING_BILLING_INFO", "CAMPAIGN_PAUSED", "ADSET_PAUSED", "IN_PROCESS", "WITH_ISSUES"]

CONFIRM = "Confirm the checked plan."
NOT_FOUND = "Checked plan not found for this client. Check it again. Nothing was created."
ACCOUNT_CHANGED = "The connected ad account changed since this plan was checked. Nothing more was sent."
SEND_TURNED_OFF = "Creating Meta campaigns was switched off for this client. Nothing more was sent; everything already made stays paused."
NO_ID = "Meta did not return an id for {what}, so it may or may not exist."
UNREAD_BACK = ("Meta made {what} but it could not be read back, so nothing more is sent. Check Meta Ads Manager; "
               "everything made stays paused.")
VALIDATE_REFUSED = "Meta refused {what} when checking it: {why}. Nothing more was sent; everything already made stays paused."
VALIDATE_UNSURE = "Meta did not confirm {what} is valid, so nothing more was sent. Everything already made stays paused."
TEST_CHANGED = "This client became the Meta test account after the plan was checked. Check it again. Nothing more was sent."
SETTLE_RETRY = "The read of the account did not come back whole. Try settling again; nothing was sent."
TOO_SOON = "Meta may still be making {what}. Settle again in {secs} seconds; nothing was sent."
TAKEN = "Another send or settle took over this plan, so this one sent nothing more."
BROKE = ("Something failed while sending {what}. Meta may have made it. Settle this plan after {mins} minutes; "
         "nothing more was sent.")
RAN_LONG = "This send ran too long, so {what} was not sent. Everything already made stays paused; check the plan again."
SETTLE_BROKE = "The settle did not finish. Try settling again; nothing was sent."
NOT_SETTLING = "This plan has no lost answer to settle."
SETTLE_AGAIN = ("Meta lost the answer for {what} a second time after it was sent again. Check Meta Ads Manager; "
                "nothing more is sent.")
DONE = "Created paused in Meta. Turn it on in Meta Ads Manager when you are ready."
SETTLED_SENT = "Meta did make {what}. Send again to continue with the rest; nothing will be made twice."
SETTLED_ABSENT = "Meta did not make {what}. Send again within ten minutes to make it once."

FIELDS = {"campaign": "id,name,status,account_id",
          "adset": "id,name,status,account_id,campaign_id",
          "ad": "id,name,status,account_id,adset_id"}


def kind(step):
    return step if step in ("campaign", "adset") else "ad"


def send_on(client):
    return sh._truthy((client or {}).get(F.SEND_FLAG))


def _audit(slug, actor, nonce, held, step, state, sent_id="", error=""):
    try:
        from src.write import audit as _a
        acct = str(held.get("account") or "")
        _a.record(run_id=nonce, client_slug=slug, customer_id="act_" + acct, action="meta_create_" + kind(step),
                  status={"sent": "APPLIED", "unknown": "UNKNOWN", "refused": "REFUSED"}.get(state, "REFUSED"),
                  resource_names=[sent_id] if sent_id else [],
                  payload={"step": step, "state": state, "run_id": (held.get("plan") or {}).get("run_id")},
                  message=(F.words(step) + ": " + state + (" (" + error + ")" if error else ""))[:500],
                  actor=actor, row_id="meta_create_" + nonce[:40] + "_" + step.replace(":", "_") + "_" + state)
    except Exception:  # noqa: BLE001 - an audit failure never masks what happened in Meta
        pass


def read_all(graph, path, fields):
    """Every page of an edge, archived and deleted included, or None when the
    read did not come back whole (round 399 note for D2)."""
    rows, after = [], None
    for _ in range(MAX_PAGES):
        p = {"fields": fields, "limit": PAGE_LIMIT, "effective_status": ALL_STATUSES}
        if after:
            p["after"] = after
        try:
            body = graph("GET", path, p)
        except (ValueError, core.Unavailable):
            return None
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list):
            return None
        rows.extend(data)
        paging = body.get("paging") if isinstance(body.get("paging"), dict) else {}
        if not paging.get("next"):
            return rows
        cursors = paging.get("cursors") if isinstance(paging.get("cursors"), dict) else {}
        nxt = cursors.get("after")
        if not isinstance(nxt, str) or not CURSOR.fullmatch(nxt) or nxt == after:
            return None
        after = nxt
    return None


def launch_hook(db, slug, actor, held, nonce, client):
    """Round 544 (audit rank 24, round B): a plan sent whole opens its launch
    follow up (loop_launch.on_meta_create), paused and awaiting activation.
    Never raises and never changes the reply; the Brain's pass backstops a
    lost hook from the stored plan."""
    try:
        try:
            from . import loop_launch as _launch
        except ImportError:
            import loop_launch as _launch
        _launch.on_meta_create(db, slug, actor, held, plan_id=nonce, client=client)
    except Exception:  # noqa: BLE001 - everything in Meta is already made and paused
        pass


def routes(bp, authorized, collection, host):
    from flask import jsonify, request

    def ask():
        v = request.get_json(silent=True)
        if not isinstance(v, dict) or not isinstance(v.get("planId"), str) or not PLAN_ID.fullmatch(v["planId"]):
            raise ValueError(CONFIRM)
        return v

    def same_account(c, held):
        try:
            return core.account(c) == core.ident(str(held.get("account") or ""))
        except ValueError:
            return False

    def resumable(held, actor, now):
        """'' when a settled plan may continue, else the reason."""
        if held.get("actor") != actor:
            return F.NOT_YOURS
        if not isinstance(held.get("plan"), dict) or str(held["plan"].get("account_id")) != str(held.get("account")):
            return F.DAMAGED
        try:
            C.recheck(held["plan"])
            ok = held.get("digest") == held["plan"].get("digest") == C.digest(held["plan"])
        except (C.CreateRefused, KeyError, TypeError):
            ok = False
        if not ok:
            return F.DAMAGED
        at = held.get("settledAt")
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not 0 <= now - at <= RESUME_TTL:
            return F.EXPIRED
        return ""

    @bp.post("/c/<slug>/meta/create/send")
    def send(slug):
        actor, c, acct, graph = authorized(slug, True)
        api.gate(c)
        if not send_on(c):   # before the claim, so the plan stays as it was
            raise ValueError(F.SEND_OFF)
        v = ask()
        if v.get("confirm") is not True:
            raise ValueError(CONFIRM)
        nonce = v["planId"]
        from google.cloud import firestore
        db = sh._db()
        ref = collection(slug).document(nonce)
        token = secrets.token_hex(16)
        started = time.time()

        @firestore.transactional
        def claim(tx):
            snap = ref.get(transaction=tx)
            h = snap.to_dict() if snap.exists else None
            if not isinstance(h, dict) or h.get("kind") != "meta_create" or str(h.get("account") or "") != acct:
                raise ValueError(NOT_FOUND)
            now = time.time()
            if not isinstance(h.get("plan"), dict) or str(h["plan"].get("account_id")) != acct:   # review R400-O5
                return h, F.DAMAGED
            if h.get("state") == "settled":
                why = resumable(h, actor, now)
            else:
                why = F.usable(h, actor=actor, now=now)
            if why:
                return h, why
            tx.update(ref, {"state": "sending", "claim": token, "sendStarted": now, "beat": now, "inFlight": None})
            return h, ""

        held, why = claim(db.transaction())
        if why:
            return jsonify(state=held.get("state"), error=why, log=held.get("log") or {}), 409

        class Taken(Exception):
            pass

        def guarded(fields):
            """Review R400-B1: every write after the claim, in a transaction,
            only while this request still holds the plan."""
            @firestore.transactional
            def put(tx):
                snap = ref.get(transaction=tx)
                h = snap.to_dict() if snap.exists else None
                if not isinstance(h, dict) or h.get("state") != "sending" or h.get("claim") != token:
                    raise Taken()
                tx.update(ref, dict(fields, beat=time.time()))
            put(db.transaction())

        plan = held["plan"]
        log = dict(held.get("log") or {})
        resent = list(held.get("resent") or [])
        stop, step = "", None
        try:
            while True:
                try:
                    step = F.next_step(plan, log)
                except F.FlowStop as e:
                    stop = str(e)
                    break
                if step is None:
                    break
                what = F.words(step)
                # The client row read again before each step: the setting, the gate and the account.
                c = host._client_row(slug) or {}
                try:
                    api.gate(c)
                except ValueError as e:
                    stop = str(e) + " Nothing more was sent."
                    break
                if not send_on(c):
                    stop = SEND_TURNED_OFF
                    break
                if not same_account(c, held):
                    stop = ACCOUNT_CHANGED
                    break
                if sh._truthy(c.get(core.TEST_FLAG)) and plan.get("test_client") is not True:
                    stop = TEST_CHANGED
                    break
                if log.get(step, {}).get("state") == "absent":
                    if step in resent:   # settled absent once already: never a third try
                        stop = SETTLE_AGAIN.format(what=what)
                        break
                    resent.append(step)
                try:
                    path, body = F.body(plan, step, log)
                except (F.FlowStop, C.CreateRefused) as e:
                    stop = str(e)
                    break
                guarded({"log": log, "resent": resent})   # still ours before Meta checks it
                try:
                    ok = graph("POST", path, dict(body, execution_options=["validate_only"]))
                except api.MetaRefused as e:
                    stop = VALIDATE_REFUSED.format(what=what, why=e.sentence.rstrip("."))
                    break
                except (ValueError, core.Unavailable):
                    stop = VALIDATE_UNSURE.format(what=what)
                    break
                if not isinstance(ok, dict) or ok.get("success") is not True:
                    stop = VALIDATE_UNSURE.format(what=what)
                    break
                if time.time() - started > SEND_BUDGET:   # well inside the time a settle waits
                    stop = RAN_LONG.format(what=what)
                    break
                # On record, under the claim, before it is sent: a crash mid send reads as a lost answer.
                guarded({"inFlight": step, "inFlightAt": time.time(), "log": log, "resent": resent})
                try:
                    answer = graph("POST", path, body)
                except api.MetaRefused as e:
                    log[step] = {"state": "refused", "error": e.sentence[:300]}
                    _audit(slug, actor, nonce, held, step, "refused", error=e.sentence[:200])
                    guarded({"inFlight": None, "log": log})
                    continue   # next_step stops with the refusal words
                except Exception:  # noqa: BLE001 - any failure after the send is a lost answer
                    answer = None
                sent_id = answer.get("id") if isinstance(answer, dict) else None
                if isinstance(sent_id, int) and not isinstance(sent_id, bool):
                    sent_id = str(sent_id)
                if not isinstance(sent_id, str) or not F._ID.fullmatch(sent_id):
                    log[step] = {"state": "unknown", "lostAt": time.time()}
                    _audit(slug, actor, nonce, held, step, "unknown")
                    guarded({"inFlight": None, "log": log})
                    stop = F.LOST.format(what=what) if answer is None else NO_ID.format(what=what) + " " + F.LOST.format(what=what)
                    break
                prior = dict(log)
                log[step] = {"state": "sent", "id": sent_id}
                _audit(slug, actor, nonce, held, step, "sent", sent_id=sent_id)
                guarded({"inFlight": None, "log": log})
                try:
                    node = graph("GET", sent_id, {"fields": FIELDS[kind(step)]})
                except (ValueError, core.Unavailable):
                    stop = UNREAD_BACK.format(what=what)
                    break
                wrong = F.read_back(node, plan, step, prior, sent_id)
                if wrong:
                    stop = wrong
                    break
            if not stop:
                state, message = "complete", DONE
            elif any(isinstance(e, dict) and e.get("state") == "unknown" for e in log.values()):
                state, message = "needs_reconciliation", stop
            else:
                state, message = "stopped", stop
            finished = time.time()
            guarded({"state": state, "inFlight": None, "log": log, "resent": resent, "finished": finished,
                     "message": message})
            if state == "complete":
                launch_hook(db, slug, actor, dict(held, state=state, log=log, finished=finished), nonce, c)
        except Taken:
            return jsonify(state="taken", error=TAKEN, log=log), 409
        except Exception:  # noqa: BLE001 - review R400-B2: a JSON answer, never an HTML 500
            what = F.words(step) if step else "this plan"
            return jsonify(state="sending", error=BROKE.format(what=what, mins=STALE_SENDING // 60 + 1), log=log), 503
        return jsonify(state=state, message=message, log=log), 200

    def open_step(plan, log):
        for s in F.steps(plan):
            e = log.get(s)
            if isinstance(e, dict) and e.get("state") == "unknown":
                return s
        return None

    @bp.post("/c/<slug>/meta/create/settle")
    def settle(slug):
        actor, c, acct, graph = authorized(slug, True)
        nonce = ask()["planId"]
        from google.cloud import firestore
        db = sh._db()
        ref = collection(slug).document(nonce)

        @firestore.transactional
        def take(tx):
            snap = ref.get(transaction=tx)
            h = snap.to_dict() if snap.exists else None
            if not isinstance(h, dict) or h.get("kind") != "meta_create" or str(h.get("account") or "") != acct:
                raise ValueError(NOT_FOUND)
            log = dict(h.get("log") or {})
            now = time.time()
            if h.get("state") == "sending":
                beat = h.get("beat")
                if isinstance(beat, bool) or not isinstance(beat, (int, float)) or now - beat < STALE_SENDING:
                    return h, None, ""
                flying = h.get("inFlight")
                recorded = isinstance(log.get(flying), dict) and log[flying].get("state") != "absent"   # review R400-O1
                if not flying or recorded:
                    # Review R400-O2: no step was in the air; nothing is unknown, so it stops for a person.
                    tx.update(ref, {"state": "stopped", "claim": None, "message": SETTLE_BROKE})
                    return h, None, "stopped"
                log[flying] = {"state": "unknown", "lostAt": h.get("inFlightAt") or beat}   # never came back
            elif h.get("state") != "needs_reconciliation":
                return h, None, ""
            tx.update(ref, {"state": "settling", "claim": None, "log": log, "inFlight": None})
            return dict(h, log=log), log, ""

        held, log, moved = take(db.transaction())
        if log is None:
            return jsonify(state=moved or held.get("state"), error=SETTLE_BROKE if moved else NOT_SETTLING,
                           log=held.get("log") or {}), 409
        plan = held["plan"]
        rows, step = [], None
        try:
            try:
                step = open_step(plan, log)
                if step is None:
                    raise F.FlowStop(NOT_SETTLING)
                k = kind(step)
                if k == "campaign":
                    rows = read_all(graph, "act_" + plan["account_id"] + "/campaigns", "id,name,status")
                    result = F.settle_campaign(rows, plan)
                elif k == "adset":
                    rows = read_all(graph, F._parent(log, "campaign") + "/adsets", "id,name,status,campaign_id")
                    result = F.settle_adset(rows, plan, {s: e for s, e in log.items() if s != step})
                else:
                    rows = read_all(graph, F._parent(log, "adset") + "/ads", "id,name,status,adset_id")
                    result = F.settle_ad(rows, plan, {s: e for s, e in log.items() if s != step}, step)
            except F.FlowStop as e:
                if rows is None and step is not None:   # a read that failed: settle again later, nothing decided
                    ref.update({"state": "needs_reconciliation", "log": log})
                    return jsonify(state="needs_reconciliation", error=SETTLE_RETRY, log=log), 503
                ref.update({"state": "needs_person", "message": str(e)})
                return jsonify(state="needs_person", message=str(e), log=log), 200
            except (KeyError, TypeError):
                ref.update({"state": "needs_person", "message": F.DAMAGED})
                return jsonify(state="needs_person", message=F.DAMAGED, log=log), 200
            what = F.words(step)
            if result["state"] == "absent":
                lost = log[step].get("lostAt")
                wait = LOST_WAIT - (time.time() - lost) if isinstance(lost, (int, float)) and not isinstance(lost, bool) else LOST_WAIT
                if wait > 0:   # review R400-B3: Meta may still be making it
                    ref.update({"state": "needs_reconciliation", "log": log})
                    return jsonify(state="needs_reconciliation", error=TOO_SOON.format(what=what, secs=int(wait) + 1), log=log), 409
                if step in (held.get("resent") or []):   # review R400-O3: no second try to offer
                    ref.update({"state": "needs_person", "message": SETTLE_AGAIN.format(what=what)})
                    return jsonify(state="needs_person", message=SETTLE_AGAIN.format(what=what), log=log), 200
            log[step] = result
            _audit(slug, actor, nonce, held, step, "sent" if result["state"] == "sent" else "absent",
                   sent_id=result.get("id", ""))
            message = (SETTLED_SENT if result["state"] == "sent" else SETTLED_ABSENT).format(what=what)
            ref.update({"state": "settled", "settledAt": time.time(), "log": log, "message": message})
            return jsonify(state="settled", message=message, log=log), 200
        except Exception:  # noqa: BLE001 - review R400-O2: never stuck in settling, never an HTML 500
            try:
                ref.update({"state": "needs_reconciliation"})
            except Exception:  # noqa: BLE001
                pass
            return jsonify(state="needs_reconciliation", error=SETTLE_BROKE, log=log), 503
