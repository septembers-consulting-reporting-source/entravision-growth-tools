"""Every Microsoft Ads write must land (round 233, M2e; plan
claude/september-reporting-msads-m2-plan-2026-10-10.md). Dormant: no route
calls it, and nothing here ever sends.

write_land.py holds the rule for Google and Meta. This is the same rule for a
call compiled by src/write/msads_manage.compile_operations, read where the
change lives through the call's own read_back:

  campaign status or budget   GetCampaignsByIds, every campaign type asked
  ad group status             GetAdGroupsByIds
  keyword status or bid       GetKeywordsByIds
  negatives added             GetNegativeKeywordsByEntityIds: each text and
                              match type is on the entity
  negatives removed           the same read: each id is gone

Each item of a call is judged on its own:
  present     it shows what was sent (a removed negative is gone)
  absent      it shows what was there before (or, with no before value, not
              what was sent; only inside the resend window, as Google's rule)
  mixed       a third value: someone changed it since. Never resent.
  unreadable  Microsoft did not return it, returned an error for it, or the
              read failed. Never resent; the scheduled pass reads again.

The rule (retry once, then fail loud), as write_land.land_meta:
  1. Read straight away. Every item present: APPLIED.
  2. Any mixed item: FAILED. Any unreadable item: PENDING (read again).
  3. Otherwise some items are proven absent. Inside the window (an update or
     removal within UPDATE_RESEND_WINDOW of the send; an add of negatives
     between CREATE_WAIT and CREATE_RESEND_WINDOW) and with an atomic claim,
     resend once, and only the absent items. A negative already on the
     entity is never added again, so a retry never doubles one (review note
     on round 232: AddNegativeKeywordsToEntities is not safe to repeat).
  4. Read again. Present: APPLIED. Still absent after an answered resend:
     FAILED plus one alert (write_land.queue_alerts). A resend whose answer
     was lost waits RESEND_WAIT for the scheduled pass.
  5. A first send Microsoft refused (whole or any item) is never resent and
     never APPLIED: FAILED, refused, with Microsoft's sentence.
  6. Unreadable past FAIL_AFTER: FAILED. A FAILED change that may still land
     from this send is read again by the scheduled pass and becomes APPLIED
     with recovered_at.

The guards' request for a call is built from the call itself
(write_request), so the account the guards fence is the account the call
goes to (review note on round 232).
"""
from __future__ import annotations

import datetime as dt
import re

# Round 779 (audit portal36-6): the package fallback every sibling uses, so
# `from portal import msads_land` works with only the repository root on
# the path. The flat import is tried first; the deployed layout is unchanged.
try:
    import write_land as W
except ImportError:
    from portal import write_land as W

PRESENT, ABSENT, UNREADABLE, MIXED = W.PRESENT, W.ABSENT, W.UNREADABLE, W.MIXED
APPLIED, FAILED, PENDING = W.APPLIED, W.FAILED, W.PENDING
FAIL_AFTER = W.FAIL_AFTER
CREATE_WAIT = W.CREATE_WAIT
UPDATE_RESEND_WINDOW = W.UPDATE_RESEND_WINDOW
CREATE_RESEND_WINDOW = W.CREATE_RESEND_WINDOW
RESEND_WAIT = W.META_RESEND_WAIT
# A FAILED change is read again for a late landing only when this send may
# still land. A refusal, someone else's value or another account is final.
WATCH_REASONS = ("msads_absent", "msads_late", "msads_unreadable")

# Review R233-S2: every read and every send has one fixed operation, verb and
# path per entity; a call or read back naming anything else is refused.
READ_PATH = {"Campaign": "/CampaignManagement/v13/Campaigns/QueryByIds",
             "AdGroup": "/CampaignManagement/v13/AdGroups/QueryByIds",
             "Keyword": "/CampaignManagement/v13/Keywords/QueryByIds",
             "EntityNegativeKeyword": "/CampaignManagement/v13/NegativeKeywords/QueryByEntityIds",
             # Round 283 (M2 slice 5): a negative keyword list's items.
             "SharedListNegative": "/CampaignManagement/v13/ListItems/QueryBySharedList",
             # Review R283-S2: the account's own negative keyword lists, read
             # at prepare so a list id from the page must be one of them.
             "NegativeKeywordLists": "/CampaignManagement/v13/SharedEntities/Query",
             # Round 285 (M2 slice 7): conversion goals.
             "ConversionGoal": "/CampaignManagement/v13/ConversionGoals/QueryByIds"}
SEND = {("Campaign", "UpdateCampaigns"): ("PUT", "/CampaignManagement/v13/Campaigns"),
        ("AdGroup", "UpdateAdGroups"): ("PUT", "/CampaignManagement/v13/AdGroups"),
        ("Keyword", "UpdateKeywords"): ("PUT", "/CampaignManagement/v13/Keywords"),
        ("EntityNegativeKeyword", "AddNegativeKeywordsToEntities"):
            ("POST", "/CampaignManagement/v13/EntityNegativeKeywords"),
        ("EntityNegativeKeyword", "DeleteNegativeKeywordsFromEntities"):
            ("DELETE", "/CampaignManagement/v13/EntityNegativeKeywords"),
        ("SharedListNegative", "AddListItemsToSharedList"): ("POST", "/CampaignManagement/v13/ListItems"),
        ("SharedListNegative", "DeleteListItemsFromSharedList"): ("DELETE", "/CampaignManagement/v13/ListItems"),
        ("ConversionGoal", "UpdateConversionGoals"): ("PUT", "/CampaignManagement/v13/ConversionGoals")}
