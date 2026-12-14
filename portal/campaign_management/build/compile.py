"""Round 805 (campaign management survey, round 7 part 2): compile a version 1 build document into
Google Ads mutate operations, campaign management's own writer side.

    compile_document(doc) -> {"customer_id": "<10 digits>", "operations": [...]}

The operations are plain dicts in exactly the shape the estimator's push.build_operations and
push.merge_campaigns make (keyed as JSON and protobuf ParseDict expect, so AdGroup and SharedSet carry
`type`), in the same order, with temporary resource names numbered from -1 across the whole request:

    for each campaign, in document order:
      budget (STANDARD, not shared), campaign (PAUSED, SEARCH, Google Search only, presence targeting),
      radius, then location ids, then excluded location ids, then the language,
      for each ad group: the ad group (PAUSED, cpc bid when the document gives one), its keywords
        (ENABLED), after the first ad group's keywords the campaign's shared negative lists (list,
        its negatives, the link to the campaign), then the group's responsive search ads (PAUSED,
        one to three, in document order; round 1047),
      then the campaign's own negatives.

The document keeps shared lists on the campaign, not on an ad group, so in a campaign with several
ad groups every list follows the first ad group's keywords (the estimator puts each list after its
own group's keywords). A list is attached to its campaign either way.

A document `document.check` blocks is refused with ValueError in plain words; nothing is guessed.
Round 805 corrections: the compile reads a plain JSON copy of the document, the same copy it checks,
so what was checked is what is compiled. An ad group with no bid of its own (absent or null) takes the
campaign's bid. A budget name is the campaign name and " budget", the campaign name cut so the whole
stays within 255 characters (the estimator has no shortening rule; its preflight blocks a budget name
over 255 instead).
Pure, standard library only. It imports nothing from lms_estimate or the host and sends nothing.
"""
from . import document as _document

BUDGET_SUFFIX = " budget"
LANGUAGE_IDS = {"en": 1000, "es": 1003}
BID_FIELDS = {"MAXIMIZE_CLICKS": "target_spend", "MANUAL_CPC": "manual_cpc"}
NETWORK_SETTINGS = {
    "target_google_search": True,
    "target_search_network": False,
    "target_content_network": False,
    "target_partner_search_network": False,
}
ALLOWED_OPERATIONS = frozenset({
    "campaign_budget_operation", "campaign_operation", "campaign_criterion_operation", "ad_group_operation",
    "ad_group_criterion_operation", "shared_set_operation", "shared_criterion_operation",
    "campaign_shared_set_operation", "ad_group_ad_operation",
})


def compile_document(doc):
    """The mutate operations for a ready build document (see the module text). Raises ValueError when
    `check` blocks the document."""
    doc = _document.plain_copy(doc)   # raises ValueError in plain words
    blocked = [f for f in _document.check(doc) if f.get("level") == "block"]
    if blocked:
        first = blocked[0]
        more = f" ({len(blocked) - 1} more)" if len(blocked) > 1 else ""
        raise ValueError(f"The build document is not ready to compile: {first['where']}: {first['message']}{more}.")
    cid = doc["account"]["customer_id"]
    lang = LANGUAGE_IDS[doc["language"]["target"]]
    ids = iter(range(-1, -10**9, -1))

    def ref(kind):
        return f"customers/{cid}/{kind}/{next(ids)}"

    ops = []
    for camp in doc["campaigns"]:
        ops += _campaign(camp, lang, ref)
    for op in ops:
        for kind in op:
            if kind not in ALLOWED_OPERATIONS:   # a bug, never input
                raise ValueError(f"The compile made an operation of a kind it may not send ({kind}).")
    return {"customer_id": cid, "operations": ops}


def _budget_name(name):
    """The campaign name and " budget", within the 255 character name limit: a longer campaign name is
    cut (trailing spaces dropped) before the suffix. Not the estimator's rule (it has none)."""
    room = _document.NAME_MAX - len(BUDGET_SUFFIX)
    return (name if len(name) <= room else name[:room].rstrip()) + BUDGET_SUFFIX


def _kw(k):
    return {"text": k["text"], "match_type": k["match"]}


