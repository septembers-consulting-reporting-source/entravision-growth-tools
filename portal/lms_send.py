"""Round 614 (decisions Oct 28 2026, item 7c, third part; LMS mission): the
search estimate's sending step, on the host side.

Two pieces, both plain Python with every outside call passed in, so the tests
run on fakes and an Entravision host plugs in its own:

* `SendLog`: the per account send log in the host's document database,
  append only. Each row is its own document, lms_sends/<account>/attempts/
  a000001, a000002 and so on, made with create, which refuses a document that
  already exists. That create is the compare and set: a send writes its
  "sending" row at the number right after the last row it read, so when two
  tabs read the same log only one of them can start; the other is refused
  and sends nothing. A row is never replaced or deleted.
* `send_version(...)`: the whole send, in this order, and it stops at the
  first thing that blocks:
    1. the version and its approval, read fresh from the store
       (push.approved_record): only an approved saved version is ever sent;
    2. the build and its checks from the same plan the preview shows;
    3. the send log, then every live check (lms_host.live_send_checks: never
       a repeat of a lost create, the account live under the manager, the
       shared negative lists, name clashes);
    4. validate only: Google checks the one request and creates nothing; no
       log row is written;
    5. otherwise the "sending" row (compare and set), the one write, and its
       answer recorded as done (with every resource name), rejected or
       unknown. Nothing is retried; an unknown answer keeps the account
       locked for sends until a person checks Google Ads and records it;
    6. after done, the read back and its compare (push.readback_findings);
    7. round 617: after done, the account, campaign, budget and ad groups are
       recorded on the estimate (store.record_sent), so the forecast can be
       compared with real results after 30 days. A record that fails never
       changes the send's answer; the page offers "Record on the estimate",
       which rebuilds the record from the send log's done row
       (record_from_log), and never sends anything.

Everything the build makes is paused (push.preflight blocks anything else),
so even a done send serves no ad until a person turns it on in Google Ads.
"""
import datetime
import json
import secrets

try:
    import lms_host as _host
except ImportError:  # pragma: no cover
    from portal import lms_host as _host

# The package is hosted by lms_host.py alone (tests/test_round318.py), so this
# module uses the package's push rules through it, never by its own import.
_push = _host._push  # noqa: SLF001

COLLECTION = "lms_sends"
ATTEMPTS = "attempts"
MAX_ROWS = 20000   # rows read per send; past it the log is unreadable and the account blocks (fail closed)

BLOCKED, VALIDATED, DONE, REJECTED, UNKNOWN = "blocked", "validated", "done", "rejected", "unknown"

LOG_UNREADABLE = "the account's send log could not be read, so nothing was sent; try again"
LOG_UNWRITABLE = "the send could not be recorded before it started, so nothing was sent; try again"
RACED = "another send to this account started a moment ago, so nothing was sent; wait for its answer"
NOT_RECORDED = ("Google answered, but the answer could not be recorded in the send log. The account stays locked for "
                "sends until a person checks it in Google Ads")
SEND_UNCLEAR = ("Google Ads did not give a clear answer, so the send may have gone through. Check the account in "
                "Google Ads before anything else is sent")
CHECK_UNCLEAR = "Google Ads could not check the request; nothing was created. Try again"
NOT_ON_ESTIMATE = ("The send is done, but the account and campaign could not be recorded on the estimate. Use Record "
                   "on the estimate below; it reads the send log and sends nothing")
NOT_ON_ESTIMATE_NO_ROW = ("The send is done, but the account and campaign could not be recorded on the estimate, and the "
                          "send log could not record the answer either. Keep the campaign id shown above and check the account in Google Ads")
NO_DONE_SEND = "the send log has no finished send of this version to that account"
NOT_ON_ESTIMATE_PARTS = ("The send is done, but its campaigns could not be worked out, so they were not recorded on the "
                         "estimate. Check each campaign in Google Ads; the send log keeps every resource name")
CAMPAIGNS_NOT_LOGGED = ("the send log's finished send made several campaigns but does not say which is which, so it "
                        "cannot be recorded on the estimate; check each campaign in Google Ads")
