"""Meta Create campaign, the send order and the lost answer rules (round 399,
decisions Oct 17 2026 section 9, Meta round D1). Pure: nothing sends.

Round D2 will send behind meta_create_send with a claim, a write_log row and
a read back per object. These rules decide, from the stored plan and the log
of what has happened so far, what may be sent next, what each body is, and
what a read after a lost answer means. They never allow a create to be sent
twice: a step whose answer was lost stops everything until a read of the
account settles it.

  usable(held, ...)      a stored plan may be sent once, by the person who
                         prepared it, within ten minutes (review S398-O4)
  next_step(plan, log)   campaign, then the ad set, then each ad, in order;
                         stop on a lost answer or a refusal
  body(plan, step, log)  the exact body, with the parent id Meta returned
  settle_*(rows, ...)    after a lost answer: none found means it did not
                         land, one paused match means it did, anything else
                         stops for a person
  read_back(...)         what Meta shows after a create must be paused, in
                         this account, under the right parent, by name
"""
import re

try:
    from . import meta_create as C
except ImportError:
    import meta_create as C

SEND_FLAG = "meta_create_send"   # a client setting, off unless set
SEND_OFF = "Creating Meta campaigns is not switched on for this client. The plan was checked with Meta; nothing was created."
PLAN_TTL = 600
EXPIRED = "This checked plan is more than ten minutes old. Check it again. Nothing was created."
USED = "This checked plan was already used. Check it again for a new one. Nothing was created."
NOT_YOURS = "Only the person who checked this plan can send it. Nothing was created."
DAMAGED = "This checked plan could not be read. Check it again. Nothing was created."
LOST = ("Meta did not answer for {what}, so it may or may not exist. Nothing more is sent until a read of the "
        "account settles it.")
REFUSED = "Meta refused {what}, so nothing after it was sent. Everything already made stays paused."
SETTLE_MANY = "More than one {what} carries this run's name. Check Meta Ads Manager; nothing more is sent."
SETTLE_ELSEWHERE = "A {what} with this run's name is not where it was sent. Check Meta Ads Manager; nothing more is sent."
SETTLE_UNREAD = "The read of the {what} after the lost answer did not come back whole, so nothing more is sent."
SETTLE_NOT_PAUSED = "The {what} found for this run is not paused. Check Meta Ads Manager; nothing more is sent."
READ_BACK_WRONG = "What Meta shows for {what} is not what was sent. Check Meta Ads Manager; nothing more is sent."

STATES = ("sent", "unknown", "refused", "absent")
_ID = re.compile(r"[0-9]{1,20}")


class FlowStop(ValueError):
    """Nothing more may be sent; the message is for the person."""


def steps(plan):
    return ["campaign", "adset"] + ["ad:%d" % i for i in range(len(plan["ads"]))]


def words(step):
    if step == "campaign":
        return "the campaign"
    if step == "adset":
        return "the ad set"
    return "ad %d" % (int(step.split(":")[1]) + 1)


def usable(held, *, actor, now):
    """'' when a stored plan may start sending, else the reason. held is the
    stored document; now is seconds (time.time())."""
    if not isinstance(held, dict) or not isinstance(held.get("plan"), dict) or held.get("kind") != "meta_create":
        return DAMAGED
    try:
        C.recheck(held["plan"])
    except C.CreateRefused:
        return DAMAGED
    if held.get("digest") != held["plan"].get("digest") or held["plan"].get("digest") != C.digest(held["plan"]):
        return DAMAGED
    if held.get("state") != "validated":
        return USED
    if not isinstance(actor, str) or not actor or held.get("actor") != actor:
        return NOT_YOURS
    created = held.get("created")
    if (isinstance(created, bool) or not isinstance(created, (int, float)) or isinstance(now, bool)
            or not isinstance(now, (int, float)) or not 0 <= now - created <= PLAN_TTL):
        return EXPIRED
    return ""


def _log(plan, log):
    """The log checked against the plan (review R399-B1, B3): a dict whose keys
    are steps of this plan; sent entries carry a string of digits, each id
    once; along the steps, every sent entry comes first, then at most one
    open entry (unknown, refused or absent), then nothing."""
    if log is None:
        log = {}
    if not isinstance(log, dict) or set(log) - set(steps(plan)):
        raise FlowStop(DAMAGED)
    ids, open_seen = [], False
    for s in steps(plan):
        e = log.get(s)
        if e is None:
            open_seen = True
            continue
        if open_seen or not isinstance(e, dict) or e.get("state") not in STATES:
            raise FlowStop(DAMAGED)
        if e["state"] == "sent":
            if not isinstance(e.get("id"), str) or not _ID.fullmatch(e["id"]):
                raise FlowStop(DAMAGED)
            ids.append(e["id"])
        else:
            open_seen = True
    if len(set(ids)) != len(ids):
        raise FlowStop(DAMAGED)
    return log


