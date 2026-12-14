"""The account reads behind the audit and budget workspace (round 139).

One adapter per platform turns that platform's live reads into one neutral
account snapshot, and everything above it (ads_audit.py, ads_insights.py, the
pages) reads only the snapshot. Google Ads is read here through the portal's
own search callable (studio_host._gads_search: the client's own credentials,
the partial account fence, reads only). Microsoft Ads (round 178) is read from
the warehouse tables the collector fills; its live entity reads come next.

Every read fails alone. A read that did not answer is None in the snapshot and
named in `errors`, and each check that needs it says it could not run; nothing
is ever read as zero because it was not read. Round 140 (Codex's R139-C02): a
read that fills its own LIMIT or Google's page of 10,000 rows may be missing
rows, so it is withheld the same way, named in `capped` and in `errors` as
ROW_LIMIT: a check never passes, and a follow up never clears, on part of a
list.

The window is the 30 complete days before the account's today (through
yesterday). Money is in the account's own currency, as Google reports it.
"""
from __future__ import annotations

import datetime as dt
import re
from concurrent.futures import ThreadPoolExecutor

try:
    import rules_bank as RB
except ImportError:  # pragma: no cover - package layout
    from portal import rules_bank as RB

WINDOW_DAYS = 30
HISTORY_WEEKS = 12
PAGE = 10000          # one search page; a read that fills it is marked capped
ROW_LIMIT = "RowLimitReached"   # round 140: a capped read is withheld, never judged in part
TIMEOUT = (4, 30)
WORKERS = 6
_ID = re.compile(r"[0-9]{1,20}")

# What each read is called on the page (round 140: the page named reads by
# their code names).
LABELS = {"customer": "account settings", "customer_ecl": "enhanced conversions", "actions": "conversion actions",
          "action_daily": "conversions by day", "campaign_settings": "campaign settings",
          "campaign_metrics": "campaign results", "networks": "results by network", "locations": "locations",
          "ad_groups": "ad groups", "ad_group_metrics": "ad group results", "ads": "ads", "ad_metrics": "ad results",
          "keywords": "keywords", "keyword_metrics": "keyword results", "search_terms": "search terms",
          "campaign_negatives": "campaign negatives", "shared_sets": "negative lists",
          "shared_negatives": "negative list keywords", "campaign_assets": "campaign assets",
          "account_assets": "account assets", "ad_group_assets": "ad group assets",
          "simulations": "budget simulations", "qs_history": "quality score history",
          "keyword_daily": "keyword spend by day", "rules": "the method rules' reads",
          "rules_months": "method monthly campaign results", "rules_keywords": "method keyword spend",
          "rules_exclusions": "method audience exclusions",
          # Round 178: Microsoft Ads reads (warehouse) and the live reads still to come.
          "ms_campaigns": "Microsoft campaign results", "ms_ad_groups": "Microsoft ad group results",
          "ms_ads": "Microsoft ad results", "ms_keywords": "Microsoft keyword results",
          "ms_search_terms": "Microsoft search terms", "ms_live_campaigns": "Microsoft campaign settings",
          "ms_budget_opportunities": "Microsoft's suggested budgets", "ms_goals": "Microsoft conversion goals",
          "ms_goal_daily": "Microsoft conversions by day",
          # Round 186: the live goal read (click window, Microsoft's own tracking status).
          "ms_live_goals": "Microsoft conversion goal settings",
          # Round 187: each campaign's locations and location option.
          "ms_locations": "Microsoft campaign locations",
          # Round 188: the account's Microsoft Click ID auto tagging.
          "ms_auto_tagging": "Microsoft auto tagging",
          # Round 193: each search campaign's ad groups (network, audience ads).
          "ms_networks": "Microsoft ad group network settings",
          # Round 194: the collector's split of campaign results by network.
          "ms_network_split": "Microsoft results by network",
          # Round 278: each keyword's quality score on each day.
          "ms_qs_history": "Microsoft quality score history",
          # Round 195: whether each spending search campaign has a negative keyword.
          "ms_negatives": "Microsoft negative keywords",
          # Round 205: the negative keyword texts for the ad groups that served paid search terms.
          "ms_negative_texts": "Microsoft negative keyword texts",
          # Round 225 (review R224-6): each campaign's own conversion goals.
          "ms_campaign_goals": "Microsoft campaign conversion goals"}


def label(name: str) -> str:
    return LABELS.get(name) or str(name).replace("_", " ")


def window(today: dt.date) -> tuple[dt.date, dt.date]:
    end = today - dt.timedelta(days=1)
    return end - dt.timedelta(days=WINDOW_DAYS - 1), end


def queries(today: dt.date) -> dict:
    start, end = window(today)
    s28 = end - dt.timedelta(days=27)
    s84 = end - dt.timedelta(days=7 * HISTORY_WEEKS - 1)
    span = f"segments.date BETWEEN '{start}' AND '{end}'"
    return {
        "customer": ("SELECT customer.id, customer.descriptive_name, customer.currency_code, customer.time_zone, "
                     "customer.auto_tagging_enabled FROM customer"),
        "customer_ecl": ("SELECT customer.conversion_tracking_setting.enhanced_conversions_for_leads_enabled "
                         "FROM customer"),
        "actions": ("SELECT conversion_action.id, conversion_action.name, conversion_action.category, "
                    "conversion_action.primary_for_goal, conversion_action.counting_type, "
                    "conversion_action.include_in_conversions_metric, conversion_action.origin, "
                    "conversion_action.status, conversion_action.type, "
                    "conversion_action.google_analytics_4_settings.property_id, "
                    "conversion_action.google_analytics_4_settings.event_name, "
                    "conversion_action.click_through_lookback_window_days FROM conversion_action "
                    "WHERE conversion_action.status = 'ENABLED'"),
        "action_daily": ("SELECT segments.conversion_action_name, segments.date, metrics.all_conversions "
                         f"FROM customer WHERE {span}"),
        "campaign_settings": (
            "SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, "
            "campaign.bidding_strategy_type, campaign.geo_target_type_setting.positive_geo_target_type, "
            "campaign.network_settings.target_google_search, campaign.network_settings.target_search_network, "
            "campaign.network_settings.target_content_network, campaign.primary_status, "
            "campaign.primary_status_reasons, campaign.maximize_conversions.target_cpa_micros, "
            "campaign.target_cpa.target_cpa_micros, campaign.target_roas.target_roas, "
            "campaign.maximize_conversion_value.target_roas, campaign_budget.amount_micros, "
            "campaign_budget.explicitly_shared FROM campaign WHERE campaign.status = 'ENABLED'"),
        "campaign_metrics": (
            "SELECT campaign.id, metrics.cost_micros, metrics.conversions, metrics.conversions_value, "
            "metrics.clicks, metrics.impressions, metrics.all_conversions, metrics.search_impression_share, "
            "metrics.search_budget_lost_impression_share, metrics.search_rank_lost_impression_share, "
            "metrics.search_top_impression_share, metrics.search_absolute_top_impression_share, "
            "metrics.top_impression_percentage, metrics.absolute_top_impression_percentage "
            f"FROM campaign WHERE {span} AND campaign.status = 'ENABLED'"),
        "networks": ("SELECT campaign.id, segments.ad_network_type, metrics.cost_micros, metrics.conversions "
                     f"FROM campaign WHERE {span} AND campaign.status = 'ENABLED' "
                     "AND campaign.advertising_channel_type = 'SEARCH'"),
        "locations": ("SELECT campaign.id, campaign_criterion.type, campaign_criterion.negative FROM campaign_criterion "
                      "WHERE campaign_criterion.type IN ('LOCATION', 'PROXIMITY', 'LOCATION_GROUP') "
                      "AND campaign.status = 'ENABLED'"),
        "ad_groups": ("SELECT ad_group.id, ad_group.name, ad_group.type, campaign.id, campaign.name, "
                      "campaign.advertising_channel_type FROM ad_group "
                      "WHERE ad_group.status = 'ENABLED' AND campaign.status = 'ENABLED'"),
        "ad_group_metrics": ("SELECT ad_group.id, metrics.cost_micros, metrics.conversions, metrics.impressions, "
                             f"metrics.clicks FROM ad_group WHERE {span} AND ad_group.status = 'ENABLED' "
                             "AND campaign.status = 'ENABLED'"),
        "ads": ("SELECT ad_group.id, campaign.id, ad_group_ad.ad.id, ad_group_ad.ad.type, ad_group_ad.ad_strength, "
                "ad_group_ad.policy_summary.approval_status FROM ad_group_ad WHERE ad_group_ad.status = 'ENABLED' "
                "AND ad_group.status = 'ENABLED' AND campaign.status = 'ENABLED'"),
        "ad_metrics": ("SELECT ad_group.id, ad_group_ad.ad.id, metrics.impressions, metrics.clicks, "
                       f"metrics.conversions, metrics.cost_micros FROM ad_group_ad WHERE {span} "
                       "AND ad_group_ad.status = 'ENABLED' AND campaign.advertising_channel_type = 'SEARCH'"),
        "keywords": ("SELECT campaign.id, ad_group.id, ad_group_criterion.criterion_id, "
                     "ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type, "
                     "ad_group_criterion.negative, ad_group_criterion.system_serving_status, "
                     "ad_group_criterion.quality_info.quality_score, "
                     "ad_group_criterion.quality_info.creative_quality_score, "
                     "ad_group_criterion.quality_info.post_click_quality_score, "
                     "ad_group_criterion.quality_info.search_predicted_ctr FROM ad_group_criterion "
                     "WHERE ad_group_criterion.type = 'KEYWORD' AND ad_group_criterion.status = 'ENABLED' "
                     "AND ad_group.status = 'ENABLED' AND campaign.status = 'ENABLED' LIMIT 10000"),
        "keyword_metrics": ("SELECT ad_group.id, ad_group_criterion.criterion_id, metrics.impressions, "
                            "metrics.clicks, metrics.cost_micros, metrics.conversions, "
                            "metrics.search_impression_share, metrics.search_rank_lost_impression_share "
                            f"FROM keyword_view WHERE {span} AND metrics.impressions > 0 "
                            "ORDER BY metrics.cost_micros DESC LIMIT 10000"),
        "search_terms": ("SELECT campaign.id, campaign.advertising_channel_type, ad_group.id, "
                         "search_term_view.search_term, search_term_view.status, metrics.impressions, "
                         "metrics.clicks, metrics.cost_micros, metrics.conversions FROM search_term_view "
                         f"WHERE {span} AND metrics.cost_micros > 0 ORDER BY metrics.cost_micros DESC LIMIT 5000"),
        "campaign_negatives": ("SELECT campaign.id, campaign_criterion.keyword.text, "
                               "campaign_criterion.keyword.match_type FROM campaign_criterion "
                               "WHERE campaign_criterion.type = 'KEYWORD' AND campaign_criterion.negative = TRUE "
                               "AND campaign.status = 'ENABLED' LIMIT 10000"),
        "shared_sets": ("SELECT campaign.id, shared_set.id FROM campaign_shared_set "
                        "WHERE campaign_shared_set.status = 'ENABLED' AND shared_set.type = 'NEGATIVE_KEYWORDS' "
                        "AND campaign.status = 'ENABLED'"),
        "shared_negatives": ("SELECT shared_set.id, shared_criterion.keyword.text, shared_criterion.keyword.match_type "
                             "FROM shared_criterion WHERE shared_set.type = 'NEGATIVE_KEYWORDS' "
                             "AND shared_set.status = 'ENABLED' LIMIT 10000"),
        "campaign_assets": ("SELECT campaign.id, campaign_asset.field_type FROM campaign_asset "
                            "WHERE campaign_asset.status = 'ENABLED' AND campaign.status = 'ENABLED'"),
        "account_assets": "SELECT customer_asset.field_type FROM customer_asset WHERE customer_asset.status = 'ENABLED'",
        "ad_group_assets": ("SELECT campaign.id, ad_group_asset.field_type FROM ad_group_asset "
                            "WHERE ad_group_asset.status = 'ENABLED' AND campaign.status = 'ENABLED'"),
        "simulations": ("SELECT campaign_simulation.campaign_id, campaign_simulation.start_date, "
                        "campaign_simulation.end_date, campaign_simulation.budget_point_list.points "
                        "FROM campaign_simulation WHERE campaign_simulation.type = 'BUDGET' "
                        "AND campaign_simulation.modification_method = 'UNIFORM'"),
        "qs_history": ("SELECT ad_group.id, ad_group_criterion.criterion_id, segments.week, metrics.impressions, "
                       "metrics.historical_quality_score, metrics.historical_creative_quality_score, "
                       "metrics.historical_landing_page_quality_score, metrics.historical_search_predicted_ctr "
                       f"FROM keyword_view WHERE segments.date BETWEEN '{s84}' AND '{end}' "
                       "AND metrics.impressions > 0 LIMIT 10000"),
        "keyword_daily": ("SELECT ad_group_criterion.keyword.text, segments.date, metrics.cost_micros, "
                          f"metrics.conversions FROM keyword_view WHERE segments.date BETWEEN '{s28}' AND '{end}' "
                          "AND metrics.cost_micros > 0 LIMIT 10000"),
    }