SEVERAL_UNCHECKED = "this build makes several campaigns, but its checks for several campaigns are missing, so nothing was sent"


class SendLogError(Exception):
    """The send log could not be read or written (never a raw database error)."""


class SendLogConflict(SendLogError):
    """The row number was taken by another writer: the compare and set failed."""


def _now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


RESOLVE_AFTER = 600   # seconds from the send's start: past the write's own timeouts and twice Cloud Run's default 300 second request limit


def _older_than(at, seconds, now=None) -> bool:
    try:
        t = datetime.datetime.fromisoformat(str(at))
        cur = now or datetime.datetime.now(datetime.timezone.utc)
        return t.tzinfo is not None and (cur - t).total_seconds() >= seconds
    except (ValueError, TypeError):
        return True   # an unreadable time cannot hold the lock for good


class SendLog:
    """lms_sends/<account digits>/attempts/aNNNNNN, append only (see the module doc)."""

    def __init__(self, collection):
        self.col = collection

    @staticmethod
    def _rid(n):
        return f"a{n:06d}"

    def _attempts(self, cid):
        cid = _push._customer_digits(cid)  # noqa: SLF001 - the package's own account id rule
        return cid, self.col.document(cid).collection(ATTEMPTS)

    def read(self, customer_id):
        """Every row for the account, oldest first, in one ordered query
        (review R614-7). Rows are numbered without gaps (a row is made only at
        the number after one that exists), so a gap, a repeat or a row whose
        number does not match its document is unreadable. Raises SendLogError."""
        try:
            _cid, col = self._attempts(customer_id)
            rows = []
            for snap in col.order_by("n").stream():
                d = snap.to_dict()
                n = len(rows) + 1
                if not isinstance(d, dict) or d.get("n") != n or getattr(snap, "id", None) != self._rid(n):
                    raise SendLogError("odd row")
                rows.append(d)
                if n > MAX_ROWS:
                    raise SendLogError("too many rows")
            return rows
        except SendLogError:
            raise
        except Exception:  # noqa: BLE001
            raise SendLogError("unreadable") from None

    def _get(self, cid, n):
        try:
            _cid, col = self._attempts(cid)
            snap = col.document(self._rid(n)).get()
            return snap.to_dict() if getattr(snap, "exists", False) else None
        except Exception:  # noqa: BLE001
            return None

    def append_at(self, customer_id, n, row):
        """Create row n, or raise SendLogConflict when another writer has it
        (compare and set). Every row carries its own random `attempt` id, so a
        create the database client retried after it had landed finds its own
        row and counts as written (review R614-3)."""
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise SendLogError("bad row number")
        try:
            cid, col = self._attempts(customer_id)
        except Exception:  # noqa: BLE001
            raise SendLogError("unwritable") from None
        body = dict(row, n=n, customer_id=cid)
        body.setdefault("attempt", secrets.token_hex(16))
        try:
            col.document(self._rid(n)).create(body)
            return body
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ not in ("AlreadyExists", "Conflict", "Exists"):
                raise SendLogError("unwritable") from None
        there = self._get(cid, n)
        if isinstance(there, dict) and there.get("attempt") == body["attempt"]:
            return there
        raise SendLogConflict("taken")

    @staticmethod
    def _open_send(rows):
        """The sending row of the open attempt at the end of the log, or None."""
        last = rows[-1] if rows else None
        if not isinstance(last, dict) or last.get("state") not in ("sending", "unknown"):
            return None
        if last["state"] == "sending":
            return last
        of = last.get("of")
        start = rows[of - 1] if isinstance(of, int) and 1 <= of <= len(rows) else None
        return start if isinstance(start, dict) and start.get("state") == "sending" else last

    @classmethod
    def resolvable(cls, rows, now=None) -> bool:
        """True when the log ends in an open attempt whose send started at
        least RESOLVE_AFTER ago, so no answer can still be on its way
        (reviews R615-1 and R615-S1: timed from the sending row, for an
        unknown answer too)."""
        start = cls._open_send(rows)
        return start is not None and _older_than(start.get("at"), RESOLVE_AFTER, now)

    def resolve(self, customer_id, *, by, note="", now=None, estimate="", with_start=False):
        """A person checked the account in Google Ads after an unclear send and
        records it (review R614-3, the way out of a lock). A trailing "sending"
        row with no answer gets "unknown" first, then "resolved"; a trailing
        "unknown" gets "resolved". Never while the send could still answer
        (`resolvable`). It never sends anything.

        Round 729 (review C727-1): with `with_start`, returns (resolved row,
        the lost send's sending row) from the same read that allowed the
        resolve, so the caller settles that send's own run and never guesses."""
        who = str(by or "").strip()[:200]
        if not who:
            raise SendLogError("a person must be named")
        rows = self.read(customer_id)
        last = rows[-1] if rows else None
        start = self._open_send(rows)
        if start is None:
            raise SendLogError("nothing to resolve")
        if not self.resolvable(rows, now):
            raise SendLogError("the send may still be waiting on its answer; try again in a few minutes")
        n = len(rows)
        if last["state"] == "sending":
            n += 1
            self.append_at(customer_id, n, {"state": "unknown", "key": last.get("key", ""), "at": _now(), "by": who,
                                            "of": last.get("n"), "messages": ["no answer was recorded for this send"]})
        n += 1
        done = self.append_at(customer_id, n, {"state": "resolved", "key": last.get("key", ""), "at": _now(), "by": who,
                                               "note": str(note or "")[:500], "from": str(estimate or "")[:120]})
        return (done, dict(start)) if with_start else done


