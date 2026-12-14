"""Microsoft Ads Manage writes, compiled here (round 232, M2d).

compile_operations(account_id, plan) turns a Manage plan into the ordered
Campaign Management v13 REST calls that would carry it out, and for each call
a read_back descriptor: the read that proves it landed (M2e's land pass).

Pure: no network, no store, no Flask, no clock. Nothing in this module
sends anything to Microsoft. portal/msads_change.py compiles plans with it on
the Manage change route (reached from portal/manage_actions.change), then
prepares and sends the calls, to the test account only until OPEN_TO_ALL
here and msads_change.SEND_READY are turned on. Every send passes the guards in
src/write/guards.check with action=ACTION (the service switch
SEPT_WRITE_ENABLED first, the Microsoft opt in msads_write_enabled, the whole
account fence) before any call leaves.

The plan is a list of actions (or {"actions": [...]}), each a dict with a
"kind" from KINDS. Calls come out in plan order; within an action, items keep
their given order and are split into batches no larger than the service's
per call limit (and never more than MAX_ITEMS). The same plan always compiles
to the same calls.

Money is currency units (Microsoft's DailyBudget and Bid.Amount are both
currency, never micros); zero, negative or non finite amounts are refused.

Field names follow src/msads_api.py's reads and Microsoft's v13 reference:
  https://learn.microsoft.com/en-us/advertising/campaign-management-service/updatecampaigns?view=bingads-13
  https://learn.microsoft.com/en-us/advertising/campaign-management-service/updateadgroups?view=bingads-13
  https://learn.microsoft.com/en-us/advertising/campaign-management-service/updatekeywords?view=bingads-13
  https://learn.microsoft.com/en-us/advertising/campaign-management-service/addnegativekeywordstoentities?view=bingads-13
  https://learn.microsoft.com/en-us/advertising/campaign-management-service/deletenegativekeywordsfromentities?view=bingads-13
Round 273 (M1, the docs check before the first call on the test account):
each operation's REST page settles the verbs. Update* is PUT and
AddNegativeKeywordsToEntities is POST, DeleteNegativeKeywordsFromEntities is
DELETE, all on the plural path; msads_change's sender sends call["method"].
No negative carries a "Type" field (none of the REST examples has one), and a
negative to delete carries its Id, MatchType and Text, as the delete example
does ("all request elements are required"): msads_change.prepare fills the
match type and text from its own read of the entity. What Microsoft answers
on the first real call is recorded in the round doc.
"""
from __future__ import annotations

import math
import unicodedata
import re

ACTION = "msads_manage"   # guards.MSADS_ACTIONS carries this name

# Round 274 (docket M1; Jefe, Oct 11 2026: "actually use this one to build the
# campaigns writes etc."): Septembers Enterprise, account id 151829094, a real
# production account that is paused, kept for write testing only. Microsoft
# changes may go to it before they are open to anyone; every other account
# waits for OPEN_TO_ALL (Jefe's call). Nothing on it is ever set Active.
# Matched by account id, never by name.
TEST_ACCOUNTS = frozenset({"151829094"})
OPEN_TO_ALL = False


def is_test_account(account_id) -> bool:
    """True only for an account id on TEST_ACCOUNTS (ASCII digits, compared
    in their plain form)."""
    s = str(account_id or "").strip()
    if not (s.isascii() and s.isdigit() and s.strip("0")):
        return False
    return str(int(s)) in TEST_ACCOUNTS


def sets_active(call) -> bool:
    """True when a compiled call sets Status to Active anywhere in its body,
    at any depth (review R274-1: a create call nests its objects; every
    Status field counts, not only the three lists Manage changes today)."""
    body = (call or {}).get("body") if isinstance(call, dict) else None

    def walk(v, depth=0) -> bool:
        if depth > 20:
            return True   # fail closed on a body too deep to read
        if isinstance(v, dict):
            for k, x in v.items():
                if str(k).lower() == "status" and str(x or "").strip().lower() == "active":
                    return True
                if walk(x, depth + 1):
                    return True
        elif isinstance(v, (list, tuple)):
            return any(walk(x, depth + 1) for x in v)
        return False
    return walk(body)