# ------------------------------------------------------------------ values

def _num(v):
    """A finite number, or None. Google writes int64 as a string."""
    if isinstance(v, bool) or v is None or v == "":
        return None
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def _n(v) -> float:
    """A count or an amount Google left out because it was zero."""
    return _num(v) or 0.0


def _money(micros) -> float:
    return round(_n(micros) / 1e6, 2)


def _share(m: dict, key: str, present: bool):
    """A lost share Google omits when it is zero. Omitted counts as zero only
    when the row carries impression share at all (the campaign competed in
    search auctions); otherwise it is unknown."""
    v = _num(m.get(key))
    if v is not None:
        return v
    return 0.0 if present else None


def _g(row: dict, *path):
    node = row
    for p in path:
        if not isinstance(node, dict):
            return None
        node = node.get(p)
    return node


def _norm(text) -> str:
    return " ".join(str(text or "").lower().split())


# ------------------------------------------------------------------ shapes

def shape_customer(rows):
    c = _g((rows or [{}])[0], "customer") or {}
    return {"id": str(c.get("id") or ""), "name": c.get("descriptiveName") or "",
            "currency": str(c.get("currencyCode") or "").upper(), "timezone": c.get("timeZone") or "",
            "auto_tagging": (bool(c.get("autoTaggingEnabled")) if rows else None)}


def shape_ecl(rows):
    if not rows:
        return None
    setting = _g(rows[0], "customer", "conversionTrackingSetting") or {}
    return bool(setting.get("enhancedConversionsForLeadsEnabled"))


def shape_actions(rows):
    out = []
    for r in rows or []:
        a = r.get("conversionAction") or {}
        out.append({"id": str(a.get("id") or ""), "name": a.get("name") or "", "category": a.get("category") or "",
                    "primary": bool(a.get("primaryForGoal")), "counting_type": a.get("countingType") or "",
                    "include": a.get("includeInConversionsMetric", True) is not False,
                    "origin": a.get("origin") or "", "type": a.get("type") or "",
                    "lookback": _num(a.get("clickThroughLookbackWindowDays")),
                    # Round 142 (Codex): which GA4 property and key event an
                    # imported action comes from; type and origin cannot say.
                    "ga4_property": str(_g(a, "googleAnalytics4Settings", "propertyId") or ""),
                    "ga4_event": str(_g(a, "googleAnalytics4Settings", "eventName") or "")})
    return out


def shape_action_daily(rows):
    return [{"action": _g(r, "segments", "conversionActionName") or "", "date": _g(r, "segments", "date") or "",
             "conversions": _n(_g(r, "metrics", "allConversions"))} for r in rows or []]


def _target_cpa(c: dict):
    for path in (("maximizeConversions", "targetCpaMicros"), ("targetCpa", "targetCpaMicros")):
        v = _num(_g(c, *path))
        if v:
            return round(v / 1e6, 2)
    return None


def _target_roas(c: dict):
    for path in (("targetRoas", "targetRoas"), ("maximizeConversionValue", "targetRoas")):
        v = _num(_g(c, *path))
        if v:
            return v
    return None


def shape_campaigns(settings, metrics):
    """Enabled campaigns with their settings, and their 30 day totals where
    they have any (a campaign with no activity has no metrics row)."""
    out = {}
    for r in settings or []:
        c, b = r.get("campaign") or {}, r.get("campaignBudget") or {}
        cid = str(c.get("id") or "")
        if not _ID.fullmatch(cid):
            continue
        net = c.get("networkSettings") or {}
        amount = _num(b.get("amountMicros"))
        out[cid] = {"id": cid, "name": c.get("name") or cid, "channel": c.get("advertisingChannelType") or "",
                    "bidding": c.get("biddingStrategyType") or "",
                    "geo_type": _g(c, "geoTargetTypeSetting", "positiveGeoTargetType") or "",
                    "google_search": net.get("targetGoogleSearch"), "partners": net.get("targetSearchNetwork"),
                    "display": net.get("targetContentNetwork"),
                    "primary_status": c.get("primaryStatus") or "",
                    "reasons": [str(x) for x in c.get("primaryStatusReasons") or []],
                    "target_cpa": _target_cpa(c), "target_roas": _target_roas(c),
                    "budget_daily": round(amount / 1e6, 2) if amount is not None else None,
                    "budget_shared": bool(b.get("explicitlyShared")),
                    "cost": 0.0, "conversions": 0.0, "value": 0.0, "clicks": 0.0, "impressions": 0.0,
                    "all_conversions": 0.0, "is_share": None, "lost_budget": None, "lost_rank": None,
                    "top_is": None, "abs_top_is": None, "top_pct": None, "abs_top_pct": None, "locations": None}
    for r in metrics or []:
        cid = str(_g(r, "campaign", "id") or "")
        row = out.get(cid)
        if row is None:
            continue
        m = r.get("metrics") or {}
        present = _num(m.get("searchImpressionShare")) is not None
        row.update(cost=_money(m.get("costMicros")), conversions=round(_n(m.get("conversions")), 2),
                   value=round(_n(m.get("conversionsValue")), 2), clicks=_n(m.get("clicks")),
                   impressions=_n(m.get("impressions")), all_conversions=round(_n(m.get("allConversions")), 2),
                   is_share=_num(m.get("searchImpressionShare")),
                   lost_budget=_share(m, "searchBudgetLostImpressionShare", present),
                   lost_rank=_share(m, "searchRankLostImpressionShare", present),
                   top_is=_num(m.get("searchTopImpressionShare")),
                   abs_top_is=_num(m.get("searchAbsoluteTopImpressionShare")),
                   top_pct=_num(m.get("topImpressionPercentage")),
                   abs_top_pct=_num(m.get("absoluteTopImpressionPercentage")))
    return out


def shape_networks(rows):
    out = {}
    for r in rows or []:
        cid = str(_g(r, "campaign", "id") or "")
        net = str(_g(r, "segments", "adNetworkType") or "")
        m = r.get("metrics") or {}
        slot = out.setdefault(cid, {}).setdefault(net, {"cost": 0.0, "conversions": 0.0})
        slot["cost"] = round(slot["cost"] + _money(m.get("costMicros")), 2)
        slot["conversions"] = round(slot["conversions"] + _n(m.get("conversions")), 2)
    return out


def shape_locations(rows):
    """{campaign id: number of positive location criteria}."""
    out = {}
    for r in rows or []:
        cid = str(_g(r, "campaign", "id") or "")
        if not cid:
            continue
        out.setdefault(cid, 0)
        if not _g(r, "campaignCriterion", "negative"):
            out[cid] += 1
    return out


def shape_ad_groups(rows, metrics):
    out = {}
    for r in rows or []:
        g, c = r.get("adGroup") or {}, r.get("campaign") or {}
        gid = str(g.get("id") or "")
        if not gid:
            continue
        out[gid] = {"id": gid, "name": g.get("name") or gid, "type": g.get("type") or "",
                    "campaign_id": str(c.get("id") or ""), "campaign": c.get("name") or "",
                    "channel": c.get("advertisingChannelType") or "",
                    "cost": 0.0, "conversions": 0.0, "impressions": 0.0, "clicks": 0.0}
    for r in metrics or []:
        gid = str(_g(r, "adGroup", "id") or "")
        if gid in out:
            m = r.get("metrics") or {}
            out[gid].update(cost=_money(m.get("costMicros")), conversions=round(_n(m.get("conversions")), 2),
                            impressions=_n(m.get("impressions")), clicks=_n(m.get("clicks")))
    return out


def shape_ads(rows, metrics):
    by = {}
    for r in metrics or []:
        key = (str(_g(r, "adGroup", "id") or ""), str(_g(r, "adGroupAd", "ad", "id") or ""))
        m = r.get("metrics") or {}
        by[key] = {"impressions": _n(m.get("impressions")), "clicks": _n(m.get("clicks")),
                   "conversions": round(_n(m.get("conversions")), 2), "cost": _money(m.get("costMicros"))}
    out = []
    for r in rows or []:
        ad = _g(r, "adGroupAd") or {}
        gid, aid = str(_g(r, "adGroup", "id") or ""), str(_g(ad, "ad", "id") or "")
        row = {"id": aid, "ad_group_id": gid, "campaign_id": str(_g(r, "campaign", "id") or ""),
               "type": _g(ad, "ad", "type") or "", "strength": ad.get("adStrength") or "",
               "approval": _g(ad, "policySummary", "approvalStatus") or "",
               "impressions": 0.0, "clicks": 0.0, "conversions": 0.0, "cost": 0.0}
        row.update(by.get((gid, aid)) or {})
        out.append(row)
    return out


def shape_keywords(rows, metrics):
    """Positive keywords with their quality and 30 day totals, and the ad
    group negatives (for conflicts)."""
    by = {}
    for r in metrics or []:
        key = (str(_g(r, "adGroup", "id") or ""), str(_g(r, "adGroupCriterion", "criterionId") or ""))
        m = r.get("metrics") or {}
        present = _num(m.get("searchImpressionShare")) is not None
        by[key] = {"impressions": _n(m.get("impressions")), "clicks": _n(m.get("clicks")),
                   "cost": _money(m.get("costMicros")), "conversions": round(_n(m.get("conversions")), 2),
                   "is_share": _num(m.get("searchImpressionShare")),
                   "lost_rank": _share(m, "searchRankLostImpressionShare", present)}
    kws, negs = [], []
    for r in rows or []:
        k = r.get("adGroupCriterion") or {}
        gid, cid = str(_g(r, "adGroup", "id") or ""), str(_g(r, "campaign", "id") or "")
        text, match = _g(k, "keyword", "text") or "", _g(k, "keyword", "matchType") or ""
        if k.get("negative"):
            negs.append({"ad_group_id": gid, "campaign_id": cid, "text": text, "match": match})
            continue
        q = k.get("qualityInfo") or {}
        kid = str(k.get("criterionId") or "")
        row = {"id": kid, "ad_group_id": gid, "campaign_id": cid, "text": text, "match": match,
               "serving": k.get("systemServingStatus") or "", "qs": _num(q.get("qualityScore")),
               "ctr_q": q.get("searchPredictedCtr") or "", "rel_q": q.get("creativeQualityScore") or "",
               "lp_q": q.get("postClickQualityScore") or "",
               "impressions": 0.0, "clicks": 0.0, "cost": 0.0, "conversions": 0.0, "is_share": None,
               "lost_rank": None}
        row.update(by.get((gid, kid)) or {})
        kws.append(row)
    return kws, negs