def _block(code, message, where="send"):
    return {"level": "block", "code": code, "message": message, "where": where}


def _blocks(findings):
    return [x for x in findings if isinstance(x, dict) and x.get("level") == "block"]


def send_key(estimate_id, version) -> str:
    """What push.resend_findings matches a second build on: the estimate and its version."""
    return f"{estimate_id}/v{int(version)}"


def _answer(ans):
    """A writer's answer as {state, names, messages}; anything odd is unknown
    (review R614-4)."""
    if not isinstance(ans, dict):
        return {"state": UNKNOWN, "names": [], "messages": []}
    st = ans.get("state")
    names = ans.get("names") if isinstance(ans.get("names"), list) else []
    msgs = [str(m)[:300] for m in (ans.get("messages") if isinstance(ans.get("messages"), list) else [])][:3]
    return {"state": st, "names": names, "messages": msgs}


def send_version(*, store, log, estimate_id, version, plan, checks, writer, reader=None,
                 by="", validate_only=False, now=_now, logger=None, run_id=""):
    """One send of one approved saved version. Returns a dict:
    {state, findings, names, messages, readback, row}. `state` is blocked,
    validated, done, rejected or unknown. Never raises for anything a send
    meets; an unexpected error before the sending row blocks, after it is
    unknown.

    plan(rec) -> {"result", "findings", "estimate_date", "package"}: the same
    build and checks the preview shows for this version and the rep's choices.
    Round 638, for one campaign per category (push.merge_campaigns): the plan
    may also give "recheck"(result) -> findings, run in place of the one
    campaign preflight after the live checks (push.merged_findings with the
    shared lists the live checks read), and "parts"(result, names) -> the
    campaigns Google created (push.sent_parts), kept in the done row as
    campaigns_json and on the sent record.
    checks(result, customer_id, key, attempts, estimate_date) -> (result, findings):
    lms_host.live_send_checks with its live reads.
    writer(customer_id, operations, validate_only=...) -> {state, names, messages}.
    reader(customer_id, result, names) -> {resource name: fields}.
    run_id: the host's write log run id for this attempt (round 727), kept on the
    sending row so a person's later resolve can settle that same run."""
    out = {"state": BLOCKED, "findings": [], "names": [], "messages": [], "readback": [], "row": None,
           "recorded": None}

    def warn(what, exc):
        if logger is not None:
            logger.warning("lms send %s: %s", what, type(exc).__name__)

    def stop(findings, code=None, message=None, where="send"):
        out["findings"] = list(findings) + ([_block(code, message, where)] if code else [])
        return out

    # 1. Approved only, read fresh from the store.
    try:
        rec = _push.approved_record(store, estimate_id, version)
    except _push.NotApproved as exc:
        return stop([], "not_approved", str(exc), "approval")
    except Exception as exc:  # noqa: BLE001 - a failed read is never treated as approved
        warn("approval read failed", exc)
        return stop([], "approval_not_read", "the approval could not be read, so nothing was sent", "approval")
    # 2. The build and the preview's own checks.
    try:
        p = plan(rec)
        result, findings = p["result"], list(p["findings"])
        estimate_date, package = p.get("estimate_date"), p.get("package")
        recheck, parts_of = p.get("recheck"), p.get("parts")
        if (recheck is None) != (parts_of is None) or not all(f is None or callable(f) for f in (recheck, parts_of)):
            raise ValueError("a several campaign plan needs both its checks and its parts")
        cid = _push._customer_digits(result["customer_id"])  # noqa: SLF001
        key = send_key(rec["id"], rec["version"])
    except (ValueError, ArithmeticError) as exc:
        return stop([], "build_failed", f"the push could not be built: {str(exc)[:200]}")
    except Exception as exc:  # noqa: BLE001
        warn("plan failed", exc)
        return stop([], "build_failed", "the push could not be built, so nothing was sent")
    if _blocks(findings):
        return stop(findings)
    # 3. The send log and every live check, then the build checked again,
    # because the shared list plan may have changed the operations.
    try:
        attempts = log.read(cid)
    except SendLogError as exc:
        warn("log read failed", exc)
        return stop(findings, "send_log_not_read", LOG_UNREADABLE)
    try:
        result, live = checks(result, cid, key, attempts, estimate_date)
        findings += list(live)
        if not _blocks(findings) and recheck is not None:
            findings += [x for x in recheck(result) if isinstance(x, dict) and x.get("level") == "block"]
        elif not _blocks(findings) and isinstance(package, dict):
            findings += [x for x in _push.preflight(package, result) if x.get("level") == "block"]
        ops = list(result["operations"])
        campaign = next((op["campaign_operation"]["create"].get("name", "") for op in ops
                         if "campaign_operation" in op), "")
        if recheck is None and sum(1 for op in ops if "campaign_operation" in op) > 1:
            # Review R638-1: several campaigns are only ever sent with their own recheck and parts.
            findings.append(_block("several_campaigns_unchecked", SEVERAL_UNCHECKED))
    except Exception as exc:  # noqa: BLE001 - before the sending row: nothing was sent
        warn("checks failed", exc)
        return stop(findings, "checks_failed", "the checks could not be run, so nothing was sent")
    if _blocks(findings):
        return stop(findings)
    out["findings"] = findings
    # 4. Validate only: Google checks the request and creates nothing; no log row.
    if validate_only:
        try:
            ans = _answer(writer(cid, ops, validate_only=True))
        except Exception as exc:  # noqa: BLE001
            warn("validate failed", exc)
            ans = _answer(None)
        if ans["state"] == "validated":
            out.update(state=VALIDATED, messages=[])
        elif ans["state"] == REJECTED:
            out.update(state=REJECTED, messages=ans["messages"])
        else:
            out.update(state=UNKNOWN, messages=[CHECK_UNCLEAR])
        return out
    # 5. Compare and set, the one write, its answer recorded.
    n = len(attempts) + 1
    start = {"state": "sending", "key": key, "at": now(), "by": str(by or "")[:200], "campaign": campaign,
             "operations": len(ops), "estimate_id": rec["id"], "version": int(rec["version"])}
    if run_id:
        start["run_id"] = str(run_id)[:40]   # round 727: the write log run this send belongs to
    try:
        log.append_at(cid, n, start)
    except SendLogConflict:
        return stop(findings, "send_raced", RACED)
    except Exception as exc:  # noqa: BLE001
        warn("log write failed", exc)
        return stop(findings, "send_log_not_written", LOG_UNWRITABLE)
    try:
        ans = _answer(writer(cid, ops, validate_only=False))
    except Exception as exc:  # noqa: BLE001 - it may have landed: unknown, never retried
        warn("write failed", exc)
        ans = _answer(None)
    st = ans["state"] if ans["state"] in (DONE, REJECTED, UNKNOWN) else UNKNOWN
    names = list(ans["names"]) if st == DONE else []
    if st == DONE and (len(names) != len(ops) or not all(isinstance(x, str) and x for x in names)):
        st, names = UNKNOWN, []
    if st == UNKNOWN and not ans["messages"]:
        ans["messages"] = [SEND_UNCLEAR]
    row = {"state": st, "key": key, "at": now(), "by": str(by or "")[:200], "of": n}
    if st == DONE:
        # Review R614-S3: the names as one JSON text, so even a 10,000 operation
        # build is one plain field (never an indexed array) under Firestore's 1 MiB.
        row["names_json"] = json.dumps(names, separators=(",", ":"))
        row["campaign"] = campaign
        if parts_of is not None:   # round 638: each campaign as Google named it, for "Record on the estimate"
            try:
                parts = parts_of(result, names)
                row["campaigns_json"] = json.dumps(parts, separators=(",", ":"))
            except Exception as exc:  # noqa: BLE001 - the send is done; the record below says it could not be kept
                warn("campaign parts failed", exc)
                parts = None
        # Round 617: the tier sent, so "Record on the estimate" can rebuild the sent record from this row.
        summ = result.get("summary") if isinstance(result.get("summary"), dict) else {}
        for k in ("monthly_budget", "daily_budget", "bid_strategy"):
            v = summ.get(k)
            if isinstance(v, (int, float, str)) and not isinstance(v, bool):
                row[k] = v
    else:
        row["messages"] = ans["messages"]
    out.update(state=st, names=names, messages=list(ans["messages"]))
    try:
        # Review R614-5: the answer goes at exactly n + 1, right after its own
        # sending row; anything else there means it could not be recorded.
        out["row"] = log.append_at(cid, n + 1, row)
    except Exception as exc:  # noqa: BLE001
        warn("answer not recorded", exc)
        out["messages"] = out["messages"] + [NOT_RECORDED]
    # 6. Read back and compare.
    if st == DONE:
        back = None
        if reader is not None:
            try:
                back = reader(cid, result, names)
            except Exception as exc:  # noqa: BLE001 - None blocks in readback_findings
                warn("read back failed", exc)
        try:
            out["readback"] = _push.readback_findings(result, names, back)
        except Exception as exc:  # noqa: BLE001
            warn("read back compare failed", exc)
            out["readback"] = [_block("readback_not_read", "what was created could not be compared; check the "
                                      "account in Google Ads")]
        # 7. Round 617: the account and campaign on the estimate.
        try:
            if parts_of is not None and parts is None:
                raise ValueError("the campaigns of this send could not be worked out")
            out["recorded"] = record_sent(store, rec["id"], rec["version"], cid, names, start["at"], by,
                                          campaign=campaign, summary=result.get("summary"), key=key,
                                          parts=parts if parts_of is not None else None)
        except Exception as exc:  # noqa: BLE001 - the send is done whatever happens here
            warn("sent record failed", exc)
            # Review N617-2: the repair reads the done row, so it is offered only when that row was written.
            # Review R638-2: and only when that row says which campaign is which.
            if parts_of is not None and parts is None:
                out["messages"] = out["messages"] + [NOT_ON_ESTIMATE_PARTS]
            else:
                out["messages"] = out["messages"] + ([NOT_ON_ESTIMATE] if out["row"] is not None else [NOT_ON_ESTIMATE_NO_ROW])
    return out