# Round 285: the derived goal types a counting change may go to. An app
# install goal has no CountType (Microsoft: "not applicable to app installs").
# Review R285-T1: the Type a live read returns is not yet seen; both the
# class name ("EventGoal") and the type name ("Event") are accepted, and the
# call always carries back exactly the Type the read showed.
GOAL_TYPES_COUNTABLE = ("UrlGoal", "DurationGoal", "PagesViewedPerVisitGoal", "EventGoal", "OfflineConversionGoal",
                        "Url", "Duration", "PagesViewedPerVisit", "Event", "OfflineConversion")
# The two negative families: an entity's own negatives and a list's items.
NEGATIVES = ("EntityNegativeKeyword", "SharedListNegative")
_SHARED_LIST_KEYS = {"Id", "Type"}

CAMPAIGN_HOST = "https://campaign.api.bingads.microsoft.com"
_DIGITS = re.compile(r"[0-9]{1,20}")
_LIST = {"Campaign": "Campaigns", "AdGroup": "AdGroups", "Keyword": "Keywords", "ConversionGoal": "ConversionGoals"}
_IDS = {"Campaign": "CampaignIds", "AdGroup": "AdGroupIds", "Keyword": "KeywordIds",
        "ConversionGoal": "ConversionGoalIds"}


class Refused(W.Refused):
    """Microsoft answered no (or a switch did). `by` is "msads" or
    "september"."""

    def __init__(self, sentence: str = "", by: str = "msads"):
        super().__init__(sentence, by)


def _id(value) -> str:
    s = value if isinstance(value, str) else (str(value) if isinstance(value, int) and not isinstance(value, bool)
                                              else "")
    s = s.strip()
    if not _DIGITS.fullmatch(s) or not s.strip("0"):
        raise ValueError("not an id")
    return str(int(s))   # review R233-T4: "05" is 5, as Microsoft answers


def _same_id(value, want: str) -> bool:
    try:
        return _id(value) == want
    except ValueError:
        return False


# ------------------------------------------------------------------ one call, whole

def _ids(values) -> list:
    if not isinstance(values, list):
        raise ValueError("ids are not a list")
    return [_id(v) for v in values]


def problem(call, *, filled: bool = False) -> str:
    """Why this call cannot be trusted as compiled, or "" when it can.
    Review R233-S1: a call kept in a store and loaded again is checked whole
    before anything is sent or judged from it. The account is the call's
    own, every send and read uses the one fixed path for its entity, and the
    body changes exactly the objects and values its read back expects."""
    try:
        if not isinstance(call, dict) or not isinstance(call.get("read_back"), dict) \
                or not isinstance(call.get("body"), dict):
            return "not a compiled Microsoft Ads call"
        acct = _id(call.get("account_id"))
        if call.get("account_id") != acct:
            return "the call's account id is not in its plain form"
        rb, body = call["read_back"], call["body"]
        entity = rb.get("entity")
        if rb.get("account_id") != acct:
            return "the read back names another account"
        if rb.get("url_path") != READ_PATH.get(entity):
            return "the read back's path is not the read for this object"
        send = SEND.get((entity, call.get("operation")))
        if send is None or (call.get("method"), call.get("url_path")) != send:
            return "the call's operation, verb or path is not the one for this object"
        if entity == "ConversionGoal":
            return _goal_problem(rb, body, filled)
        if entity in _LIST:
            items = body.get(_LIST[entity])
            ids = _ids(rb.get("ids"))
            expect = rb.get("expect")
            if not isinstance(items, list) or not ids or not isinstance(expect, dict) or set(expect) != set(ids):
                return "the read back does not cover the body"
            if [_id(o.get("Id")) if isinstance(o, dict) else None for o in items] != ids:
                return "the body changes other objects than the read back reads"
            for o in items:
                want = expect[_id(o["Id"])]
                if not isinstance(want, dict) or len(want) != 1:
                    return "the read back expects an unknown change"
                (field, value), = want.items()
                if field not in ("Status", "DailyBudget", "Bid.Amount") or _field(o, field) != value:
                    return "the body sends a value the read back does not expect"
                if set(o) != {"Id", field.split(".")[0]}:
                    return "the body changes a field the read back does not read"
            if entity == "Campaign":
                if body.get("AccountId") != acct or not rb.get("campaign_types"):
                    return "a campaign call must name its account and every campaign type"
            elif entity == "AdGroup":
                if body.get("CampaignId") != _id(rb.get("campaign_id")):
                    return "the body names another campaign than the read back"
            elif body.get("AdGroupId") != _id(rb.get("ad_group_id")):
                return "the body names another ad group than the read back"
            if set(body) != {_LIST[entity], {"Campaign": "AccountId", "AdGroup": "CampaignId",
                                             "Keyword": "AdGroupId"}[entity]}:
                return "the body carries more than the change"
            return ""
        if entity == "SharedListNegative":
            return _list_problem(call, acct, rb, body)
        groups = body.get("EntityNegativeKeywords")
        if set(body) != {"EntityNegativeKeywords"} or not isinstance(groups, list) or len(groups) != 1 \
                or not isinstance(groups[0], dict):
            return "a negatives call must change one entity"
        g = groups[0]
        etype = rb.get("entity_type")
        if etype not in ("Campaign", "AdGroup") or g.get("EntityType") != etype \
                or g.get("EntityId") != _id(rb.get("entity_id")):
            return "the body names another entity than the read back"
        parent = _id(rb.get("parent_id"))
        if etype == "Campaign" and parent != acct:
            return "a campaign's negatives are read under its own account"
        negs = g.get("NegativeKeywords")
        if not isinstance(negs, list) or not negs or not all(isinstance(n, dict) for n in negs):
            return "the body has no negatives"
        if call["operation"] == "AddNegativeKeywordsToEntities":
            want = rb.get("expect_present")
            if "expect_absent_ids" in rb or not isinstance(want, list) or \
                    [(n.get("Text"), n.get("MatchType")) for n in negs] != \
                    [(w.get("text"), w.get("match")) if isinstance(w, dict) else None for w in want]:
                return "the negatives sent are not the negatives read back"
            # Round 273: a negative carries exactly its text and match type
            # (no REST example has a "Type" field).
            if any(set(n) != {"Text", "MatchType"} for n in negs):
                return "a negative to add carries only its text and match type"
        else:
            if "expect_present" in rb or [_id(n.get("Id")) for n in negs] != _ids(rb.get("expect_absent_ids")):
                return "the negatives removed are not the negatives read back"
            # Round 273: Microsoft's delete example sends Id, MatchType and
            # Text. prepare fills the last two from its read; a call that
            # leaves without them (filled) is refused here.
            for n in negs:
                if not set(n) <= {"Id", "MatchType", "Text"}:
                    return "a negative to remove carries only its id, match type and text"
                if ("MatchType" in n) != ("Text" in n):
                    return "a negative to remove carries both its match type and its text, or neither"
                if "MatchType" in n and (n["MatchType"] not in ("Exact", "Phrase") or not isinstance(n["Text"], str)
                                         or not n["Text"].strip()):
                    return "a negative to remove has an unusable match type or text"
                if filled and "MatchType" not in n:
                    return "a negative to remove is missing its match type and text"
        return ""
    except (ValueError, TypeError, KeyError, AttributeError):
        return "the call is not well formed"