def shape_search_terms(rows):
    """Round 140: only terms that cost money. K01 and K02 only ever flag
    those, S04 counts overlap that was paid for, and every term with an
    impression (most of them never clicked) can fill the read's limit on a
    mid size broad match account, where a capped read now decides nothing
    (Codex's R139-C02)."""
    out = []
    for r in rows or []:
        m = r.get("metrics") or {}
        if not _money(m.get("costMicros")):
            continue
        out.append({"term": _g(r, "searchTermView", "searchTerm") or "",
                    "status": _g(r, "searchTermView", "status") or "",
                    "ad_group_id": str(_g(r, "adGroup", "id") or ""), "campaign_id": str(_g(r, "campaign", "id") or ""),
                    "channel": _g(r, "campaign", "advertisingChannelType") or "",
                    "impressions": _n(m.get("impressions")), "clicks": _n(m.get("clicks")),
                    "cost": _money(m.get("costMicros")), "conversions": round(_n(m.get("conversions")), 2)})
    return out


def shape_negatives(campaign_rows, set_rows, shared_rows):
    """({campaign id: [(text, match)]}, {campaign id: [(text, match)]}) from
    the campaign's own negatives and the negative lists attached to it."""
    own = {}
    for r in campaign_rows or []:
        cid = str(_g(r, "campaign", "id") or "")
        own.setdefault(cid, []).append((_g(r, "campaignCriterion", "keyword", "text") or "",
                                        _g(r, "campaignCriterion", "keyword", "matchType") or ""))
    lists = {}
    for r in shared_rows or []:
        sid = str(_g(r, "sharedSet", "id") or "")
        lists.setdefault(sid, []).append((_g(r, "sharedCriterion", "keyword", "text") or "",
                                          _g(r, "sharedCriterion", "keyword", "matchType") or ""))
    shared = {}
    for r in set_rows or []:
        cid, sid = str(_g(r, "campaign", "id") or ""), str(_g(r, "sharedSet", "id") or "")
        shared.setdefault(cid, []).extend(lists.get(sid, []))
        shared.setdefault(cid, [])
    return own, shared


def shape_assets(account_rows, campaign_rows, ad_group_rows):
    acct = {}
    for r in account_rows or []:
        f = _g(r, "customerAsset", "fieldType") or ""
        acct[f] = acct.get(f, 0) + 1
    camp = {}
    for r in campaign_rows or []:
        cid, f = str(_g(r, "campaign", "id") or ""), _g(r, "campaignAsset", "fieldType") or ""
        slot = camp.setdefault(cid, {})
        slot[f] = slot.get(f, 0) + 1
    below = {}
    for r in ad_group_rows or []:
        cid, f = str(_g(r, "campaign", "id") or ""), _g(r, "adGroupAsset", "fieldType") or ""
        below.setdefault(f, set()).add(cid)
    return {"account": acct, "campaign": camp, "ad_group_campaigns": {k: sorted(v) for k, v in below.items()}}


def shape_simulations(rows):
    out = {}
    for r in rows or []:
        s = r.get("campaignSimulation") or {}
        cid = str(s.get("campaignId") or "")
        pts = []
        for p in _g(s, "budgetPointList", "points") or []:
            budget = _num(p.get("budgetAmountMicros"))
            if budget is None:
                continue
            pts.append({"budget": round(budget / 1e6, 2), "cost": _money(p.get("costMicros")),
                        "conversions": round(_n(p.get("biddableConversions")), 2),
                        "value": round(_n(p.get("biddableConversionsValue")), 2),
                        "clicks": _n(p.get("clicks")), "impressions": _n(p.get("impressions"))})
        if cid and pts:
            out[cid] = {"start": s.get("startDate") or "", "end": s.get("endDate") or "",
                        "points": sorted(pts, key=lambda x: x["budget"])}
    return out


def shape_qs_history(rows):
    return [{"week": _g(r, "segments", "week") or "", "ad_group_id": str(_g(r, "adGroup", "id") or ""),
             "impressions": _n(_g(r, "metrics", "impressions")),
             "qs": _num(_g(r, "metrics", "historicalQualityScore")),
             "rel_q": _g(r, "metrics", "historicalCreativeQualityScore") or "",
             "lp_q": _g(r, "metrics", "historicalLandingPageQualityScore") or "",
             "ctr_q": _g(r, "metrics", "historicalSearchPredictedCtr") or ""} for r in rows or []]


def shape_keyword_daily(rows):
    return [{"keyword": _g(r, "adGroupCriterion", "keyword", "text") or "", "date": _g(r, "segments", "date") or "",
             "cost": _money(_g(r, "metrics", "costMicros")), "conversions": _n(_g(r, "metrics", "conversions"))}
            for r in rows or []]


# ------------------------------------------------------------------ the read

def read_google(search, client: dict, today: dt.date, *, workers: int = WORKERS) -> dict:
    """The snapshot for one Google Ads account. `search(client, query,
    timeout=...)` returns the result rows of one page."""
    q = queries(today)
    start, end = window(today)
    raw, errors, capped = {}, {}, []

    def one(name):
        try:
            rows = search(client, q[name], timeout=TIMEOUT)
            return name, rows if isinstance(rows, list) else list(rows or []), ""
        except Exception as exc:  # noqa: BLE001 - each read fails alone, named
            return name, None, type(exc).__name__

    def rules():
        try:
            return RB.read_account(search, client, today), ""
        except Exception as exc:  # noqa: BLE001
            return None, type(exc).__name__

    limits = {name: min(PAGE, int(m.group(1))) if (m := re.search(r"LIMIT (\d+)", sql)) else PAGE
              for name, sql in q.items()}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        rules_future = pool.submit(rules)
        for name, rows, err in pool.map(one, list(q)):
            raw[name] = rows
            if err:
                errors[name] = err
            elif rows is not None and len(rows) >= limits[name]:
                capped.append(name)
                # A prefix cannot prove that omitted entities passed a check.
                raw[name] = None
                errors[name] = ROW_LIMIT
        rules_read, rules_err = rules_future.result()
    if rules_err:
        errors["rules"] = rules_err
    elif rules_read:
        # Individual method reads fail independently. Preserve those failures
        # at the snapshot boundary so the stored audit and its banner agree
        # with the checks that report data_needed.
        for name, error in (rules_read.get("errors") or {}).items():
            key = "rules_" + name
            errors[key] = error
            if error == ROW_LIMIT:
                capped.append(key)

    def ok(*names):
        return all(raw.get(n) is not None for n in names)

    campaigns = shape_campaigns(raw["campaign_settings"], raw["campaign_metrics"]) \
        if ok("campaign_settings", "campaign_metrics") else None
    locations = shape_locations(raw["locations"]) if ok("locations") else None
    if campaigns is not None and locations is not None:
        for cid, row in campaigns.items():
            row["locations"] = locations.get(cid, 0)
    keywords, ag_negatives = (shape_keywords(raw["keywords"], raw["keyword_metrics"])
                              if ok("keywords", "keyword_metrics") else (None, None))
    own, shared = (shape_negatives(raw["campaign_negatives"], raw["shared_sets"], raw["shared_negatives"])
                   if ok("campaign_negatives", "shared_sets", "shared_negatives") else (None, None))
    return {
        "platform": "gads", "state": "read",
        "window": {"start": start.isoformat(), "end": end.isoformat(), "days": WINDOW_DAYS},
        "account": dict(shape_customer(raw["customer"]) if ok("customer") else {"auto_tagging": None},
                        ecl=shape_ecl(raw["customer_ecl"]) if ok("customer_ecl") else None),
        "campaigns": campaigns,
        "networks": shape_networks(raw["networks"]) if ok("networks") else None,
        "actions": shape_actions(raw["actions"]) if ok("actions") else None,
        "action_daily": shape_action_daily(raw["action_daily"]) if ok("action_daily") else None,
        "ad_groups": shape_ad_groups(raw["ad_groups"], raw["ad_group_metrics"])
        if ok("ad_groups", "ad_group_metrics") else None,
        "ads": shape_ads(raw["ads"], raw["ad_metrics"]) if ok("ads", "ad_metrics") else None,
        "keywords": keywords, "ag_negatives": ag_negatives,
        "campaign_negatives": own, "shared_negatives": shared,
        "search_terms": shape_search_terms(raw["search_terms"]) if ok("search_terms") else None,
        "assets": (shape_assets(raw["account_assets"], raw["campaign_assets"], raw["ad_group_assets"])
                   if ok("account_assets", "campaign_assets", "ad_group_assets") else None),
        "simulations": shape_simulations(raw["simulations"]) if ok("simulations") else None,
        "qs_history": shape_qs_history(raw["qs_history"]) if ok("qs_history") else None,
        "keyword_daily": shape_keyword_daily(raw["keyword_daily"]) if ok("keyword_daily") else None,
        "rules": rules_read,
        "capped": sorted(capped),
        "errors": errors,
    }


# ------------------------------------------------------------------ round 142: the mature window and the delay

def mature_terms_query(win: dict) -> str:
    """Every paid search term over the mature window (search_policy.window),
    the same shape as the audit's own read."""
    return ("SELECT campaign.id, campaign.advertising_channel_type, ad_group.id, search_term_view.search_term, "
            "search_term_view.status, metrics.impressions, metrics.clicks, metrics.cost_micros, metrics.conversions "
            f"FROM search_term_view WHERE segments.date BETWEEN '{win['start']}' AND '{win['end']}' "
            "AND metrics.cost_micros > 0 ORDER BY metrics.cost_micros DESC LIMIT 5000")


def read_mature_terms(search, client: dict, win: dict | None) -> dict:
    """{state: complete | capped | unavailable | no_window, terms, window}.
    A read that fills its limit is withheld, as every read here is."""
    if not win:
        return {"state": "no_window", "terms": None, "window": None}
    try:
        rows = search(client, mature_terms_query(win), timeout=TIMEOUT)
        rows = rows if isinstance(rows, list) else list(rows or [])
    except Exception as exc:  # noqa: BLE001 - the verdicts then say data needed
        return {"state": "unavailable", "terms": None, "window": win, "error": type(exc).__name__}
    if len(rows) >= 5000:
        return {"state": "capped", "terms": None, "window": win, "error": ROW_LIMIT}
    return {"state": "complete", "terms": shape_search_terms(rows), "window": win}


GOAL_LEVELS_QUERY = ("SELECT conversion_goal_campaign_config.campaign, conversion_goal_campaign_config.goal_config_level, conversion_goal_campaign_config.custom_conversion_goal "
                     "FROM conversion_goal_campaign_config")


def read_goal_levels(search, client: dict) -> dict | None:
    """Round 142b: each campaign's conversion goal setting, {campaign id:
    CUSTOMER | CAMPAIGN}. CUSTOMER uses the account's goals; CAMPAIGN its
    own. None when the read fails or fills its limit (unread, never a guess)."""
    try:
        rows = search(client, GOAL_LEVELS_QUERY, timeout=TIMEOUT)
        rows = rows if isinstance(rows, list) else list(rows or [])
    except Exception:  # noqa: BLE001 - K02 then says the goals could not be read
        return None
    if len(rows) >= PAGE:
        return None
    out = {}
    for r in rows:
        cfg = r.get("conversionGoalCampaignConfig") or {}
        m = re.search(r"campaigns/([0-9]{1,20})", str(cfg.get("campaign") or ""))
        if m:
            out[m.group(1)] = ("CAMPAIGN" if cfg.get("customConversionGoal") else cfg.get("goalConfigLevel"))
    return out


def read_customer_goals(search, client: dict) -> dict | None:
    """Account-default goal eligibility, keyed by category and origin."""
    q = ("SELECT customer_conversion_goal.category, customer_conversion_goal.origin, "
         "customer_conversion_goal.biddable FROM customer_conversion_goal")
    try:
        rows = list(search(client, q, timeout=TIMEOUT) or [])
        if len(rows) >= PAGE:
            return None
        out = {}
        for row in rows:
            g = row.get("customerConversionGoal") or {}
            if not g.get("category") or not g.get("origin"):
                return None
            value = g.get("biddable", False)
            if not isinstance(value, bool):
                return None
            out[g["category"] + "|" + g["origin"]] = value
        return out
    except Exception:
        return None