def _collection(names, part):
    return [x for x in names if isinstance(x, str) and f"/{part}/" in x]


def sent_fields(customer_id, names, sent_at, *, campaign="", summary=None, key="", parts=None):
    """What the estimate keeps about one done send: the account, the campaign,
    its budget and ad groups as Google answered them, the tier and when. One
    campaign per build; anything else is refused (ValueError).

    Round 638: `parts` (push.sent_parts of a one campaign per category send)
    gives every campaign its own row in `campaigns`; the campaigns Google named
    must be exactly those, in order. The record's own campaign, name, budget and
    ad groups are the first campaign's (what a retried record matches on); its
    monthly and daily budget are the plan's."""
    camps = _collection(names, "campaigns")
    s = summary if isinstance(summary, dict) else {}
    if parts is not None:
        rows = parts if isinstance(parts, list) else None
        if not rows or len(rows) < 2 or not all(isinstance(p, dict) for p in rows) \
                or camps != [p.get("campaign") for p in rows]:
            raise ValueError("a done send of one campaign per category names each of its campaigns once, in order")
        first = rows[0]
        return {"customer_id": customer_id, "campaign": camps[0], "campaign_name": first.get("campaign_name") or campaign,
                "budget": first.get("budget") or "", "ad_groups": list(first.get("ad_groups") or [])[:100],
                "monthly_budget": s.get("monthly_budget"), "daily_budget": s.get("daily_budget"),
                "bid_strategy": s.get("bid_strategy") or "", "sent_at": sent_at, "send_key": key,
                "campaigns": [{k: p.get(k) for k in ("campaign", "campaign_name", "budget", "ad_groups",
                                                      "monthly_budget", "daily_budget")} for p in rows]}
    if len(camps) != 1:
        raise ValueError("a done send names exactly one campaign")
    budgets = _collection(names, "campaignBudgets")
    return {"customer_id": customer_id, "campaign": camps[0], "campaign_name": campaign,
            "budget": budgets[0] if len(budgets) == 1 else "", "ad_groups": _collection(names, "adGroups")[:100],
            "monthly_budget": s.get("monthly_budget"), "daily_budget": s.get("daily_budget"),
            "bid_strategy": s.get("bid_strategy") or "", "sent_at": sent_at, "send_key": key}


