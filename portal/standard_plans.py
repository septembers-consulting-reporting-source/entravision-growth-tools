"""Compilers for Demand Gen, Shopping and Display campaigns.

Round 39 (Jefe: "I want you to fully build out every campaing type now
based on the api instructions"). Each compiler follows the same contract
as pmax_plan.compile_plan: a browser plan plus the server's context in,
reviewed atomic mutateOperations plus a fingerprint out, and a refusal
before any write when a fact is missing. The shared pieces are imported
from pmax_plan (text, amounts, catalogs, choose) and geo_targeting (the
full location doc), so a rule fixed once is fixed everywhere.

What each type is, per the docs read for this round:

* DEMAND_GEN (docs/demand-gen/create-campaign): budget, campaign, ad
  group with channel controls (Gmail, Discover, Display, YouTube in feed
  / in stream / Shorts), then an image ad (DemandGenMultiAssetAdInfo) or
  a video ad (DemandGenVideoResponsiveAdInfo). Bidding: maximize clicks,
  target CPA, maximize conversions, target ROAS. This is also where
  video building lives, because the video overview page says verbatim:
  "The Google Ads API only supports fetching and reporting on existing
  Video campaigns ... You cannot create new Video campaigns or update
  existing ones using the Google Ads API."

* SHOPPING (docs/shopping-ads/*): budget, campaign with shopping_setting
  (merchant id, feed label, priority 0-2), SHOPPING_PRODUCT_ADS ad group
  with a CPC bid, an EMPTY ShoppingProductAdInfo, and a listing group
  tree as AD GROUP criteria (not asset group filters - that is PMax's
  shape), uploaded whole in one request, at least one UNIT, every
  subdivision closed by an Other node, bids only on positive UNITs.

* DISPLAY (docs/display-upload-ads/*): budget, campaign, DISPLAY_STANDARD
  ad group, an HTML5 media bundle asset created inline from the zip, and
  a DisplayUploadAdInfo referencing it. Google gates HTML5 ads by
  account: AMPHTML, or "The account has spent more than $9000 USD, and
  is more than 90 days old", or an allowlist. That gate is Google's and
  is stated in the builder rather than discovered at validate.

Every campaign compiles PAUSED with the operator's EU political
advertising declaration, the same rule as Search and Performance Max.
"""
import hashlib
import json

try:
    import geo_targeting
    from pmax_plan import (PlanError, require, text, amount, catalog, choose,
                           url, unique)
except ImportError:  # pragma: no cover - package path
    from portal import geo_targeting
    from portal.pmax_plan import (PlanError, require, text, amount, catalog,
                                  choose, url, unique)

TYPES = ("DEMAND_GEN", "SHOPPING", "DISPLAY")

# Demand Gen ad shapes, from the v22 ad_type_infos proto comments, quoted
# in the round 39 review doc: logos "At least 1 and max 5", headlines
# "At least 1 and max 5", descriptions "At least 1 and max 5", marketing
# images "Required if square_marketing_images is not present" and the
# reverse. Character limits mirror the RSA/PMax families.
DG_TEXT = {"headlines": (1, 5, 40), "descriptions": (1, 5, 90)}
DG_LOGOS = (1, 5)
DG_IMAGES_MAX = 20
DG_CHANNELS = ("gmail", "discover", "display", "youtubeInFeed",
               "youtubeInStream", "youtubeShorts")

SHOPPING_PRIORITIES = (0, 1, 2)
SHOPPING_ITEM_MAX, SHOPPING_ITEM_CHARS = 500, 50

MEDIA_BUNDLE_MAX_BYTES = 1_000_000   # OUR request budget for the HTML5 zip.

BIDDING = {
    "DEMAND_GEN": {
        "MAXIMIZE_CLICKS": lambda plan: {"targetSpend": {}},
        "MAXIMIZE_CONVERSIONS": lambda plan: {"maximizeConversions": {}},
        "TARGET_CPA": lambda plan: {"targetCpa": {"targetCpaMicros": str(
            amount(plan.get("targetCpa"), "Target CPA"))}},
        "TARGET_ROAS": lambda plan: {"targetRoas": {"targetRoas":
            amount(plan.get("targetRoasPercent"), "Target ROAS", __import__("decimal").Decimal(".01"))}},
    },
    "SHOPPING": {
        "MANUAL_CPC": lambda plan: {"manualCpc": {"enhancedCpcEnabled": False}},
        "MAXIMIZE_CLICKS": lambda plan: {"targetSpend": {}},
        "TARGET_ROAS": lambda plan: {"targetRoas": {"targetRoas":
            amount(plan.get("targetRoasPercent"), "Target ROAS", __import__("decimal").Decimal(".01"))}},
    },
    "DISPLAY": {
        "MAXIMIZE_CONVERSIONS": lambda plan: {"maximizeConversions": {}},
        "TARGET_CPA": lambda plan: {"targetCpa": {"targetCpaMicros": str(
            amount(plan.get("targetCpa"), "Target CPA"))}},
        "MANUAL_CPC": lambda plan: {"manualCpc": {"enhancedCpcEnabled": False}},
    },
}


