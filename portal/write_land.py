"""Every write must land (round 212; Jefe, Oct 9 2026, decisions Confirmed item 8).

A change sent to an ad account must land. If it does not, that is a failure,
never a state a person quietly closes with a note. This module is the rule
and the reads it rests on, for Google Ads Manage changes first.

Read the change where it lives. Change history is not proof, because not
every change lands there. Each operation September sent is confirmed by
reading the exact object it changed, in the account, and comparing the field
to what was sent:

  campaign budget          the budget's amount
  status (pause, enable)   that campaign's, ad group's, ad's or keyword's status
  removal                  the object is gone or REMOVED
  conversion counting      the conversion action's counting type
  account settings         each customer field in the update mask
  edited ad                final URL, every headline and description, pins
  new ad group             found by campaign and name; type and bid override
  new ad (paused)          a newer ad than the group's newest before the send, by its text and URL; PAUSED
  new negative list        found by name and type
  negative keyword         found in its list, campaign or ad group by exact text and match type
  keyword                  found in its ad group by exact text and match type
  new asset                found by its content (callout text, sitelink text, ...)
  list or asset link       the link's own resource name and status

The rule (retry once, then fail loud):
  1. Read the object straight away.
  2. If every read proves the change is NOT there, send it once more. Only
     ever after a read proves it absent, so nothing is ever doubled: a
     create waits CREATE_WAIT after the first send before a read can prove
     it absent, and every resend is claimed atomically by the caller first.
     An object found by its identity whose other fields differ is MIXED:
     it landed, so it is never resent.
  3. Read again. Still not there, or the platform refused it: FAILED, with
     one alert per failure and the one fix.
  4. A read that cannot tell keeps the change PENDING; the scheduled pass
     reads it again (settle). Still unknown after FAIL_AFTER: FAILED, alerted
     the same way. A FAILED change that a later read finds is APPLIED again,
     with a recovery message.

A FAILED or PENDING change never becomes a chart mark (mark_allowed).

This module only reads and decides. It never sends anything itself: the
caller passes `resend`, which goes through the same writer, switches and
write_log as the first send. Tests use fakes only.
"""
from __future__ import annotations

import datetime as dt
import re

PRESENT, ABSENT, UNREADABLE, MIXED = "present", "absent", "unreadable", "mixed"
APPLIED, FAILED, PENDING = "APPLIED", "FAILED", "PENDING"
FAIL_AFTER = dt.timedelta(hours=6)
CREATE_WAIT = dt.timedelta(minutes=15)
# Round 218 corrections (review S218-1, S218-2, T218-5): a read that shows a
# different value cannot tell "never landed" from "landed, then someone
# changed it". So a resend may go only close to the first send: an update
# within UPDATE_RESEND_WINDOW, a create between CREATE_WAIT and
# CREATE_RESEND_WINDOW. Later, a change proven absent is FAILED and never
# resent, so a newer value a person set is never overwritten.
UPDATE_RESEND_WINDOW = dt.timedelta(minutes=10)
CREATE_RESEND_WINDOW = dt.timedelta(minutes=45)
FIND_LIMIT = 200

_DIGITS = re.compile(r"[0-9]{1,20}")
_RES = re.compile(r"customers/([0-9]{1,20})/([A-Za-z]+)/([0-9~A-Z_]{1,200})")


class Refused(Exception):
    """The platform (or September's own switches) answered and refused the
    resend. `sentence` is what it said; `by` is 'google' or 'september'."""

    def __init__(self, sentence: str = "", by: str = "google"):
        super().__init__(sentence)
        self.sentence = str(sentence or "")[:500]
        self.by = by


class RetryProhibited(Refused):
    """Round 375 (Codex C370-2): our own switches or checks stop a resend
    before it goes (the end time is now too close, a read the checks need
    failed). That says nothing about the first send, whose answer is still
    unknown: nothing is sent again, and the first send is read back as
    before, keeps its hold and is APPLIED if Meta shows it."""

    def __init__(self, sentence: str = ""):
        super().__init__(sentence, "september")


# ------------------------------------------------------------------ helpers

def _id(value) -> str:
    value = str(value if value is not None else "")
    if not _DIGITS.fullmatch(value):
        raise ValueError("not a numeric id")
    return value


def quote(text) -> str:
    """A GAQL string literal. Backslashes and both quote marks are escaped
    and line breaks refused, so a keyword can never end the literal."""
    text = str(text)
    if any(c in text for c in "\r\n\x00"):
        raise ValueError("a line break cannot be read back")
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'").replace('"', '\\"') + "'"


def _res(name, customer: str, kind: str | None = None) -> tuple:
    """(kind, id) of a resource name in this customer, or ValueError."""
    m = _RES.fullmatch(str(name or ""))
    if not m or m.group(1) != customer or (kind and m.group(2) != kind):
        raise ValueError("a resource outside this account")
    return m.group(2), m.group(3)


def _tail(name: str) -> str:
    return str(name).rsplit("/", 1)[-1]


def _get(obj, path: str):
    for part in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def _one(read, query: str):
    rows = read(query) or []
    return rows[0] if rows else None


def _result(state: str, why: str, **observed) -> dict:
    out = {"state": state, "why": why[:300]}
    if observed:
        out["observed"] = observed
    return out


def _num(value):
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _blank(value) -> str:
    """An enum Google returns as UNSPECIFIED (or 0 for a number) for a field
    that was never set compares equal to the field not sent."""
    value = "" if value is None else str(value)
    return "" if value in ("UNSPECIFIED", "UNKNOWN", "0") else value


def _texts(items) -> list:
    """Headlines or descriptions as a sorted list of (text, pin)."""
    out = []
    for x in items or []:
        x = x or {}
        text = x.get("text")
        if text is None:
            text = _get(x, "asset.textAsset.text")
        pin = x.get("pinnedField") or "UNSPECIFIED"
        out.append((str(text or "").strip(), pin))
    return sorted(out)


# ------------------------------------------------------------------ status tables

# operation key: (GAQL table, row key, resource kind)
STATUS_TABLES = {
    "campaignOperation": ("campaign", "campaign", "campaigns"),
    "adGroupOperation": ("ad_group", "adGroup", "adGroups"),
    "adGroupAdOperation": ("ad_group_ad", "adGroupAd", "adGroupAds"),
    "adGroupCriterionOperation": ("ad_group_criterion", "adGroupCriterion", "adGroupCriteria"),
    "campaignCriterionOperation": ("campaign_criterion", "campaignCriterion", "campaignCriteria"),
    "sharedCriterionOperation": ("shared_criterion", "sharedCriterion", "sharedCriteria"),
    "sharedSetOperation": ("shared_set", "sharedSet", "sharedSets"),
    "campaignSharedSetOperation": ("campaign_shared_set", "campaignSharedSet", "campaignSharedSets"),
    "customerAssetOperation": ("customer_asset", "customerAsset", "customerAssets"),
    "campaignAssetOperation": ("campaign_asset", "campaignAsset", "campaignAssets"),
    "adGroupAssetOperation": ("ad_group_asset", "adGroupAsset", "adGroupAssets"),
    "assetOperation": ("asset", "asset", "assets"),
    "campaignBudgetOperation": ("campaign_budget", "campaignBudget", "campaignBudgets"),
}
# Tables whose rows carry a status field (shared_criterion and asset do not).
HAS_STATUS = {"campaign", "ad_group", "ad_group_ad", "ad_group_criterion", "campaign_criterion", "shared_set",
              "campaign_shared_set", "customer_asset", "campaign_asset", "ad_group_asset", "campaign_budget"}