def _goal_problem(rb, body, filled) -> str:
    """Round 285: a counting call changes exactly the goals its read back
    reads, each only its CountType (All or Unique), plus the goal's own
    derived Type that prepare fills from its read (required once filled)."""
    from src.write import msads_manage as MM
    items = body.get("ConversionGoals")
    ids = _ids(rb.get("ids"))
    expect = rb.get("expect")
    if set(body) != {"ConversionGoals"} or not isinstance(items, list) or not ids or len(ids) > MM.GOAL_LIMIT:
        return "the body carries more than the change"
    if not isinstance(expect, dict) or set(expect) != set(ids) or rb.get("goal_types") != MM.GOAL_TYPES:
        return "the read back does not cover the body"
    if [_id(o.get("Id")) if isinstance(o, dict) else None for o in items] != ids:
        return "the body changes other goals than the read back reads"
    for o in items:
        want = expect[_id(o["Id"])]
        if want != {"CountType": o.get("CountType")} or o.get("CountType") not in MM.COUNT_TYPES:
            return "the body sends a counting the read back does not expect"
        if not set(o) <= {"Id", "CountType", "Type"}:
            return "a goal carries only its id, counting and type"
        if "Type" in o and o["Type"] not in GOAL_TYPES_COUNTABLE:
            return "a goal of this type has no counting to change"
        if filled and "Type" not in o:
            return "a goal is missing its type"
    return ""


def goal_fields(rb: dict, raw: dict) -> dict | None:
    """Round 285: {goal id: {"Type", "Scope", "IsAutoGoal", "Status"}} for each
    goal the read returned whole, or None when the read is not whole (round
    295 added Status, review R290-T1)."""
    got = raw.get("ConversionGoals") if isinstance(raw, dict) else None
    errors, whole = _errors_by_index(raw) if isinstance(raw, dict) else ({}, True)
    if whole or errors or not isinstance(got, list):
        return None
    out = {}
    for g in got:
        if not isinstance(g, dict):
            continue
        try:
            gid = _id(g.get("Id"))
        except ValueError:
            return None
        out[gid] = {"Type": str(g.get("Type") or ""), "Scope": str(g.get("Scope") or ""),
                    "IsAutoGoal": g.get("IsAutoGoal"), "Status": str(g.get("Status") or "")}
    return out


def _list_problem(call, acct, rb, body) -> str:
    """Round 283: a list items call changes exactly one list of this account,
    names it as NegativeKeywordList in Account scope, and sends exactly the
    items its read back expects."""
    lid = _id(rb.get("list_id"))
    sl = body.get("SharedList")
    if not isinstance(sl, dict) or set(sl) != _SHARED_LIST_KEYS or sl.get("Id") != lid \
            or sl.get("Type") != "NegativeKeywordList":
        return "the body names another list than the read back"
    if body.get("SharedEntityScope") != "Account":
        return "a negative keyword list is changed in the account's own scope"
    if call["operation"] == "AddListItemsToSharedList":
        items = body.get("ListItems")
        want = rb.get("expect_present")
        if set(body) != {"ListItems", "SharedList", "SharedEntityScope"} or "expect_absent_ids" in rb:
            return "the body carries more than the change"
        if not isinstance(items, list) or not items or not all(isinstance(n, dict) for n in items):
            return "the body has no negatives"
        if not isinstance(want, list) or [(n.get("Text"), n.get("MatchType")) for n in items] != \
                [(w.get("text"), w.get("match")) if isinstance(w, dict) else None for w in want]:
            return "the negatives sent are not the negatives read back"
        for n in items:
            if set(n) != {"Type", "Text", "MatchType"} or n.get("Type") != "NegativeKeyword":
                return "a list item to add carries only its type, text and match type"
            if n.get("MatchType") not in ("Exact", "Phrase") or not isinstance(n.get("Text"), str) \
                    or not n["Text"].strip():
                return "a list item to add has an unusable match type or text"
        return ""
    if set(body) != {"ListItemIds", "SharedList", "SharedEntityScope"} or "expect_present" in rb:
        return "the body carries more than the change"
    ids = body.get("ListItemIds")
    if not isinstance(ids, list) or not ids or ids != _ids(rb.get("expect_absent_ids")):
        return "the negatives removed are not the negatives read back"
    return ""