def _base(plan, ctx, channel_type):
    """The parts every campaign shares: identity, money, dates, geo,
    language, the EU declaration, the paused status. Returns the pieces
    the type-specific compiler assembles."""
    require(isinstance(plan, dict) and isinstance(ctx, dict),
            "Plan and server context must be objects.")
    for key in ("clientSlug", "customerId", "currency", "contextRevision"):
        require(bool(ctx.get(key)) and plan.get(key) == ctx[key],
                f"{key} changed. Reload and validate again.")
    customer = ctx["customerId"]
    rn = lambda kind, ident: f"customers/{customer}/{kind}/{ident}"  # noqa: E731
    require(ctx.get("accountCurrency") == ctx["currency"],
            "Account currency differs from the draft.")
    require(plan.get("status") == "PAUSED", "Campaign must be created paused.")
    name = text(plan.get("name"), 128, "Campaign name")
    # Round 48 (Jefe): budget type parity with Search and Performance Max. A
    # daily budget is an average per day and needs no dates; a total campaign
    # budget is spent over a fixed window, so it needs both a start and an end
    # date and compiles to period CUSTOM_PERIOD. amount() refuses anything that
    # is not a positive decimal, which is the only budget floor (no ceiling).
    budget_type = plan.get("budgetType", "DAILY")
    require(budget_type in ("DAILY", "TOTAL"),
            "Choose a daily or a total campaign budget.")
    budget = amount(plan.get("dailyBudget"), "Budget")
    if budget_type == "TOTAL":
        require(bool(plan.get("startDate")) and bool(plan.get("endDate")),
                "A total campaign budget needs both a start date and an end date.")
    from datetime import date
    try:
        today = date.fromisoformat(ctx["accountToday"])
        start = date.fromisoformat(plan["startDate"]) if plan.get("startDate") else today
        end = date.fromisoformat(plan["endDate"]) if plan.get("endDate") else None
    except (KeyError, TypeError, ValueError) as e:
        raise PlanError("Account date or campaign dates unavailable. Reload "
                        "and choose valid dates.") from e
    require(start >= today and (end is None or end >= start),
            "Campaign dates are in the past or reversed.")
    eu = plan.get("euPoliticalAdvertising")
    require(type(eu) is bool,
            "Declare whether this campaign contains EU political advertising.")
    mode = plan.get("bidding")
    table = BIDDING[channel_type]
    require(mode in table, f"Choose a bidding strategy this campaign type "
                           f"supports: {', '.join(sorted(table))}.")
    strategy = table[mode](plan)

    campaign = {"resourceName": rn("campaigns", -2), "name": name,
                "status": "PAUSED", "advertisingChannelType": channel_type,
                "campaignBudget": rn("campaignBudgets", -1),
                "containsEuPoliticalAdvertising":
                    "CONTAINS_EU_POLITICAL_ADVERTISING" if eu
                    else "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING",
                **strategy}
    if start > today:
        campaign["startDateTime"] = f"{start} 00:00:00"
    if end:
        campaign["endDateTime"] = f"{end} 23:59:59"

    geo_spec = {"geoTargetType": plan.get("geoTargetType", "PRESENCE"),
                "locations": plan.get("locations") or [],
                "locationId": plan.get("locationId") or "",
                "excludedLocations": plan.get("excludedLocations") or [],
                "proximities": plan.get("proximities") or []}
    _geo_catalog = (ctx.get("locations") or {}).get("items") or []
    type_setting, geo_ops = geo_targeting.build(
        geo_spec, rn=rn,
        resolve=lambda i: geo_targeting.resolve_geo_id(
            i, catalog_items=_geo_catalog, require=require),
        require=require)
    # All countries and territories is a real, deliberate choice (no positive
    # location criteria). Any other case needs at least one target so a
    # campaign never ships aimed at the whole world by omission.
    all_countries = bool(plan.get("allCountries"))
    if not all_countries:
        require(bool(geo_targeting.positive_locations(geo_spec))
                or bool(geo_spec["proximities"]),
                "Choose at least one targeted location or radius, or select "
                "All countries and territories.")
    campaign["geoTargetTypeSetting"] = type_setting

    budget_fields = ({"totalAmountMicros": str(budget), "period": "CUSTOM_PERIOD"}
                     if budget_type == "TOTAL"
                     else {"amountMicros": str(budget), "period": "DAILY"})
    ops = [{"campaignBudgetOperation": {"create": {
        "resourceName": rn("campaignBudgets", -1), "name": name + " budget",
        "deliveryMethod": "STANDARD", "explicitlyShared": False,
        **budget_fields}}},
        {"campaignOperation": {"create": campaign}}]
    ops.extend(geo_ops)
    language = choose(ctx, "languages", plan.get("languageId"))
    ops.append({"campaignCriterionOperation": {"create": {
        "campaign": rn("campaigns", -2),
        "language": {"languageConstant": language["resourceName"]}}}})
    conv_ops, conv_fp = _conversion_goal_ops(plan, ctx, customer, rn, name)
    ops.extend(conv_ops)
    fp_extra = {"budgetType": budget_type, "budgetMicros": str(budget), **conv_fp}
    return customer, rn, campaign, ops, budget, geo_spec, eu, mode, fp_extra