def read_term_keywords(search, client: dict, win: dict | None) -> dict:
    """Round 142c (Codex, round 142b remaining 1): which keyword matched each
    search term over the mature window. {state: complete | capped |
    unavailable, map: {(ad group id, term): [{keyword, match, cost}]}}. A
    term can match through several keywords; a term with no keyword row
    (a dynamic or automatic match) is simply absent from the map."""
    if not win:
        return {"state": "unavailable", "map": {}}
    q = ("SELECT ad_group.id, search_term_view.search_term, segments.keyword.info.text, "
         "segments.keyword.info.match_type, metrics.cost_micros FROM search_term_view "
         f"WHERE segments.date BETWEEN '{win['start']}' AND '{win['end']}' AND metrics.cost_micros > 0 LIMIT 5000")
    try:
        rows = search(client, q, timeout=TIMEOUT)
        rows = rows if isinstance(rows, list) else list(rows or [])
    except Exception:  # noqa: BLE001 - the cards say the matched keyword was not read
        return {"state": "unavailable", "map": {}}
    if len(rows) >= 5000:
        return {"state": "capped", "map": {}}
    out = {}
    for r in rows:
        gid = str(_g(r, "adGroup", "id") or "")
        term = str(_g(r, "searchTermView", "searchTerm") or "")
        info = (_g(r, "segments", "keyword") or {}).get("info") or {}
        text = str(info.get("text") or "")
        if not gid or not term or not text:
            continue
        hits = out.setdefault((gid, term), [])
        hit = next((h for h in hits if h["keyword"] == text and h["match"] == str(info.get("matchType") or "")), None)
        if hit is None:
            hit = {"keyword": text, "match": str(info.get("matchType") or ""), "cost": 0.0}
            hits.append(hit)
        hit["cost"] = round(hit["cost"] + _n(_g(r, "metrics", "costMicros")) / 1e6, 2)
    return {"state": "complete", "map": out}


def read_group_keywords(search, client: dict, win: dict) -> dict | None:
    """Round 142b (Codex, remaining 5): each ad group's keywords' own totals
    over the same mature window, {ad group id: {cost, conversions, keywords}},
    shown beside its terms and never added to them. None when unread."""
    q = ("SELECT ad_group.id, metrics.cost_micros, metrics.conversions FROM keyword_view "
         f"WHERE segments.date BETWEEN '{win['start']}' AND '{win['end']}' LIMIT 10000")
    try:
        rows = search(client, q, timeout=TIMEOUT)
        rows = rows if isinstance(rows, list) else list(rows or [])
    except Exception:  # noqa: BLE001 - the cards say the parent totals were not read
        return None
    if len(rows) >= PAGE:
        return None
    from decimal import Decimal, InvalidOperation
    out = {}
    for r in rows:
        gid = str(_g(r, "adGroup", "id") or "")
        if not gid:
            return None
        # Round 142c: Google's JSON leaves a zero valued metric out of the row
        # (proto3), so an omitted field is that zero; a field that is present
        # and not a finite, non negative number makes the read unavailable.
        metrics = r.get("metrics") or {}
        try:
            vals = []
            for k in ("costMicros", "conversions"):
                raw = metrics[k] if k in metrics else 0
                # None and True read as "None" and "True", which Decimal refuses.
                v = Decimal(str(raw))
                if not v.is_finite() or v < 0:
                    return None
                vals.append(v)
            cost, conv = vals
        except (InvalidOperation, TypeError, ValueError):
            return None
        g = out.setdefault(gid, {"cost": Decimal(0), "conversions": Decimal(0), "keywords": 0})
        g["cost"] += cost / Decimal(1000000)
        g["conversions"] += conv
        g["keywords"] += 1
    return {gid: dict(g, cost=float(g["cost"]), conversions=float(g["conversions"])) for gid, g in out.items()}


LAG_BUCKET_DAYS = {  # the top of each of Google's buckets, in days
    "LESS_THAN_ONE_DAY": 1, "ONE_TO_TWO_DAYS": 2, "TWO_TO_THREE_DAYS": 3, "THREE_TO_FOUR_DAYS": 4,
    "FOUR_TO_FIVE_DAYS": 5, "FIVE_TO_SIX_DAYS": 6, "SIX_TO_SEVEN_DAYS": 7, "SEVEN_TO_EIGHT_DAYS": 8,
    "EIGHT_TO_NINE_DAYS": 9, "NINE_TO_TEN_DAYS": 10, "TEN_TO_ELEVEN_DAYS": 11, "ELEVEN_TO_TWELVE_DAYS": 12,
    "TWELVE_TO_THIRTEEN_DAYS": 13, "THIRTEEN_TO_FOURTEEN_DAYS": 14, "FOURTEEN_TO_TWENTY_ONE_DAYS": 21,
    "TWENTY_ONE_TO_THIRTY_DAYS": 30, "THIRTY_TO_FORTY_FIVE_DAYS": 45, "FORTY_FIVE_TO_SIXTY_DAYS": 60,
    "SIXTY_TO_NINETY_DAYS": 90}
COHORT_DAYS = 60


def delay_queries(today: dt.date) -> dict:
    end = today - dt.timedelta(days=1)
    c0 = end - dt.timedelta(days=COHORT_DAYS - 1)
    l0 = end - dt.timedelta(days=89)
    return {
        # Each day's conversions per action as Google reports them today;
        # kept read after read, this is how long a day keeps growing.
        "cohorts": ("SELECT segments.conversion_action, segments.date, metrics.all_conversions FROM customer "
                    f"WHERE segments.date BETWEEN '{c0}' AND '{end}' AND metrics.all_conversions > 0"),
        # Google's own split. It counts from the impression, not the click.
        "lag": ("SELECT segments.conversion_action, segments.conversion_lag_bucket, metrics.all_conversions "
                f"FROM campaign WHERE segments.date BETWEEN '{l0}' AND '{end}' AND metrics.all_conversions > 0"),
    }


def _action_id(value) -> str:
    m = re.search(r"conversionActions/([0-9]{1,20})", str(value or ""))
    return m.group(1) if m else ""


def read_delay_signals(search, client: dict, today: dt.date) -> dict:
    """{cohorts: {action id: {date: conversions}} | None, lag: {action id:
    {bucket: conversions}} | None, errors}. Each read fails alone."""
    out = {"cohorts": None, "lag": None, "errors": {}}
    q = delay_queries(today)
    for name in ("cohorts", "lag"):
        try:
            rows = search(client, q[name], timeout=TIMEOUT)
            rows = rows if isinstance(rows, list) else list(rows or [])
        except Exception as exc:  # noqa: BLE001
            out["errors"][name] = type(exc).__name__
            continue
        if len(rows) >= PAGE:
            out["errors"][name] = ROW_LIMIT
            continue
        got = {}
        for r in rows:
            aid = _action_id(_g(r, "segments", "conversionAction"))
            if not aid:
                continue
            key = (_g(r, "segments", "date") if name == "cohorts" else _g(r, "segments", "conversionLagBucket")) or ""
            if not key:
                continue
            slot = got.setdefault(aid, {})
            slot[key] = round(slot.get(key, 0.0) + _n(_g(r, "metrics", "allConversions")), 4)
        out[name] = got
    return out


# ------------------------------------------------------------------ round 178: Microsoft Ads (M1, slice 1)
#
# Microsoft has no query language: every metric is an asynchronous report
# (claude/september-reporting-msads-parity-map.md, section 3). The collector
# already lands seven of them in the warehouse in Google's column names
# (src/extract.py MSADS_REPORTS, tables msads_*), so the audit reads those,
# summed over the same 30 day window as Google's. The live entity reads
# (networks, locations, negatives, extensions, conversion goal settings,
# budget suggestions) come in the next Microsoft round; until then each one is
# None and named in `errors` as NOT_YET, so every check that needs it says it
# could not run. Nothing is read as zero because it was not read.

NOT_YET = "NotReadYet"
NO_ROWS = "NoRowsInWarehouse"
STALE = "WarehouseRowsStale"
MS_STALE_DAYS = 3
SKIPPED = "SkippedNoCampaignRead"
MS_TABLES = {"ms_campaigns": "msads_campaigns", "ms_ad_groups": "msads_ad_groups", "ms_ads": "msads_ads",
             "ms_keywords": "msads_keywords", "ms_search_terms": "msads_search_terms",
             # Round 180: the conversion goals the collector syncs, and their results by day.
             "ms_goals": "msads_conversion_catalog", "ms_goal_daily": "msads_conversion_actions",
             # Round 194: campaign results split by network (search partners).
             "ms_network_split": "msads_campaign_networks",
             # Round 278: each keyword's quality score on each day (12 weeks).
             "ms_qs_history": "msads_keyword_quality"}
# Reads the live adapter adds next round, by the snapshot key they fill.
# Round 179: Microsoft has no step simulation; its suggested budget is the
# live read ms_budget_opportunities, so "simulations" is not waited for.
# Round 277 (M2 reads housekeeping): locations, campaign negatives and the
# negative lists are read live now (ms_locations, ms_negatives and
# ms_negative_texts, each named in MS_LIVE when it does not answer), and
# Microsoft's G06, G04 and S07 judge from those. Naming them here too said
# "not read" for reads that answered, and a second time, with the wrong
# reason, for the ones that did not.
# Round 278: quality score history is read from the warehouse now
# (ms_qs_history), so it left this list too.
MS_NOT_YET = ("customer_ecl", "account_assets", "campaign_assets", "ad_group_assets",
              "keyword_daily", "rules")
# Round 179: the live reads (Campaign Management and Ad Insight), each named.
# Round 225 (review R225-3): the campaign goal read is one call, so it goes
# right after the goal read, never last, where a slow account's shared budget
# would run out first.
MS_LIVE = ("ms_live_campaigns", "ms_budget_opportunities", "ms_auto_tagging", "ms_live_goals", "ms_campaign_goals",
           "ms_locations", "ms_networks", "ms_negatives", "ms_negative_texts")
# Round 187: the location read is two or three calls per campaign, so it runs
# only for an account of at most this many campaigns in the window (speed
# first: the shared 20 second budget). Above it, locations stay unread, named.
MS_LOCATION_MAX = 25
TOO_MANY = "TooManyCampaignsToRead"
# Microsoft's location option in Google's words (round 187). The deprecated
# "searching for or viewing" option is converted by Microsoft to the default.
MS_INTENT = {"peoplein": "PRESENCE", "peopleinorsearchingfororviewingpages": "PRESENCE_OR_INTEREST",
             "peoplesearchingfororviewingpages": "PRESENCE_OR_INTEREST"}
NO_LOCATION = "NO_LOCATION"
# Round 188 review: the live reads that hold for one account only answer
# {"account_id", "value"}; one that read another account is not used.
MS_ONE_ACCOUNT = ("ms_auto_tagging", "ms_locations", "ms_live_goals", "ms_networks", "ms_negatives",
                  "ms_negative_texts", "ms_campaign_goals")
# Round 205: the four maps msads_terms.applicable takes, each a dict.
MS_TEXT_MAPS = ("campaign_neg", "group_neg", "lists_of_campaign", "list_items")


def ms_text_maps_ok(value) -> bool:
    """Round 205: the negative texts answer is a dict of exactly the four
    maps, each a dict. In campaign_neg, group_neg and list_items each value is
    a list of {"text", "match"} dicts or None (not retrieved); in
    lists_of_campaign each value is a list of list ids or None."""
    if not isinstance(value, dict) or set(value) != set(MS_TEXT_MAPS):
        return False
    for key in MS_TEXT_MAPS:
        got = value[key]
        if not isinstance(got, dict):
            return False
        for v in got.values():
            if v is None:
                continue
            if not isinstance(v, list):
                return False
            if key == "lists_of_campaign":
                if not all(isinstance(i, (str, int)) and not isinstance(i, bool) for i in v):
                    return False
            elif not all(isinstance(n, dict) and isinstance(n.get("text"), str) and n["text"].strip()
                         and n.get("match") in ("exact", "phrase") for n in v):
                return False   # review: Microsoft's negatives are exact or phrase, with a text
    return True


# Round 193: Microsoft's ad group networks. Syndicated puts an ad group on
# search partners; owned only (and a brand's retailer network) keeps it off.
MS_SYNDICATED = ("ownedandoperatedandsyndicatedsearch", "syndicatedsearchonly")
MS_NOT_SYNDICATED = ("ownedandoperatedonly", "inhousepromotion")
MS_AUDIENCE_OFF = -100
OTHER_ACCOUNT = "NotTheAccountOfTheseRows"