def _read_status(read, customer, op_key, name) -> tuple:
    table, row_key, kind = STATUS_TABLES[op_key]
    _res(name, customer, kind)
    fields = [f"{table}.resource_name"] + ([f"{table}.status"] if table in HAS_STATUS else [])
    row = _one(read, f"SELECT {', '.join(fields)} FROM {table} WHERE {table}.resource_name = {quote(name)}")
    obj = (row or {}).get(row_key) if row else None
    return obj, (obj or {}).get("status")


# ------------------------------------------------------------------ per operation checks

def _check_remove(read, customer, op_key, name):
    obj, status = _read_status(read, customer, op_key, name)
    if obj is None or status == "REMOVED":
        return _result(PRESENT, "The account no longer shows what was removed.", resource=name)
    return _result(ABSENT, "The account still shows what the change removed.", resource=name, status=status)


def _check_budget(read, customer, body, mask):
    name = body.get("resourceName")
    _res(name, customer, "campaignBudgets")
    want = _num(body.get("amountMicros"))
    row = _one(read, "SELECT campaign_budget.resource_name, campaign_budget.amount_micros FROM campaign_budget "
                     f"WHERE campaign_budget.resource_name = {quote(name)}")
    got = _num(_get(row, "campaignBudget.amountMicros")) if row else None
    if row is None:
        return _result(ABSENT, "The account does not show this budget.", resource=name)
    if got == want:
        return _result(PRESENT, "The budget shows the amount sent.", resource=name, amountMicros=got)
    return _result(ABSENT, "The budget shows a different amount than the one sent.", resource=name,
                   amountMicros=got)


def _check_status(read, customer, op_key, body):
    name = body.get("resourceName")
    obj, status = _read_status(read, customer, op_key, name)
    want = body.get("status")
    if obj is None:
        return _result(ABSENT, "The account does not show this item.", resource=name)
    if status == want:
        return _result(PRESENT, f"The account shows it {str(want).lower()}.", resource=name, status=status)
    return _result(ABSENT, f"The account shows it {str(status).lower()}, not {str(want).lower()}.",
                   resource=name, status=status)


def _check_counting(read, customer, body):
    name = body.get("resourceName")
    _res(name, customer, "conversionActions")
    row = _one(read, "SELECT conversion_action.resource_name, conversion_action.counting_type FROM conversion_action "
                     f"WHERE conversion_action.resource_name = {quote(name)}")
    got = _get(row, "conversionAction.countingType") if row else None
    if row is None:
        return _result(ABSENT, "The account does not show this conversion action.", resource=name)
    if got == body.get("countingType"):
        return _result(PRESENT, "The conversion action counts the way that was sent.", resource=name, counting=got)
    return _result(ABSENT, "The conversion action counts differently than what was sent.", resource=name,
                   counting=got)


ACCOUNT_FIELDS = {
    "tracking_url_template": ("customer.tracking_url_template", "trackingUrlTemplate"),
    "final_url_suffix": ("customer.final_url_suffix", "finalUrlSuffix"),
    "auto_tagging_enabled": ("customer.auto_tagging_enabled", "autoTaggingEnabled"),
    "call_reporting_setting.call_reporting_enabled": (
        "customer.call_reporting_setting.call_reporting_enabled", "callReportingSetting.callReportingEnabled"),
    "call_reporting_setting.call_conversion_reporting_enabled": (
        "customer.call_reporting_setting.call_conversion_reporting_enabled",
        "callReportingSetting.callConversionReportingEnabled"),
}


def _check_account(read, customer, body, mask):
    if body.get("resourceName") != f"customers/{customer}":
        raise ValueError("a resource outside this account")
    paths = [p.strip() for p in str(mask or "").split(",") if p.strip()]
    if not paths or any(p not in ACCOUNT_FIELDS for p in paths):
        raise ValueError("an account field with no read back")
    row = _one(read, "SELECT " + ", ".join(ACCOUNT_FIELDS[p][0] for p in paths) + " FROM customer LIMIT 1")
    cust = (row or {}).get("customer") if row else None
    if cust is None:
        return _result(UNREADABLE, "The account settings could not be read.")
    seen = {}
    for p in paths:
        key = ACCOUNT_FIELDS[p][1]
        want, got = _get(body, key), _get(cust, key)
        if isinstance(want, bool):
            if got is None and want is False:
                # Review TR-212-6: a JSON answer leaves out a false boolean,
                # so an absent field reads as false, the proto default.
                got = False
            got = bool(got)
        elif isinstance(want, str):
            got = "" if got is None else str(got)
        seen[key] = got
        if got != want:
            return _result(ABSENT, f"The account shows {key} differently than what was sent.", **seen)
    return _result(PRESENT, "The account shows every setting that was sent.", **seen)


def _check_ad(read, customer, body):
    name = body.get("resourceName")
    _res(name, customer, "ads")
    row = _one(read, "SELECT ad.resource_name, ad.final_urls, ad.responsive_search_ad.headlines, "
                     "ad.responsive_search_ad.descriptions FROM ad "
                     f"WHERE ad.resource_name = {quote(name)}")
    ad = (row or {}).get("ad") if row else None
    if ad is None:
        return _result(ABSENT, "The account does not show this ad.", resource=name)
    want = body.get("responsiveSearchAd") or {}
    got = ad.get("responsiveSearchAd") or {}
    diffs = []
    if list(ad.get("finalUrls") or []) != list(body.get("finalUrls") or []):
        diffs.append("final URL")
    if _texts(got.get("headlines")) != _texts(want.get("headlines")):
        diffs.append("headlines")
    if _texts(got.get("descriptions")) != _texts(want.get("descriptions")):
        diffs.append("descriptions")
    if diffs:
        return _result(ABSENT, "The ad's " + " and ".join(diffs) + " differ from what was sent.", resource=name)
    return _result(PRESENT, "The ad shows every field that was sent.", resource=name)


def _found(rows, row_key, names, ok, what) -> dict:
    """PRESENT when a live row matches `ok` (preferring the name the platform
    returned). Review TR-212-2 and SR-212-1: a live row that matches the
    lookup but not every field proves the create landed and something
    differs, so it is MIXED (never resent), not ABSENT. A search that filled
    its limit without a match cannot prove absence, so it is UNREADABLE."""
    rows = rows or []
    live = []
    for row in rows or []:
        obj = (row or {}).get(row_key) or {}
        if obj.get("status") == "REMOVED":
            continue
        live.append(obj)
    if names:
        live.sort(key=lambda o: o.get("resourceName") not in names)
    for obj in live:
        if ok(obj):
            return _result(PRESENT, f"The account shows the new {what}.", resource=obj.get("resourceName"))
    if live:
        return _result(MIXED, f"The account shows a {what} like the new one, but not every field is what was sent.",
                       resource=live[0].get("resourceName"))
    if len(rows) >= FIND_LIMIT:
        return _result(UNREADABLE, f"Too many items to prove the new {what} is absent.")
    return _result(ABSENT, f"The account does not show the new {what}.")


def _keyword_where(prefix: str, kw: dict) -> str:
    match = str(kw.get("matchType") or "")
    if match not in ("EXACT", "PHRASE", "BROAD"):
        raise ValueError("an unknown match type")
    return (f"{prefix}.keyword.text = {quote(kw.get('text') or '')} "
            f"AND {prefix}.keyword.match_type = '{match}'")