# Temp id for the standard types' custom conversion goal, far from the ad
# group and criterion temps (-1, -2, -3, ...), same idea as search.py.
_TMP_CUSTOM_GOAL = -900


def _conversion_goal_ops(plan, ctx, customer, rn, name):
    """Round 48 (Jefe): account default goals, or a pinned set of conversion
    actions, exactly as Search and Performance Max do it. A pinned set is a
    custom conversion goal bound at the campaign level with every account
    standard goal switched off, so the set cannot widen through an inherited
    primary goal. Returns (ops, fingerprint_fields).
    """
    mode = plan.get("goalMode", "ACCOUNT_DEFAULT")
    require(mode in ("ACCOUNT_DEFAULT", "SELECTED_ACTIONS"),
            "Choose account goals or selected conversion actions.")
    # Both modes, not one: pin the conversion account in either, so account
    # default can never compile against another account's actions.
    require(ctx.get("conversionCustomerId") == customer,
            "Cross-account conversion tracking: configure a custom goal in the "
            "conversion account first. This builder cannot create it in "
            "another account.")
    if mode == "ACCOUNT_DEFAULT":
        require(not plan.get("conversionActionIds"),
                "Account default mode cannot also select conversion actions.")
        return [], {"goalMode": "ACCOUNT_DEFAULT", "conversionActions": [],
                    "conversionActionsPinned": False, "standardGoalsDisabled": 0}

    ids = unique(plan.get("conversionActionIds"), 1, 100, 128, "Conversion actions")
    goals = [choose(ctx, "conversionActions", x) for x in ids]
    for g in goals:
        require(g.get("enabled") is True and bool(g.get("resourceName")),
                "A selected conversion action is disabled or has no resource name.")
    resources = [g["resourceName"] for g in goals]
    standard = catalog(ctx, "standardGoals")
    require(bool(standard),
            "Standard conversion goal coverage is unavailable, so a pinned "
            "conversion action set cannot be guaranteed. Refresh and validate.")
    ccg = rn("customConversionGoals", _TMP_CUSTOM_GOAL)
    ops = [{"customConversionGoalOperation": {"create": {
        "resourceName": ccg, "name": f"{name} selected actions",
        "status": "ENABLED", "conversionActions": resources}}},
        {"conversionGoalCampaignConfigOperation": {"update": {
            "resourceName": rn("conversionGoalCampaignConfigs", -2),
            "goalConfigLevel": "CAMPAIGN", "customConversionGoal": ccg},
            "updateMask": "goal_config_level,custom_conversion_goal"}}]
    for sg in standard:
        category, origin = str(sg.get("category")), str(sg.get("origin"))
        ops.append({"campaignConversionGoalOperation": {"update": {
            "resourceName": rn("campaignConversionGoals",
                               f"-2~{category}~{origin}"),
            "biddable": False}, "updateMask": "biddable"}})
    return ops, {"goalMode": "SELECTED_ACTIONS", "conversionActions": resources,
                 "conversionActionsPinned": True,
                 "standardGoalsDisabled": len(standard)}