# ------------------------------------------------------------------ the guards' request

def write_request(client: dict, call: dict, *, dry_run: bool = True):
    """The guards' request for one compiled call. Its account is the call's
    own account_id, and the call's read back and body must name that same
    account, so nothing is fenced against one account and sent to another."""
    from src.write import guards
    from src.write import msads_manage as MM
    why = problem(call, filled=not dry_run)
    if why:
        raise ValueError(why)
    acct = call["account_id"]
    return guards.WriteRequest(client=client, action=MM.ACTION, customer_id=acct, operations=[call],
                               dry_run=dry_run, note=str(call.get("operation") or "")[:80])


# ------------------------------------------------------------------ reading

def read_request(read_back: dict) -> tuple[str, dict]:
    """The read a read_back descriptor names, as (url, body) for
    msads_api.call. Raises ValueError on a descriptor it does not know."""
    rb = read_back if isinstance(read_back, dict) else {}
    entity = rb.get("entity")
    path = READ_PATH.get(entity)
    if path is None or rb.get("url_path") != path:
        raise ValueError("unknown read path")
    acct = _id(rb.get("account_id"))
    if entity == "Campaign":
        body = {"AccountId": acct, "CampaignIds": [_id(i) for i in rb.get("ids") or []],
                "CampaignType": str(rb.get("campaign_types") or ""), "ReturnAdditionalFields": None}
        if not body["CampaignType"]:
            raise ValueError("a campaign read must name every campaign type")
    elif entity == "AdGroup":
        body = {"CampaignId": _id(rb.get("campaign_id")), "AdGroupIds": [_id(i) for i in rb.get("ids") or []],
                "ReturnAdditionalFields": None}
    elif entity == "Keyword":
        body = {"AdGroupId": _id(rb.get("ad_group_id")), "KeywordIds": [_id(i) for i in rb.get("ids") or []],
                "ReturnAdditionalFields": None}
    elif entity == "ConversionGoal":
        # The same read as msads_api.conversion_goals (round 173), by ids.
        body = {"ConversionGoalIds": [_id(i) for i in rb.get("ids") or []],
                "ConversionGoalTypes": str(rb.get("goal_types") or ""), "ReturnAdditionalFields": None}
        if not body["ConversionGoalTypes"]:
            raise ValueError("a goal read must name its goal types")
    elif entity == "EntityNegativeKeyword":
        if rb.get("entity_type") not in ("Campaign", "AdGroup"):
            raise ValueError("unknown entity type")
        body = {"EntityIds": [_id(rb.get("entity_id"))], "EntityType": rb["entity_type"],
                "ParentEntityId": _id(rb.get("parent_id"))}
    elif entity == "SharedListNegative":
        # The same read as msads_api.list_negative_keywords (round 202).
        body = {"SharedList": {"Id": _id(rb.get("list_id")), "Type": "NegativeKeywordList"},
                "SharedEntityScope": "Account"}
    elif entity == "NegativeKeywordLists":
        # The same read as msads_api.negative_lists (round 195).
        body = {"SharedEntityType": "NegativeKeywordList", "SharedEntityScope": "Account"}
    else:
        raise ValueError("unknown read")
    if entity in _IDS and not body[_IDS[entity]]:
        raise ValueError("no ids to read")
    return CAMPAIGN_HOST + path, body


def api_reader(call_fn, token: str, provider: str, customer_id: str):
    """read(read_back) through msads_api.call (passed in, so tests use a
    fake). The CustomerAccountId header is the read back's own account."""
    def read(read_back):
        url, body = read_request(read_back)
        return call_fn(url, body, token, provider, customer_id, read_back["account_id"])
    return read


def _errors_by_index(raw) -> tuple[dict, bool]:
    """PartialErrors by item index; True when an error names no index (the
    whole answer is then unreadable)."""
    out, whole = {}, False
    errors = raw.get("PartialErrors")
    if errors is None:
        errors = []
    if not isinstance(errors, list):
        return {}, True   # review R233-T1: an answer we cannot read is unreadable whole
    for e in errors:
        if not isinstance(e, dict):
            whole = True
            continue
        idx = e.get("Index")
        if isinstance(idx, int) and not isinstance(idx, bool) and idx >= 0:
            out[idx] = str(e.get("Message") or e.get("ErrorCode") or "error")[:200]
        else:
            whole = True
    return out, whole


# Microsoft's campaign status carries the budget too: a campaign paused by
# hand and also out of budget reads BudgetAndManualPaused, and an active one
# out of budget reads BudgetPaused. Each still shows what a Manage write set.
_STATUS_AS = {"budgetandmanualpaused": "paused", "budgetpaused": "active"}


