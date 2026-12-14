"""Search campaign builder: the complete one, 2026-09-10 (round 6).

The Studio integration notes named this module's absence directly: "Complete
the Search operation builder: budget, paused campaign, account-compatible
bidding, campaign criteria, paused ad group, explicit keyword criteria and
responsive search ad." This is that module, shaped exactly like pmax.py so a
reviewer who has read one has read both: a pure build_operations anyone can
test without credentials, and a guarded, audited create() that actually sends.

One atomic mutate, temp negative ids, either the whole campaign exists or
none of it does.

On statuses: the campaign and the ad group are created PAUSED explicitly and
guards.assert_created_paused proves it. Keyword criteria and the ad itself
carry NO status field. Google defaults them to enabled, and that is correct
here: an enabled keyword inside a paused campaign cannot serve, and pausing
every keyword individually would turn the human activation step from "enable
the campaign and its ad group after review" into un-pausing hundreds of rows
one by one, which nobody would do and which therefore would not be a review
step, it would be an abandonment step. The serving gate is the campaign; the
guard proves no operation in the batch explicitly asks to serve.
"""

from __future__ import annotations

import json

from .. import config
from . import guards
from .guards import WriteRefused, WriteRequest

try:  # portal package vs bare module, same as elsewhere
    from portal import geo_targeting
except ImportError:  # pragma: no cover - path shim
    import geo_targeting

GADS_BASE = "https://googleads.googleapis.com"

TMP_BUDGET = -1
TMP_CAMPAIGN = -2
TMP_AD_GROUP = -3
TMP_CUSTOM_GOAL = -900   # far from the ad group temps (-3, -4, ...)

MATCH_TYPES = {"EXACT", "PHRASE", "BROAD"}

# Round 37, from the Google Ads Search getting-started and AI Max guides,
# read in full.
#
# Pinning: ServedAssetFieldType. An unpinned asset rotates, which is what
# Google wants; a pinned one always fills that slot. The docs are explicit
# that pinning is optional, so "" is a real value here and the default.
PIN_FIELDS = {"", "HEADLINE_1", "HEADLINE_2", "HEADLINE_3",
              "DESCRIPTION_1", "DESCRIPTION_2"}
# Responsive search ad shape. Not on the getting-started page, which only
# shows a three headline sample; these are Google's published RSA limits
# and the studio has enforced them since round 6.
RSA = {"headlines": (3, 15, 30), "descriptions": (2, 4, 90)}
PATH_CHARS = 15
# AI Max asset automation. Same enum family as Performance Max, two of the
# types apply to Search.
AI_MAX_AUTOMATIONS = {
    "textCustomization": "TEXT_ASSET_AUTOMATION",
    "finalUrlExpansion": "FINAL_URL_EXPANSION_TEXT_ASSET_AUTOMATION",
}
TEXT_EXCLUSION_MAX, TEXT_EXCLUSION_CHARS = 25, 30
MESSAGING_RESTRICTION_MAX, MESSAGING_RESTRICTION_CHARS = 40, 300
# A user list on a Search ad group. TARGETING restricts who can see the
# ads; OBSERVATION only reports and lets you bid differently. Google's own
# remarketing overview calls observation "monitor ... without restricting
# your reach", and a builder that silently chose targeting would collapse
# a new campaign's reach to a list of a few thousand people. So observation
# is the default and targeting is a choice somebody makes on purpose.
AUDIENCE_MODES = {"OBSERVATION", "TARGETING"}


class SearchError(Exception):
    pass


def _rn(customer_id: str, kind: str, ident) -> str:
    return f"customers/{customer_id}/{kind}/{ident}"


def _rsa(headlines, descriptions, path1="", path2="") -> dict:
    """The responsive search ad, with pins where a pin was asked for.

    An unpinned asset is sent with no pinnedField at all rather than an
    empty one, because Google reads an empty enum as a value and rotation
    is the behaviour we want by default."""
    def asset(entry):
        if isinstance(entry, dict):
            out = {"text": str(entry.get("text") or "").strip()}
            pin = str(entry.get("pinnedField") or "")
            if pin:
                out["pinnedField"] = pin
            return out
        return {"text": str(entry).strip()}
    ad = {"headlines": [asset(t) for t in headlines],
          "descriptions": [asset(t) for t in descriptions]}
    if path1:
        ad["path1"] = str(path1).strip()
    if path2:
        ad["path2"] = str(path2).strip()
    return ad