def _image_ref(ctx, customer, ref, minimum, label):
    """One catalog image, proven to fit its slot. Same rule as PMax: a
    missing dimension is a refusal, never an assumption."""
    asset = choose(ctx, "assets", ref)
    require(asset.get("customerId") == customer, "Asset belongs to a different account.")
    require(asset.get("type") == "IMAGE", f"{label} must be an image asset.")
    w, h, ratio = minimum
    require(isinstance(asset.get("width"), int) and isinstance(asset.get("height"), int)
            and asset["width"] >= w and asset["height"] >= h
            and abs(asset["width"] / asset["height"] - ratio) <= .015,
            f"{label}: needs at least {w}x{h} at {ratio}:1 (within 1%).")
    return asset["resourceName"]


def _texts(values, low, high, chars, label):
    return [{"text": t} for t in unique(values, low, high, chars, label)]


def compile_demand_gen(plan, ctx):
    customer, rn, campaign, ops, budget, geo_spec, eu, bid_mode, fp_extra = _base(
        plan, ctx, "DEMAND_GEN")

    group = {"resourceName": rn("adGroups", -3),
             "campaign": rn("campaigns", -2),
             "name": text(plan.get("groupName"), 128, "Ad group name"),
             "status": "PAUSED"}
    channels = plan.get("channels")
    if channels is not None:
        require(isinstance(channels, dict) and set(channels) <= set(DG_CHANNELS)
                and all(type(v) is bool for v in channels.values()),
                "Channel controls must switch the six named channels.")
        require(any(channels.get(c) for c in DG_CHANNELS),
                "Switch on at least one channel, or leave channel controls "
                "unset to run on all of them.")
        group["demandGenAdGroupSettings"] = {"channelControls": {
            "selectedChannels": {c: bool(channels.get(c)) for c in DG_CHANNELS}}}
    ops.append({"adGroupOperation": {"create": group}})

    ad_kind = plan.get("adKind")
    require(ad_kind in ("IMAGE", "VIDEO"),
            "Choose the ad: an image ad or a video ad.")
    final_url = url(plan.get("finalUrl"))
    business = text(plan.get("businessName"), 25, "Business name")
    logos = [_image_ref(ctx, customer, x, (128, 128, 1.0), "Logo")
             for x in unique(plan.get("logoIds"), *DG_LOGOS, 128, "Logos")]

    if ad_kind == "IMAGE":
        landscape = [_image_ref(ctx, customer, x, (600, 314, 1.91), "Landscape image")
                     for x in unique(plan.get("imageIds") or [], 0, DG_IMAGES_MAX, 128, "Landscape images")]
        square = [_image_ref(ctx, customer, x, (300, 300, 1.0), "Square image")
                  for x in unique(plan.get("squareImageIds") or [], 0, DG_IMAGES_MAX, 128, "Square images")]
        require(bool(landscape) or bool(square),
                "A Demand Gen image ad needs a landscape image or a square "
                "image; the proto requires one of the two.")
        ad = {"demandGenMultiAssetAd": {
            "headlines": _texts(plan.get("headlines"), *DG_TEXT["headlines"], "Headlines"),
            "descriptions": _texts(plan.get("descriptions"), *DG_TEXT["descriptions"], "Descriptions"),
            "businessName": business,
            "logoImages": [{"asset": a} for a in logos],
            "leadFormOnly": False}}
        if landscape:
            ad["demandGenMultiAssetAd"]["marketingImages"] = [{"asset": a} for a in landscape]
        if square:
            ad["demandGenMultiAssetAd"]["squareMarketingImages"] = [{"asset": a} for a in square]
    else:
        videos = []
        for ref in unique(plan.get("videoIds"), 1, 5, 128, "Videos"):
            asset = choose(ctx, "assets", ref)
            require(asset.get("customerId") == customer, "Asset belongs to a different account.")
            require(asset.get("type") == "YOUTUBE_VIDEO",
                    "A Demand Gen video ad takes Google Ads YouTube video assets.")
            videos.append(asset["resourceName"])
        ad = {"demandGenVideoResponsiveAd": {
            "videos": [{"asset": a} for a in videos],
            "headlines": _texts(plan.get("headlines"), 1, 5, 40, "Headlines"),
            "longHeadlines": _texts(plan.get("longHeadlines"), 1, 5, 90, "Long headlines"),
            "descriptions": _texts(plan.get("descriptions"), 1, 5, 90, "Descriptions"),
            "logoImages": [{"asset": a} for a in logos],
            "businessName": {"text": business}}}
        # businessName in the video shape is an AdTextAsset; in the multi
        # asset shape it is a plain string. The proto is the authority for
        # both and a test pins each.
    cta = str(plan.get("callToAction") or "").strip()
    if cta and ad_kind == "IMAGE":
        ad["demandGenMultiAssetAd"]["callToActionText"] = text(cta, 15, "Call to action")
    ops.append({"adGroupAdOperation": {"create": {
        "adGroup": rn("adGroups", -3),
        "ad": {"finalUrls": [final_url], **ad}}}})
    return ops, {**fp_extra, "adKind": ad_kind, "channels": channels or "ALL"}