def _status_word(value) -> str:
    s = str(value or "").strip().lower()
    return _STATUS_AS.get(s, s)


def _status_same(a, b) -> bool:
    return bool(_status_word(a)) and _status_word(a) == _status_word(b)


def _money_same(a, b) -> bool:
    try:
        return abs(round(float(a), 2) - round(float(b), 2)) < 0.005
    except (TypeError, ValueError, ArithmeticError):   # review R233-T2: 10**400 overflows
        return False


def _field(obj: dict, name: str):
    if name == "Bid.Amount":
        bid = obj.get("Bid")
        return bid.get("Amount") if isinstance(bid, dict) else None
    return obj.get(name)


def _same(name: str, a, b) -> bool:
    if a is None or b is None:
        return False
    return _money_same(a, b) if name in ("DailyBudget", "Bid.Amount") else _status_same(a, b)


def _judge_updates(rb: dict, raw: dict, before: dict | None) -> list[dict]:
    entity = rb["entity"]
    ids = [str(i) for i in rb.get("ids") or []]
    got = raw.get(_LIST[entity])
    if not isinstance(got, list):
        return [{"key": i, "state": UNREADABLE, "why": "Microsoft returned no list."} for i in ids]
    errors, whole = _errors_by_index(raw)
    # Microsoft answers ByIds reads in the order asked, with null for an
    # item it did not return; anything else is matched by id.
    by_id = {}
    for obj in got:
        if isinstance(obj, dict):
            try:
                by_id.setdefault(_id(obj.get("Id")), obj)
            except ValueError:
                continue
    out = []
    for n, i in enumerate(ids):
        want = (rb.get("expect") or {}).get(i) or {}
        obj = by_id.get(i)
        if whole or n in errors or obj is None or not want:
            out.append({"key": i, "state": UNREADABLE,
                        "why": errors.get(n) or "Microsoft did not return this object."})
            continue
        seen = {f: _field(obj, f) for f in want}
        if any(seen[f] is None for f in want):
            # Review R233-S4: an object without the field cannot tell.
            out.append({"key": i, "state": UNREADABLE, "why": "Microsoft did not return the changed field."})
            continue
        if all(_same(f, seen[f], want[f]) for f in want):
            out.append({"key": i, "state": PRESENT, "seen": seen})
            continue
        was = before.get(i) if isinstance(before, dict) else None   # review R233-T7
        if isinstance(was, dict) and all(f in was for f in want):
            if all(_same(f, seen[f], was[f]) for f in want):
                out.append({"key": i, "state": ABSENT, "seen": seen})
            else:
                out.append({"key": i, "state": MIXED, "seen": seen})
        else:
            # Review R233-S4: with no earlier value, a value other than the
            # one sent may be a person's newer one. It is not there, but it
            # is never resent: unproven.
            out.append({"key": i, "state": ABSENT, "seen": seen, "unproven": True})
    return out


def _entity_negatives(rb: dict, raw: dict):
    """The entity's negatives as [(id, text_lower, match_lower)], or None
    when Microsoft did not return this entity whole."""
    errors, whole = _errors_by_index(raw)
    got = raw.get("EntityNegativeKeywords")
    if whole or errors or not isinstance(got, list) or len(got) != 1 or not isinstance(got[0], dict):
        return None
    e = got[0]
    if not _same_id(e.get("EntityId"), str(rb.get("entity_id"))):
        return None
    # Codex C233-1: a list Microsoft left out is not proof that nothing is
    # there. Only an explicit empty answer (null or []) is an empty list.
    if "NegativeKeywords" not in e:
        return None
    items = e.get("NegativeKeywords")
    if items is None:
        items = []
    if not isinstance(items, list):
        return None
    out = []
    for k in items:
        if not isinstance(k, dict) or not isinstance(k.get("Text"), str):
            return None
        # Review R233-T3: ids in their plain form; a negative whose id cannot
        # be read makes the whole read unreadable, so it never counts as gone.
        try:
            kid = _id(k.get("Id"))
        except ValueError:
            return None
        out.append((kid, " ".join(k["Text"].split()).lower(), str(k.get("MatchType") or "").strip().lower()))
    return out


def _list_items(rb: dict, raw: dict):
    """Round 283: the list's negatives as [(id, text_lower, match_lower)], or
    None when Microsoft did not return the list whole. As with an entity's
    negatives (Codex C233-1), a ListItems Microsoft left out is not proof of
    an empty list; only null or [] is. An item that is not a negative
    keyword, or whose id or text cannot be read, makes the read unreadable."""
    errors, whole = _errors_by_index(raw)
    if whole or errors or "ListItems" not in raw:
        return None
    items = raw.get("ListItems")
    if items is None:
        items = []
    if not isinstance(items, list):
        return None
    out = []
    for k in items:
        if not isinstance(k, dict) or not isinstance(k.get("Text"), str):
            return None
        if str(k.get("Type") or "NegativeKeyword") != "NegativeKeyword":
            return None
        try:
            kid = _id(k.get("Id"))
        except ValueError:
            return None
        out.append((kid, " ".join(k["Text"].split()).lower(), str(k.get("MatchType") or "").strip().lower()))
    return out