NO_FLOOR = ("The ad group's newest ad before the send was not recorded, so a read cannot tell the new ad from "
            "an earlier one.")


def floor_of(floors, group_name):
    """The ad group's highest ad id recorded before the send (Manage
    create-ad), as digits, or None when it was not recorded."""
    if not isinstance(floors, dict):
        return None
    value = floors.get(str(group_name or ""))
    value = "" if value is None or isinstance(value, bool) else str(value)
    return value if _DIGITS.fullmatch(value) else None


def _check_new_ad(read, customer, body, names, floors=None):
    """Round 1014 (O6 slice A): a new responsive search ad (Manage
    create-ad). Review of round 1014: an identical paused ad made earlier
    must never read as this one, or a lost answer would be APPLIED on an
    ad that was already there. So the approval records the ad group's
    highest ad id before the send (`floors`, keyed by the ad group's
    resource name), and only responsive search ads with a higher id are
    candidates:

      a candidate with the same final URL, headlines and descriptions (with
      pins) and display paths, PAUSED      PRESENT
      the same content in any other status  MIXED (landed, never resent)
      only candidates that differ           MIXED (a newer ad landed in the
                                            group, never resent)
      no candidate                          ABSENT
      no recorded floor                     UNREADABLE, never ABSENT"""
    if body.get("status") != "PAUSED":
        raise ValueError("a new ad is read back only when it was created paused")
    group = _id(_res(body.get("adGroup"), customer, "adGroups")[1])
    ad = body.get("ad") or {}
    want = ad.get("responsiveSearchAd") or {}
    if not want:
        raise ValueError("only a responsive search ad is read back here")
    floor = floor_of(floors, body.get("adGroup"))
    if floor is None:
        return _result(UNREADABLE, NO_FLOOR)
    rows = read("SELECT ad_group_ad.resource_name, ad_group_ad.status, ad_group_ad.ad.id, ad_group_ad.ad.type, "
                "ad_group_ad.ad.final_urls, ad_group_ad.ad.responsive_search_ad.headlines, "
                "ad_group_ad.ad.responsive_search_ad.descriptions, ad_group_ad.ad.responsive_search_ad.path1, "
                "ad_group_ad.ad.responsive_search_ad.path2 FROM ad_group_ad "
                f"WHERE ad_group.id = {group} AND ad_group_ad.ad.type = 'RESPONSIVE_SEARCH_AD' "
                f"AND ad_group_ad.ad.id > {floor} "
                f"ORDER BY ad_group_ad.ad.id DESC LIMIT {FIND_LIMIT}") or []
    prefix = f"customers/{customer}/adGroupAds/{group}~"
    candidates = []
    for row in rows:
        obj = (row or {}).get("adGroupAd") or {}
        name = str(obj.get("resourceName") or "")
        tail = name[len(prefix):] if name.startswith(prefix) else ""
        # Checked again here, not only in the query: an ad at or under the
        # floor was there before the send.
        if _DIGITS.fullmatch(tail) and int(tail) > int(floor):
            candidates.append(obj)
    if not candidates:
        if len(rows) >= FIND_LIMIT:
            return _result(UNREADABLE, "Too many ads in the ad group to prove the new paused ad is absent.")
        return _result(ABSENT, "The account does not show the new paused ad.")
    if names:
        candidates.sort(key=lambda o: o.get("resourceName") not in names)

    def same(obj):
        got_ad = obj.get("ad") or {}
        got = got_ad.get("responsiveSearchAd") or {}
        return (list(got_ad.get("finalUrls") or []) == list(ad.get("finalUrls") or [])
                and _texts(got.get("headlines")) == _texts(want.get("headlines"))
                and _texts(got.get("descriptions")) == _texts(want.get("descriptions"))
                and str(got.get("path1") or "") == str(want.get("path1") or "")
                and str(got.get("path2") or "") == str(want.get("path2") or ""))
    matching = [o for o in candidates if same(o)]
    for obj in matching:
        if obj.get("status") == "PAUSED":
            return _result(PRESENT, "The account shows the new paused ad.", resource=obj.get("resourceName"))
    if matching:
        obj = matching[0]
        status = str(obj.get("status") or "")
        said = (f"The account shows the new ad {status.lower()}, not paused." if status
                else "The account shows the new ad, but its status could not be read.")
        return _result(MIXED, said, resource=obj.get("resourceName"), status=status or None)
    return _result(MIXED, "The account shows a newer ad in the ad group, but not every field is what was sent.",
                   resource=candidates[0].get("resourceName"))


def _check_create(read, customer, op_key, body, names, floors=None):
    if op_key == "adGroupOperation":
        camp = _id(_res(body.get("campaign"), customer, "campaigns")[1])
        rows = read("SELECT ad_group.resource_name, ad_group.name, ad_group.status, ad_group.type, "
                    "ad_group.cpc_bid_micros, ad_group.target_cpa_micros, ad_group.target_roas FROM ad_group "
                    f"WHERE campaign.id = {camp} AND ad_group.name = {quote(body.get('name') or '')} "
                    f"LIMIT {FIND_LIMIT}")

        def ok(o):
            if o.get("type") != body.get("type") or o.get("status") != body.get("status"):
                return False
            for key in ("cpcBidMicros", "targetCpaMicros"):
                if key in body and _num(o.get(key)) != _num(body.get(key)):
                    return False
            if "targetRoas" in body and abs(float(o.get("targetRoas") or 0) - float(body["targetRoas"])) > 1e-9:
                return False
            return True
        return _found(rows, "adGroup", names, ok, "ad group")
    if op_key == "adGroupAdOperation":
        return _check_new_ad(read, customer, body, names, floors)
    if op_key == "sharedSetOperation":
        rows = read("SELECT shared_set.resource_name, shared_set.name, shared_set.type, shared_set.status "
                    f"FROM shared_set WHERE shared_set.name = {quote(body.get('name') or '')} "
                    f"AND shared_set.type = 'NEGATIVE_KEYWORDS' LIMIT {FIND_LIMIT}")
        return _found(rows, "sharedSet", names, lambda o: True, "negative list")
    if op_key == "sharedCriterionOperation":
        lst = _id(_res(body.get("sharedSet"), customer, "sharedSets")[1])
        rows = read("SELECT shared_criterion.resource_name, shared_criterion.keyword.text, "
                    "shared_criterion.keyword.match_type FROM shared_criterion "
                    f"WHERE shared_set.id = {lst} AND {_keyword_where('shared_criterion', body.get('keyword') or {})} "
                    f"LIMIT {FIND_LIMIT}")
        return _found(rows, "sharedCriterion", names, lambda o: True, "negative keyword")
    if op_key == "campaignCriterionOperation":
        camp = _id(_res(body.get("campaign"), customer, "campaigns")[1])
        if body.get("negative") is not True:
            raise ValueError("only campaign negatives are read back here")
        rows = read("SELECT campaign_criterion.resource_name, campaign_criterion.status, "
                    "campaign_criterion.negative FROM campaign_criterion "
                    f"WHERE campaign.id = {camp} AND campaign_criterion.negative = TRUE AND "
                    f"{_keyword_where('campaign_criterion', body.get('keyword') or {})} LIMIT {FIND_LIMIT}")
        return _found(rows, "campaignCriterion", names, lambda o: True, "negative keyword")
    if op_key == "adGroupCriterionOperation":
        group = _id(_res(body.get("adGroup"), customer, "adGroups")[1])
        negative = body.get("negative") is True
        rows = read("SELECT ad_group_criterion.resource_name, ad_group_criterion.status, "
                    "ad_group_criterion.negative FROM ad_group_criterion "
                    f"WHERE ad_group.id = {group} AND ad_group_criterion.negative = {'TRUE' if negative else 'FALSE'} "
                    f"AND {_keyword_where('ad_group_criterion', body.get('keyword') or {})} LIMIT {FIND_LIMIT}")
        return _found(rows, "adGroupCriterion", names, lambda o: True,
                      "negative keyword" if negative else "keyword")
    if op_key == "campaignSharedSetOperation":
        camp = _id(_res(body.get("campaign"), customer, "campaigns")[1])
        lst = _id(_res(body.get("sharedSet"), customer, "sharedSets")[1])
        name = f"customers/{customer}/campaignSharedSets/{camp}~{lst}"
        obj, status = _read_status(read, customer, op_key, name)
        if obj is not None and status != "REMOVED":
            return _result(PRESENT, "The campaign shows the list attached.", resource=name)
        return _result(ABSENT, "The campaign does not show the list attached.", resource=name)
    if op_key in ("customerAssetOperation", "campaignAssetOperation", "adGroupAssetOperation"):
        asset = _id(_res(body.get("asset"), customer, "assets")[1])
        ft = str(body.get("fieldType") or "")
        if not re.fullmatch(r"[A-Z_]{1,40}", ft):
            raise ValueError("an unknown field type")
        if op_key == "customerAssetOperation":
            name = f"customers/{customer}/customerAssets/{asset}~{ft}"
        elif op_key == "campaignAssetOperation":
            name = f"customers/{customer}/campaignAssets/{_id(_res(body.get('campaign'), customer, 'campaigns')[1])}~{asset}~{ft}"
        else:
            name = f"customers/{customer}/adGroupAssets/{_id(_res(body.get('adGroup'), customer, 'adGroups')[1])}~{asset}~{ft}"
        obj, status = _read_status(read, customer, op_key, name)
        if obj is not None and status != "REMOVED":
            return _result(PRESENT, "The asset shows linked.", resource=name)
        return _result(ABSENT, "The asset does not show linked.", resource=name)
    if op_key == "assetOperation":
        return _check_asset(read, customer, body, names)
    raise ValueError("a create with no read back")