def build_operations(customer_id: str, *, name: str, group_name: str = "",
                     budget_micros: int, final_url: str,
                     budget_type: str = "DAILY",
                     goal_mode: str = "ACCOUNT_DEFAULT",
                     conversion_actions: list | None = None,
                     standard_goals: list | None = None,
                     headlines: list | None = None,
                     descriptions: list | None = None,
                     keywords: list | None = None, bidding: dict,
                     groups: list | None = None,
                     start_date: str = "", end_date: str = "",
                     location_id: str = "", language_id: str = "",
                     locations: list | None = None,
                     excluded_locations: list | None = None,
                     geo_target_type: str = "PRESENCE",
                     proximities: list | None = None,
                     negative_keywords: list | None = None,
                     group_negative_keywords: list | None = None,
                     path1: str = "", path2: str = "",
                     group_cpc_bid_micros: int | None = None,
                     user_lists: list | None = None,
                     audience_mode: str = "OBSERVATION",
                     ai_max: dict | None = None) -> list[dict]:
    """Assemble the full operation list. Pure function: no network, no auth.

    keywords is a list of {"text": str, "matchType": "EXACT|PHRASE|BROAD"}.
    bidding as in pmax.build_operations. Dates are YYYY-MM-DD in the account's
    timezone; location_id/language_id are full constant resource names.
    """
    def _geo_require(cond, message=""):
        if not cond:
            raise SearchError(message or "Invalid location targeting.")

    def check_keywords(entries, where):
        for k in entries or ():
            if not isinstance(k, dict) or not str(k.get("text") or "").strip():
                raise SearchError(f"Every {where} keyword needs text.")
            if k.get("matchType") not in MATCH_TYPES:
                raise SearchError(f"Unknown match type {k.get('matchType')!r}. "
                                  "EXACT, PHRASE or BROAD, spelled out, always.")

    # One campaign, one or more ad groups. A legacy caller passes the flat
    # group_name/headlines/descriptions/keywords for a single group; the
    # studio passes groups=[{name, headlines, descriptions, keywords, ...}].
    # Either way it is a list of ad group dicts from here on, and every ad
    # group is validated before a single operation is emitted so the batch
    # never half-forms.
    if groups is None:
        groups = [{"name": group_name, "headlines": headlines,
                   "descriptions": descriptions, "keywords": keywords,
                   "path1": path1, "path2": path2,
                   "group_negative_keywords": group_negative_keywords,
                   "group_cpc_bid_micros": group_cpc_bid_micros,
                   "user_lists": user_lists}]
    if not isinstance(groups, list) or not groups:
        raise SearchError("A Search campaign needs at least one ad group.")

    check_keywords(negative_keywords, "campaign negative")

    def check_text(values, kind):
        low, high, chars = RSA[kind]
        clean = [t for t in values if str(t.get("text") if isinstance(t, dict) else t).strip()]
        if not low <= len(clean) <= high:
            raise SearchError(f"A responsive search ad needs {low} to {high} {kind}.")
        for entry in clean:
            text = str(entry.get("text") if isinstance(entry, dict) else entry)
            if len(text.strip()) > chars:
                raise SearchError(f"A {kind[:-1]} is over {chars} characters: "
                                  f"{text.strip()[:40]}…")
            pin = str((entry.get("pinnedField") if isinstance(entry, dict) else "") or "")
            if pin not in PIN_FIELDS:
                raise SearchError(f"Unknown pin {pin!r}.")
            if pin and not pin.startswith(kind[:-1].upper()):
                raise SearchError(f"A {kind[:-1]} cannot be pinned to {pin}.")
        return clean

    def norm_group(g):
        gname = str(g.get("name") or "").strip()
        if not gname:
            raise SearchError("Every ad group needs a name.")
        gkw = g.get("keywords") or []
        check_keywords(gkw, "keyword")
        if not gkw:
            raise SearchError(f'Ad group "{gname}" needs at least one keyword.')
        check_keywords(g.get("group_negative_keywords"), "ad group negative")
        gp1, gp2 = str(g.get("path1") or "").strip(), str(g.get("path2") or "").strip()
        for label, value in (("path1", gp1), ("path2", gp2)):
            if value and len(value) > PATH_CHARS:
                raise SearchError(f"{label} is over {PATH_CHARS} characters.")
        if gp2 and not gp1:
            raise SearchError("A second display path needs a first one.")
        return {"name": gname,
                "headlines": check_text(g.get("headlines") or [], "headlines"),
                "descriptions": check_text(g.get("descriptions") or [], "descriptions"),
                "keywords": gkw, "path1": gp1, "path2": gp2,
                "group_negative_keywords": g.get("group_negative_keywords") or [],
                "group_cpc_bid_micros": g.get("group_cpc_bid_micros"),
                "user_lists": g.get("user_lists") or []}

    norm_groups = [norm_group(g) for g in groups]
    if audience_mode not in AUDIENCE_MODES:
        raise SearchError("Audience mode is OBSERVATION or TARGETING.")
    any_user_lists = any(g["user_lists"] for g in norm_groups)

    ops: list[dict] = []

    # 1. Budget. Round 47: a daily budget (an average per day, no dates
    #    required) or a total campaign budget (spent over a fixed window, so
    #    period CUSTOM_PERIOD and the campaign carries a start and end date).
    #    A total budget cannot be shared, per Google. Never shared either way,
    #    same reasoning as PMax: changing it later can never move another
    #    campaign's spend. Budget type cannot change after creation.
    budget = {
        "resourceName": _rn(customer_id, "campaignBudgets", TMP_BUDGET),
        "name": f"{name} budget",
        "deliveryMethod": "STANDARD",
        "explicitlyShared": False,
    }
    if budget_type == "TOTAL":
        budget["totalAmountMicros"] = int(budget_micros)
        budget["period"] = "CUSTOM_PERIOD"
    else:
        budget["amountMicros"] = int(budget_micros)
        budget["period"] = "DAILY"
    ops.append({"campaignBudgetOperation": {"create": budget}})

    # 2. Campaign. PAUSED, Google Search only. Search partners and the
    #    display network are opt-ins a human makes looking at results, not
    #    defaults a builder writes: partner and display placements are where
    #    a new Search campaign's budget quietly leaks.
    campaign = {
        "resourceName": _rn(customer_id, "campaigns", TMP_CAMPAIGN),
        "name": name,
        "status": "PAUSED",
        "advertisingChannelType": "SEARCH",
        "campaignBudget": _rn(customer_id, "campaignBudgets", TMP_BUDGET),
        # Google requires this self declaration on every new campaign since
        # 2025-09-03; creation without it fails with FieldError.REQUIRED
        # (round 6b, from Codex's review). September does not sell or place
        # political advertising, and this system refuses to be the tool that
        # does: the declaration is fixed, not a plan field a caller can flip.
        "containsEuPoliticalAdvertising": "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING",
        "networkSettings": {
            "targetGoogleSearch": True,
            "targetSearchNetwork": False,
            "targetContentNetwork": False,
            "targetPartnerSearchNetwork": False,
        },
    }
    # Round 6c, proven by Codex against the live endpoint: v23 REMOVED the
    # date-only campaign fields; v25 knows startDateTime/endDateTime,
    # "yyyy-MM-dd HH:mm:ss" in the customer's timezone. The plan still
    # speaks in account days, so a day becomes its bounds: a start is the
    # day's first second, an end its last. A start of "today" is best sent
    # as no start at all (Google's default is now), which the caller does
    # by passing start_date="".
    if start_date:
        campaign["startDateTime"] = f"{start_date} 00:00:00"
    if end_date:
        campaign["endDateTime"] = f"{end_date} 23:59:59"
    # Location targeting, the full doc, shared with the Performance Max
    # builder (portal/geo_targeting.py): many positive locations, exclusions,
    # proximity, and the presence choice. The Search writer already takes
    # full geo target constant resource names, so resolve is the identity.
    geo_spec = {
        "geoTargetType": geo_target_type,
        "locations": [str(x) for x in (locations or [])],
        "locationId": location_id,
        "excludedLocations": [str(x) for x in (excluded_locations or [])],
        "proximities": proximities or [],
    }
    type_setting, geo_ops = geo_targeting.build(
        geo_spec, rn=lambda kind, temp: _rn(customer_id, kind, temp),
        resolve=lambda x: geo_targeting.resolve_geo_id(
            x, catalog_items=[], require=_geo_require),
        require=_geo_require, campaign_temp=TMP_CAMPAIGN)
    if (geo_targeting.positive_locations(geo_spec) or geo_spec["proximities"]
            or geo_spec["excludedLocations"]):
        campaign["geoTargetTypeSetting"] = type_setting
    if any_user_lists and audience_mode == "OBSERVATION":
        # Observation is a CAMPAIGN setting, not a property of the
        # criterion: bid_only on the AUDIENCE dimension is what stops a
        # user list from restricting who can see the ads. Without it a
        # single attached list turns a new Search campaign into a
        # campaign that reaches only that list, which is the quietest
        # way to make a launch look like a failure.
        campaign["targetingSetting"] = {"targetRestrictions": [
            {"targetingDimension": "AUDIENCE", "bidOnly": True}]}
    settings = ai_max or {}
    if settings.get("enabled"):
        campaign["aiMaxSetting"] = {"enableAiMax": True}
        automations = settings.get("automation") or {}
        chosen = [{"assetAutomationType": enum,
                   "assetAutomationStatus": "OPTED_IN" if automations.get(key) else "OPTED_OUT"}
                  for key, enum in AI_MAX_AUTOMATIONS.items() if key in automations]
        if chosen:
            campaign["assetAutomationSettings"] = chosen
        exclusions = [str(t).strip() for t in (settings.get("termExclusions") or []) if str(t).strip()]
        if len(exclusions) > TEXT_EXCLUSION_MAX:
            raise SearchError(f"At most {TEXT_EXCLUSION_MAX} term exclusions.")
        if any(len(t) > TEXT_EXCLUSION_CHARS for t in exclusions):
            raise SearchError(f"A term exclusion is over {TEXT_EXCLUSION_CHARS} characters.")
        restrictions = [str(t).strip() for t in (settings.get("messagingRestrictions") or []) if str(t).strip()]
        if len(restrictions) > MESSAGING_RESTRICTION_MAX:
            raise SearchError(f"At most {MESSAGING_RESTRICTION_MAX} messaging restrictions.")
        if any(len(t) > MESSAGING_RESTRICTION_CHARS for t in restrictions):
            raise SearchError(f"A messaging restriction is over {MESSAGING_RESTRICTION_CHARS} characters.")
        guidelines = {}
        if exclusions:
            guidelines["termExclusions"] = exclusions
        if restrictions:
            guidelines["messagingRestrictions"] = [
                {"restrictionType": "RESTRICTION_BASED_EXCLUSION", "prompt": t}
                for t in restrictions]
        if guidelines:
            campaign["textGuidelines"] = guidelines
    campaign.update(bidding)
    ops.append({"campaignOperation": {"create": campaign}})

    # 3. Campaign criteria: locations (positive, negative, proximity) from
    #    the shared builder, then language.
    ops.extend(geo_ops)
    if language_id:
        ops.append({"campaignCriterionOperation": {"create": {
            "campaign": _rn(customer_id, "campaigns", TMP_CAMPAIGN),
            "language": {"languageConstant": language_id},
        }}})

    # 3b. Campaign negative keywords. The words this campaign must never
    #     answer, whatever the match type does. They cost nothing and they
    #     are the cheapest protection a new campaign has.
    for k in negative_keywords or ():
        ops.append({"campaignCriterionOperation": {"create": {
            "campaign": _rn(customer_id, "campaigns", TMP_CAMPAIGN),
            "negative": True,
            "keyword": {"text": str(k["text"]).strip(),
                        "matchType": k["matchType"]},
        }}})

    # 3c. Conversion goals. Round 47: the campaign optimizes toward the
    #     account's primary goals (ACCOUNT_DEFAULT, nothing to write) or a
    #     chosen set of conversion actions (SELECTED_ACTIONS). Selecting a set
    #     is a custom conversion goal bound at the campaign level, with every
    #     account standard goal switched off so the pinned set cannot be
    #     widened by an inherited primary goal. This mirrors the Performance
    #     Max builder exactly.
    if goal_mode == "SELECTED_ACTIONS":
        resources = [str(r) for r in (conversion_actions or []) if str(r or "").strip()]
        if not resources:
            raise SearchError("Selected conversion actions mode needs at least "
                              "one conversion action.")
        ccg = _rn(customer_id, "customConversionGoals", TMP_CUSTOM_GOAL)
        ops.append({"customConversionGoalOperation": {"create": {
            "resourceName": ccg,
            "name": f"{name} selected actions",
            "status": "ENABLED",
            "conversionActions": resources,
        }}})
        ops.append({"conversionGoalCampaignConfigOperation": {"update": {
            "resourceName": _rn(customer_id, "conversionGoalCampaignConfigs", TMP_CAMPAIGN),
            "goalConfigLevel": "CAMPAIGN",
            "customConversionGoal": ccg,
        }, "updateMask": "goal_config_level,custom_conversion_goal"}})
        # The coverage is the claim: every account standard goal is switched
        # off. An empty standard-goal list would silently let the campaign
        # inherit account primaries, so the caller must supply them.
        if not standard_goals:
            raise SearchError("Standard conversion goal coverage is unavailable, "
                              "so a pinned conversion action set cannot be "
                              "guaranteed. Refresh the account and validate again.")
        for sg in standard_goals:
            category, origin = str(sg.get("category")), str(sg.get("origin"))
            ops.append({"campaignConversionGoalOperation": {"update": {
                "resourceName": _rn(customer_id, "campaignConversionGoals",
                                    f"{TMP_CAMPAIGN}~{category}~{origin}"),
                "biddable": False,
            }, "updateMask": "biddable"}})

    # 4. One or more ad groups. Each ad group gets its own temp id (-3, -4,
    #    -5, ...) so keywords and the ad attach to the right group, and each
    #    is PAUSED: the campaign is the serving gate, but the ad groups are
    #    paused too so activating the campaign does not light every group at
    #    once before a human has looked at each.
    ai_settings = ai_max or {}
    for i, g in enumerate(norm_groups):
        ag_temp = TMP_AD_GROUP - i
        ag_rn = _rn(customer_id, "adGroups", ag_temp)
        group = {
            "resourceName": ag_rn,
            "campaign": _rn(customer_id, "campaigns", TMP_CAMPAIGN),
            "name": g["name"],
            "status": "PAUSED",
            "type": "SEARCH_STANDARD",
        }
        if g["group_cpc_bid_micros"] is not None:
            group["cpcBidMicros"] = int(g["group_cpc_bid_micros"])
        if ai_settings.get("enabled") and ai_settings.get("disableSearchTermMatching"):
            # With AI Max on, every keyword is treated as broad unless this
            # is set. Campaign.keyword_match_type does not apply at all and
            # setting it returns CANNOT_SET_CAMPAIGN_KEYWORD_MATCH_TYPE, so
            # this ad group flag is the only place the behaviour is chosen.
            group["aiMaxAdGroupSetting"] = {"disableSearchTermMatching": True}
        ops.append({"adGroupOperation": {"create": group}})

        # 5. Keywords, one explicit criterion each. Explicit because the plan
        #    the reviewer approved lists them one by one, so the mutate must too.
        for k in g["keywords"]:
            ops.append({"adGroupCriterionOperation": {"create": {
                "adGroup": ag_rn,
                "keyword": {"text": str(k["text"]).strip(),
                            "matchType": k["matchType"]},
            }}})

        # 5b. Ad group negative keywords.
        for k in g["group_negative_keywords"]:
            ops.append({"adGroupCriterionOperation": {"create": {
                "adGroup": ag_rn,
                "negative": True,
                "keyword": {"text": str(k["text"]).strip(),
                            "matchType": k["matchType"]},
            }}})

        # 5c. Audiences. A Search ad group targets a UserList directly, which
        #     is the resource Customer Match and remarketing lists actually
        #     are; Performance Max is the one that needs an Audience wrapper.
        for resource in g["user_lists"]:
            ops.append({"adGroupCriterionOperation": {"create": {
                "adGroup": ag_rn,
                "userList": {"userList": str(resource)},
            }}})

        # 6. The responsive search ad for this ad group.
        ops.append({"adGroupAdOperation": {"create": {
            "adGroup": ag_rn,
            "ad": {
                "finalUrls": [final_url],
                "responsiveSearchAd": _rsa(g["headlines"], g["descriptions"],
                                           g["path1"], g["path2"]),
            },
        }}})

    return ops