def list_ids(raw) -> set | None:
    """Review R283-S2: the ids of the account's negative keyword lists from
    GetSharedEntities, or None when the answer is not whole. Only a list
    Microsoft names a NegativeKeywordList (or names no type, as the typed
    query returns) counts."""
    if not isinstance(raw, dict) or raw.get("PartialErrors") or "SharedEntities" not in raw:
        return None
    got = raw.get("SharedEntities") or []
    if not isinstance(got, list):
        return None
    out = set()
    for e in got:
        if not isinstance(e, dict):
            return None
        try:
            lid = _id(e.get("Id"))
        except ValueError:
            return None
        if str(e.get("Type") or "NegativeKeywordList") == "NegativeKeywordList":
            out.add(lid)
    return out


def negatives_of(rb: dict, raw: dict):
    """Either family's negatives, by the read back's entity."""
    if not isinstance(raw, dict):
        return None
    if rb.get("entity") == "SharedListNegative":
        return _list_items(rb, raw)
    return _entity_negatives(rb, raw)


def removal_fields(rb: dict, raw: dict) -> dict | None:
    """Round 273: {negative id: {"MatchType", "Text"}} as Microsoft wrote
    them, for each negative the read shows on the entity, or None when the
    read is not whole by _entity_negatives' rules. Only Exact and Phrase
    count; anything else is left out, so its removal is never filled."""
    if _entity_negatives(rb, raw) is None:
        return None
    out = {}
    for k in raw["EntityNegativeKeywords"][0].get("NegativeKeywords") or []:
        match = str(k.get("MatchType") or "").strip().capitalize()
        if match in ("Exact", "Phrase") and k["Text"].strip():
            out[_id(k.get("Id"))] = {"MatchType": match, "Text": k["Text"]}
    return out


def _neg_key(n: dict) -> str:
    return f"{n['match']}:{n['text'].lower()}"


def _judge_negatives(rb: dict, raw: dict) -> list[dict]:
    have = negatives_of(rb, raw)
    whose = "this list's" if rb.get("entity") == "SharedListNegative" else "this entity's"
    if "expect_absent_ids" in rb:
        ids = [str(i) for i in rb.get("expect_absent_ids") or []]
        if have is None:
            return [{"key": i, "state": UNREADABLE, "why": f"Microsoft did not return {whose} negatives."}
                    for i in ids]
        on = {h[0] for h in have}
        return [{"key": i, "state": ABSENT if i in on else PRESENT} for i in ids]
    want = rb.get("expect_present") or []
    if have is None:
        return [{"key": _neg_key(n), "state": UNREADABLE, "why": f"Microsoft did not return {whose} negatives."}
                for n in want]
    on = {(h[1], h[2]) for h in have}
    return [{"key": _neg_key(n), "state": PRESENT if (n["text"].lower(), n["match"].lower()) in on else ABSENT}
            for n in want]


def judge(call: dict, raw, before: dict | None = None) -> dict:
    """One call's read, item by item, and the call's state: PRESENT when
    every item is, MIXED when any item shows a third value, UNREADABLE when
    any item could not be read, otherwise ABSENT with `missing`, the items a
    resend may carry."""
    rb = call.get("read_back") if isinstance(call, dict) else None
    if not isinstance(rb, dict) or not isinstance(raw, dict):
        return {"state": UNREADABLE, "why": "Microsoft could not be read just now.", "each": [], "missing": []}
    if rb.get("entity") in _LIST:
        each = _judge_updates(rb, raw, before)
    elif rb.get("entity") in NEGATIVES:
        each = _judge_negatives(rb, raw)
    else:
        return {"state": UNREADABLE, "why": "No read back for this change.", "each": [], "missing": []}
    states = {e["state"] for e in each}
    missing = [e["key"] for e in each if e["state"] == ABSENT]
    unproven = any(e.get("unproven") for e in each)
    if not each:
        return {"state": UNREADABLE, "why": "Nothing to read back.", "each": each, "missing": []}
    if states == {PRESENT}:
        return {"state": PRESENT, "why": "Microsoft shows the change.", "each": each, "missing": []}
    if MIXED in states:
        return {"state": MIXED, "why": "Microsoft shows a value that is neither what was sent nor what was there "
                                       "before: someone changed it since.", "each": each, "missing": missing}
    if UNREADABLE in states:
        return {"state": UNREADABLE, "why": "Microsoft did not return part of the change.", "each": each,
                "missing": missing}
    return {"state": ABSENT, "why": f"Microsoft does not show {len(missing)} of {len(each)} parts of the change.",
            "each": each, "missing": missing, "unproven": unproven}


def read_call(read, call: dict, before: dict | None = None) -> dict:
    """judge() on a fresh read. A read that raises, or a read back that names
    another account than the call, is UNREADABLE."""
    why = problem(call)
    if why:
        return {"state": UNREADABLE, "why": f"This change cannot be read back: {why}. Nothing is sent.",
                "each": [], "missing": [], "shape": True}
    try:
        raw = read(call["read_back"])
        # Review R233-S3: an answer that breaks the judge is unreadable, never
        # an exception that leaves the change PENDING for ever.
        return judge(call, raw, before)
    except Exception as exc:  # noqa: BLE001 - the scheduled pass reads again
        return {"state": UNREADABLE, "why": f"Microsoft could not be read just now ({type(exc).__name__}).",
                "each": [], "missing": []}


# ------------------------------------------------------------------ the resend body