ASSET_FIELDS = ("asset.resource_name, asset.type, asset.final_urls, asset.callout_asset.callout_text, "
                "asset.sitelink_asset.link_text, asset.sitelink_asset.description1, "
                "asset.sitelink_asset.description2, asset.structured_snippet_asset.header, "
                "asset.structured_snippet_asset.values, asset.call_asset.country_code, asset.call_asset.phone_number, "
                "asset.price_asset.type, asset.price_asset.price_qualifier, asset.price_asset.language_code, "
                "asset.price_asset.price_offerings, asset.promotion_asset.promotion_target, "
                "asset.promotion_asset.percent_off, asset.promotion_asset.money_amount_off.amount_micros, "
                "asset.promotion_asset.money_amount_off.currency_code, asset.promotion_asset.occasion, "
                "asset.promotion_asset.promotion_code, asset.promotion_asset.redemption_start_date, "
                "asset.promotion_asset.redemption_end_date, asset.promotion_asset.language_code")


def _same_offerings(got, want) -> bool:
    def key(o):
        o = o or {}
        unit = str(o.get("unit") or "UNSPECIFIED")
        price = o.get("price") or {}
        return (str(o.get("header") or ""), str(o.get("description") or ""), _num(price.get("amountMicros")),
                str(price.get("currencyCode") or ""), unit,
                str(o.get("finalUrl") or ""))
    return sorted(map(key, got or [])) == sorted(map(key, want or []))


def _check_asset(read, customer, body, names):
    """A new asset, found by its content. Text assets carry no name of their
    own, so an identical asset made earlier also reads as present: that is
    safe for this rule (the resend never runs, so nothing doubles) and the
    account does hold the asset that was asked for."""
    if "calloutAsset" in body:
        where, kind = f"asset.callout_asset.callout_text = {quote(body['calloutAsset'].get('calloutText') or '')}", "callout"
    elif "sitelinkAsset" in body:
        where, kind = f"asset.sitelink_asset.link_text = {quote(body['sitelinkAsset'].get('linkText') or '')}", "sitelink"
    elif "structuredSnippetAsset" in body:
        where, kind = (f"asset.structured_snippet_asset.header = {quote(body['structuredSnippetAsset'].get('header') or '')}",
                       "structured snippet")
    elif "callAsset" in body:
        # Review TR-212-3: Google may store the number in another format, so
        # call assets are matched on their digits, client side.
        where, kind = (f"asset.type = 'CALL' AND asset.call_asset.country_code = "
                       f"{quote(body['callAsset'].get('countryCode') or '')}"), "call asset"
    elif "priceAsset" in body:
        ptype = str(body["priceAsset"].get("type") or "")
        if not re.fullmatch(r"[A-Z_]{1,40}", ptype):
            raise ValueError("an unknown price type")
        where, kind = f"asset.type = 'PRICE' AND asset.price_asset.type = '{ptype}'", "price asset"
    elif "promotionAsset" in body:
        where, kind = (f"asset.promotion_asset.promotion_target = "
                       f"{quote(body['promotionAsset'].get('promotionTarget') or '')}", "promotion")
    else:
        raise ValueError("an asset kind with no read back")
    rows = read(f"SELECT {ASSET_FIELDS} FROM asset WHERE {where} ORDER BY asset.id DESC LIMIT {FIND_LIMIT}")

    def ok(o):
        if "finalUrls" in body and list(o.get("finalUrls") or []) != list(body["finalUrls"]):
            return False
        if "calloutAsset" in body:
            return True
        if "sitelinkAsset" in body:
            w, g = body["sitelinkAsset"], o.get("sitelinkAsset") or {}
            return all(str(g.get(k) or "") == str(w.get(k) or "") for k in ("description1", "description2"))
        if "structuredSnippetAsset" in body:
            return list((o.get("structuredSnippetAsset") or {}).get("values") or []) == \
                list(body["structuredSnippetAsset"].get("values") or [])
        if "callAsset" in body:
            def digits(v):
                return re.sub(r"[^0-9]", "", str(v or ""))
            return digits((o.get("callAsset") or {}).get("phoneNumber")) == digits(body["callAsset"].get("phoneNumber"))
        if "priceAsset" in body:
            w, g = body["priceAsset"], o.get("priceAsset") or {}
            return (g.get("type") == w.get("type")
                    and str(g.get("priceQualifier") or "UNSPECIFIED") == str(w.get("priceQualifier") or "UNSPECIFIED")
                    and _same_offerings(g.get("priceOfferings"), w.get("priceOfferings")))
        w, g = body["promotionAsset"], o.get("promotionAsset") or {}
        for key in ("percentOff", "occasion", "promotionCode", "redemptionStartDate", "redemptionEndDate"):
            if _blank(g.get(key)) != _blank(w.get(key)):
                return False
        wm, gm = w.get("moneyAmountOff") or {}, g.get("moneyAmountOff") or {}
        return _num(wm.get("amountMicros")) == _num(gm.get("amountMicros")) and \
            str(wm.get("currencyCode") or "") == str(gm.get("currencyCode") or "")
    return _found(rows, "asset", names, ok, kind)