def ms_row_accounts(rows) -> set:
    """The Microsoft account ids the window's campaign rows name ("" when a
    row names none, which never matches an account)."""
    return {str(r.get("customer_id") or "") for r in rows or []}
# Round 186: how far the live goal read may be trusted for this client.
#   "full"     one account, read whole: Microsoft's list is every goal the
#              client has, so it replaces the catalog;
#   "windows"  a campaign scoped or several account client: the account's list
#              also holds goals of campaigns that are not this client's, so it
#              only refreshes the settings of goals the catalog already holds.
GOAL_FULL, GOAL_WINDOWS = "full", "windows"
EMPTY_ANSWER = "EmptyAnswer"
MS_LIMIT = 10000

# The latest value of a column over the window (names and statuses can change
# inside it), BigQuery standard SQL.
_LAST = "ARRAY_AGG({c} IGNORE NULLS ORDER BY date DESC LIMIT 1)[SAFE_OFFSET(0)] AS {a}"
_SUMS = ("SUM(cost) AS cost, SUM(conversions) AS conversions, SUM(clicks) AS clicks, "
         "SUM(impressions) AS impressions")


def _last(col: str, alias: str = "") -> str:
    return _LAST.format(c=col, a=alias or col)


def ms_queries() -> dict:
    """{read: SQL} over one table each ({t}), for @slug between @start and
    @end. Every read is grouped to one row per entity, so a read that fills
    MS_LIMIT is withheld like a capped Google read."""
    lim = f" LIMIT {MS_LIMIT}"
    where = " WHERE client_slug=@slug AND date BETWEEN @start AND @end "
    return {
        "ms_campaigns": (
            "SELECT campaign_id, " + ", ".join((_last("campaign_name"), _last("campaign_status"),
                                               _last("campaign_advertising_channel_type"),
                                               _last("campaign_bidding_strategy_type"), _last("customer_id"),
                                               _last("customer_descriptive_name"),
                                               _last("customer_currency_code"))) + ", "
            + _SUMS + ", SUM(conversions_value) AS conversions_value, SUM(all_conversions) AS all_conversions, "
            # Share weighted by the impressions of the days that report it:
            # an estimate across days, said so on the page.
            "SAFE_DIVIDE(SUM(search_impression_share * impressions), "
            "SUM(IF(search_impression_share IS NULL, 0, impressions))) AS is_share, "
            "SAFE_DIVIDE(SUM(search_budget_lost_impression_share * impressions), "
            "SUM(IF(search_budget_lost_impression_share IS NULL, 0, impressions))) AS lost_budget, "
            # Round 189: the loss to ad rank, weighted the same way.
            "SAFE_DIVIDE(SUM(search_rank_lost_impression_share * impressions), "
            "SUM(IF(search_rank_lost_impression_share IS NULL, 0, impressions))) AS lost_rank, "
            "COUNT(DISTINCT customer_currency_code) AS currencies, MAX(date) AS last_day "
            "FROM {t}" + where + "GROUP BY campaign_id" + lim),
        "ms_ad_groups": (
            "SELECT ad_group_id, " + ", ".join((_last("campaign_id"), _last("campaign_name"), _last("ad_group_name"),
                                               _last("ad_group_status"), _last("ad_group_type"))) + ", "
            + _SUMS + " FROM {t}" + where + "GROUP BY ad_group_id" + lim),
        "ms_ads": (
            "SELECT ad_group_id, ad_group_ad_ad_id, " + ", ".join((_last("campaign_id"), _last("ad_group_ad_ad_type"),
                                                                   _last("ad_group_ad_status"))) + ", "
            + _SUMS + " FROM {t}" + where + "GROUP BY ad_group_id, ad_group_ad_ad_id" + lim),
        "ms_keywords": (
            "SELECT ad_group_id, ad_group_criterion_criterion_id, " + ", ".join((
                _last("campaign_id"), _last("ad_group_criterion_keyword_text"),
                _last("ad_group_criterion_keyword_match_type"), _last("ad_group_criterion_status"),
                _last("ad_group_criterion_quality_info_quality_score"),
                _last("ad_group_criterion_quality_info_search_predicted_ctr"),
                _last("ad_group_criterion_quality_info_creative_quality_score"),
                _last("ad_group_criterion_quality_info_post_click_quality_score"))) + ", "
            + _SUMS + " FROM {t}" + where + "GROUP BY ad_group_id, ad_group_criterion_criterion_id" + lim),
        "ms_search_terms": (
            "SELECT campaign_id, ad_group_id, search_term_view_search_term AS term, " + _SUMS
            + " FROM {t}" + where + "AND cost > 0 GROUP BY campaign_id, ad_group_id, term" + lim),
        # Round 180: the catalog is the latest sync of each goal (it carries
        # no date; the window's parameters are carried, not used).
        "ms_goals": (
            "SELECT conversion_action_id, name, category, type, status, primary_for_goal, counting_type, "
            "tracking_status FROM {t} WHERE client_slug=@slug AND @start <= @end "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY conversion_action_id ORDER BY synced_at DESC) = 1" + lim),
        # Round 194: each campaign's 30 days on each network.
        "ms_network_split": (
            "SELECT campaign_id, ad_network_type, SUM(cost) AS cost, SUM(conversions) AS conversions, "
            "MAX(date) AS last_day FROM {t}" + where + "GROUP BY campaign_id, ad_network_type" + lim),
        # Round 278: Quality score history, one row per keyword per week
        # (weeks start on Monday, as Google's segments.week). The score is
        # weighed by the impressions of the days Microsoft scored, and those
        # are the row's impressions, so a day with no score weighs nothing.
        # The three parts are the week's last scored value. Read over
        # HISTORY_WEEKS weeks, not the audit's 30 days (read_microsoft).
        "ms_qs_history": (
            "SELECT DATE_TRUNC(date, WEEK(MONDAY)) AS week, ad_group_id, "
            "ad_group_criterion_criterion_id AS keyword_id, "
            "SUM(IF(historical_quality_score IS NULL, 0, impressions)) AS impressions, "
            "SAFE_DIVIDE(SUM(historical_quality_score * impressions), "
            "SUM(IF(historical_quality_score IS NULL, 0, impressions))) AS qs, "
            + ", ".join((_last("historical_creative_quality_score", "rel_q"),
                         _last("historical_landing_page_quality_score", "lp_q"),
                         _last("historical_search_predicted_ctr", "ctr_q")))
            # Review R278-2: the first day the table holds for this client,
            # so a week the collector read only part of is never judged.
            + ", MIN(MIN(date)) OVER () AS first_day"
            + " FROM {t}" + where + "AND impressions > 0 GROUP BY week, ad_group_id, keyword_id" + lim),
        # Round 180 review: grouped by goal id (a name can be shared or renamed).
        "ms_goal_daily": (
            "SELECT date, conversion_action_id AS goal_id, "
            + _last("conversion_action_name", "action") + ", SUM(all_conversions) AS conversions FROM {t}"
            + where + "GROUP BY date, goal_id" + lim),
    }


def ms_qs_history(rows):
    """Round 278: the warehouse's weekly rows in the shape shape_qs_history
    gives Google's, so ads_insights.history_series and Q05 read both alike."""
    out = []
    rows = [r for r in rows or [] if isinstance(r, dict)]
    # Review R278-2: a week that starts before the first day collected was
    # read in part (the collector's first run starts mid week), so it is left
    # out rather than judged on a few days.
    first = min((str(r.get("first_day") or "")[:10] for r in rows if r.get("first_day")), default="")
    for r in rows:
        if first and str(r.get("week") or "")[:10] < first:
            continue
        out.append({"week": str(r.get("week") or "")[:10], "ad_group_id": str(r.get("ad_group_id") or ""),
                    "impressions": _n(r.get("impressions")), "qs": _num(r.get("qs")),
                    "rel_q": str(r.get("rel_q") or ""), "lp_q": str(r.get("lp_q") or ""),
                    "ctr_q": str(r.get("ctr_q") or "")})
    return out


def _enabled(v) -> bool:
    return str(v or "").upper() == "ENABLED"


def ms_campaigns(rows):
    """Enabled campaigns with their 30 day totals, the shape shape_campaigns
    gives. Settings a report cannot carry (networks, locations, budget) are
    None, never a guess."""
    out = {}
    for r in rows or []:
        cid = str(r.get("campaign_id") or "")
        if not _ID.fullmatch(cid) or not _enabled(r.get("campaign_status")):
            continue
        out[cid] = {"id": cid, "name": r.get("campaign_name") or cid,
                    "channel": str(r.get("campaign_advertising_channel_type") or ""),
                    "bidding": str(r.get("campaign_bidding_strategy_type") or ""), "geo_type": "",
                    "google_search": None, "partners": None, "display": None, "primary_status": "", "reasons": [],
                    # Round 179 review: shared or not is unknown until the live read says.
                    "target_cpa": None, "target_roas": None, "budget_daily": None, "budget_shared": None,
                    "cost": round(_n(r.get("cost")), 2), "conversions": round(_n(r.get("conversions")), 2),
                    "value": round(_n(r.get("conversions_value")), 2), "clicks": _n(r.get("clicks")),
                    "impressions": _n(r.get("impressions")), "all_conversions": round(_n(r.get("all_conversions")), 2),
                    "is_share": _num(r.get("is_share")), "lost_budget": _num(r.get("lost_budget")),
                    # Round 189: Microsoft's loss to ad rank from the collector.
                    "lost_rank": _num(r.get("lost_rank")), "top_is": None, "abs_top_is": None, "top_pct": None, "abs_top_pct": None,
                    "locations": None}
    return out


def ms_account(rows) -> dict:
    """The account the campaign rows name. Two currencies in one window is
    no currency: money is never added across them."""
    rows = [r for r in rows or [] if r.get("customer_id")]
    if not rows:
        return {"auto_tagging": None, "ecl": None}
    cur = {str(r.get("customer_currency_code") or "").upper() for r in rows if r.get("customer_currency_code")}
    many = any(int(_n(r.get("currencies"))) > 1 for r in rows) or len(cur) > 1
    first = rows[0]
    return {"id": str(first.get("customer_id") or ""), "name": first.get("customer_descriptive_name") or "",
            "currency": "" if many else (cur.pop() if cur else ""), "timezone": "",
            # Microsoft's auto tagging (MSCLKID) is an account setting read in M1's live slice.
            "auto_tagging": None, "ecl": None}


def ms_ad_groups(rows, campaigns):
    out = {}
    for r in rows or []:
        gid, cid = str(r.get("ad_group_id") or ""), str(r.get("campaign_id") or "")
        if not gid or not _enabled(r.get("ad_group_status")) or cid not in campaigns:
            continue
        out[gid] = {"id": gid, "name": r.get("ad_group_name") or gid, "type": str(r.get("ad_group_type") or ""),
                    "campaign_id": cid, "campaign": campaigns[cid]["name"], "channel": campaigns[cid]["channel"],
                    "cost": round(_n(r.get("cost")), 2), "conversions": round(_n(r.get("conversions")), 2),
                    "impressions": _n(r.get("impressions")), "clicks": _n(r.get("clicks"))}
    return out


def ms_ads(rows, groups):
    """Ads that served in the window (the report has no row for an ad with no
    impressions). Microsoft has no ad strength and no policy summary in a
    report: both are left empty and the checks that need them do not apply."""
    out = []
    for r in rows or []:
        gid = str(r.get("ad_group_id") or "")
        if gid not in groups or not _enabled(r.get("ad_group_ad_status")):
            continue
        out.append({"id": str(r.get("ad_group_ad_ad_id") or ""), "ad_group_id": gid,
                    "campaign_id": groups[gid]["campaign_id"], "type": str(r.get("ad_group_ad_ad_type") or ""),
                    "strength": "", "approval": "", "impressions": _n(r.get("impressions")),
                    "clicks": _n(r.get("clicks")), "conversions": round(_n(r.get("conversions")), 2),
                    "cost": round(_n(r.get("cost")), 2)})
    return out