def create(client: dict, *, name: str, group_name: str = "", budget_micros: int,
           final_url: str, headlines: list | None = None,
           descriptions: list | None = None, keywords: list | None = None,
           groups: list | None = None, bidding: dict, run_id: str = "",
           dry_run: bool = True, actor: str = "system",
           start_date: str = "", end_date: str = "",
           location_id: str = "", language_id: str = "",
           **extras) -> dict:
    """Guarded, audited, atomic Search campaign creation.

    dry_run defaults to True. A caller must opt into spending money.
    One or more ad groups: a legacy caller passes the flat
    group_name/headlines/descriptions/keywords; the studio passes groups=[...].
    Returns {"status", "operations", "resource_names", "change_log_line"}.
    """
    import requests

    from .. import auth
    from . import audit

    customer_id = str(client.get("gads_customer_id") or "").replace("-", "")
    slug = client.get("client_slug", "")
    if not customer_id:
        raise SearchError(f"No gads_customer_id on the registry row for {slug}")

    ops = build_operations(
        customer_id, name=name, group_name=group_name,
        budget_micros=budget_micros, final_url=final_url,
        headlines=headlines, descriptions=descriptions, keywords=keywords,
        groups=groups, bidding=bidding, start_date=start_date, end_date=end_date,
        location_id=location_id, language_id=language_id, **extras,
    )

    # The audit record and the paused guard read the ad copy; aggregate it
    # across every ad group so a multi group campaign is audited whole.
    _groups = groups if groups is not None else [
        {"headlines": headlines or [], "descriptions": descriptions or [],
         "keywords": keywords or []}]
    # Round 766: a value that is not a list is left for the shape guard to
    # refuse in plain words; it is never iterated here.
    def _texts(value):
        return value if isinstance(value, (list, tuple)) else []
    all_headlines = [h for g in _groups for h in _texts(g.get("headlines"))]
    all_descriptions = [d for g in _groups for d in _texts(g.get("descriptions"))]
    keyword_count = sum(len(g.get("keywords") or []) for g in _groups)

    req = WriteRequest(
        client=client, action="create_search", customer_id=customer_id,
        budget_micros=budget_micros, operations=ops,
        assets={"HEADLINE": all_headlines, "DESCRIPTION": all_descriptions},
        # Round 766: Google's 3 to 15 headlines and 2 to 4 descriptions are
        # per responsive search ad, so the shape guard judges each ad group.
        asset_groups=[
            {"name": str((g.get("name") if groups is not None else group_name) or ""),
             "assets": {"HEADLINE": g.get("headlines") or [],
                        "DESCRIPTION": g.get("descriptions") or []}}
            for g in _groups],
        dry_run=dry_run, note=name,
    )

    try:
        guards.check(req)
    except WriteRefused as e:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_search", status="REFUSED",
                     budget_micros=budget_micros, payload={"operations": ops},
                     message=str(e), actor=actor)
        raise

    body = {"mutateOperations": ops}

    if dry_run:
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_search", status="DRY_RUN",
                     budget_micros=budget_micros, payload=body,
                     message=f"{len(ops)} operations, not sent", actor=actor)
        return {"status": "DRY_RUN", "operations": ops, "resource_names": [],
                "change_log_line": ""}

    url = f"{GADS_BASE}/{config.GADS_API_VERSION}/customers/{customer_id}/googleAds:mutate"

    # Round 767 (src06-2): the send has send_mutate's three outcomes. A lost
    # answer (no answer, a 5xx, a 408 or 499, a body that cannot be read, a
    # 200 without a receipt for every operation) is one UNKNOWN row and
    # GoogleUnknown: the campaign may exist, so it is never called an error
    # or a success and never sent again from here.
    from .manage import UNANSWERED, GoogleUnknown, google_reasons

    def unknown(why, cause=None):
        said = (f"{why} The answer was lost, so the campaign may or may not have been created. "
                "Nothing will be sent again automatically. Check the account before trying again.")
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_search", status="UNKNOWN",
                     budget_micros=budget_micros, payload=body, message=said,
                     actor=actor)
        lost = GoogleUnknown(said)
        lost.why = why  # the short cause, for the publish path's own sentence
        raise lost from cause

    headers = auth.google_ads_headers(client)
    try:
        resp = requests.post(url, headers=headers, data=json.dumps(body), timeout=120)
    except Exception as exc:  # noqa: BLE001 - any failure of the send is a lost answer
        unknown(f"Google did not answer ({type(exc).__name__}).", exc)

    code = getattr(resp, "status_code", None)
    if isinstance(code, int) and 400 <= code < 500 and code not in UNANSWERED:
        # Round 767 (src06-3): Google's own reasons, each whole, then a
        # count; never the cut body.
        try:
            reasons = google_reasons(str(resp.text or ""))
        except Exception:  # noqa: BLE001
            reasons = ""
        msg = (f"Google refused the campaign: {reasons} (HTTP {code})" if reasons else
               f"Google refused the campaign (HTTP {code}) and gave no reason that could be read.")
        audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                     action="create_search", status="ERROR",
                     budget_micros=budget_micros, payload=body, message=msg,
                     actor=actor)
        raise SearchError(msg)
    if not isinstance(code, int) or not 200 <= code < 300:
        unknown(f"Google answered HTTP {code}, which does not say whether the campaign was created.")

    try:
        answer = resp.json()
        results = answer.get("mutateOperationResponses", [])
        flagged = bool(answer.get("partialFailureError") or answer.get("error"))
    except Exception as exc:  # noqa: BLE001
        unknown(f"Google answered with a body that could not be read ({type(exc).__name__}).", exc)
    if flagged:
        # Round 770 (the round 768 review, note 3): a 200 that carries an
        # error beside its receipts is not a clean success, as in the
        # Performance Max writer and manage.send_mutate.
        unknown("Google answered with an error beside its receipts.")
    # Round 770: the receipts are read one for one against the operations.
    # An empty receipt is never skipped, so an extra one cannot stand in
    # for it.
    names = []
    for r in results if isinstance(results, list) else []:
        first = next(iter(r.values()), None) if isinstance(r, dict) else None
        names.append(first.get("resourceName") if isinstance(first, dict) else None)
    if len(names) != len(ops) or not all(isinstance(n, str) and n.strip() for n in names):
        unknown("Google did not return a receipt for every part of the campaign.")

    line = audit.change_log_line(
        "create_search", slug,
        f"Created Search campaign \"{name}\" at "
        f"{budget_micros / 1_000_000:,.2f} per day, {len(_groups)} ad "
        f"group{'s' if len(_groups) != 1 else ''}, {keyword_count} keywords",
    )
    audit.record(run_id=run_id, client_slug=slug, customer_id=customer_id,
                 action="create_search", status="APPLIED",
                 budget_micros=budget_micros, resource_names=names,
                 payload=body, message=f"{len(names)} resources created",
                 actor=actor)

    return {"status": "APPLIED", "operations": ops, "resource_names": names,
            "change_log_line": line}