def _step(plan, step):
    if not isinstance(step, str) or step not in steps(plan):
        raise FlowStop(DAMAGED)
    return step


def _parent(log, key):
    e = log.get(key)
    if not isinstance(e, dict) or e.get("state") != "sent":
        raise FlowStop(DAMAGED)
    return e["id"]


def next_step(plan, log):
    """The next step to send, or None when every object exists. Raises
    FlowStop on a lost answer or a refusal, or a log that does not fit."""
    log = _log(plan, log)
    for s in steps(plan):
        e = log.get(s)
        if e is None or e["state"] == "absent":
            return s
        if e["state"] == "unknown":
            raise FlowStop(LOST.format(what=words(s)))
        if e["state"] == "refused":
            raise FlowStop(REFUSED.format(what=words(s)))
    return None


def body(plan, step, log):
    """The exact body for this step: the campaign as checked, the ad set with
    the campaign's id, an ad with the ad set's id. Every object paused."""
    ops = C.operations(plan)   # rechecks the plan and its digest
    if step != next_step(plan, log):
        raise FlowStop("That is not the next object to create. Nothing was sent.")
    if step == "campaign":
        return ops[0]["path"], dict(ops[0]["body"])
    camp = _parent(log, "campaign")
    if step == "adset":
        return ops[1]["path"], dict(ops[1]["body"], campaign_id=camp)
    i = int(step.split(":")[1])
    return ops[2 + i]["path"], dict(ops[2 + i]["body"], adset_id=_parent(log, "adset"))


def _settle(rows, name, parent_key, parent_id, kind):
    """rows: a full read (every page) of the objects under the parent. A
    name match under another or a missing parent stops (review R399-B2)."""
    if not isinstance(rows, (list, tuple)):
        raise FlowStop(SETTLE_UNREAD.format(what=kind))
    named = [r for r in rows if isinstance(r, dict) and r.get("name") == name]
    if not named:
        return {"state": "absent"}
    if len(named) > 1:
        raise FlowStop(SETTLE_MANY.format(what=kind))
    r = named[0]
    if parent_key and str(r.get(parent_key) or "") != parent_id:
        raise FlowStop(SETTLE_ELSEWHERE.format(what=kind))
    if r.get("status") != C.PAUSED or not isinstance(r.get("id"), str) or not _ID.fullmatch(r["id"]):
        raise FlowStop(SETTLE_NOT_PAUSED.format(what=kind))
    return {"state": "sent", "id": r["id"]}


def settle_campaign(rows, plan):
    """After a lost answer on the campaign: rows is a full read of the
    account's campaigns. Matched by the exact name, which ends with the run id."""
    name = plan["campaign"]["name"]
    if not name.endswith(C.run_suffix(plan["run_id"])):
        raise FlowStop(DAMAGED)
    return _settle(rows, name, None, None, "campaign")


def settle_adset(rows, plan, log):
    """After a lost answer on the ad set: rows is a full read of the campaign's ad sets."""
    log = _log(plan, log)
    return _settle(rows, plan["adset"]["name"], "campaign_id", _parent(log, "campaign"), "ad set")


def settle_ad(rows, plan, log, step):
    """After a lost answer on an ad: rows is a full read of the ad set's ads."""
    log = _log(plan, log)
    step = _step(plan, step)
    if not step.startswith("ad:"):
        raise FlowStop(DAMAGED)
    i = int(step.split(":")[1])
    return _settle(rows, plan["ads"][i]["name"], "adset_id", _parent(log, "adset"), "ad")


def read_back(node, plan, step, log, sent_id):
    """'' when Meta's read of a new object matches what was sent, else the reason."""
    log = _log(plan, log)
    step = _step(plan, step)
    if step != "campaign":
        _parent(log, "campaign" if step == "adset" else "adset")   # the parent must be logged as sent
    what = words(step)
    wrong = READ_BACK_WRONG.format(what=what)
    if not isinstance(node, dict) or node.get("status") != C.PAUSED or not isinstance(sent_id, str) or not _ID.fullmatch(sent_id) or str(node.get("id") or "") != sent_id:
        return wrong
    if str(node.get("account_id") or "") != plan["account_id"]:
        return wrong
    if step == "campaign":
        ok = node.get("name") == plan["campaign"]["name"]
    elif step == "adset":
        ok = node.get("name") == plan["adset"]["name"] and str(node.get("campaign_id")) == _parent(log, "campaign")
    else:
        i = int(step.split(":")[1])
        ok = node.get("name") == plan["ads"][i]["name"] and str(node.get("adset_id")) == _parent(log, "adset")
    return "" if ok else wrong