def check_op(read, customer, op: dict, names=(), floors=None) -> dict:
    """One compiled operation, read where it lives. Returns {'state':
    present|absent|unreadable, 'why', 'observed'}. A read that raises, or an
    operation this module cannot read, is unreadable; never a guess."""
    try:
        customer = _id(customer)
        if not isinstance(op, dict) or len(op) != 1:
            raise ValueError("one operation at a time")
        (op_key, body), = op.items()
        if not isinstance(body, dict):
            raise ValueError("an empty operation")
        if isinstance(body.get("remove"), str):
            if op_key not in STATUS_TABLES:
                raise ValueError("a removal with no read back")
            return _check_remove(read, customer, op_key, body["remove"])
        upd, mask = body.get("update"), str(body.get("updateMask") or "")
        if isinstance(upd, dict):
            if op_key == "campaignBudgetOperation" and mask == "amount_micros":
                return _check_budget(read, customer, upd, mask)
            if op_key == "conversionActionOperation" and mask == "counting_type":
                return _check_counting(read, customer, upd)
            if op_key == "customerOperation":
                return _check_account(read, customer, upd, mask)
            if op_key == "adOperation":
                return _check_ad(read, customer, upd)
            if mask == "status" and op_key in STATUS_TABLES:
                return _check_status(read, customer, op_key, upd)
            raise ValueError("an update with no read back")
        if isinstance(body.get("create"), dict):
            return _check_create(read, customer, op_key, body["create"], [str(n) for n in names or []], floors)
        raise ValueError("an operation with no read back")
    except ValueError as exc:
        out = _result(UNREADABLE, f"No read back for this change: {exc}.")
        out["shape"] = True
        return out
    except Exception as exc:  # noqa: BLE001 - the scheduled pass reads again
        return _result(UNREADABLE, f"The account could not be read just now ({type(exc).__name__}).")


def gap(customer, ops) -> str:
    """Why a compiled change has no read back at all, or '' when every
    operation has one. Checked with a read that answers nothing, so only the
    shape is judged."""
    for op in ops or []:
        got = check_op(lambda _q: [], customer, op)
        if got.get("shape"):
            return got["why"]
    return "" if ops else "No change to read back."


def check(read, customer, ops, names=(), floors=None) -> dict:
    """Every operation of one change. PRESENT when all are there, ABSENT
    only when every one reads absent (the request is all or nothing, so only
    then is a resend safe), MIXED when some are and some are not, else
    UNREADABLE."""
    if not ops:
        return _result(UNREADABLE, "No change to read back.")
    each = [check_op(read, customer, op, names, floors) for op in ops]
    states = {e["state"] for e in each}
    if states == {PRESENT}:
        return {"state": PRESENT, "why": each[0]["why"], "each": each}
    if MIXED in states:
        first = next(e for e in each if e["state"] == MIXED)
        return {"state": MIXED, "why": first["why"], "each": each}
    if UNREADABLE in states:
        first = next(e for e in each if e["state"] == UNREADABLE)
        return {"state": UNREADABLE, "why": first["why"], "each": each}
    if states == {ABSENT}:
        return {"state": ABSENT, "why": each[0]["why"], "each": each}
    return {"state": MIXED, "why": "Part of the change is in the account and part is not.", "each": each}


# ------------------------------------------------------------------ the rule

def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def _parse(value):
    try:
        t = dt.datetime.fromisoformat(str(value))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


FIX = {
    "refused": "Fix what Google said, then prepare the change again.",
    "absent": "Open the account in Google Ads to see what blocks the change, then prepare it again.",
    "mixed": "Open the account in Google Ads, compare it with the approved change, then prepare what is missing again.",
    "unreadable": "Reconnect the Google Ads sign in on Connections so the account can be read.",
    "september": "Turn writes back on for this client, then prepare the change again.",
    "late": "Open the account in Google Ads to see whether the change is there; if not, prepare it again.",
    "changed": "The approved change no longer matches what would be sent now. Prepare it again.",
    "account": "This client's Google Ads account changed since the send. Open the earlier account in Google Ads "
               "to check the change.",
    # Round 221 (slice 3a): Meta Manage status and name edits.
    "meta_refused": "Fix what Meta said, then prepare the change again.",
    "meta_absent": "Open the ad account in Meta Ads Manager to see what blocks the change, then prepare it again.",
    "meta_mixed": "Open the ad account in Meta Ads Manager: someone changed this since it was sent. Prepare the "
                  "change again only if it is still wanted.",
    "meta_late": "Open the ad account in Meta Ads Manager to see whether the change is there; if not, prepare it again.",
    # Round 222 (slice 3b): the scheduled pass for Meta Manage changes.
    "meta_unreadable": "Reconnect the Meta sign in on Connections so the ad account can be read.",
    "meta_account": "This client's Meta ad account changed since the send. Open the earlier ad account in Meta Ads "
                    "Manager to check the change.",
    # Round 223 (slice 3c): Customer Match uploads.
    "cm_refused": "Fix what Google said about the upload, then send the list again.",
    "cm_partial": "Google took only part of the upload. Fix what Google said, then send the list again.",
    "cm_lost": "Part of the upload got no answer from Google, so it cannot be confirmed. Send the list again; "
               "people already on the list are not added twice.",
    "cm_unanswered": "Open the list in Google Ads to see whether the upload is there; if not, send the list again.",
    "cm_unreadable": "Reconnect the Google sign in on Connections so the upload's answer can be read; if it is not "
                     "there, send the list again.",
}


def _fail(rec, reason, why, now):
    rec.update({"state": FAILED, "reason": reason, "why": str(why or "")[:300], "fix": FIX[reason],
                "failed_at": _iso(now)})
    return rec


def _apply(rec, basis, now):
    was_failed = rec.get("state") == FAILED
    rec.update({"state": APPLIED, "basis": basis, "applied_at": _iso(now)})
    for key in ("reason", "fix"):
        rec.pop(key, None)
    if was_failed:
        rec["recovered_at"] = _iso(now)
    return rec


def _read(rec, read, customer, ops, names, now, label, floors=None):
    got = check(read, customer, ops, names, floors)
    rec.setdefault("reads", []).append({"at": _iso(now), "label": label, "state": got["state"], "why": got["why"]})
    rec["reads"] = rec["reads"][-20:]
    # Round 1021 (Codex C1014-1): a create whose answer was lost has no name
    # until a read finds it. A read that proves the change there keeps the
    # name it found on the record, so the receipt names the new object (the
    # new paused ad's follow up reads it by that name). Only a PRESENT read
    # names anything: a MIXED one found something else, never this change.
    if got["state"] == PRESENT:
        kept = [str(n) for n in rec.get("names") or []]
        for op, one in zip(ops or [], got.get("each") or []):
            found = ((one or {}).get("observed") or {}).get("resource")
            if _creates([op]) and isinstance(found, str) and found and found not in kept:
                kept.append(found)
        rec["names"] = kept[:20]
    return got


def _creates(ops) -> bool:
    return any(isinstance(b, dict) and isinstance(b.get("create"), dict)
               for op in ops or [] if isinstance(op, dict) for b in op.values())