def only_missing(call: dict, missing) -> dict | None:
    """The same call carrying only the items a read proved absent, or None
    when there are none. Present items never go again, so a negative on the
    entity is never added twice and a value someone set is never written
    over."""
    keep = set(str(k) for k in missing or [])
    if not keep or not isinstance(call, dict):
        return None
    import copy
    out = copy.deepcopy(call)
    body, rb = out["body"], out["read_back"]
    entity = rb.get("entity")
    if entity in _LIST:
        name = _LIST[entity]
        body[name] = [o for o in body.get(name) or [] if str(o.get("Id")) in keep]
        rb["ids"] = [i for i in rb.get("ids") or [] if str(i) in keep]
        rb["expect"] = {i: v for i, v in (rb.get("expect") or {}).items() if str(i) in keep}
        left = len(body[name])
    elif entity == "EntityNegativeKeyword":
        group = body["EntityNegativeKeywords"][0]
        if "expect_absent_ids" in rb:
            group["NegativeKeywords"] = [n for n in group.get("NegativeKeywords") or [] if str(n.get("Id")) in keep]
            rb["expect_absent_ids"] = [i for i in rb["expect_absent_ids"] if str(i) in keep]
        else:
            group["NegativeKeywords"] = [n for n in group.get("NegativeKeywords") or []
                                         if f"{str(n.get('MatchType')).lower()}:{str(n.get('Text')).lower()}"
                                         in {k.lower() for k in keep}]
            rb["expect_present"] = [n for n in rb["expect_present"] if _neg_key(n).lower() in
                                    {k.lower() for k in keep}]
        left = len(group["NegativeKeywords"])
    elif entity == "SharedListNegative":
        if "expect_absent_ids" in rb:
            body["ListItemIds"] = [i for i in body.get("ListItemIds") or [] if str(i) in keep]
            rb["expect_absent_ids"] = [i for i in rb["expect_absent_ids"] if str(i) in keep]
            left = len(body["ListItemIds"])
        else:
            low = {k.lower() for k in keep}
            body["ListItems"] = [n for n in body.get("ListItems") or []
                                 if f"{str(n.get('MatchType')).lower()}:{str(n.get('Text')).lower()}" in low]
            rb["expect_present"] = [n for n in rb["expect_present"] if _neg_key(n).lower() in low]
            left = len(body["ListItems"])
    else:
        return None
    return out if left else None


# ------------------------------------------------------------------ the rule

FIX = {
    "msads_refused": "Fix what Microsoft said, then prepare the change again.",
    "msads_absent": "Open the account in Microsoft Advertising to see what blocks the change, then prepare it again.",
    "msads_mixed": "Open the account in Microsoft Advertising: someone changed this since it was sent. Prepare the "
                   "change again only if it is still wanted.",
    "msads_late": "Open the account in Microsoft Advertising to see whether the change is there; if not, prepare "
                  "it again.",
    "msads_unreadable": "Reconnect the Microsoft sign in on Connections so the account can be read.",
    # Review R233-T8, R233-S6: final, never read again.
    "msads_account": "This change no longer matches the account it was sent to. Open the account in Microsoft "
                     "Advertising to check the change.",
    "september": W.FIX["september"],
}


def _fail(rec, reason, why, now):
    rec.update({"state": FAILED, "reason": reason, "why": str(why or "")[:300], "fix": FIX[reason],
                "failed_at": W._iso(now)})
    return rec


def _is_add(call) -> bool:
    rb = (call or {}).get("read_back") or {}
    return rb.get("entity") in NEGATIVES and "expect_present" in rb


def _window(rec, call, now) -> str:
    """"open" when a resend may go now, "wait" when an add is still inside
    CREATE_WAIT, "late" when past the window or the send time is unknown or
    in the future."""
    sent = W._parse(rec.get("sent_at"))
    if sent is None or now < sent:
        return "late"
    if _is_add(call):
        if now - sent > CREATE_RESEND_WINDOW:
            return "late"
        return "open" if now - sent >= CREATE_WAIT else "wait"
    return "open" if now - sent <= UPDATE_RESEND_WINDOW else "late"


def _read(rec, read, call, before, now, label):
    got = read_call(read, call, before)
    rec.setdefault("reads", []).append({"at": W._iso(now), "label": label, "state": got["state"],
                                        "why": got["why"], "missing": list(got.get("missing") or [])[:50]})
    rec["reads"] = rec["reads"][-20:]
    return got


def _resend(rec, read, call, before, got, resend, claim, now):
    """Called only after a read proved items absent and none mixed or
    unreadable, inside the window. Claimed first (atomic, once ever per
    change), then only the absent items go."""
    if resend is None or claim is None:
        return _fail(rec, "msads_absent", got["why"], now)
    part = only_missing(call, got.get("missing"))
    if part is None:
        return _fail(rec, "msads_absent", got["why"], now)
    try:
        claimed = claim() is True
    except Exception:  # noqa: BLE001 - an unclaimed resend never runs
        claimed = False
    if not claimed:
        rec["resend_claim"] = "held elsewhere"
        return rec
    rec["resent"] = True
    rec["resent_at"] = W._iso(now)
    rec["resent_items"] = list(got.get("missing") or [])[:50]
    try:
        resend(part)
    except W.Refused as exc:
        return _fail(rec, "september" if exc.by == "september" else "msads_refused",
                     exc.sentence or "Microsoft refused the change.", now)
    except Exception as exc:  # noqa: BLE001 - the answer was lost again: the read says
        rec["resend_answer"] = f"lost ({type(exc).__name__})"
    again = _read(rec, read, call, before, now, "after resend")
    if again["state"] == PRESENT:
        return W._apply(rec, "read back after one resend", now)
    if again["state"] == MIXED:
        return _fail(rec, "msads_mixed", again["why"], now)
    if again["state"] == UNREADABLE or rec.get("resend_answer"):
        return rec   # the scheduled pass reads again (a lost answer gets RESEND_WAIT)
    return _fail(rec, "msads_absent", "Microsoft still does not show the change after it was sent again.", now)