def compile_shopping(plan, ctx):
    customer, rn, campaign, ops, budget, geo_spec, eu, bid_mode, fp_extra = _base(
        plan, ctx, "SHOPPING")
    merchant = str(plan.get("merchantId") or "")
    link = choose(ctx, "merchants", merchant)
    require(link.get("status") == "ENABLED",
            "That Merchant Center link is not active. Accept the link in "
            "Merchant Center, refresh, and select it again.")
    priority = plan.get("campaignPriority", 0)
    require(priority in SHOPPING_PRIORITIES,
            "Campaign priority is 0, 1 or 2. Campaigns with numerically "
            "higher priorities take precedence.")
    campaign["shoppingSetting"] = {
        "merchantId": merchant,
        "campaignPriority": priority,
        "feedLabel": text(plan.get("feedLabel"), 20, "Feed label")}

    cpc = amount(plan.get("cpcBid"), "Ad group CPC bid")
    ops.append({"adGroupOperation": {"create": {
        "resourceName": rn("adGroups", -3), "campaign": rn("campaigns", -2),
        "name": text(plan.get("groupName"), 128, "Ad group name"),
        "status": "PAUSED", "type": "SHOPPING_PRODUCT_ADS",
        "cpcBidMicros": str(cpc)}}})
    ops.append({"adGroupAdOperation": {"create": {
        "adGroup": rn("adGroups", -3),
        "ad": {"shoppingProductAd": {}}}}})

    # The listing tree, whole, in the one request, as ad group criteria.
    # "You need at least one unit node to make a tree valid" and "Ads
    # won't serve until you create a valid listing group tree", so a tree
    # always compiles: all products, or item ids plus the Other node.
    products = plan.get("products")
    require(isinstance(products, dict) and products.get("mode") in ("ALL", "ITEM_IDS"),
            "Choose the products: all of them, or specific item IDs.")

    def criterion(temp_id, listing, *, bid=None, negative=False):
        crit = {"adGroup": rn("adGroups", -3),
                "resourceName": rn("adGroupCriteria", f"-3~{temp_id}"),
                "status": "ENABLED", "listingGroup": listing}
        if bid is not None:
            crit["cpcBidMicros"] = str(bid)
        if negative:
            crit.pop("cpcBidMicros", None)
            crit["negative"] = True
        return {"adGroupCriterionOperation": {"create": crit}}

    if products["mode"] == "ALL":
        require(products.get("confirmedAll") is True,
                "Confirm this ad group should bid on every product in the feed.")
        ops.append(criterion(-10, {"type": "UNIT"}, bid=cpc))
    else:
        ids = unique(products.get("itemIds"), 1, SHOPPING_ITEM_MAX,
                     SHOPPING_ITEM_CHARS, "Product item IDs")
        ops.append(criterion(-10, {"type": "SUBDIVISION"}))
        for n, item in enumerate(ids, start=11):
            ops.append(criterion(-n, {
                "type": "UNIT", "parentAdGroupCriterion": rn("adGroupCriteria", "-3~-10"),
                "caseValue": {"productItemId": {"value": item}}}, bid=cpc))
        # Every subdivision is completely partitioned: the empty case value
        # is the Other node, and here it is EXCLUDED so only the listed
        # items are bid on. cpc bids never ride a negative criterion.
        ops.append(criterion(-9, {
            "type": "UNIT", "parentAdGroupCriterion": rn("adGroupCriteria", "-3~-10"),
            "caseValue": {"productItemId": {}}}, negative=True))
    return ops, {**fp_extra, "merchantId": merchant, "campaignPriority": priority,
                 "productMode": products["mode"]}