def _resend(rec, read, customer, ops, names, resend, claim, now, floors=None):
    """Step 2 and 3: called only after a read proved every operation absent.
    Review SR-212-2: the resend is claimed first through `claim`, which the
    caller makes atomic (a Firestore transaction or a precondition on the
    change's record), so a crash, a redelivered task or two overlapping
    passes can never send it twice. No claim, no resend."""
    if rec.get("resent"):
        return _fail(rec, "absent", "The change is still not in the account after it was sent again.", now)
    if resend is None or claim is None:
        return _fail(rec, "absent", "The account does not show the change.", now)
    try:
        claimed = bool(claim())
    except Exception:  # noqa: BLE001 - an unclaimed resend never runs
        claimed = False
    if not claimed:
        rec["state"] = PENDING
        rec["resend_claim"] = "held elsewhere"
        return rec
    rec["resent"] = True
    rec["resent_at"] = _iso(now)
    try:
        more = resend() or []
    except Refused as exc:
        return _fail(rec, exc.by if exc.by in ("september", "changed") else "refused",
                     exc.sentence or "Google refused the change.", now)
    except Exception as exc:  # noqa: BLE001 - the answer was lost again: the read says
        more = []
        rec["resend_answer"] = f"lost ({type(exc).__name__})"
    names = list(names or []) + [str(n) for n in more if n]
    rec["names"] = names[:20]
    got = _read(rec, read, customer, ops, names, now, "after resend", floors)
    if got["state"] == PRESENT:
        return _apply(rec, "read back after one resend", now)
    if got["state"] == UNREADABLE:
        rec["state"] = PENDING
        return rec
    return _fail(rec, "mixed" if got["state"] == MIXED else "absent",
                 "The change is still not in the account after it was sent again.", now)


def _may_resend_now(rec, ops, now) -> bool:
    """Review TR-212-1 and SR-212-4: a create is resent only once a read at
    least CREATE_WAIT after the first send still proves it absent, so a
    first request Google is still working on cannot land beside its resend.
    An update or a removal sets the same value twice, so it may go at once.
    Round 218 corrections: never after its window (_too_late)."""
    if _too_late(rec, ops, now):
        return False
    if not _creates(ops):
        return True
    sent = _parse(rec.get("sent_at"))
    return sent is not None and now - sent >= CREATE_WAIT


def _too_late(rec, ops, now) -> bool:
    """Past the resend window (or no known send time): a resend could
    overwrite what someone set since, so it never goes."""
    sent = _parse(rec.get("sent_at"))
    if sent is None:
        return True
    return now - sent > (CREATE_RESEND_WINDOW if _creates(ops) else UPDATE_RESEND_WINDOW)


LATE_WHY = ("The account does not show the change, and it is too long since it was sent to send it again safely: "
            "someone may have changed it since.")


def land(read, customer, ops, *, resend, claim, now, sent_at=None, names=(), floors=None) -> dict:
    """The rule, right after a send whose answer was lost (or not trusted).
    Returns the record to keep with the approval: state APPLIED, FAILED or
    PENDING, every read with its time, whether it was resent, and for a
    failure the one fix. `sent_at` is when the first send went out."""
    rec = {"state": PENDING, "resent": False, "fail_after": _iso(now + FAIL_AFTER), "names": list(names or [])[:20],
           "sent_at": _iso(sent_at or now)}
    got = _read(rec, read, customer, ops, names, now, "first", floors)
    if got["state"] == PRESENT:
        return _apply(rec, "read back", now)
    if got["state"] == MIXED:
        return _fail(rec, "mixed", got["why"], now)
    if got["state"] == ABSENT and _may_resend_now(rec, ops, now):
        return _resend(rec, read, customer, ops, names, resend, claim, now, floors)
    if got["state"] == ABSENT and _too_late(rec, ops, now):
        return _fail(rec, "late", LATE_WHY, now)
    return rec


def settle(rec, read, customer, ops, *, now, resend=None, claim=None, floors=None) -> dict:
    """The scheduled pass. PENDING: read again; there is APPLIED; proven
    absent is resent once (if not yet, once a create has waited, and only
    with a claimed resend) or FAILED; still unreadable past fail_after is
    FAILED. FAILED: read again, and a change that has since landed is
    APPLIED with recovered_at, so its recovery message goes out. APPLIED is
    final."""
    rec = dict(rec or {})
    state = rec.get("state")
    if state == APPLIED:
        return rec
    names = rec.get("names") or []
    got = _read(rec, read, customer, ops, names, now, "scheduled", floors)
    if got["state"] == PRESENT:
        return _apply(rec, "read back", now)
    if state == FAILED:
        return rec
    if got["state"] == MIXED:
        return _fail(rec, "mixed", got["why"], now)
    if got["state"] == ABSENT and not rec.get("resent") and _too_late(rec, ops, now):
        return _fail(rec, "late", LATE_WHY, now)
    if got["state"] == ABSENT and (rec.get("resent") or _may_resend_now(rec, ops, now)):
        rec = _resend(rec, read, customer, ops, names, resend, claim, now, floors)
        if rec.get("state") != PENDING:
            return rec
        # Recheck R212-1: a claim held elsewhere (say a pass that crashed
        # after claiming) must not leave the change PENDING for ever; the
        # six hour rule still turns it FAILED and alerted.
    limit = _parse(rec.get("fail_after"))
    if limit is not None and now >= limit:
        if got["state"] == ABSENT:
            return _fail(rec, "absent", "The account still does not show the change.", now)
        return _fail(rec, "unreadable", "The account could not confirm the change for six hours.", now)
    rec["state"] = PENDING
    return rec


def mark_allowed(rec) -> bool:
    """Only a change confirmed in the account becomes a chart mark."""
    return (rec or {}).get("state") == APPLIED


# ------------------------------------------------------------------ Meta (round 221, slice 3a)

META_FIELDS = ("status", "name", "daily_budget", "lifetime_budget", "end_time", "bid_amount", "bid_constraints")
# Round 370 (Meta 5 E2): the schedule fields are read only when the change
# carries them, and compared as Meta shows them (budgets as minor units, the
# end time as a UTC instant), through meta_manage.read_value.
META_SCHEDULE = ("daily_budget", "lifetime_budget", "end_time")
# Round 381 (Meta 5 F2): the bid fields the same way (the bid as minor units,
# bid_constraints on its roas_average_floor).
META_BID = ("bid_amount", "bid_constraints")


def _mm():
    try:
        import meta_manage as MM
    except ImportError:  # pragma: no cover
        from portal import meta_manage as MM
    return MM


def check_meta_node(call, account: str, entity_id: str, change: dict, before: dict) -> dict:
    """A Meta Manage edit, read on the object itself (Graph GET
    id,account_id,status,name, plus the budget and end time fields the
    change carries, round 370, and the bid fields, round 381). PRESENT when every changed field shows
    what was sent, ABSENT when every one still shows what it was before,
    MIXED when a field shows a third value (someone changed it since: never
    resent). An object outside `account` is UNREADABLE, so nothing is ever
    sent into another account; a read that raises is UNREADABLE."""
    try:
        account = _id(str(account or "").replace("act_", "", 1))
        entity_id = _id(entity_id)
        if not isinstance(change, dict) or not change or any(k not in META_FIELDS for k in change):
            raise ValueError("only a status, name, budget, end time or bid edit is read back")
        if not isinstance(before, dict) or any(k not in before for k in change):
            raise ValueError("no earlier value to compare")
    except ValueError as exc:
        out = _result(UNREADABLE, f"No read back for this change: {exc}.")
        out["shape"] = True
        return out
    try:
        extra = "".join("," + k for k in META_SCHEDULE + META_BID if k in change)
        obj = call("GET", entity_id, {"fields": "id,account_id,status,name" + extra}) or {}
    except Exception as exc:  # noqa: BLE001 - the scheduled readback reads again
        return _result(UNREADABLE, f"Meta could not be read just now ({type(exc).__name__}).")
    if not isinstance(obj, dict) or str(obj.get("id") or "") != entity_id:
        return _result(UNREADABLE, "Meta did not return this object.", id=entity_id)
    if str(obj.get("account_id") or "").replace("act_", "", 1) != account:
        return _result(UNREADABLE, "Meta shows this object in another ad account, so nothing is sent to it.",
                       id=entity_id)
    seen = {k: obj.get(k) for k in change}
    same = _mm().same_value
    if all(same(k, seen[k], change[k]) for k in change):
        return _result(PRESENT, "Meta shows the change on the object.", id=entity_id, **seen)
    if all(same(k, seen[k], before[k]) for k in change):
        return _result(ABSENT, "Meta still shows the object as it was before the change.", id=entity_id, **seen)
    return _result(MIXED, "Meta shows a value that is neither what was sent nor what was there before: "
                          "someone changed it since.", id=entity_id, **seen)