BASE = "/CampaignManagement/v13"   # msads_api.CAMPAIGN_URL's path

MAX_ITEMS = 1000
# Microsoft's per call limits, capped by MAX_ITEMS. UpdateCampaigns takes 100
# per call and UpdateKeywords 1000 (v13 docs). UpdateAdGroups takes 1000; 100
# is kept on purpose so an ad group change stays a small call. Add and Delete
# negatives take one entity per call with up to 20,000 negatives; 1000 is kept.
LIMIT = {"Campaigns": 100, "AdGroups": 100, "Keywords": 1000, "EntityNegativeKeywords": MAX_ITEMS,
         # Round 283: AddListItemsToSharedList and DeleteListItemsFromSharedList
         # take up to 5,000 items per call; 1000 is kept.
         "ListItems": MAX_ITEMS}

STATUSES = ("Active", "Paused")       # the only statuses a Manage write sets
MATCH_TYPES = ("Exact", "Phrase", "Broad")
# Microsoft's negative keywords are exact or phrase only (msads_api reads
# them that way too); Broad is a known word, refused for a negative.
NEGATIVE_MATCH = ("Exact", "Phrase")
MAX_NEGATIVE_CHARS = 100
# A daily budget or bid this large is almost surely micros sent by mistake.
MICROS_SUSPECT = 1_000_000

# Round 233 (M2e, review note on round 232): GetCampaignsByIds returns only
# Search campaigns unless CampaignType names the others, so every campaign
# read back asks for every type msads_api reads (msads_api.CAMPAIGN_TYPES;
# a test keeps the two equal). Without it a Shopping or Performance Max
# campaign would read as missing.
CAMPAIGN_TYPES = "Search,Shopping,Audience,Hotel,PerformanceMax,App"

KINDS = (
    "campaign_status", "campaign_budget", "ad_group_status", "keyword_status",
    "keyword_bid", "campaign_negatives", "ad_group_negatives", "remove_negative",
    # Round 283 (M2 slice 5): a negative keyword list's own items.
    "list_negatives", "remove_list_negative",
    # Round 285 (M2 slice 7): a conversion goal's counting.
    "goal_count_type",
)
# Round 285: UpdateConversionGoals takes up to 100 goals per call. CountType
# is All (every conversion) or Unique (one per click), Google's MANY_PER_CLICK
# and ONE_PER_CLICK. The goal's derived "Type" is filled by msads_change.
# prepare from its own read, as a removal's text is (round 273).
#   https://learn.microsoft.com/en-us/advertising/campaign-management-service/updateconversiongoals?view=bingads-13
COUNT_TYPES = ("All", "Unique")
GOAL_LIMIT = 100
# The read back asks for every goal type but in store (a customer outside
# that pilot gets the whole read refused, round 272); an in store goal then
# reads as missing and is never prepared.
GOAL_TYPES = "Url,Duration,PagesViewedPerVisit,Event,AppInstall,OfflineConversion"

# Review R232-S1: ASCII digits only (\d also takes "²" and other scripts'
# digits, which accounts.digits() then strips to nothing), and never zero.
_DIGITS = re.compile(r"[0-9]{1,20}")


def _id(value, what: str) -> str:
    s = value if isinstance(value, str) else (str(value) if isinstance(value, int) and not isinstance(value, bool) else "")
    s = s.strip()
    if not _DIGITS.fullmatch(s) or not s.strip("0"):
        raise ValueError(f"{what} must be digits only, got {value!r}")
    # Round 233 (review R233-T4): "05" and "5" are one id. Microsoft answers
    # with 5, so the read back and the repeat checks use that form.
    return str(int(s))


def _status(value) -> str:
    s = str(value or "").strip()
    for word in STATUSES:
        if s.lower() == word.lower():
            return word
    raise ValueError(f"status must be one of {', '.join(STATUSES)}, got {value!r}")