def ms_keywords(rows, groups):
    kws = []
    for r in rows or []:
        gid = str(r.get("ad_group_id") or "")
        if gid not in groups or not _enabled(r.get("ad_group_criterion_status")):
            continue
        kws.append({"id": str(r.get("ad_group_criterion_criterion_id") or ""), "ad_group_id": gid,
                    "campaign_id": groups[gid]["campaign_id"],
                    "text": r.get("ad_group_criterion_keyword_text") or "",
                    "match": str(r.get("ad_group_criterion_keyword_match_type") or ""), "serving": "",
                    "qs": _num(r.get("ad_group_criterion_quality_info_quality_score")),
                    "ctr_q": r.get("ad_group_criterion_quality_info_search_predicted_ctr") or "",
                    "rel_q": r.get("ad_group_criterion_quality_info_creative_quality_score") or "",
                    "lp_q": r.get("ad_group_criterion_quality_info_post_click_quality_score") or "",
                    "impressions": _n(r.get("impressions")), "clicks": _n(r.get("clicks")),
                    "cost": round(_n(r.get("cost")), 2), "conversions": round(_n(r.get("conversions")), 2),
                    "is_share": None, "lost_rank": None})
    return kws


def ms_search_terms(rows, campaigns):
    """Paid terms (the read keeps cost > 0). Microsoft reports no added or
    excluded status for a term, so status is empty here; read_microsoft then
    rebuilds it in Google's words from the keyword and negative text reads
    (round 209, ms_term_status). A term whose status cannot be known keeps
    it empty, and the checks that rely on it skip that term."""
    out = []
    for r in rows or []:
        cid = str(r.get("campaign_id") or "")
        if cid not in campaigns or not _n(r.get("cost")):
            continue
        out.append({"term": r.get("term") or "", "status": "", "ad_group_id": str(r.get("ad_group_id") or ""),
                    "campaign_id": cid, "channel": campaigns[cid]["channel"],
                    "impressions": _n(r.get("impressions")), "clicks": _n(r.get("clicks")),
                    "cost": round(_n(r.get("cost")), 2), "conversions": round(_n(r.get("conversions")), 2)})
    return out


# Round 209: msads_terms' values in Google's words, so the checks written
# for Google (k01, the mature terms records) read Microsoft's terms as is.
# Unknown is empty: those terms stay skipped, exactly as before the rebuild.
MS_TERM_STATUS = {"added": "ADDED", "excluded": "EXCLUDED", "added_excluded": "ADDED_EXCLUDED",
                  "none": "NONE", "unknown": ""}


def ms_term_in_scope(t: dict, campaigns: dict) -> bool:
    """Round 209: a term the negative texts read was asked about (a search
    campaign that spends, an ad group id): the same pairs read_microsoft
    hands that read. Only these can name the read's failure; any other term
    was never in its scope (no check of search terms judges it)."""
    c = campaigns.get(str(t.get("campaign_id") or "")) or {}
    return c.get("channel") == "SEARCH" and (c.get("cost") or 0) > 0 and bool(t.get("ad_group_id"))


def ms_paused_keywords(rows, groups):
    """Round 209: {ad group id: set of word tuples} of the paused keywords
    (not enabled, not deleted) of the ad groups the snapshot keeps, from
    the raw keyword rows: ms_keywords keeps only the enabled ones, and
    Google's ADDED may count a paused keyword, so a term only a paused
    keyword matches cannot be called none."""
    try:
        from src.msads_api import _words
    except ImportError:  # pragma: no cover - package layout
        from msads_api import _words
    out = {}
    for r in rows or []:
        gid = str(r.get("ad_group_id") or "")
        if gid in (groups or {}) and str(r.get("ad_group_criterion_status") or "").upper() == "PAUSED":
            out.setdefault(gid, set()).add(tuple(_words(r.get("ad_group_criterion_keyword_text") or "")))
    return out


KEYWORDS_UNREAD, PAUSED_KEYWORD = "KeywordsUnread", "PausedKeyword"


def ms_term_status(terms, keywords, groups, texts, campaigns, paused=None, texts_error=None):
    """Round 209: give each snapshot search term its
    rebuilt status (risk R2, read only), in place: "status" in Google's
    words, and "excluded_by" {text, match} when a negative blocks it. The
    keywords are the enabled ones of the term's ad group; keywords not
    read, or an ad group the snapshot did not keep (its keywords were not
    kept either), are unknown. A term only a paused keyword of its ad group
    matches (paused {ad group id: word tuples}) is unknown too. The
    negatives come from the four maps; texts {} (no pair was read) or None
    (not read) are unknown.
    Round 209: each (campaign, ad group) pair's negatives are gathered and
    prepared once (msads_terms.compile_negatives) and each ad group's
    keywords are a set of word tuples, so a term costs a few lookups, not a
    pass over every negative; the answer is msads_terms.status' own.
    Returns ms_terms_unknown: None when every term in the read's scope
    (ms_term_in_scope) is known, else {"terms", "cost", "why"}: why is the
    negative texts' failure (texts_error, or IncompleteAnswer for an answer
    that left the pair out), else KeywordsUnread, else PausedKeyword."""
    try:
        import msads_terms as MT
        from src.msads_api import _words
    except ImportError:  # pragma: no cover - package layout
        from portal import msads_terms as MT
        from msads_api import _words
    by_group = None
    if keywords is not None and groups is not None:
        by_group = {}
        for k in keywords:
            by_group.setdefault(str(k.get("ad_group_id") or ""), set()).add(tuple(_words(k.get("text") or "")))
    paused = paused or {}
    maps = texts if isinstance(texts, dict) and all(isinstance(texts.get(m), dict) for m in MS_TEXT_MAPS) else None
    prepared, split = {}, {}
    count, cost, whys = 0, 0.0, set()
    empty = frozenset()
    for t in terms or []:
        cid, gid = str(t.get("campaign_id") or ""), str(t.get("ad_group_id") or "")
        kept = by_group is not None and gid in groups
        kws = by_group.get(gid, empty) if kept else None
        key = (cid, gid)
        if key not in prepared:
            negs = MT.applicable(cid, gid, **{m: maps[m] for m in MS_TEXT_MAPS}) if maps is not None else None
            prepared[key] = MT.compile_negatives(negs, split)
        words = tuple(_words(t.get("term") or ""))
        got = MT.status_fast(words, kws, prepared[key])
        why = None
        if got["status"] == MT.UNKNOWN:
            why = KEYWORDS_UNREAD if not kept else (texts_error or "IncompleteAnswer")
        elif got["status"] in (MT.NONE, MT.EXCLUDED) and words and words in paused.get(gid, empty):
            got, why = {"status": MT.UNKNOWN, "by": None}, PAUSED_KEYWORD
        t["status"] = MS_TERM_STATUS[got["status"]]
        t.pop("excluded_by", None)
        if got["status"] in (MT.EXCLUDED, MT.ADDED_EXCLUDED) and isinstance(got["by"], dict):
            t["excluded_by"] = {"text": got["by"].get("text"), "match": got["by"].get("match")}
        if why and ms_term_in_scope(t, campaigns):
            count += 1
            cost += t.get("cost") or 0
            whys.add(why)
    if not count:
        return None
    for w in sorted(whys - {KEYWORDS_UNREAD, PAUSED_KEYWORD}) + [KEYWORDS_UNREAD, PAUSED_KEYWORD]:
        if w in whys:
            return {"terms": count, "cost": round(cost, 2), "why": w}


def ms_actions(rows):
    """Round 180: Microsoft's conversion goals in the snapshot's action shape.
    A goal is primary when it is active and not excluded from bidding.
    ExcludeFromBidding exists only for customers in Microsoft's Include in
    Conversions pilot and defaults to false, so a goal without it counts. The
    click window is not in the catalog: lookback stays None unless the live
    goal read (round 186) carries ConversionWindowInMinutes, then it is in
    days (Microsoft allows 1 minute to 90 days)."""
    out = []
    for r in rows or []:
        name = str(r.get("name") or "")
        if not name:
            continue
        status = str(r.get("status") or "").upper()
        included = r.get("primary_for_goal") not in (False, "false", "FALSE", "False")
        out.append({"id": str(r.get("conversion_action_id") or ""), "name": name,
                    "category": str(r.get("category") or ""), "primary": status == "ENABLED" and included,
                    "counting_type": str(r.get("counting_type") or ""), "include": included,
                    "origin": "MICROSOFT", "type": str(r.get("type") or ""),
                    "lookback": _ms_window_days(r.get("lookback_minutes")),
                    "ga4_property": "", "ga4_event": "", "tracking_status": str(r.get("tracking_status") or "")})
    return out


def _ms_window_days(minutes):
    """ConversionWindowInMinutes in days; anything outside Microsoft's own
    range (1 to 129600 minutes) is unknown, never a short window."""
    m = _num(minutes)
    if m is None or not 1 <= m <= 129600:
        return None
    return round(m / 1440, 4)


# The settings the live goal read refreshes on a goal the catalog holds.
_GOAL_SETTINGS = ("category", "primary", "counting_type", "include", "type", "lookback", "tracking_status")


def ms_merge_goals(actions, live_rows, scope: str):
    """Round 186: the live goal read over the catalog's goals. Returns
    (actions, source): source "full" when Microsoft's list replaced the
    catalog, "windows" when it refreshed the catalog's own goals by id, None
    when the live read gave nothing to use. A goal the catalog does not hold
    is never added under "windows" (it can belong to another client's
    campaigns), and a goal the live read does not list keeps the catalog's
    settings and an unknown window."""
    if not live_rows:
        # Round 186 review: an empty answer is never "no goal" (round 180's
        # rule for the catalog, and the collector's "empty never deletes").
        return actions, None
    live = ms_actions(live_rows)
    if scope == GOAL_FULL:
        return live, GOAL_FULL
    if actions is None:
        return None, None
    by_id = {a["id"]: a for a in live if a.get("id")}
    out = []
    for a in actions:
        got = by_id.get(a.get("id"))
        out.append(dict(a, **{k: got[k] for k in _GOAL_SETTINGS}) if got else dict(a))
    return out, GOAL_WINDOWS


def ms_action_daily(rows, actions=None):
    """Each goal's results by day, named by the catalog's name for its id
    (the name the checks match on), else the name the row carries."""
    names = {a["id"]: a["name"] for a in actions or [] if a.get("id")}
    return [{"action": names.get(str(r.get("goal_id") or "")) or str(r.get("action") or ""),
             # Round 186 review: the id too, so T07 counts two same named goals apart.
             "goal_id": str(r.get("goal_id") or ""),
             "date": str(r.get("date") or "")[:10], "conversions": _n(r.get("conversions"))} for r in rows or []]


def ms_apply_live(campaigns: dict, live_rows, opportunities) -> None:
    """Round 179: the live campaign read fills what a report cannot carry:
    the daily budget and the bid strategy (a live value wins over the
    report's join). A suggested budget rides on its campaign. A campaign the
    live read does not list keeps None: unknown, never a guess."""
    for r in live_rows or []:
        c = campaigns.get(str(r.get("id") or ""))
        if c is None:
            continue
        budget = _num(r.get("daily_budget"))
        c["budget_daily"] = round(budget, 2) if budget is not None else None
        c["budget_shared"] = bool(r.get("budget_id"))
        # Round 193: the campaign's audience ads bid adjustment (None: Microsoft's default).
        c["ms_audience_read"] = True
        c["ms_audience_adjust"] = _num(r.get("audience_adjust"))
        if r.get("bidding"):
            c["bidding"] = str(r["bidding"])
    for o in opportunities or []:
        c = campaigns.get(str(o.get("campaign_id") or ""))
        rec = _num(o.get("recommended"))
        if c is not None and rec is not None:
            c["ms_suggestion"] = {"current": _num(o.get("current")), "recommended": round(rec, 2),
                                  "shared": c.get("budget_shared") is not False,
                                  "more_clicks": _num(o.get("more_clicks")),
                                  "more_impressions": _num(o.get("more_impressions"))}