def _meta_read(rec, read, now, label):
    try:
        got = read()
    except Exception as exc:  # noqa: BLE001 - a read that cannot tell
        got = _result(UNREADABLE, f"Meta could not be read just now ({type(exc).__name__}).")
    rec.setdefault("reads", []).append({"at": _iso(now), "label": label, "state": got["state"], "why": got["why"]})
    rec["reads"] = rec["reads"][-20:]
    return got


def land_meta(read, *, resend, claim, now, sent_at, refused: str = "") -> dict:
    """The rule for a Meta node edit whose answer was lost. `read()` returns
    check_meta_node's result; `resend()` sends the same edit again (raises
    Refused when Meta answered no, anything else is a lost answer);
    `claim()` is atomic and True for exactly one caller. `refused` is Meta's
    sentence when the first send itself was refused: then nothing is resent.
    An edit sets the same value twice, so it may be resent at once, but only
    within UPDATE_RESEND_WINDOW of `sent_at`."""
    rec = {"state": PENDING, "resent": False, "fail_after": _iso(now + FAIL_AFTER), "names": [],
           "sent_at": _iso(sent_at or now)}
    got = _meta_read(rec, read, now, "first")
    if refused:
        # Round 222: kept, so the scheduled pass never calls a refused send
        # APPLIED when a later read shows the value.
        rec["first_refused"] = str(refused)[:300]
    if refused:
        # Review R221-1: Meta refused this send, so the value the account
        # shows was not set by it. Never APPLIED, never resent.
        extra = " The account already shows that value, but not from this change." if got["state"] == PRESENT else ""
        return _fail(rec, "meta_refused", refused + extra, now)
    if got["state"] == PRESENT:
        return _apply(rec, "read back", now)
    if got["state"] == MIXED:
        return _fail(rec, "meta_mixed", got["why"], now)
    if got["state"] != ABSENT:
        return rec
    if refused:
        return _fail(rec, "meta_refused", refused, now)
    sent = _parse(rec["sent_at"])
    if sent is None or now - sent > UPDATE_RESEND_WINDOW:
        return _fail(rec, "meta_late", LATE_WHY, now)
    if resend is None or claim is None:
        return _fail(rec, "meta_absent", got["why"], now)
    return _meta_resend(rec, read, resend, claim, now)


def _meta_resend(rec, read, resend, claim, now) -> dict:
    """Called only after a read proved the edit absent, inside its window.
    The claim is atomic and once ever per plan and object, shared by the
    request and the scheduled pass, so the edit is resent at most once."""
    try:
        claimed = claim() is True
    except Exception:  # noqa: BLE001 - an unclaimed resend never runs
        claimed = False
    if not claimed:
        rec["resend_claim"] = "held elsewhere"
        return rec
    rec["resent"] = True
    rec["resent_at"] = _iso(now)
    try:
        resend()
    except RetryProhibited as exc:
        # Nothing went out: the record stays PENDING, never resent, and the
        # first send is read until its fail_after.
        rec["resent"] = False
        rec.pop("resent_at", None)
        rec["retry_prohibited"] = exc.sentence or "Not sent again."
        rec["retry_prohibited_at"] = _iso(now)
        return rec
    except Refused as exc:
        reason = "september" if exc.by == "september" else "meta_refused"
        return _fail(rec, reason, exc.sentence or "Meta refused the change.", now)
    except Exception as exc:  # noqa: BLE001 - the answer was lost again: the read says
        rec["resend_answer"] = f"lost ({type(exc).__name__})"
    got = _meta_read(rec, read, now, "after resend")
    if got["state"] == PRESENT:
        return _apply(rec, "read back after one resend", now)
    if got["state"] == UNREADABLE:
        return rec
    if got["state"] == ABSENT and rec.get("resend_answer"):
        # Review R221-2: the resend's own answer was lost, so Meta may still
        # be working on it. Only an acknowledged resend that still reads as
        # before is FAILED; this one waits for the scheduled readback.
        return rec
    if got["state"] == MIXED:
        return _fail(rec, "meta_mixed", got["why"], now)
    return _fail(rec, "meta_absent", "Meta still does not show the change after it was sent again.", now)


# Round 222 (slice 3b): a FAILED Meta edit is watched for a late landing only
# when it may still land from this send. A refusal (Meta's or ours), someone
# else's value, or another account is final: a later read showing the value
# would not be this change.
META_WATCH_REASONS = ("meta_absent", "meta_late", "meta_unreadable")
# A resend whose own answer was lost is given this long before a read that
# still shows the old value fails it (Meta may still be working on it).
META_RESEND_WAIT = dt.timedelta(minutes=15)
META_REFUSED_PRESENT = " The account already shows that value, but not from this change."


def settle_meta(rec, read, *, now, resend=None, claim=None) -> dict:
    """The scheduled pass for a Meta node edit. PENDING: read again; there is
    APPLIED; proven absent inside its window and never resent is resent once
    (claimed); absent after a resend, or past its window, is FAILED; a third
    value is FAILED; unreadable past fail_after is FAILED. A first send Meta
    refused is FAILED as refused, never APPLIED. FAILED with a watch reason:
    read again, and one that has since landed is APPLIED with recovered_at.
    Other FAILED and APPLIED records are final and never read."""
    rec = dict(rec or {})
    state = rec.get("state")
    if state == APPLIED or (state == FAILED and rec.get("reason") not in META_WATCH_REASONS):
        return rec
    got = _meta_read(rec, read, now, "scheduled")
    if state == FAILED:
        if got["state"] == PRESENT:
            return _apply(rec, "read back", now)
        return rec
    refused = rec.get("first_refused")
    if refused:
        return _fail(rec, "meta_refused", str(refused) + (META_REFUSED_PRESENT if got["state"] == PRESENT else ""),
                     now)
    if got["state"] == PRESENT:
        return _apply(rec, "read back", now)
    if got["state"] == MIXED:
        return _fail(rec, "meta_mixed", got["why"], now)
    if got["state"] == ABSENT:
        if rec.get("resent"):
            resent = _parse(rec.get("resent_at"))
            if not (rec.get("resend_answer") and resent is not None and now - resent < META_RESEND_WAIT):
                return _fail(rec, "meta_absent", "Meta still does not show the change after it was sent again.",
                             now)
        elif not rec.get("retry_prohibited"):
            # Round 375 (Codex C370-2): a resend our checks stopped is never
            # tried again; the first send waits for fail_after (below).
            sent = _parse(rec.get("sent_at"))
            if sent is None or now < sent or now - sent > UPDATE_RESEND_WINDOW:
                # A send time in the future (clocks that disagree) is never
                # taken as inside the window: no resend.
                return _fail(rec, "meta_late", LATE_WHY, now)
            if resend is None or claim is None:
                return _fail(rec, "meta_absent", got["why"], now)
            rec = _meta_resend(rec, read, resend, claim, now)
            if rec.get("state") != PENDING:
                return rec
    limit = _parse(rec.get("fail_after"))
    if limit is not None and now >= limit:
        if got["state"] == ABSENT:
            return _fail(rec, "meta_absent", "Meta still does not show the change.", now)
        return _fail(rec, "meta_unreadable", "Meta could not confirm the change for six hours.", now)
    rec["state"] = PENDING
    return rec