def _amount(value, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{what} must be a number in currency units, got {value!r}")
    try:
        n = float(value)
    except ValueError:
        raise ValueError(f"{what} must be a number in currency units, got {value!r}") from None
    if not math.isfinite(n) or n <= 0:
        raise ValueError(f"{what} must be more than zero, got {value!r}")
    if n >= MICROS_SUSPECT:
        raise ValueError(f"{what} {value!r} looks like micros; Microsoft takes currency units")
    # Review R232-T1: judged after rounding, so 0.004 never becomes a zero bid.
    r = round(n, 2)
    if r <= 0:
        raise ValueError(f"{what} rounds to zero, got {value!r}")
    return r


def _match(value, allowed=MATCH_TYPES) -> str:
    s = str(value or "").strip()
    for word in MATCH_TYPES:
        if s.lower() == word.lower():
            if word not in allowed:
                raise ValueError(f"match type {word} is not allowed here; use {' or '.join(allowed)}")
            return word
    raise ValueError(f"match type must be one of {', '.join(MATCH_TYPES)}, got {value!r}")


def _text(value) -> str:
    if not isinstance(value, str):
        raise ValueError(f"negative keyword text must be text, got {value!r}")
    # Review R232-S5: control and invisible characters are refused, not sent.
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cs") for ch in value if ch not in "\t\n\r"):
        raise ValueError("negative keyword text has control or invisible characters")
    t = " ".join(value.split())
    if not t:
        raise ValueError("negative keyword text is empty")
    if len(t) > MAX_NEGATIVE_CHARS:
        raise ValueError(f"negative keyword is {len(t)} characters; the most is {MAX_NEGATIVE_CHARS}")
    return t


def _items(action: dict, key: str) -> list:
    got = action.get(key)
    if not isinstance(got, list) or not got:
        raise ValueError(f"{action.get('kind')} needs a non empty list in {key!r}")
    return got


def _batches(items: list, limit: int) -> list[list]:
    size = min(limit, MAX_ITEMS)
    return [items[i:i + size] for i in range(0, len(items), size)]


def _no_repeats(keys: list, what: str) -> None:
    seen = set()
    for k in keys:
        if k in seen:
            raise ValueError(f"{what} {k} appears twice in one action")
        seen.add(k)


def _call(operation: str, method: str, resource: str, body: dict, read_back: dict) -> dict:
    return {"service": "CampaignManagement", "operation": operation, "method": method,
            "url_path": f"{BASE}/{resource}", "body": body, "read_back": read_back}


# ------------------------------------------------------------------ per kind

def _campaign_updates(acct: str, action: dict, field: str) -> list[dict]:
    rows = []
    for c in _items(action, "campaigns"):
        if not isinstance(c, dict):
            raise ValueError("each campaign must be an object")
        cid = _id(c.get("id"), "campaign id")
        if field == "Status":
            rows.append((cid, {"Id": cid, "Status": _status(c.get("status"))}))
        else:
            rows.append((cid, {"Id": cid, "DailyBudget": _amount(c.get("daily_budget"), "daily budget")}))
    _no_repeats([r[0] for r in rows], "campaign")
    out = []
    for batch in _batches(rows, LIMIT["Campaigns"]):
        # A campaign on a shared budget refuses a DailyBudget update
        # (CampaignServiceCannotUpdateSharedBudget, the Campaign page);
        # msads_change.prepare reads BudgetId and refuses it first.
        out.append(_call("UpdateCampaigns", "PUT", "Campaigns",
                         {"AccountId": acct, "Campaigns": [b for _, b in batch]},
                         {"entity": "Campaign", "operation": "GetCampaignsByIds",
                          "url_path": f"{BASE}/Campaigns/QueryByIds", "account_id": acct,
                          "campaign_types": CAMPAIGN_TYPES,
                          "ids": [i for i, _ in batch],
                          "expect": {i: {field: b[field]} for i, b in batch}}))
    return out


def _ad_group_status(acct: str, action: dict) -> list[dict]:
    cid = _id(action.get("campaign_id"), "campaign id")
    rows = []
    for g in _items(action, "ad_groups"):
        if not isinstance(g, dict):
            raise ValueError("each ad group must be an object")
        gid = _id(g.get("id"), "ad group id")
        rows.append((gid, {"Id": gid, "Status": _status(g.get("status"))}))
    _no_repeats([r[0] for r in rows], "ad group")
    return [_call("UpdateAdGroups", "PUT", "AdGroups",
                  {"CampaignId": cid, "AdGroups": [b for _, b in batch]},
                  {"entity": "AdGroup", "operation": "GetAdGroupsByIds",
                   "url_path": f"{BASE}/AdGroups/QueryByIds", "account_id": acct, "campaign_id": cid,
                   "ids": [i for i, _ in batch], "expect": {i: {"Status": b["Status"]} for i, b in batch}})
            for batch in _batches(rows, LIMIT["AdGroups"])]


def _keyword_updates(acct: str, action: dict, field: str) -> list[dict]:
    gid = _id(action.get("ad_group_id"), "ad group id")
    rows = []
    for k in _items(action, "keywords"):
        if not isinstance(k, dict):
            raise ValueError("each keyword must be an object")
        kid = _id(k.get("id"), "keyword id")
        if field == "Status":
            rows.append((kid, {"Id": kid, "Status": _status(k.get("status"))}))
        else:
            amt = _amount(k.get("bid"), "keyword bid")
            rows.append((kid, {"Id": kid, "Bid": {"Amount": amt}}))
    _no_repeats([r[0] for r in rows], "keyword")
    out = []
    for batch in _batches(rows, LIMIT["Keywords"]):
        expect = {}
        for i, b in batch:
            expect[i] = {"Status": b["Status"]} if field == "Status" else {"Bid.Amount": b["Bid"]["Amount"]}
        out.append(_call("UpdateKeywords", "PUT", "Keywords",
                         {"AdGroupId": gid, "Keywords": [b for _, b in batch]},
                         {"entity": "Keyword", "operation": "GetKeywordsByIds",
                          "url_path": f"{BASE}/Keywords/QueryByIds", "account_id": acct, "ad_group_id": gid,
                          "ids": [i for i, _ in batch], "expect": expect}))
    return out


def _add_negatives(acct: str, action: dict, entity_type: str) -> list[dict]:
    key = "campaign_id" if entity_type == "Campaign" else "ad_group_id"
    eid = _id(action.get(key), key.replace("_", " "))
    # An ad group's negatives are read back with its campaign as the parent
    # (msads_api.entity_negative_keywords' ParentEntityId); a campaign's
    # parent is the account.
    parent = _id(action.get("campaign_id"), "campaign id") if entity_type == "AdGroup" else acct
    rows = []
    for n in _items(action, "negatives"):
        if not isinstance(n, dict):
            raise ValueError("each negative keyword must be an object")
        rows.append({"Text": _text(n.get("text")), "MatchType": _match(n.get("match"), NEGATIVE_MATCH)})
    _no_repeats([(r["Text"].lower(), r["MatchType"]) for r in rows], "negative keyword")
    return [_call("AddNegativeKeywordsToEntities", "POST", "EntityNegativeKeywords",
                  {"EntityNegativeKeywords": [{
                      "EntityId": eid, "EntityType": entity_type,
                      "NegativeKeywords": [{"Text": r["Text"], "MatchType": r["MatchType"]}
                                           for r in batch]}]},
                  {"entity": "EntityNegativeKeyword", "operation": "GetNegativeKeywordsByEntityIds",
                   "url_path": f"{BASE}/NegativeKeywords/QueryByEntityIds", "account_id": acct,
                   "entity_type": entity_type, "entity_id": eid, "parent_id": parent,
                   # New negatives get their ids in the answer; the read proves
                   # each text and match type is now on the entity.
                   "expect_present": [{"text": r["Text"], "match": r["MatchType"]} for r in batch]})
            for batch in _batches(rows, LIMIT["EntityNegativeKeywords"])]


def _remove_negative(acct: str, action: dict) -> list[dict]:
    etype = str(action.get("entity_type") or "").strip()
    if etype not in ("Campaign", "AdGroup"):
        raise ValueError(f"entity_type must be Campaign or AdGroup, got {action.get('entity_type')!r}")
    eid = _id(action.get("entity_id"), "entity id")
    parent = _id(action.get("campaign_id"), "campaign id") if etype == "AdGroup" else acct
    ids = action.get("negative_ids")
    if ids is None and action.get("negative_id") is not None:
        ids = [action.get("negative_id")]
    if not isinstance(ids, list) or not ids:
        raise ValueError("remove_negative needs a negative_id or a non empty negative_ids list")
    nids = [_id(x, "negative keyword id") for x in ids]
    _no_repeats(nids, "negative keyword id")
    return [_call("DeleteNegativeKeywordsFromEntities", "DELETE", "EntityNegativeKeywords",
                  {"EntityNegativeKeywords": [{
                      "EntityId": eid, "EntityType": etype,
                      # Round 273: MatchType and Text are filled by prepare
                      # from its read; a call without them is never sent.
                      "NegativeKeywords": [{"Id": n} for n in batch]}]},
                  {"entity": "EntityNegativeKeyword", "operation": "GetNegativeKeywordsByEntityIds",
                   "url_path": f"{BASE}/NegativeKeywords/QueryByEntityIds", "account_id": acct,
                   "entity_type": etype, "entity_id": eid, "parent_id": parent,
                   "expect_absent_ids": list(batch)})
            for batch in _batches(nids, LIMIT["EntityNegativeKeywords"])]


def _goal_count_types(acct: str, action: dict) -> list[dict]:
    rows = []
    for g in _items(action, "goals"):
        if not isinstance(g, dict):
            raise ValueError("each conversion goal must be an object")
        gid = _id(g.get("id"), "conversion goal id")
        raw = str(g.get("count") or "").strip()
        count = next((c for c in COUNT_TYPES if c.lower() == raw.lower()), None)
        if count is None:
            raise ValueError(f"counting must be All or Unique, got {g.get('count')!r}")
        rows.append((gid, {"Id": gid, "CountType": count}))
    _no_repeats([r[0] for r in rows], "conversion goal")
    return [_call("UpdateConversionGoals", "PUT", "ConversionGoals",
                  {"ConversionGoals": [b for _, b in batch]},
                  {"entity": "ConversionGoal", "operation": "GetConversionGoalsByIds",
                   "url_path": f"{BASE}/ConversionGoals/QueryByIds", "account_id": acct,
                   "goal_types": GOAL_TYPES, "ids": [i for i, _ in batch],
                   "expect": {i: {"CountType": b["CountType"]} for i, b in batch}})
            for batch in _batches(rows, GOAL_LIMIT)]


def _list_negatives(acct: str, action: dict) -> list[dict]:
    """Round 283 (M2 slice 5): add negatives to one of the account's negative
    keyword lists (AddListItemsToSharedList, POST ListItems). Every campaign
    the list is attached to gets them. Each item names its derived type
    (SharedListItem is abstract; REST names it with "Type"), and the list is
    named as the read names it (round 202's GetListItemsBySharedList)."""
    lid = _id(action.get("list_id"), "negative keyword list id")
    rows = []
    for n in _items(action, "negatives"):
        if not isinstance(n, dict):
            raise ValueError("each negative keyword must be an object")
        rows.append({"Text": _text(n.get("text")), "MatchType": _match(n.get("match"), NEGATIVE_MATCH)})
    _no_repeats([(r["Text"].lower(), r["MatchType"]) for r in rows], "negative keyword")
    return [_call("AddListItemsToSharedList", "POST", "ListItems",
                  {"ListItems": [{"Type": "NegativeKeyword", "Text": r["Text"], "MatchType": r["MatchType"]}
                                 for r in batch],
                   "SharedList": {"Id": lid, "Type": "NegativeKeywordList"},
                   "SharedEntityScope": "Account"},
                  {"entity": "SharedListNegative", "operation": "GetListItemsBySharedList",
                   "url_path": f"{BASE}/ListItems/QueryBySharedList", "account_id": acct, "list_id": lid,
                   "expect_present": [{"text": r["Text"], "match": r["MatchType"]} for r in batch]})
            for batch in _batches(rows, LIMIT["ListItems"])]


def _remove_list_negative(acct: str, action: dict) -> list[dict]:
    """Round 283: remove negatives from one list by their item ids
    (DeleteListItemsFromSharedList, DELETE ListItems). Unlike an entity's
    own negatives, the delete takes ids only."""
    lid = _id(action.get("list_id"), "negative keyword list id")
    ids = action.get("negative_ids")
    if ids is None and action.get("negative_id") is not None:
        ids = [action.get("negative_id")]
    if not isinstance(ids, list) or not ids:
        raise ValueError("remove_list_negative needs a negative_id or a non empty negative_ids list")
    nids = [_id(x, "negative keyword id") for x in ids]
    _no_repeats(nids, "negative keyword id")
    return [_call("DeleteListItemsFromSharedList", "DELETE", "ListItems",
                  {"ListItemIds": list(batch), "SharedList": {"Id": lid, "Type": "NegativeKeywordList"},
                   "SharedEntityScope": "Account"},
                  {"entity": "SharedListNegative", "operation": "GetListItemsBySharedList",
                   "url_path": f"{BASE}/ListItems/QueryBySharedList", "account_id": acct, "list_id": lid,
                   "expect_absent_ids": list(batch)})
            for batch in _batches(nids, LIMIT["ListItems"])]


def _plan_keys(call: dict) -> list[tuple]:
    """What one call changes, as keys a plan may hold only once (round 233,
    review note on round 232): the same field of the same object, the same
    negative on the same entity, the same negative removed twice."""
    rb = call["read_back"]
    entity = rb["entity"]
    if entity == "EntityNegativeKeyword":
        where = (rb["entity_type"], rb["entity_id"])
        if "expect_absent_ids" in rb:
            return [("remove", *where, i) for i in rb["expect_absent_ids"]]
        return [("add", *where, n["text"].lower(), n["match"]) for n in rb["expect_present"]]
    if entity == "SharedListNegative":
        where = ("List", rb["list_id"])
        if "expect_absent_ids" in rb:
            return [("remove", *where, i) for i in rb["expect_absent_ids"]]
        return [("add", *where, n["text"].lower(), n["match"]) for n in rb["expect_present"]]
    return [(entity, i, f) for i, fields in rb["expect"].items() for f in fields]


def compile_operations(account_id, plan) -> list[dict]:
    """Every call, in send order, as {"service", "operation", "method",
    "url_path", "body", "read_back"}. Raises ValueError on anything it cannot
    prove well formed; an unknown kind is refused, never skipped."""
    acct = _id(account_id, "account id")
    actions = plan.get("actions") if isinstance(plan, dict) else plan
    if not isinstance(actions, list) or not actions:
        raise ValueError("plan must be a non empty list of actions")
    out: list[dict] = []
    for a in actions:
        if not isinstance(a, dict):
            raise ValueError("each action must be an object")
        kind = a.get("kind")
        if kind == "campaign_status":
            out += _campaign_updates(acct, a, "Status")
        elif kind == "campaign_budget":
            out += _campaign_updates(acct, a, "DailyBudget")
        elif kind == "ad_group_status":
            out += _ad_group_status(acct, a)
        elif kind == "keyword_status":
            out += _keyword_updates(acct, a, "Status")
        elif kind == "keyword_bid":
            out += _keyword_updates(acct, a, "Bid")
        elif kind == "campaign_negatives":
            out += _add_negatives(acct, a, "Campaign")
        elif kind == "ad_group_negatives":
            out += _add_negatives(acct, a, "AdGroup")
        elif kind == "remove_negative":
            out += _remove_negative(acct, a)
        elif kind == "goal_count_type":
            out += _goal_count_types(acct, a)
        elif kind == "list_negatives":
            out += _list_negatives(acct, a)
        elif kind == "remove_list_negative":
            out += _remove_list_negative(acct, a)
        else:
            raise ValueError(f"unknown Microsoft Ads action kind {kind!r}")
    seen: set = set()
    for c in out:
        for key in _plan_keys(c):
            if key in seen:
                raise ValueError("the plan changes the same thing twice (" + " ".join(map(str, key))
                                 + "); keep one action for it")
            seen.add(key)
    for i, c in enumerate(out):
        c["seq"] = i
        c["account_id"] = acct
    return out