def land(read, call: dict, *, resend, claim, now, sent_at, before: dict | None = None, refused: str = "") -> dict:
    """The rule for one compiled Microsoft call, right after its send.
    `read(read_back)` returns Microsoft's raw answer; `resend(part)` sends a
    call carrying only the absent items (raises Refused when Microsoft
    answered no); `claim()` is atomic and True for exactly one caller;
    `before` is each item's earlier value ({id: {field: value}}) when the
    caller has it; `refused` is Microsoft's sentence when the first send was
    refused in whole or in part: then nothing is resent and it is FAILED."""
    rec = {"state": PENDING, "resent": False, "fail_after": W._iso(now + FAIL_AFTER),
           "sent_at": W._iso(sent_at or now), "operation": str((call or {}).get("operation") or "")[:60],
           "account_id": str((call or {}).get("account_id") or "")[:20]}
    if refused:
        rec["first_refused"] = str(refused)[:300]
    got = _read(rec, read, call, before, now, "first")
    if got.get("shape"):
        return _fail(rec, "msads_account", got["why"], now)
    return _decide(rec, read, call, before, got, resend, claim, now)


def _decide(rec, read, call, before, got, resend, claim, now):
    refused = rec.get("first_refused")
    if refused:
        # Review R233-T5: never APPLIED, never resent; the why says what the
        # account shows.
        if got["state"] == PRESENT:
            extra = " The account already shows that value, but not from this change."
        elif any(e["state"] == PRESENT for e in got.get("each") or []):
            extra = " Part of it shows in the account, but not all of it."
        else:
            extra = ""
        return _fail(rec, "msads_refused", str(refused) + extra, now)
    if got["state"] == PRESENT:
        return W._apply(rec, "read back", now)
    if got["state"] == MIXED:
        return _fail(rec, "msads_mixed", got["why"], now)
    if got["state"] != ABSENT:
        return rec
    if got.get("unproven"):
        return _fail(rec, "msads_absent", "Microsoft shows another value than the one sent, and with no earlier "
                                          "value to compare it is not sent again.", now)
    win = _window(rec, call, now)
    if win == "late":
        return _fail(rec, "msads_late", W.LATE_WHY, now)
    if win == "wait":
        return rec
    return _resend(rec, read, call, before, got, resend, claim, now)


def settle(rec, read, call: dict, *, now, resend=None, claim=None, before: dict | None = None) -> dict:
    """The scheduled pass. PENDING: read again and decide as land() does; a
    resend goes at most once ever. After a resend: present is APPLIED,
    absent is FAILED (a lost resend answer waits RESEND_WAIT first).
    Unreadable past fail_after: FAILED. FAILED with a watch reason: read
    again, and one that has since landed is APPLIED with recovered_at.
    APPLIED and other FAILED records are final and never read."""
    rec = dict(rec or {})
    rec["reads"] = [dict(r) for r in rec.get("reads") or [] if isinstance(r, dict)]   # review R233-T9
    state = rec.get("state")
    if state == APPLIED or (state == FAILED and rec.get("reason") not in WATCH_REASONS):
        return rec
    if str((call or {}).get("account_id") or "") != str(rec.get("account_id") or ""):
        # Review R233-S6: the change is read only in the account it went to.
        return _fail(rec, "msads_account", "This change now names another account than the one it was sent to.",
                     now)
    got = _read(rec, read, call, before, now, "scheduled")
    if got.get("shape"):
        return _fail(rec, "msads_account", got["why"], now)
    if state == FAILED:
        return W._apply(rec, "read back", now) if got["state"] == PRESENT else rec
    if rec.get("resent") and not rec.get("first_refused"):
        if got["state"] == PRESENT:
            return W._apply(rec, "read back after one resend", now)
        if got["state"] == MIXED:
            return _fail(rec, "msads_mixed", got["why"], now)
        if got["state"] == ABSENT:
            resent = W._parse(rec.get("resent_at"))
            if not (rec.get("resend_answer") and resent is not None and now - resent < RESEND_WAIT):
                return _fail(rec, "msads_absent", "Microsoft still does not show the change after it was sent "
                                                  "again.", now)
    else:
        rec = _decide(rec, read, call, before, got, resend, claim, now)
        if rec.get("state") != PENDING:
            return rec
    limit = W._parse(rec.get("fail_after"))
    if limit is not None and now >= limit:
        if got["state"] == ABSENT:
            return _fail(rec, "msads_absent", "Microsoft still does not show the change.", now)
        return _fail(rec, "msads_unreadable", "Microsoft could not confirm the change for six hours.", now)
    rec["state"] = PENDING
    return rec


def mark_allowed(rec) -> bool:
    """Only a change confirmed in the account becomes a chart mark."""
    return W.mark_allowed(rec)


def queue_alerts(db, rec, *, slug: str, run_id: str, what: str) -> int:
    """One alert per FAILED change and one recovery message, through the same
    outbox as Google and Meta (write_land.queue_alerts)."""
    return W.queue_alerts(db, rec, slug=slug, run_id=run_id, what=what)