# ------------------------------------------------------------------ Customer Match (round 223, slice 3c)

# Google says an upload can take up to 24 hours to process. A delivery with
# no final answer after twice that is FAILED and told.
CM_FAIL_AFTER = dt.timedelta(hours=48)


def land_list(delivery: dict, now, *, unreadable: bool = False) -> dict:
    """The land record of one Customer Match delivery (an upload of one or
    more batches), read from Google's own answer for each request
    (requestStatus) as the list record holds it. Never resent here: an
    upload Google refused, partly took, or left unanswered is FAILED with
    the fix, and only a person sends the list again. `unreadable` says this
    refresh could not read any of Google's answers (a sign in that no
    longer works), so a deadline then names the reconnect fix.

      a batch refused, or whose answer was lost (send time)   FAILED, final
      every request SUCCESS                                   APPLIED
      any FAILURE, or PARTIAL_SUCCESS                         FAILED, final
      no final answer 48 hours after the send                 FAILED; APPLIED
                                                              with recovered_at
                                                              if Google later
                                                              accepts it
      otherwise                                               PENDING
    """
    d = delivery or {}
    prev = dict(d.get("land") or {})
    at = _parse(d.get("at")) or now
    if not prev.get("state"):
        prev = {"state": PENDING, "resent": False, "names": [], "sent_at": _iso(at),
                "fail_after": _iso(at + CM_FAIL_AFTER)}
    state = prev.get("state")
    if state == APPLIED:
        return prev
    if state == FAILED and prev.get("reason") not in CM_WAITING:
        return prev
    refused = d.get("refused") or {}
    if refused.get("count"):
        return _fail(prev, "cm_refused", str(refused.get("why") or "Google refused part of the upload.")[:300], now)
    if int(d.get("lost") or 0):
        lost, went = int(d["lost"]), len(d.get("request_ids") or [])
        unsent = int(d.get("unsent") or 0)
        return _fail(prev, "cm_lost", f"{lost} of {lost + went} parts of the upload got no answer from Google"
                     + (f", and {unsent} more were not sent." if unsent else "."), now)
    got = str(d.get("state") or "sent")
    if got == "accepted":
        return _apply(prev, "read back: Google accepted every request", now)
    if got == "failed":
        return _fail(prev, "cm_refused", "Google answered that it could not process the upload.", now)
    if got == "partial":
        return _fail(prev, "cm_partial", "Google answered that it took only part of the upload.", now)
    if state == FAILED:
        return prev
    limit = _parse(prev.get("fail_after"))
    if limit is not None and now >= limit:
        if unreadable:
            return _fail(prev, "cm_unreadable", "Google's answer for the upload could not be read for 48 hours.", now)
        return _fail(prev, "cm_unanswered", "Google gave no final answer for the upload in 48 hours.", now)
    prev["state"] = PENDING
    return prev


# A FAILED delivery that Google may still answer: read again, and APPLIED
# with recovered_at when it accepts; a FAILURE or partial answer replaces the
# reason (the same alert id keeps it to one alert).
CM_WAITING = ("cm_unanswered", "cm_unreadable")


CM_WATCH_FOR = dt.timedelta(days=7)


def list_final(delivery: dict, now=None) -> bool:
    """Nothing more to read or tell for this delivery: settled and told, an
    upload from before the rule (never alerted), or a FAILED one Google has
    not answered for seven days after it failed."""
    rec = (delivery or {}).get("land") or {}
    if rec.get("legacy") and rec.get("state") in (APPLIED, FAILED):
        return True
    failed = _parse(rec.get("failed_at"))
    if (rec.get("state") == FAILED and rec.get("alerted") and now is not None and failed is not None
            and now - failed > CM_WATCH_FOR):
        return True
    if rec.get("state") == APPLIED:
        return not rec.get("recovered_at") or bool(rec.get("recovery_told")) or not rec.get("alerted")
    if rec.get("state") == FAILED:
        return rec.get("reason") not in CM_WAITING and (bool(rec.get("alerted")) or bool(rec.get("legacy")))
    return False


# ------------------------------------------------------------------ alerts

OUTBOX = "write_alerts"


def alert_id(slug: str, run_id: str) -> str:
    """Review SR-212-6: one id per client and run, from a hash, so two run
    ids can never share an alert and nothing in the id is free text."""
    import hashlib
    return hashlib.sha256(f"{slug}\x00{run_id}".encode()).hexdigest()[:32]


def alert_docs(rec, *, slug: str, run_id: str, what: str) -> list:
    """The alert documents this record calls for: one while it is FAILED
    (keyed by client and run, so a second FAILED pass never sends a second
    alert), and one recovery message once a change whose failure alert went
    out lands. Agency only: `what` names the change, never a person or a
    customer list."""
    if not run_id or not slug:
        return []
    base = alert_id(slug, run_id)
    out = []
    if rec.get("state") == FAILED:
        out.append({"id": f"{base}.failed", "kind": "write_failed", "client": slug, "run_id": str(run_id)[:120],
                    "what": str(what)[:200], "why": str(rec.get("why") or "")[:300],
                    "fix": rec.get("fix") or FIX["absent"], "at": rec.get("failed_at")})
    if rec.get("recovered_at") and rec.get("alerted"):
        out.append({"id": f"{base}.recovered", "kind": "write_recovered", "client": slug, "run_id": str(run_id)[:120],
                    "what": str(what)[:200], "why": "The change is now in the account.",
                    "thread": f"{base}.failed", "at": rec.get("recovered_at")})
    return out


def _exists_error(exc) -> bool:
    return type(exc).__name__ in ("AlreadyExists", "Exists", "Conflict") or getattr(exc, "code", None) == 409


def queue_alerts(db, rec, *, slug: str, run_id: str, what: str) -> int:
    """Writes each alert once (Firestore create refuses an id that exists)
    and notes on `rec` that the failure alert is out (rec["alerted"]), so the
    caller saves it and a recovery follows only a failure that was told.
    Returns how many were new. Review SR-212-5: only "already exists" is
    swallowed; any other error raises, so a lost alert is never silent.
    Delivery is the silent failure alerts' job (decisions rank 3)."""
    new = 0
    for doc in alert_docs(rec, slug=slug, run_id=run_id, what=what):
        ref = db.collection(OUTBOX).document(doc["id"])
        try:
            ref.create(doc)
            new += 1
        except Exception as exc:  # noqa: BLE001
            if not _exists_error(exc):
                raise
        if doc["kind"] == "write_failed":
            rec["alerted"] = True
    return new