def _campaign(camp, lang, ref):
    ops = []
    name = camp["name"]
    budget_rn = ref("campaignBudgets")
    ops.append({"campaign_budget_operation": {"create": {
        "resource_name": budget_rn,
        "name": _budget_name(name),
        "amount_micros": camp["budget"]["daily_micros"],
        "delivery_method": "STANDARD",
        "explicitly_shared": False,
    }}})
    bidding = camp["bidding"]
    campaign_rn = ref("campaigns")
    ops.append({"campaign_operation": {"create": {
        "resource_name": campaign_rn,
        "name": name,
        "status": "PAUSED",
        "advertising_channel_type": "SEARCH",
        "campaign_budget": budget_rn,
        "network_settings": dict(NETWORK_SETTINGS),
        BID_FIELDS[bidding["strategy"]]: {},
        "geo_target_type_setting": {
            "positive_geo_target_type": "PRESENCE",
            "negative_geo_target_type": "PRESENCE",
        },
        "contains_eu_political_advertising": "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING",
    }}})

    lo = camp["locations"]
    r = lo.get("radius")
    if r is not None:
        ops.append({"campaign_criterion_operation": {"create": {
            "campaign": campaign_rn,
            "proximity": {
                "geo_point": {
                    "latitude_in_micro_degrees": r["latitude_micro"],
                    "longitude_in_micro_degrees": r["longitude_micro"],
                },
                "radius": float(r["radius"]),
                "radius_units": r["units"],
            },
        }}})
    for gid in lo["ids"]:
        ops.append({"campaign_criterion_operation": {"create": {
            "campaign": campaign_rn, "location": {"geo_target_constant": f"geoTargetConstants/{int(gid)}"},
        }}})
    for gid in lo["excluded_ids"]:
        ops.append({"campaign_criterion_operation": {"create": {
            "campaign": campaign_rn, "negative": True,
            "location": {"geo_target_constant": f"geoTargetConstants/{int(gid)}"},
        }}})
    ops.append({"campaign_criterion_operation": {"create": {
        "campaign": campaign_rn, "language": {"language_constant": f"languageConstants/{lang}"},
    }}})

    campaign_bid = bidding.get("cpc_bid_micros")
    for gi, g in enumerate(camp["ad_groups"]):
        ag_rn = ref("adGroups")
        ag = {"resource_name": ag_rn, "name": g["name"], "status": "PAUSED", "type": "SEARCH_STANDARD",
              "campaign": campaign_rn}
        bid = g.get("cpc_bid_micros")
        if bid is None:   # review T2: absent or null, the group takes the campaign's bid
            bid = campaign_bid
        if bid is not None:
            ag["cpc_bid_micros"] = bid
        ops.append({"ad_group_operation": {"create": ag}})
        for k in g["keywords"]:
            ops.append({"ad_group_criterion_operation": {"create": {
                "ad_group": ag_rn, "status": "ENABLED", "keyword": _kw(k),
            }}})
        if gi == 0:
            for sl in camp["negatives"]["shared_lists"]:
                ss_rn = ref("sharedSets")
                ops.append({"shared_set_operation": {"create": {
                    "resource_name": ss_rn, "name": sl["name"], "type": "NEGATIVE_KEYWORDS",
                }}})
                for k in sl["keywords"]:
                    ops.append({"shared_criterion_operation": {"create": {"shared_set": ss_rn, "keyword": _kw(k)}}})
                ops.append({"campaign_shared_set_operation": {"create": {"campaign": campaign_rn, "shared_set": ss_rn}}})
        for ad in g["ads"]:   # Round 1047: up to three responsive search ads per ad group, in order
            ops.append({"ad_group_ad_operation": {"create": {"ad_group": ag_rn, "status": "PAUSED", "ad": {
                "final_urls": [ad["final_url"]],
                "responsive_search_ad": {
                    "headlines": [{"text": h} for h in ad["headlines"]],
                    "descriptions": [{"text": d} for d in ad["descriptions"]],
                    "path1": ad["path1"],
                    "path2": ad["path2"],
                },
            }}}})

    for k in camp["negatives"]["keywords"]:
        ops.append({"campaign_criterion_operation": {"create": {
            "campaign": campaign_rn, "negative": True, "keyword": _kw(k),
        }}})
    return ops