def ms_apply_locations(campaigns: dict, rows) -> bool:
    """Round 187: {campaign_id, locations, intent} rows from the live read.
    `locations` counts the active places a campaign targets (locations and
    radii, exclusions left out); `intent` is Microsoft's IntentOption. A
    campaign with no place has no location option to judge (G06 covers it);
    one with places and no readable option keeps "" (unknown, G01 waits).
    True only when every campaign was answered."""
    by_id = {str(r.get("campaign_id") or ""): r for r in rows or []}
    for cid, c in campaigns.items():
        r = by_id.get(cid)
        if r is None:
            continue
        n = int(_n(r.get("locations")))
        c["locations"] = n
        c["geo_type"] = MS_INTENT.get(str(r.get("intent") or "").lower(), "") if n else NO_LOCATION
    return bool(campaigns) and all(cid in by_id for cid in campaigns)


def ms_network_split(rows, campaigns: dict, end: dt.date):
    """Round 194: {campaign id: {network: {cost, conversions}}}, the shape
    shape_networks gives Google, for the window's campaigns. None (with the
    reason) when it cannot be trusted whole: a spending search campaign with
    no row (the collector has not loaded it), or rows that stop days before
    the window's end. Never a zero for an unread campaign."""
    out, last = {}, {}
    for r in rows or []:
        cid = str(r.get("campaign_id") or "")
        if cid not in campaigns:
            continue
        last[cid] = max(last.get(cid, ""), str(r.get("last_day") or "")[:10])
        slot = out.setdefault(cid, {}).setdefault(str(r.get("ad_network_type") or "OTHER"),
                                                  {"cost": 0.0, "conversions": 0.0})
        slot["cost"] = round(slot["cost"] + _n(r.get("cost")), 2)
        slot["conversions"] = round(slot["conversions"] + _n(r.get("conversions")), 2)
    # Review: only a campaign that may run on partners needs its split (the
    # live read says False for one kept on Microsoft's own sites).
    spending = [cid for cid, c in campaigns.items() if c.get("channel") == "SEARCH" and (c.get("cost") or 0) > 0]
    if any(cid not in out for cid in spending if campaigns[cid].get("partners") is not False):
        return None, NO_ROWS
    required = [cid for cid in spending if campaigns[cid].get("partners") is not False]
    if any(not last.get(cid) for cid in required):
        return None, NO_ROWS
    if any(last[cid] < (end - dt.timedelta(days=MS_STALE_DAYS)).isoformat() for cid in required):
        return None, STALE
    return out, ""


def ms_apply_networks(campaigns: dict, rows) -> bool:
    """Round 193: {campaign_id, ad_groups} rows from the live ad group read,
    over a campaign's active ad groups only.
      partners  True when one is on syndicated search partners, False when
                every one is on owned sites only, None when one network is
                unreadable and none is syndicated;
      display   True when one shows audience ads (its own adjustment, or the
                campaign's when it sets none, above minus 100), False when
                every one keeps them off, None when one sets none and its
                campaign sets none (or was not read): Microsoft's default.
    A campaign with no active ad group serves nothing: both False. True only
    when every campaign asked was answered. Review: Microsoft gives an
    adjustment only to a customer on the Microsoft Audience Network, so a
    value that is set (0 included) says the account is on it; a missing one
    does not, so it stays unknown."""
    by_id = {str(r.get("campaign_id") or ""): r for r in rows or []}
    for cid, c in campaigns.items():
        r = by_id.get(cid)
        if r is None:
            continue
        active = [g for g in r.get("ad_groups") or [] if str(g.get("status") or "").lower() == "active"]
        nets = [str(g.get("network") or "").lower() for g in active]
        if any(n in MS_SYNDICATED for n in nets):
            c["partners"] = True
        elif all(n in MS_NOT_SYNDICATED for n in nets):
            c["partners"] = False
        else:
            c["partners"] = None
        camp_adj = c.get("ms_audience_adjust") if c.get("ms_audience_read") else None
        shows = []
        for g in active:
            adj = _num(g.get("audience_adjust"))
            adj = camp_adj if adj is None else adj
            shows.append(None if adj is None else adj > MS_AUDIENCE_OFF)
        c["display"] = True if any(v is True for v in shows) else (False if all(v is False for v in shows) else None)
        c["ad_groups_read"] = True
    return bool(by_id) and all(cid in by_id for cid in campaigns)


def read_ms_mature_terms(fetch, campaigns: dict | None, win: dict | None, *, first_day=None, keywords=None,
                         groups=None, texts=None, paused=None, texts_error=None) -> dict:
    """Round 217 (Microsoft M1, terms page slice 1): Microsoft's paid search
    terms over the mature window, the same shape as read_mature_terms
    ({state, terms, window}) plus `unknown` from the status rebuild (round
    209). States: no_window; not_collected when the collector's first day
    (`first_day`, an ISO date) is after the window's start or is not known,
    so a short history never reads as no spend; unavailable when the read or
    the campaigns failed; capped at MS_LIMIT; complete. Round 224: read by
    the Microsoft audit run (ads_store.run); the page comes in slice 2b."""
    if not win:
        return {"state": "no_window", "terms": None, "window": None}
    first = str(first_day or "")[:10]
    if not first or first > str(win.get("start") or ""):
        return {"state": "not_collected", "terms": None, "window": win, "first_day": first or None}
    if campaigns is None:
        return {"state": "unavailable", "terms": None, "window": win, "error": "CampaignsUnread"}
    try:
        start, end = dt.date.fromisoformat(win["start"]), dt.date.fromisoformat(win["end"])
        rows = fetch("ms_search_terms", ms_queries()["ms_search_terms"], start, end)
        rows = rows if isinstance(rows, list) else list(rows or [])
    except Exception as exc:  # noqa: BLE001 - the verdicts then say data needed
        return {"state": "unavailable", "terms": None, "window": win, "error": type(exc).__name__}
    if len(rows) >= MS_LIMIT:
        return {"state": "capped", "terms": None, "window": win, "error": ROW_LIMIT}
    try:
        terms = ms_search_terms(rows, campaigns)
        # Review R217-1: a campaign not in `campaigns` (paused or removed since
        # the window) loses its terms; they are counted, never silently gone.
        kept = {id(r) for r in rows if str(r.get("campaign_id") or "") in campaigns}
        gone = [r for r in rows if id(r) not in kept and _n(r.get("cost"))]
        dropped = {"terms": len(gone), "cost": round(sum(_n(r.get("cost")) for r in gone), 2)} if gone else None
    except Exception as exc:  # noqa: BLE001 - review R224-2: a bad row is unavailable, never a failed audit
        return {"state": "unavailable", "terms": None, "window": win, "error": type(exc).__name__}
    try:
        unknown = ms_term_status(terms, keywords, groups, texts, campaigns, paused, texts_error)
    except Exception as exc:  # noqa: BLE001 - review R217-4: every status stays unknown
        for t in terms:
            t["status"] = ""
        unknown = {"terms": len(terms), "cost": round(sum(t["cost"] for t in terms), 2),
                   "why": type(exc).__name__}
    return {"state": "complete", "terms": terms, "window": win, "unknown": unknown, "dropped": dropped,
            "first_day": first}