def record_sent(store, estimate_id, version, customer_id, names, sent_at, by, *, campaign="", summary=None, key="",
                parts=None):
    """store.record_sent with the fields of one done send. Raises when the store
    has no sent records (a host store from before round 617) or refuses it."""
    rec = getattr(store, "record_sent", None)
    if rec is None:
        raise AttributeError("this estimate store keeps no sent records")
    return rec(estimate_id, version, sent_fields(customer_id, names, sent_at, campaign=campaign, summary=summary,
                                                  key=key, parts=parts), by=by)


def record_from_log(store, log, estimate_id, version, customer_id, *, by, summary=None):
    """Round 617: "Record on the estimate". Reads the account's send log and
    records the newest done send of this version (key estimate/v<n>) on the
    estimate: its resource names, campaign and the time its sending row was
    written. Never sends, never writes to the log. Raises SendLogError when the
    log cannot be read or holds no such send; the store's own error passes
    through."""
    cid = _push._customer_digits(customer_id)  # noqa: SLF001
    key = send_key(estimate_id, version)
    rows = log.read(cid)
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if not (isinstance(row, dict) and row.get("state") == DONE and row.get("key") == key):
            continue
        n = row.get("of")
        start = rows[n - 1] if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= i else None
        if not (isinstance(start, dict) and start.get("state") == "sending" and start.get("key") == key):
            raise SendLogError("the send log's finished send does not follow its own start")
        names = names_of(row)
        if not names:
            raise SendLogError("the send log's finished send has no resource names")
        if summary is None:
            summary = {k: row.get(k) for k in ("monthly_budget", "daily_budget", "bid_strategy")}
        parts = None
        if row.get("campaigns_json") is None and len(_collection(names, "campaigns")) > 1:
            raise SendLogError(CAMPAIGNS_NOT_LOGGED)   # review R638-2
        if row.get("campaigns_json") is not None:   # round 638: a one campaign per category send
            try:
                parts = json.loads(row.get("campaigns_json"))
            except (ValueError, TypeError):
                raise SendLogError("the send log's finished send has campaigns that cannot be read") from None
            if not isinstance(parts, list):
                raise SendLogError("the send log's finished send has campaigns that cannot be read")
        return record_sent(store, estimate_id, version, cid, names, start.get("at"), by,
                           campaign=row.get("campaign") or start.get("campaign") or "", summary=summary, key=key,
                           parts=parts)
    raise SendLogError(NO_DONE_SEND)


def names_of(row) -> list:
    """The resource names a done row logged."""
    try:
        v = json.loads(row.get("names_json") or "[]")
    except (ValueError, TypeError, AttributeError):
        return []
    return v if isinstance(v, list) else []