def compile_display(plan, ctx):
    customer, rn, campaign, ops, budget, geo_spec, eu, bid_mode, fp_extra = _base(
        plan, ctx, "DISPLAY")
    ops.append({"adGroupOperation": {"create": {
        "resourceName": rn("adGroups", -3), "campaign": rn("campaigns", -2),
        "name": text(plan.get("groupName"), 128, "Ad group name"),
        "status": "PAUSED", "type": "DISPLAY_STANDARD"}}})
    bundle = plan.get("mediaBundle")
    require(isinstance(bundle, dict) and isinstance(bundle.get("data"), str)
            and bundle.get("name"),
            "Attach the HTML5 zip. The ad is the bundle; there is nothing "
            "to create without it.")
    import base64
    try:
        raw = base64.b64decode(bundle["data"], validate=True)
    except Exception as e:  # noqa: BLE001
        raise PlanError("The HTML5 zip did not decode. Re-attach it.") from e
    require(0 < len(raw) <= MEDIA_BUNDLE_MAX_BYTES,
            f"The HTML5 zip must be under {MEDIA_BUNDLE_MAX_BYTES // 1000} KB "
            f"(our request budget, not Google's documented limit; the "
            f"eligibility page documents no size).")
    require(raw[:2] == b"PK", "That file is not a zip archive.")
    ops.append({"assetOperation": {"create": {
        "resourceName": rn("assets", -20),
        "name": text(bundle["name"], 128, "Bundle name"),
        "type": "MEDIA_BUNDLE",
        "mediaBundleAsset": {"data": bundle["data"]}}}})
    ops.append({"adGroupAdOperation": {"create": {
        "adGroup": rn("adGroups", -3),
        "ad": {"finalUrls": [url(plan.get("finalUrl"))],
               "displayUploadAd": {
                   "displayUploadProductType": "HTML5_UPLOAD_AD",
                   "mediaBundle": {"asset": rn("assets", -20)}}}}}})
    return ops, {**fp_extra, "bundleBytes": len(raw)}


COMPILERS = {"DEMAND_GEN": compile_demand_gen, "SHOPPING": compile_shopping,
             "DISPLAY": compile_display}

ALLOWED_KEYS = {
    "type", "schemaVersion", "clientSlug", "customerId", "currency",
    "contextRevision", "name", "status", "budgetType", "dailyBudget",
    "startDate", "goalMode", "conversionActionIds",
    "endDate", "bidding", "targetCpa", "targetRoasPercent",
    "euPoliticalAdvertising", "geoTargetType", "locations", "locationId",
    "excludedLocations", "proximities", "allCountries", "languageId", "groupName",
    # demand gen
    "adKind", "channels", "finalUrl", "businessName", "logoIds", "imageIds",
    "squareImageIds", "headlines", "longHeadlines", "descriptions",
    "videoIds", "callToAction",
    # shopping
    "merchantId", "feedLabel", "campaignPriority", "cpcBid", "products",
    # display
    "mediaBundle",
}


def compile_plan(plan, ctx):
    """Dispatch on the plan's type. One entry point so the host, the
    fingerprint and the tests treat the three types identically."""
    require(isinstance(plan, dict), "The plan must be an object.")
    require(plan.get("schemaVersion") == 1, "Use a version 1 standard draft.")
    require(set(plan) <= ALLOWED_KEYS,
            "Unsupported plan fields. Remove them or implement their "
            "mapping before publishing.")
    ctype = plan.get("type")
    require(ctype in COMPILERS,
            "This builder compiles DEMAND_GEN, SHOPPING and DISPLAY. Video "
            "campaigns cannot be created through the Google Ads API at all; "
            "video ads are built in Demand Gen.")
    ops, extras = COMPILERS[ctype](plan, ctx)
    require(len(ops) <= 1000, "Campaign exceeds the 1,000 operation request "
                              "budget.")
    require(bool(ctx.get("apiVersion")),
            "The Google Ads API version is not configured, so an approval "
            "cannot be bound to one.")
    fingerprint = {
        "type": ctype, "customerId": ctx["customerId"],
        "currency": ctx["currency"], "status": "PAUSED",
        "bidding": plan.get("bidding"),
        "euPoliticalAdvertising": plan.get("euPoliticalAdvertising"),
        "operationCount": len(ops),
        "contextRevision": ctx["contextRevision"],
        "apiVersion": ctx["apiVersion"],
        **extras,
    }
    fingerprint["operationsSha256"] = hashlib.sha256(
        json.dumps(ops, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"mutateOperations": ops, "partialFailure": False,
            "fingerprint": fingerprint}