def read_microsoft(client: dict, today: dt.date, *, fetch=None, connected: bool | None = None, live=None,
                   goal_scope: str = GOAL_WINDOWS) -> dict:
    """The snapshot for one Microsoft Ads account, from the warehouse.
    `fetch(name, sql_template, start, end)` returns the grouped rows of one
    msads_* read (the routes run it on BigQuery); None means no reader, and
    nothing is read. Each read fails alone. `live(name)` (round 179) answers
    the live reads in MS_LIVE; None leaves them unread and named.
    `goal_scope` (round 186) says how far the live goal read may be trusted;
    the default is the careful one."""
    start, end = window(today)
    win = {"start": start.isoformat(), "end": end.isoformat(), "days": WINDOW_DAYS}
    if fetch is None or connected is False:
        return {"platform": "msads", "state": "not_connected", "window": win, "errors": {}}
    q = ms_queries()
    raw, errors, capped = {}, {}, []
    reason = ""

    s_hist = end - dt.timedelta(days=7 * HISTORY_WEEKS - 1)

    def one(name):
        try:
            # Round 278: quality score history reads its 12 weeks.
            rows = fetch(name, q[name], s_hist if name == "ms_qs_history" else start, end)
            return name, rows if isinstance(rows, list) else list(rows or []), ""
        except Exception as exc:  # noqa: BLE001 - each read fails alone, named
            return name, None, type(exc).__name__

    with ThreadPoolExecutor(max_workers=min(WORKERS, len(q))) as pool:
        for name, rows, err in pool.map(one, list(q)):
            raw[name] = rows
            if err:
                errors[name] = err
            elif rows is not None and len(rows) >= MS_LIMIT:
                capped.append(name)
                raw[name] = None
                errors[name] = ROW_LIMIT
    for name in MS_NOT_YET:
        errors[name] = NOT_YET
    # Round 178 review: no campaign rows, or rows that stop days before the
    # window's end, are a collector that has not loaded (or stopped), never a
    # clean account. The audit then has no spend to judge and says so.
    got = raw.get("ms_campaigns")
    if got is not None:
        last = max((str(r.get("last_day") or "")[:10] for r in got), default="")
        if not got:
            raw["ms_campaigns"], errors["ms_campaigns"] = None, NO_ROWS
            reason = ("no Microsoft Ads campaign rows are in the warehouse for these 30 days, so the collector "
                      "has not loaded this account yet")
        elif last and last < (end - dt.timedelta(days=MS_STALE_DAYS)).isoformat():
            raw["ms_campaigns"], errors["ms_campaigns"] = None, STALE
            reason = f"the Microsoft Ads rows in the warehouse stop on {last}, so the collector is behind"
    if raw.get("ms_qs_history") is not None and not raw["ms_qs_history"]:
        # Round 278: no scored row is a table the collector has not filled
        # yet (its first run after the ship), never a flat history.
        raw["ms_qs_history"], errors["ms_qs_history"] = None, NO_ROWS
    if raw.get("ms_goals") is not None and not raw["ms_goals"]:
        # Round 180: no goal synced is not "no goal": the catalog was never written.
        raw["ms_goals"], errors["ms_goals"] = None, NO_ROWS
    campaigns = ms_campaigns(raw["ms_campaigns"]) if raw.get("ms_campaigns") is not None else None
    actions = ms_actions(raw["ms_goals"]) if raw.get("ms_goals") is not None else None
    got_live = {}
    account_lists = None   # round 214: the account's own negative lists
    for name in MS_LIVE:
        if live is None:
            errors[name] = NOT_YET
            continue
        if campaigns is None:
            # Round 179 review: no audit without campaigns, so no live call.
            errors[name] = SKIPPED
            continue
        if name == "ms_locations" and len(campaigns) > MS_LOCATION_MAX:
            errors[name] = TOO_MANY
            continue
        if name == "ms_locations" and not campaigns:
            continue   # nothing enabled in the window: nothing to read
        if name == "ms_campaign_goals" and not campaigns:
            got_live[name] = []
            continue   # no campaign in the window: nothing to read
        search_ids = sorted(cid for cid, c in campaigns.items() if c.get("channel") == "SEARCH")
        if name == "ms_networks" and len(search_ids) > MS_LOCATION_MAX:
            errors[name] = TOO_MANY
            continue
        if name == "ms_networks" and not search_ids:
            continue   # no search campaign: G02 and G03 do not apply
        spending_ids = [cid for cid in search_ids if (campaigns[cid].get("cost") or 0) > 0]
        if name == "ms_negatives" and len(spending_ids) > MS_LOCATION_MAX:
            errors[name] = TOO_MANY
            continue
        if name == "ms_negatives" and not spending_ids:
            got_live[name] = []
            continue   # no spending search campaign: G04 does not apply
        pairs = []
        if name == "ms_negative_texts":
            # Round 205: the ad groups that served paid search terms in a
            # spending search campaign. Too many campaigns is named as for the
            # other per campaign reads; no search term rows means there is no
            # term to rebuild, so the read is skipped; no such pair means
            # nothing applies, an empty answer with no call.
            if len(spending_ids) > MS_LOCATION_MAX:
                errors[name] = TOO_MANY
                continue
            if raw.get("ms_search_terms") is None:
                errors[name] = SKIPPED
                continue
            spending = set(spending_ids)
            cost = {}
            for r in raw["ms_search_terms"]:
                if not isinstance(r, dict):
                    continue
                key = (str(r.get("campaign_id") or ""), str(r.get("ad_group_id") or ""))
                if key[0] in spending and key[1] and _n(r.get("cost")) > 0:
                    cost[key] = cost.get(key, 0.0) + _n(r.get("cost"))
            # Review: the ad group call cap is spent where the money is, the
            # most spent first, then by id, so the order stays stable.
            pairs = sorted(cost, key=lambda k: (-round(cost[k], 2), k))
            if not pairs:
                got_live[name] = {}
                continue
        try:
            # Round 187: the location read is per campaign, so it is handed
            # the client's own campaigns (never another client's). Round 193:
            # the ad group read, the client's own search campaigns.
            rows = live(name, sorted(campaigns)) if name == "ms_locations" else \
                live(name, search_ids) if name == "ms_networks" else \
                live(name, spending_ids) if name == "ms_negatives" else \
                live(name, [list(p) for p in pairs]) if name == "ms_negative_texts" else live(name)
            if name in MS_ONE_ACCOUNT:
                # Round 188 review: these answers name the account the live
                # call read, and count only when it is the one account every
                # campaign row of the window names (a client moved between
                # accounts inside the window is not judged on either).
                got = rows if isinstance(rows, dict) else {}
                acct = str(got.get("account_id") or "")
                if not acct or ms_row_accounts(raw.get("ms_campaigns")) != {acct}:
                    errors[name] = OTHER_ACCOUNT
                    continue
                if name == "ms_negative_texts":
                    # Round 214: the account's own lists, when that read answered.
                    al = got.get("account_lists")
                    account_lists = al if isinstance(al, list) and all(
                        isinstance(i, str) and i.isdigit() for i in al) else None
                rows = got.get("value")
            if name == "ms_auto_tagging":
                # Round 188: one setting, True or False; anything else is unread.
                if rows is True or rows is False:
                    got_live[name] = rows
                else:
                    errors[name] = EMPTY_ANSWER
                continue
            if name == "ms_negative_texts":
                # Round 205: exactly the four maps, each well formed, or the
                # read is unread (a half answer would make a term's status
                # look known when it is not).
                if ms_text_maps_ok(rows):
                    got_live[name] = {k: rows[k] for k in MS_TEXT_MAPS}
                    got_live["ms_account_lists"] = account_lists
                else:
                    errors[name] = "IncompleteAnswer"
                continue
            if name == "ms_campaign_goals":
                # Round 225: only a list of dicts is read; anything else is unread.
                if isinstance(rows, list) and all(isinstance(r, dict) for r in rows):
                    got_live[name] = rows
                else:
                    errors[name] = "IncompleteAnswer"
                continue
            got_live[name] = rows if isinstance(rows, list) else list(rows or [])
        except Exception as exc:  # noqa: BLE001 - each read fails alone, named
            errors[name] = type(exc).__name__
    if campaigns is not None:
        ms_apply_live(campaigns, got_live.get("ms_live_campaigns"), got_live.get("ms_budget_opportunities"))
    if campaigns is not None and "ms_locations" in got_live:
        if not ms_apply_locations(campaigns, got_live["ms_locations"]):
            errors["ms_locations"] = "IncompleteAnswer"
    if campaigns is not None and "ms_networks" in got_live:
        # Round 193: after the campaign read, so an ad group that sets no
        # adjustment takes its campaign's.
        searching = {cid: c for cid, c in campaigns.items() if c.get("channel") == "SEARCH"}
        if not ms_apply_networks(searching, got_live["ms_networks"]):
            errors["ms_networks"] = "IncompleteAnswer"
    ms_negatives = None
    if campaigns is not None and "ms_negatives" in got_live:
        # Round 195: {campaign id: True, False or None}; complete or not at all.
        by_id = {str(r.get("campaign_id") or ""): r.get("has") for r in got_live["ms_negatives"]
                 if isinstance(r, dict)}
        want = [cid for cid, c in campaigns.items() if c.get("channel") == "SEARCH" and (c.get("cost") or 0) > 0]
        if all(cid in by_id for cid in want):
            ms_negatives = {cid: by_id[cid] if by_id[cid] in (True, False) else None for cid in want}
        else:
            errors["ms_negatives"] = "IncompleteAnswer"
    # Round 225 (review R224-6): {campaign id: its own goal ids, [] for none,
    # or None unread} for the campaigns of the window; None when not read.
    campaign_goals = None
    # Like the negative texts (round 205), a failed goal read is kept beside
    # the answer, not in the run's errors: it decides only whether K02 judges
    # a campaign's terms, so it never turns a complete 30 day audit partial.
    goals_error = errors.get("ms_campaign_goals")
    if goals_error not in (None, NOT_YET, SKIPPED):
        errors.pop("ms_campaign_goals")
    if campaigns is not None and "ms_campaign_goals" in got_live:
        by_id = {}
        for r in got_live["ms_campaign_goals"]:
            g = r.get("goal_ids")
            by_id[str(r.get("id") or "")] = [str(i) for i in g] if isinstance(g, list) and all(
                isinstance(i, str) and i.isdigit() for i in g) else None
        campaign_goals = {cid: by_id.get(cid) for cid in campaigns}
    networks = None
    if campaigns is not None and raw.get("ms_network_split") is not None:
        networks, why = ms_network_split(raw["ms_network_split"], campaigns, end)
        if why:
            errors["ms_network_split"] = why
    actions, goals_live = ms_merge_goals(actions, got_live.get("ms_live_goals"), goal_scope)
    if got_live.get("ms_live_goals") == []:
        errors["ms_live_goals"] = EMPTY_ANSWER
    if goals_live == GOAL_FULL:
        # The catalog is not needed when Microsoft listed every goal itself.
        errors.pop("ms_goals", None)
    groups = ms_ad_groups(raw["ms_ad_groups"], campaigns) \
        if campaigns is not None and raw.get("ms_ad_groups") is not None else None
    keywords = ms_keywords(raw["ms_keywords"], groups) \
        if groups is not None and raw.get("ms_keywords") is not None else None
    terms = ms_search_terms(raw["ms_search_terms"], campaigns) \
        if campaigns is not None and raw.get("ms_search_terms") is not None else None
    # Round 205 review, restored in round 209: the negative texts' failure is
    # kept beside them as ms_negative_texts_error, not in the run's errors,
    # so it never turns a complete audit partial. Not yet and skipped stay
    # in the errors: every live read says those. Round 209: the terms in the
    # read's scope left unknown, and why, are in ms_terms_unknown instead.
    texts_error = errors.get("ms_negative_texts")
    texts = got_live.get("ms_negative_texts")
    if texts_error not in (None, NOT_YET, SKIPPED):
        errors.pop("ms_negative_texts")
    terms_unknown = None
    if terms is not None:
        terms_unknown = ms_term_status(terms, keywords, groups, texts, campaigns,
                                       ms_paused_keywords(raw.get("ms_keywords"), groups), texts_error)
    account = ms_account(raw.get("ms_campaigns"))
    if "ms_auto_tagging" in got_live and account.get("id"):
        account["auto_tagging"] = got_live["ms_auto_tagging"]
    return {
        "platform": "msads", "state": "read", "source": "warehouse", "window": win, "reason": reason,
        "account": account,
        "campaigns": campaigns, "networks": networks,
        "actions": actions, "goals_live": goals_live,
        "action_daily": ms_action_daily(raw["ms_goal_daily"], actions) if raw.get("ms_goal_daily") is not None else None,
        "ad_groups": groups,
        "ads": ms_ads(raw["ms_ads"], groups) if groups is not None and raw.get("ms_ads") is not None else None,
        "keywords": keywords,
        "ag_negatives": None, "campaign_negatives": None, "shared_negatives": None, "ms_negatives": ms_negatives,
        # Round 205: the negative texts; round 209 rebuilds each term's status from them.
        "ms_negative_texts": texts,
        "ms_negative_texts_error": texts_error,
        # Round 209: {"terms", "cost", "why"} for the terms in scope left unknown, or None.
        "ms_terms_unknown": terms_unknown,
        # Round 214: whether the account's own negative lists were read (they
        # apply to every campaign); K01 waits until they are.
        "ms_account_lists_read": isinstance(got_live.get("ms_account_lists"), list),
        # Round 225: each campaign's own conversion goals (ms_customer_goals).
        "ms_campaign_goals": campaign_goals,
        "ms_campaign_goals_error": goals_error,
        "search_terms": terms,
        "assets": None, "simulations": None, "keyword_daily": None, "rules": None,
        # Round 278: Quality score history from the warehouse.
        "qs_history": ms_qs_history(raw["ms_qs_history"]) if raw.get("ms_qs_history") is not None else None,
        "capped": sorted(capped), "errors": errors,
        # Round 224 (terms page slice 2a): what the mature terms read needs,
        # private to the audit run (ads_store.run pops it before evaluate, so
        # it is never kept or shown).
        "_ms_mature": {"fetch": fetch, "campaigns": campaigns, "keywords": keywords, "groups": groups,
                       "texts": texts, "texts_error": texts_error,
                       "paused": ms_paused_keywords(raw.get("ms_keywords"), groups)},
    }


MS_FIRST_DAY_SQL = "SELECT MIN(date) AS first_day FROM {t} WHERE client_slug=@slug AND date <= @end"


def read_ms_first_day(fetch, today: dt.date):
    """Round 224: (first day, error). The first day the collector has
    Microsoft campaign rows for this client (an ISO date), or None when
    there are none, so a short history reads as not collected, never as no
    spend. A read that fails gives its error name instead (review R224-7),
    so it reads as unavailable. Its own read, never a cached 30 day one."""
    try:
        rows = fetch("ms_campaigns", MS_FIRST_DAY_SQL, today, today)
        rows = rows if isinstance(rows, list) else list(rows or [])
    except Exception as exc:  # noqa: BLE001
        return None, type(exc).__name__
    got = str(((rows[0] or {}) if rows else {}).get("first_day") or "")[:10]
    try:
        dt.date.fromisoformat(got)
    except ValueError:
        return None, ""
    return got, ""


def ms_customer_goals(snapshot: dict) -> tuple:
    """Round 224, corrected in round 225 (review R224-6): Microsoft lets a
    campaign bid on conversion goals of its own (campaign level conversions,
    the campaign's GoalIds). When Microsoft listed every goal itself
    (goals_live full), a campaign with goals of its own is "CAMPAIGN" (never
    judged on the account's goals), one with none is "CUSTOMER" (judged on
    the account's counted goals), and one whose goals were not read is None
    (the check says the goal settings could not be read). Anything less than
    a full goal list judges nothing. Returns (goal_levels, customer_goals)."""
    if (snapshot or {}).get("goals_live") != GOAL_FULL or snapshot.get("actions") is None:
        return None, None
    own = snapshot.get("ms_campaign_goals")
    levels = {}
    for cid in (snapshot.get("campaigns") or {}):
        got = own.get(cid) if isinstance(own, dict) else None
        levels[cid] = None if not isinstance(got, list) else "CAMPAIGN" if got else "CUSTOMER"
    goals = {str(a.get("category") or "") + "|" + str(a.get("origin") or ""): True
             for a in snapshot["actions"] if a.get("primary") and a.get("include")}
    return levels, goals


def read(platform: str, search, client: dict, today: dt.date) -> dict:
    if platform == "gads":
        return read_google(search, client, today)
    # Round 178: the routes hand the audit a warehouse reader; called bare,
    # Microsoft reads nothing and says so.
    return read_microsoft(client, today)


def norm(text) -> str:
    return _norm(text)
