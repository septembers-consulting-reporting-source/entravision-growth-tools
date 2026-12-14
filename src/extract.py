"""Extractors. Raw REST, no heavy client libraries: three endpoints do not
justify the google-ads lib's dependency tree, and version bumps stay one
config value.

Retry policy: exponential backoff on 429/5xx and Meta codes 17/613,
starting 60s, doubling, capped 16 min, max 5 attempts. On final failure the
exception carries client + report so alerts are attributed.
"""

from __future__ import annotations

import math
import re
import time
import json
from datetime import date, timedelta

import requests

from . import accounts, auth, config

RETRYABLE_HTTP = {429, 500, 502, 503, 504}
META_RETRYABLE_CODES = {17, 613, 80004}

# 2026-09-13 (Jefe): Google sometimes reports a transient capacity failure in
# its own analytics backend as HTTP 400. A 400 means "your request is wrong",
# so we correctly never retry it, and the run lost ga4/example_client/demographics to
# a condition that would have cleared on its own:
#
#   HTTP 400: f1::SYSTEM_SERVER_BUSY ... No F1 workers available for
#   scheduling distributed work on pool {f1-worker}
#
# These markers are quoted from that response. Matching the body rather than
# the status keeps genuinely malformed requests failing fast, which is what a
# 400 is for, while a backend that is merely busy gets another go. The retry
# schedule here is deliberately short: this class clears in seconds, and the
# pipeline already runs close to its Cloud Run request timeout, so the slow
# 60 second schedule below would trade a stale table for a dead run.
TRANSIENT_INSIDE_A_400 = (
    "SYSTEM_SERVER_BUSY",
    "No F1 workers available",
    "Failed to schedule query",
)
TRANSIENT_400_ATTEMPTS = 4
TRANSIENT_400_FIRST_DELAY = 5


class ExtractError(RuntimeError):
    def __init__(self, platform: str, client_slug: str, report: str, message: str):
        super().__init__(f"[{platform}/{client_slug}/{report}] {message}")
        self.platform, self.client_slug, self.report = platform, client_slug, report


class AuthFailure(ExtractError):
    """Round 120 (circles audit, loop closer 2): the connection failed, not
    this read. A revoked or expired sign in, a token that is not stored, a
    person who lost access to the account. It used to leave the run as a
    RuntimeError, so nobody was told and the Connections tab kept saying
    healthy. The fix is a reconnect, so the run says exactly that."""

    def __init__(self, platform: str, client_slug: str, report: str, message: str, reason: str = ""):
        super().__init__(platform, client_slug, report, message)
        self.reason = reason or message


class SetupFailure(ExtractError):
    """Round 149 corrections (Sec N4): September's own app credential failed
    (Microsoft's invalid_client, AADSTS7000215 or AADSTS7000222 for the
    Microsoft Ads app's client secret). A setup failure for September, never a
    client's sign in: auth_failure_of never makes it an AuthFailure, so no
    client is marked signed out and no agency is told to reconnect."""


# Words that make a failure the connection's and not the read's. Quoted from
# Google's and Meta's own answers. A developer token problem is September's
# credential, never a client's sign in, so it is never one of these.
_AUTH_WORDS = ("invalid_grant", "unauthorized_client", "invalid_client", "Token has been expired or revoked",
               "USER_PERMISSION_DENIED", "UNAUTHENTICATED", "Error validating access token",
               "Session has expired", "has not authorized application", "The user has not authorized",
               "does not have sufficient permissions",
               # Round 149: Microsoft Advertising's sign in failures, by their
               # documented code names (105, 109, 106, 2003). src/msads_api.py
               # puts the name in every error it raises.
               # https://learn.microsoft.com/en-us/advertising/guides/operation-error-codes?view=bingads-13
               "InvalidCredentials", "AuthenticationTokenExpired", "UserIsNotAuthorized",
               "ReportingServiceAccountNotAuthorized")


def auth_failure_of(platform: str, slug: str, report: str, exc: BaseException):
    """An AuthFailure when exc is a connection failure, else None."""
    if isinstance(exc, AuthFailure):
        return exc
    if isinstance(exc, SetupFailure) or getattr(exc, "kind", "") == "setup":
        return None   # September's app credential, never a client's sign in (round 149 corrections)
    text = str(exc)
    if "DEVELOPER_TOKEN" in text or "developer token" in text.lower() or "developertoken" in text.lower():
        return None
    name = type(exc).__name__
    if isinstance(exc, auth.UnresolvedIdentityError):
        return AuthFailure(platform, slug, report, f"no sign in to read with: {text[:300]}",
                           "No sign in is connected to read this account.")
    if name == "NotFound" and "secrets/" in text:
        return AuthFailure(platform, slug, report, "the stored sign in is missing",
                           "The stored sign in is missing.")
    if any(w in text for w in _AUTH_WORDS):
        return AuthFailure(platform, slug, report, text[:400],
                           "The sign in was revoked, expired or lost access to the account.")
    return None


def _meta_auth_code(body) -> bool:
    err = body.get("error") if isinstance(body, dict) else None
    return bool(err) and (err.get("code") == 190 or (err.get("code") in (10, 200) and
                                                    "permission" in str(err.get("message", "")).lower()))


def _dstr(days_ago: int) -> str:
    return (date.today() - timedelta(days=days_ago)).isoformat()


def _backoff_request(fn, platform: str, slug: str, report: str, max_attempts: int = 5):
    delay = 60
    transient_400 = 0
    attempt = 0
    while attempt < max_attempts:
        attempt += 1
        try:
            resp = fn()
        except ExtractError:
            raise
        except Exception as e:  # noqa: BLE001 - classified, then raised as it was
            # Round 120: the sign in is resolved inside fn, so a revoked token
            # surfaces here, before any request. It is the connection's.
            failed = auth_failure_of(platform, slug, report, e)
            if failed is not None:
                raise failed from e
            raise
        if resp.status_code < 400:
            body = resp.json()
            # Meta returns 200 with an error object sometimes; treat uniformly
            err = body.get("error") if isinstance(body, dict) else None
            if not err:
                return body
            if err.get("code") in META_RETRYABLE_CODES and attempt < max_attempts:
                time.sleep(min(delay, 960)); delay *= 2
                continue
            if _meta_auth_code(body):
                raise AuthFailure(platform, slug, report, str(err.get("message", err))[:500],
                                  "The sign in was revoked, expired or lost access to the account.")
            raise ExtractError(platform, slug, report, str(err.get("message", err))[:500])
        if resp.status_code in RETRYABLE_HTTP and attempt < max_attempts:
            time.sleep(min(delay, 960)); delay *= 2
            continue
        if (resp.status_code == 400
                and transient_400 < TRANSIENT_400_ATTEMPTS
                and any(m in resp.text for m in TRANSIENT_INSIDE_A_400)):
            time.sleep(TRANSIENT_400_FIRST_DELAY * (2 ** transient_400))
            transient_400 += 1
            # A busy backend is not one of this report's real attempts, so it
            # does not spend the main budget. TRANSIENT_400_ATTEMPTS bounds it.
            attempt -= 1
            continue
        if resp.status_code in (400, 401, 403):
            try:
                answer = resp.json()
            except Exception:  # noqa: BLE001
                answer = None
            failed = auth_failure_of(platform, slug, report, ExtractError(
                platform, slug, report, f"HTTP {resp.status_code}: {resp.text[:500]}"))
            if (answer is not None and _meta_auth_code(answer)) or (failed is not None and resp.status_code != 400):
                raise AuthFailure(platform, slug, report, f"HTTP {resp.status_code}: {resp.text[:500]}",
                                  "The sign in was revoked, expired or lost access to the account.")
        raise ExtractError(platform, slug, report, f"HTTP {resp.status_code}: {resp.text[:500]}")
    raise ExtractError(platform, slug, report, "retries exhausted")


# ---------------------------------------------------------------- Google Ads

GADS_REPORTS: dict[str, dict] = {
    "campaigns": {
        "window": "summary",
        "query": (
            "SELECT segments.date, customer.id, customer.descriptive_name, customer.currency_code, "
            "campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, "
            "campaign.bidding_strategy_type, metrics.impressions, metrics.clicks, metrics.cost_micros, "
            "metrics.conversions, metrics.conversions_value, metrics.all_conversions, metrics.ctr, "
            "metrics.average_cpc, metrics.average_cpm, metrics.search_impression_share, "
            # 2026-09-10: metrics.video_views is UNRECOGNIZED_FIELD on v25 (run
            # google_ads/example_client/campaigns, 403, first production run after the
            # project reached Explorer access). The field is dropped rather than
            # renamed by guesswork; it returns when its v25 name is confirmed
            # against the field reference. transform records the column as None,
            # never 0, because a metric we stopped asking for is not a zero.
            "metrics.search_budget_lost_impression_share, metrics.engagements "
            "FROM campaign WHERE segments.date BETWEEN '{start}' AND '{end}'"
        ),
    },
    "ad_groups": {
        "window": "summary",
        "query": (
            "SELECT segments.date, campaign.id, campaign.name, ad_group.id, ad_group.name, "
            "ad_group.status, ad_group.type, metrics.impressions, metrics.clicks, metrics.cost_micros, "
            "metrics.conversions, metrics.conversions_value, metrics.ctr, metrics.average_cpc "
            "FROM ad_group WHERE segments.date BETWEEN '{start}' AND '{end}'"
        ),
    },
    "keywords": {
        "window": "detail",
        "query": (
            "SELECT segments.date, campaign.name, ad_group.name, ad_group_criterion.keyword.text, "
            "ad_group_criterion.keyword.match_type, ad_group_criterion.status, "
            "ad_group_criterion.quality_info.quality_score, metrics.impressions, metrics.clicks, "
            "metrics.cost_micros, metrics.conversions, metrics.conversions_value, metrics.ctr, "
            "metrics.average_cpc FROM keyword_view "
            "WHERE segments.date BETWEEN '{start}' AND '{end}' AND metrics.impressions > 0"
        ),
    },
    "search_terms": {
        "window": "detail",
        "query": (
            "SELECT segments.date, campaign.name, ad_group.name, search_term_view.search_term, "
            "search_term_view.status, metrics.impressions, metrics.clicks, metrics.cost_micros, "
            "metrics.conversions, metrics.conversions_value, metrics.ctr FROM search_term_view "
            "WHERE segments.date BETWEEN '{start}' AND '{end}' AND metrics.impressions > 0"
        ),
    },
    "ads": {
        "window": "detail",
        "query": (
            "SELECT segments.date, campaign.name, ad_group.name, ad_group_ad.ad.id, "
            "ad_group_ad.ad.name, ad_group_ad.ad.type, ad_group_ad.status, ad_group_ad.ad.final_urls, "
            "metrics.impressions, metrics.clicks, metrics.cost_micros, metrics.conversions, "
            "metrics.conversions_value, metrics.ctr FROM ad_group_ad "
            "WHERE segments.date BETWEEN '{start}' AND '{end}' AND metrics.impressions > 0"
        ),
    },
    "conversion_actions": {
        "window": "summary",
        "query": (
            "SELECT segments.date, campaign.name, segments.conversion_action_name, "
            "segments.conversion_action_category, metrics.conversions, metrics.conversions_value "
            "FROM campaign WHERE segments.date BETWEEN '{start}' AND '{end}' AND metrics.conversions > 0"
        ),
    },
    # Round 112 (Jefe: "for ecommerce it should know what products are
    # specifically being sold and how that ties into your ads"). Spend and
    # results by product, for Shopping and Performance Max campaigns with a
    # Merchant Center feed. An account with no product campaigns returns no
    # rows, which is the honest answer, not an error.
    "products": {
        "window": "summary",
        "query": (
            "SELECT segments.date, segments.product_item_id, segments.product_title, "
            "segments.product_brand, campaign.id, campaign.name, "
            "campaign.advertising_channel_type, metrics.impressions, metrics.clicks, "
            "metrics.cost_micros, metrics.conversions, metrics.conversions_value "
            "FROM shopping_performance_view WHERE segments.date BETWEEN '{start}' AND '{end}' "
            "AND metrics.impressions > 0"
        ),
    },
}


# Round 115 (the identity cheat code). The account's conversion actions as
# configuration, not as counts: each action's send_to (from its own event
# snippet), whether it is primary for bidding, and, for an action imported
# from GA4, the GA4 event it IS. Not windowed: the catalog is the account
# now. Tried whole first; a field this API version refuses is dropped and
# recorded as unread (None), never as an empty answer.
GADS_CATALOG_FIELDS = [
    ("core", "conversion_action.id, conversion_action.name, conversion_action.category, "
             "conversion_action.type, conversion_action.status, conversion_action.primary_for_goal, "
             "conversion_action.counting_type"),
    ("snippets", "conversion_action.tag_snippets"),
    ("ga4", "conversion_action.google_analytics_4_settings.event_name, "
            "conversion_action.google_analytics_4_settings.property_id"),
]
_FIELD_REFUSED = ("UNRECOGNIZED_FIELD", "PROHIBITED_FIELD", "INVALID_FIELD", "tag_snippets",
                  "google_analytics_4_settings")


def gads_conversion_catalog(client: dict) -> tuple[list[dict], list[str]]:
    """(results, parts read). Removed actions are left out: they measure
    nothing now. An authorization or quota failure raises like every other
    read; only a refused optional field narrows the query."""
    customer_id = str(client["gads_customer_id"]).replace("-", "")
    url = (f"https://googleads.googleapis.com/{config.GADS_API_VERSION}"
           f"/customers/{customer_id}/googleAds:searchStream")
    parts = [k for k, _ in GADS_CATALOG_FIELDS]
    while True:
        fields = ", ".join(f for k, f in GADS_CATALOG_FIELDS if k in parts)
        query = f"SELECT {fields} FROM conversion_action WHERE conversion_action.status != 'REMOVED'"
        try:
            body = _backoff_request(
                lambda: requests.post(url, headers=auth.google_ads_headers(client),
                                      json={"query": query}, timeout=120),
                "google_ads", client["client_slug"], "conversion_catalog")
        except ExtractError as e:
            optional = [k for k in parts if k != "core"]
            msg = str(e)
            if optional and any(m in msg for m in _FIELD_REFUSED):
                named = [k for k, f in (("snippets", "tag_snippets"), ("ga4", "google_analytics_4_settings"))
                         if k in optional and f in msg]
                parts.remove((named or optional)[-1])
                continue
            raise
        chunks = body if isinstance(body, list) else [body]
        results: list[dict] = []
        for c in chunks:
            results.extend(c.get("results", []))
        return results, parts


# Round 427 (section 8, connector 1 round A; decisions Oct 18 2026 section 6
# answer 7): calls from call assets and call ads, per campaign day. Kept out
# of GADS_REPORTS on purpose: it is read beside the main reports (src/main.py
# _sync_gads_calls), so a refused field loses this table alone, sends no
# alert per run and never marks the sign in failed; the Microsoft mirror and
# the coverage list of every Google client stay as they are. An account with
# no call assets returns no rows, which is the honest answer.
GADS_EXTRA: dict[str, dict] = {
    "calls": {
        "window": "summary",
        "query": (
            "SELECT segments.date, campaign.id, campaign.name, metrics.phone_calls, "
            "metrics.phone_impressions FROM campaign WHERE segments.date BETWEEN '{start}' AND '{end}' "
            "AND metrics.phone_impressions > 0"
        ),
    },
}


def gads_search(client: dict, report: str) -> list[dict]:
    spec = GADS_REPORTS[report] if report in GADS_REPORTS else GADS_EXTRA[report]
    # Round 124: config.lookback, so a repair re-read can widen it.
    days = config.lookback(spec["window"])
    # Round 130: a view scoped to some campaigns appends its campaign filter;
    # a whole account appends nothing, so its query is exactly as before.
    query = spec["query"].format(start=_dstr(days), end=_dstr(1)) + accounts.gaql_filter(client)
    customer_id = str(client["gads_customer_id"]).replace("-", "")
    url = (
        f"https://googleads.googleapis.com/{config.GADS_API_VERSION}"
        f"/customers/{customer_id}/googleAds:searchStream"
    )

    body = _backoff_request(
        lambda: requests.post(url, headers=auth.google_ads_headers(client),
                              json={"query": query}, timeout=120),
        "google_ads", client["client_slug"], report,
    )
    chunks = body if isinstance(body, list) else [body]
    results: list[dict] = []
    for c in chunks:
        results.extend(c.get("results", []))
    return results


# ---------------------------------------------------------- Microsoft Ads
#
# Round 149 (Jefe: the Microsoft Ads connection is the Google Ads blueprint,
# no deviation). msads_report is gads_search's twin: one function per report,
# the same windows, rows in the Google column names (round 149 data map,
# section 13) so every SQL reader works by a table name swap. The read
# mechanism differs because Microsoft has no query language: each report is
# submitted, polled and downloaded (src/msads_api.py). Money is plain
# currency (no micros), percents become fractions, "--" is None, never 0.
#
# Where Microsoft has no column for a Google one, the column is None
# (engagements, search term status, GA4 links): not read is never zero.

def _mstatus(v: str) -> str:
    """Microsoft entity status in Google's words: Active is ENABLED, every
    paused flavour (Paused, BudgetPaused, BudgetAndManualPaused) is PAUSED,
    Deleted is REMOVED; anything else keeps its own name, upper case."""
    s = str(v or "").strip()
    k = s.lower().replace(" ", "")
    if not s:
        return ""
    if k == "active":
        return "ENABLED"
    if "paused" in k:
        return "PAUSED"
    if k == "deleted":
        return "REMOVED"
    return _upper(s)


def _upper(v: str) -> str:
    """"SignUp" -> "SIGN_UP", "Search & content" -> "SEARCH_CONTENT"."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(v or "").strip())
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_").upper()


# Report CampaignType ("Search & content", "Performance max") and entity
# CampaignType ("Search", "PerformanceMax") in Google's channel names.
# Audience is Microsoft's own kind and keeps its own name: it is never
# called Display or Demand Gen (round 149 blueprint, point 5).
_CHANNEL = {"search": "SEARCH", "searchcontent": "SEARCH", "dynamicsearch": "SEARCH", "dynamicsearchads": "SEARCH",
            "shopping": "SHOPPING", "performancemax": "PERFORMANCE_MAX", "audience": "AUDIENCE", "hotel": "HOTEL"}


def _channel(v: str) -> str:
    k = re.sub(r"[^a-z]", "", str(v or "").lower())
    return _CHANNEL.get(k, _upper(v)) if k else ""


_BIDDING = {"ManualCpcBiddingScheme": "MANUAL_CPC", "EnhancedCpcBiddingScheme": "ENHANCED_CPC",
            "MaxClicksBiddingScheme": "TARGET_SPEND", "MaxConversionsBiddingScheme": "MAXIMIZE_CONVERSIONS",
            "MaxConversionValueBiddingScheme": "MAXIMIZE_CONVERSION_VALUE", "TargetCpaBiddingScheme": "TARGET_CPA",
            "TargetRoasBiddingScheme": "TARGET_ROAS", "TargetImpressionShareBiddingScheme": "TARGET_IMPRESSION_SHARE",
            "ManualCpmBiddingScheme": "MANUAL_CPM", "ManualCpvBiddingScheme": "MANUAL_CPV",
            "CommissionBiddingScheme": "COMMISSION", "PercentCpcBiddingScheme": "PERCENT_CPC"}


def _bidding(v: str) -> str | None:
    s = str(v or "").strip()
    if not s:
        return None
    return _BIDDING.get(s) or _upper(s.replace("BiddingScheme", ""))


_SUBSCORE = {1: "BELOW_AVERAGE", 2: "AVERAGE", 3: "ABOVE_AVERAGE"}


def _subscore(v) -> str | None:
    from . import msads_api as M
    n = M.integer(v)
    return _SUBSCORE.get(n) if n is not None else None


def _money(v) -> float | None:
    from . import msads_api as M
    d = M.money(v)
    return float(d) if d is not None else None


def _metrics(r: dict, *, cpc=False, cpm=False, ctr=True, value=True) -> dict:
    from . import msads_api as M
    out = {"impressions": M.integer(r.get("Impressions")), "clicks": M.integer(r.get("Clicks")),
           "cost": _money(r.get("Spend")), "conversions": M.number(r.get("ConversionsQualified"))}
    if value:
        out["conversions_value"] = _money(r.get("Revenue"))
    if ctr:
        out["ctr"] = M.percent(r.get("Ctr"))
    if cpc:
        out["average_cpc"] = _money(r.get("AverageCpc"))
    if cpm:
        out["average_cpm"] = _money(r.get("AverageCpm"))
    return out


def _ms_campaigns(r: dict, slug: str, cache: dict) -> dict:
    from . import msads_api as M
    camp = (cache.get("campaigns_by_id") or {}).get(M.digits(r.get("CampaignId"))) or {}
    return dict({"date": M.iso_date(r.get("TimePeriod")), "client_slug": slug,
                 "customer_id": M.digits(r.get("AccountId")), "customer_descriptive_name": r.get("AccountName") or "",
                 "customer_currency_code": r.get("CurrencyCode") or "",
                 "campaign_id": M.digits(r.get("CampaignId")), "campaign_name": r.get("CampaignName") or "",
                 "campaign_status": _mstatus(r.get("CampaignStatus")),
                 "campaign_advertising_channel_type": _channel(r.get("CampaignType")),
                 # Not a campaign report column: joined from the campaign
                 # entity read. None when that read did not name it.
                 "campaign_bidding_strategy_type": _bidding(camp.get("bidding_scheme")),
                 "all_conversions": M.number(r.get("AllConversionsQualified")),
                 "search_impression_share": M.percent(r.get("ImpressionSharePercent")),
                 "search_budget_lost_impression_share": M.percent(r.get("ImpressionLostToBudgetPercent")),
                 # Round 189: impressions lost to ad rank (empty when Microsoft
                 # has no figure, as for Shopping campaigns).
                 "search_rank_lost_impression_share": M.percent(r.get("ImpressionLostToRankAggPercent")),
                 "video_views": M.integer(r.get("VideoViews")),
                 "engagements": None,   # Microsoft has no engagements column
                 "manager_customer_id": cache.get("manager_customer_id") or ""},
                **_metrics(r, cpc=True, cpm=True))


# Round 194: Microsoft's Network report column in Google's ad network
# words. Microsoft's own sites (the newer "Microsoft sites and select
# traffic", the older "Bing and Yahoo! search" and AOL) are SEARCH; syndicated
# partners are SEARCH_PARTNERS; the Audience Network (and the older Content)
# is CONTENT. Anything else is OTHER, kept, never folded into search.
#   https://learn.microsoft.com/en-us/advertising/reporting-service/campaignperformancereportcolumn?view=bingads-13
MS_NETWORKS = {"microsoft sites and select traffic": "SEARCH", "bing and yahoo! search": "SEARCH",
               "aol search": "SEARCH", "syndicated search partners": "SEARCH_PARTNERS",
               "audience": "CONTENT", "content": "CONTENT"}


def _ms_network(v) -> str:
    return MS_NETWORKS.get(" ".join(str(v or "").split()).lower(), "OTHER")


def _ms_campaign_networks(r: dict, slug: str, cache: dict) -> dict:
    """Round 194: one campaign's results on one network on one day."""
    from . import msads_api as M
    return dict({"date": M.iso_date(r.get("TimePeriod")), "client_slug": slug,
                 "customer_id": M.digits(r.get("AccountId")), "campaign_id": M.digits(r.get("CampaignId")),
                 "network": str(r.get("Network") or "")[:100], "ad_network_type": _ms_network(r.get("Network"))},
                **_metrics(r, ctr=False, value=False))


def _ms_ad_groups(r: dict, slug: str, cache: dict) -> dict:
    from . import msads_api as M
    return dict({"date": M.iso_date(r.get("TimePeriod")), "client_slug": slug,
                 "campaign_id": M.digits(r.get("CampaignId")), "campaign_name": r.get("CampaignName") or "",
                 "ad_group_id": M.digits(r.get("AdGroupId")), "ad_group_name": r.get("AdGroupName") or "",
                 "ad_group_status": _mstatus(r.get("Status")), "ad_group_type": _upper(r.get("AdGroupType")) or None},
                **_metrics(r, cpc=True))


def _ms_keywords(r: dict, slug: str, cache: dict) -> dict:
    from . import msads_api as M
    return dict({"date": M.iso_date(r.get("TimePeriod")), "client_slug": slug,
                 "campaign_name": r.get("CampaignName") or "", "ad_group_name": r.get("AdGroupName") or "",
                 "ad_group_criterion_keyword_text": r.get("Keyword") or "",
                 "ad_group_criterion_keyword_match_type": _upper(r.get("BidMatchType")),
                 "ad_group_criterion_status": _mstatus(r.get("KeywordStatus")),
                 "ad_group_criterion_quality_info_quality_score": M.integer(r.get("QualityScore")),
                 # The three sub scores, 1 to 3 in Microsoft's report, in the
                 # words Google's quality_info uses for the same three.
                 "ad_group_criterion_quality_info_search_predicted_ctr": _subscore(r.get("ExpectedCtr")),
                 "ad_group_criterion_quality_info_creative_quality_score": _subscore(r.get("AdRelevance")),
                 "ad_group_criterion_quality_info_post_click_quality_score": _subscore(r.get("LandingPageExperience")),
                 "campaign_id": M.digits(r.get("CampaignId")), "ad_group_id": M.digits(r.get("AdGroupId")),
                 "ad_group_criterion_criterion_id": M.digits(r.get("KeywordId"))},
                **_metrics(r, cpc=True))


def _ms_keyword_quality(r: dict, slug: str, cache: dict) -> dict:
    """Round 278: a keyword's quality score as Microsoft calculated it on that
    day. The report's QualityScore column is today's score repeated on every
    day of the window, so it can never be a history; HistoricalQualityScore
    and its three parts are the score of each row's own day (Microsoft's
    KeywordPerformanceReportColumn docs; Daily aggregation only, which every
    report here uses). "--" (not computed) is None, never a zero."""
    from . import msads_api as M
    return {"date": M.iso_date(r.get("TimePeriod")), "client_slug": slug,
            "campaign_id": M.digits(r.get("CampaignId")), "ad_group_id": M.digits(r.get("AdGroupId")),
            "ad_group_criterion_criterion_id": M.digits(r.get("KeywordId")),
            "impressions": M.integer(r.get("Impressions")),
            "historical_quality_score": M.integer(r.get("HistoricalQualityScore")),
            "historical_search_predicted_ctr": _subscore(r.get("HistoricalExpectedCtr")),
            "historical_creative_quality_score": _subscore(r.get("HistoricalAdRelevance")),
            "historical_landing_page_quality_score": _subscore(r.get("HistoricalLandingPageExperience"))}


def _ms_search_terms(r: dict, slug: str, cache: dict) -> dict:
    from . import msads_api as M
    return dict({"date": M.iso_date(r.get("TimePeriod")), "client_slug": slug,
                 "campaign_name": r.get("CampaignName") or "", "ad_group_name": r.get("AdGroupName") or "",
                 "search_term_view_search_term": r.get("SearchQuery") or "",
                 # Microsoft reports no added or excluded status for a term.
                 "search_term_view_status": None,
                 "ad_group_criterion_keyword_text": r.get("Keyword") or "",
                 "search_term_match_type": _upper(r.get("DeliveredMatchType")),
                 "campaign_id": M.digits(r.get("CampaignId")), "ad_group_id": M.digits(r.get("AdGroupId"))},
                **_metrics(r))


def _ms_ads(r: dict, slug: str, cache: dict) -> dict:
    from . import msads_api as M
    return dict({"date": M.iso_date(r.get("TimePeriod")), "client_slug": slug,
                 "campaign_name": r.get("CampaignName") or "", "ad_group_name": r.get("AdGroupName") or "",
                 "ad_group_ad_ad_id": M.digits(r.get("AdId")), "ad_group_ad_ad_name": r.get("AdTitle") or "",
                 "ad_group_ad_ad_type": _upper(r.get("AdType")), "ad_group_ad_status": _mstatus(r.get("AdStatus")),
                 "ad_group_ad_ad_final_urls": r.get("FinalUrl") or "",
                 "campaign_id": M.digits(r.get("CampaignId")), "ad_group_id": M.digits(r.get("AdGroupId"))},
                **_metrics(r))


def _ms_conversion_actions(r: dict, slug: str, cache: dict) -> dict:
    from . import msads_api as M
    goal = (cache.get("goals_by_id") or {}).get(M.digits(r.get("GoalId"))) or {}
    return {"date": M.iso_date(r.get("TimePeriod")), "client_slug": slug,
            "campaign_name": r.get("CampaignName") or "", "conversion_action_name": r.get("Goal") or "",
            # GoalType is the goal's mechanism (Url, Event); the business
            # category is the goal's GoalCategory, joined from the goal read.
            "conversion_action_category": _upper(goal.get("GoalCategory")) or None,
            "conversion_action_id": M.digits(r.get("GoalId")), "campaign_id": M.digits(r.get("CampaignId")),
            "conversions": M.number(r.get("ConversionsQualified")), "conversions_value": _money(r.get("Revenue")),
            "all_conversions": M.number(r.get("AllConversionsQualified"))}


def _ms_products(r: dict, slug: str, cache: dict) -> dict:
    from . import msads_api as M
    return dict({"date": M.iso_date(r.get("TimePeriod")), "client_slug": slug,
                 "product_item_id": r.get("MerchantProductId") or "", "product_title": r.get("Title") or "",
                 "product_brand": r.get("Brand") or "", "campaign_id": M.digits(r.get("CampaignId")),
                 "campaign_name": r.get("CampaignName") or "",
                 "campaign_advertising_channel_type": _channel(r.get("CampaignType"))},
                **_metrics(r, ctr=False))


# Report request type, columns (each checked against its ...ReportColumn
# page on learn.microsoft.com, 2026-10-05), the Google window, the Google
# row filter (keep), and the row mapper. Same report names and order as
# GADS_REPORTS, so receipts and coverage mirror Google's one for one, apart
# from the Microsoft only reports (load_bq.MSADS_OWN; round 194).
_POS = lambda key: (lambda row: (row.get(key) or 0) > 0)  # noqa: E731
MSADS_REPORTS: dict[str, dict] = {
    "campaigns": {
        "window": "summary", "type": "CampaignPerformanceReportRequest",
        "columns": ["TimePeriod", "AccountId", "AccountName", "CurrencyCode", "CampaignId", "CampaignName",
                    "CampaignStatus", "CampaignType", "Impressions", "Clicks", "Spend", "ConversionsQualified",
                    "Revenue", "AllConversionsQualified", "Ctr", "AverageCpc", "AverageCpm",
                    "ImpressionSharePercent", "ImpressionLostToBudgetPercent", "ImpressionLostToRankAggPercent",
                    "VideoViews"],
        "keep": None, "map": _ms_campaigns,
    },
    "ad_groups": {
        "window": "summary", "type": "AdGroupPerformanceReportRequest",
        "columns": ["TimePeriod", "CampaignId", "CampaignName", "AdGroupId", "AdGroupName", "Status", "AdGroupType",
                    "Impressions", "Clicks", "Spend", "ConversionsQualified", "Revenue", "Ctr", "AverageCpc"],
        "keep": None, "map": _ms_ad_groups,
    },
    "keywords": {
        "window": "detail", "type": "KeywordPerformanceReportRequest",
        "columns": ["TimePeriod", "CampaignId", "CampaignName", "AdGroupId", "AdGroupName", "KeywordId", "Keyword",
                    "BidMatchType", "KeywordStatus", "QualityScore", "ExpectedCtr", "AdRelevance",
                    "LandingPageExperience", "Impressions", "Clicks", "Spend", "ConversionsQualified", "Revenue",
                    "Ctr", "AverageCpc"],
        "keep": _POS("impressions"), "map": _ms_keywords,
    },
    # Round 278: each keyword's quality score on each day (Quality score
    # history, Q05). Its own report, so a refusal loses the history alone and
    # never the keyword results above.
    "keyword_quality": {
        "window": "detail", "type": "KeywordPerformanceReportRequest",
        "columns": ["TimePeriod", "CampaignId", "AdGroupId", "KeywordId", "Impressions", "HistoricalQualityScore",
                    "HistoricalExpectedCtr", "HistoricalAdRelevance", "HistoricalLandingPageExperience"],
        "keep": _POS("impressions"), "map": _ms_keyword_quality,
    },
    "search_terms": {
        "window": "detail", "type": "SearchQueryPerformanceReportRequest",
        "columns": ["TimePeriod", "CampaignId", "CampaignName", "AdGroupId", "AdGroupName", "SearchQuery", "Keyword",
                    "KeywordId", "BidMatchType", "DeliveredMatchType", "Impressions", "Clicks", "Spend",
                    "ConversionsQualified", "Revenue", "Ctr"],
        "keep": _POS("impressions"), "map": _ms_search_terms,
    },
    "ads": {
        "window": "detail", "type": "AdPerformanceReportRequest",
        "columns": ["TimePeriod", "CampaignId", "CampaignName", "AdGroupId", "AdGroupName", "AdId", "AdTitle", "AdType",
                    "AdStatus", "FinalUrl", "Impressions", "Clicks", "Spend", "ConversionsQualified", "Revenue", "Ctr"],
        "keep": _POS("impressions"), "map": _ms_ads,
    },
    "conversion_actions": {
        "window": "summary", "type": "ConversionPerformanceReportRequest",
        "columns": ["TimePeriod", "CampaignId", "CampaignName", "Goal", "GoalId", "GoalType", "ConversionsQualified",
                    "Revenue", "AllConversionsQualified"],
        "keep": _POS("conversions"), "map": _ms_conversion_actions,
    },
    # Round 194: campaign results split by network (G03, search partners).
    "campaign_networks": {
        "window": "summary", "type": "CampaignPerformanceReportRequest",
        "columns": ["TimePeriod", "AccountId", "CampaignId", "Network", "Impressions", "Clicks", "Spend",
                    "ConversionsQualified"],
        # Review: a day with a late click and no impression still has spend.
        "keep": lambda row: any((row.get(k) or 0) > 0 for k in ("impressions", "clicks", "cost")),
        "map": _ms_campaign_networks,
    },
    # Shopping and Performance Max products. An account with no product
    # campaigns returns no rows, which is the honest answer, not an error.
    "products": {
        "window": "summary", "type": "ProductDimensionPerformanceReportRequest",
        "columns": ["TimePeriod", "MerchantProductId", "Title", "Brand", "CampaignId", "CampaignName",
                    "CampaignType", "Impressions", "Clicks", "Spend", "ConversionsQualified", "Revenue"],
        "keep": _POS("impressions"), "map": _ms_products,
    },
}


def _msads_raise(client: dict, report: str, e: BaseException):
    """A Microsoft failure in the classes Google's reads raise: the sign in
    failing is an AuthFailure, everything else an ExtractError."""
    from . import msads_api as M
    slug = str(client.get("client_slug") or "")
    if isinstance(e, ExtractError):
        return e
    if isinstance(e, M.MsadsError):
        if e.kind == "setup":
            return SetupFailure(M.PLATFORM, slug, report, str(e)[:500])
        if e.kind == "auth":
            return AuthFailure(M.PLATFORM, slug, report, str(e)[:500],
                               "The sign in was revoked, expired or lost access to the account.")
        return ExtractError(M.PLATFORM, slug, report, str(e)[:500])
    failed = auth_failure_of(M.PLATFORM, slug, report, e)
    if failed is not None:
        return failed
    if isinstance(e, (ValueError, KeyError, TypeError)):
        return ExtractError(M.PLATFORM, slug, report, f"unreadable answer: {type(e).__name__}: {str(e)[:300]}")
    return None


def msads_context(client: dict, cache: dict | None = None) -> dict:
    """Who reads this client's account and how (one per client per run):
    the access token, identity provider, CustomerId and AccountId."""
    from . import msads_api as M
    if cache is not None and cache.get("ctx"):
        return cache["ctx"]
    ident = M.identity(client)   # round 149 corrections: a manager mode client's provider is the agency's, now
    ctx = {"token": M.token_for(ident), "provider": ident.provider, "customer_id": ident.customer_id,
           "account_id": ident.account_id}
    if cache is not None:
        cache["ctx"] = ctx
        cache["manager_customer_id"] = M.digits(client.get("msads_manager_customer_id"))
    return ctx


def msads_scope(client: dict) -> list[str]:
    """The campaigns this client reads on its account (strict: a scope that
    cannot be read raises accounts.ScopeError and nothing is read); [] is the
    whole account."""
    # Round 152b: an account view (accounts.views) carries its own scope in
    # _campaign_ids; a flat client reads msads_campaign_ids, as before.
    return accounts.campaign_ids_of(client, "msads")


def _ms_call(client: dict, report: str, fn):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - classified, then raised
        mapped = _msads_raise(client, report, e)
        if mapped is not None:
            raise mapped from e
        raise


def msads_rows(client: dict, report: str, start: date, end: date, *, cache: dict | None = None,
               time_zone: str = "", spec: dict | None = None) -> list[dict]:
    """The raw report rows (column name to string) over [start, end] for the
    client's account or its campaigns, split into reports of at most 300
    campaigns and joined. `spec` ({type, columns}) defaults to the named
    MSADS_REPORTS entry (src/intraday.py passes its own)."""
    from . import msads_api as M
    spec = spec or MSADS_REPORTS[report]
    ctx = _ms_call(client, report, lambda: msads_context(client, cache))
    scope = msads_scope(client)
    chunks = M.split_campaigns(scope) if scope else [None]
    rows: list[dict] = []
    for chunk in chunks:
        req = M.report_request(spec["type"], spec["columns"], ctx["account_id"], start, end,
                               time_zone=time_zone or str(client.get("msads_time_zone") or ""),
                               campaign_ids=chunk, name=f"sept {client.get('client_slug', '')} {report}")
        rows += _ms_call(client, report, lambda r=req: M.run_report(
            ctx["token"], ctx["provider"], ctx["customer_id"], ctx["account_id"], r, spec["columns"]))
    return rows


def _ms_join(client: dict, report: str, cache: dict) -> None:
    """The entity reads a report's mapping joins: campaigns (bidding scheme)
    and conversion goals (category). Read once per run per client."""
    from . import msads_api as M
    ctx = msads_context(client, cache)
    if report == "campaigns" and "campaigns_by_id" not in cache:
        got = _ms_call(client, report, lambda: M.campaigns(ctx["token"], ctx["provider"], ctx["customer_id"],
                                                            ctx["account_id"]))
        cache["campaigns_by_id"] = {c["id"]: c for c in got}
    if report == "conversion_actions" and "goals_by_id" not in cache:
        got = _ms_call(client, report, lambda: M.conversion_goals(ctx["token"], ctx["provider"], ctx["customer_id"],
                                                                   ctx["account_id"]))
        cache["goals"] = got
        cache["goals_by_id"] = {M.digits(g.get("Id")): g for g in got}


def msads_report(client: dict, report: str, cache: dict | None = None) -> list[dict]:
    """gads_search's twin: one report over the same window as Google's
    (config.lookback, so a repair re-read widens it), mapped to the Google
    column names. Raises AuthFailure or ExtractError like every read."""
    spec = MSADS_REPORTS[report]
    cache = {} if cache is None else cache
    days = config.lookback(spec["window"])
    start, end = date.today() - timedelta(days=days), date.today() - timedelta(days=1)
    _ms_call(client, report, lambda: _ms_join(client, report, cache))
    raw = msads_rows(client, report, start, end, cache=cache)
    slug = client["client_slug"]
    out = []
    for r in raw:
        row = _ms_call(client, report, lambda r=r: spec["map"](r, slug, cache))
        if spec["keep"] is None or spec["keep"](row):
            out.append(row)
    return out


def msads_normalized(rows: list[dict], client_slug: str) -> list[dict]:
    """norm_performance rows from mapped msads_campaigns rows, platform
    "microsoft_ads", the same columns gads_normalized fills."""
    out = []
    for r in rows:
        out.append({"date": r.get("date") or "", "client_slug": client_slug, "platform": "microsoft_ads",
                    "account_id": str(r.get("customer_id") or ""), "account_name": r.get("customer_descriptive_name") or "",
                    "campaign_id": str(r.get("campaign_id") or ""), "campaign_name": r.get("campaign_name") or "",
                    "objective": r.get("campaign_advertising_channel_type") or "",
                    "impressions": float(r.get("impressions") or 0), "clicks": float(r.get("clicks") or 0),
                    "spend": float(r.get("cost") or 0), "conversions": float(r.get("conversions") or 0),
                    "conversion_value": float(r.get("conversions_value") or 0),
                    "video_views": float(r["video_views"]) if r.get("video_views") is not None else None,
                    "engagements": None, "currency": r.get("customer_currency_code") or ""})
    return out


_COUNTING = {"all": "MANY_PER_CLICK", "unique": "ONE_PER_CLICK"}


def msads_catalog_rows(goals: list[dict], client_slug: str, now: str) -> list[dict]:
    """The conversion catalog (gads_conversion_catalog's columns) from
    Microsoft's conversion goals. Deleted goals are left out, as Google's
    REMOVED actions are. send_to is the goal's UET tag id; the GA4 columns
    are None because Microsoft goals have no GA4 link (not applicable,
    never "unread")."""
    from . import msads_api as M
    out = []
    for g in goals or []:
        name = str(g.get("Name") or "")
        status = str(g.get("Status") or "")
        if not name or status.lower() == "deleted":
            continue
        exclude = M.flag(g.get("ExcludeFromBidding"))
        out.append({"client_slug": client_slug, "conversion_action_id": M.digits(g.get("Id")), "name": name,
                    "category": _upper(g.get("GoalCategory")), "type": _upper(re.sub(r"Goal$", "", str(g.get("Type") or ""))),
                    "status": _mstatus(status), "primary_for_goal": (not exclude) if exclude is not None else None,
                    "counting_type": _COUNTING.get(str(g.get("CountType") or "").lower(), _upper(g.get("CountType"))),
                    "send_to": M.digits(g.get("TagId")), "ga4_event_name": None, "ga4_property_id": None,
                    "tracking_status": str(g.get("TrackingStatus") or ""), "synced_at": now})
    return out


def msads_conversion_goals(client: dict, cache: dict | None = None) -> list[dict]:
    """The account's conversion goals (cached from this run's conversion
    actions read when it ran)."""
    cache = {} if cache is None else cache
    _ms_call(client, "conversion_catalog", lambda: _ms_join(client, "conversion_actions", cache))
    return list(cache.get("goals") or [])


# --------------------------------------------------------------------- Meta

META_BASE_FIELDS = [
    "date_start", "date_stop", "account_id", "account_name", "account_currency",
    "campaign_id", "campaign_name", "objective", "impressions", "reach", "frequency",
    "spend", "clicks", "inline_link_clicks", "ctr", "cpc", "cpm",
    "actions", "action_values", "video_thruplay_watched_actions",
]

# Video retention checkpoints, ad level only (campaign/adset stay lean).
# Each comes back action-list shaped like video_thruplay_watched_actions;
# together with 3s views they are the seven honest points Meta exposes on
# a video's survival curve -- the drop-zone read is built entirely on them.
# Round 317 (Meta 1a): video lengths read one at a time after the library
# read, at most this many per run (Graph v26 has no root ?ids= read).
VIDEO_LENGTH_LOOKUPS = 60
# Review R317-1 and R317-2: the per video reads stop at Meta's first
# throttle answer, after a few failures in a row, or after this many seconds.
VIDEO_LENGTH_BUDGET_S = 90.0
VIDEO_LENGTH_FAILS = 5
# Review R317-6: Meta's error code as it reads in the answer, or HTTP 429;
# never a bare number elsewhere in the text (a slug, an id).
_META_THROTTLE = re.compile(r'"code":\s*(4|17|32|613|80004)\b|HTTP 429\b|request limit|rate limit|too many calls', re.I)

META_VIDEO_FIELDS = [
    "video_play_actions",
    "video_p25_watched_actions", "video_p50_watched_actions",
    "video_p75_watched_actions", "video_p95_watched_actions",
    "video_p100_watched_actions", "video_avg_time_watched_actions",
]

META_LEVELS: dict[str, dict] = {
    "campaigns": {"level": "campaign", "window": "summary", "fields": META_BASE_FIELDS},
    "adsets": {"level": "adset", "window": "detail",
               "fields": META_BASE_FIELDS + ["adset_id", "adset_name"]},
    "ads": {"level": "ad", "window": "detail",
            "fields": META_BASE_FIELDS + ["adset_id", "adset_name", "ad_id", "ad_name",
                                           "quality_ranking", "engagement_rate_ranking",
                                           "conversion_rate_ranking"]
                                        + META_VIDEO_FIELDS},
}


def meta_insights(client: dict, report: str, max_pages: int = 60, coverage: dict | None = None) -> list[dict]:
    spec = META_LEVELS[report]
    days = config.lookback(spec["window"])
    acct = str(client["meta_ad_account_id"]).replace("act_", "").replace("-", "")
    token = auth.meta_token(client)

    if coverage is not None:
        import datetime as dt
        from zoneinfo import ZoneInfo
        coverage.clear()
        account = _backoff_request(lambda: requests.get(
            f"https://graph.facebook.com/{config.META_API_VERSION}/act_{acct}",
            params={"fields": "timezone_name,currency"},
            headers={"Authorization": f"Bearer {token}"}, timeout=120),
            "meta", client["client_slug"], "daily_coverage")
        zone = account.get("timezone_name")
        today = dt.datetime.now(ZoneInfo(zone)).date()
        currency = account.get("currency")
        if not currency:
            raise ValueError("Daily coverage requires the account currency.")
        coverage.update(account_id=acct, timezone=zone, currency=currency,
                        start=str(today-dt.timedelta(days=days)),
                        end=str(today-dt.timedelta(days=1)))

    params = {
        "level": spec["level"],
        "fields": ",".join(spec["fields"]),
        "time_range": f'{{"since":"{_dstr(days)}","until":"{_dstr(1)}"}}',
        "time_increment": "1",
        "action_attribution_windows": str(config.META_ATTRIBUTION_WINDOWS).replace("'", '"'),
        "limit": "500",
    }
    if coverage is not None:
        params["time_range"] = json.dumps({"since": coverage["start"], "until": coverage["end"]})
    if spec["level"] != "campaign":
        params["filtering"] = '[{"field":"impressions","operator":"GREATER_THAN","value":0}]'
    # Round 130: a view scoped to some campaigns adds its campaign filter
    # beside the impressions one; a whole account is left exactly as it was.
    scoped = accounts.meta_filtering(params.get("filtering"), client)
    if scoped:
        params["filtering"] = scoped

    url = f"https://graph.facebook.com/{config.META_API_VERSION}/act_{acct}/insights"
    data: list[dict] = []
    next_url, next_params = url, params
    for _ in range(max_pages):
        body = _backoff_request(
            lambda u=next_url, p=next_params: requests.get(
                u, params=p, headers={"Authorization": f"Bearer {token}"}, timeout=120),
            "meta", client["client_slug"], report,
        )
        if coverage is not None and not isinstance(body.get("data"), list):
            raise ValueError("Daily coverage response has no valid data list.")
        data.extend(body.get("data", []))
        nxt = (body.get("paging") or {}).get("next")
        if not nxt:
            break
        next_url, next_params = nxt, None
        time.sleep(1.5)  # pacing keeps a 10 client run inside account limits
    if nxt:
        # The safety cap is a cap, not the end of the data: what came back
        # is a partial window, and a partial window published over a
        # complete one is a loss dressed as a load. The caller logs the
        # error and keeps the previous rows.
        raise ExtractError("meta", client["client_slug"], report,
                           f"page cap {max_pages} reached with more pages available; "
                           f"{len(data)} rows not published")
    if coverage is not None:
        coverage["complete"] = True
    return data



def meta_ads_7d(client: dict, max_pages: int = 20) -> list[dict]:
    """Publish recent and own-baseline totals together, or publish neither.

    Whole-period ad reads have the same scope. Account timezone is read from
    Meta; the server's calendar cannot choose which account day is complete.
    An absent inline_link_clicks on a returned row retains the existing zero
    convention; explicit null is missing, and all-click CTR is never read.
    """
    import datetime as dt
    import math
    import uuid
    from zoneinfo import ZoneInfo
    acct = str(client["meta_ad_account_id"]).replace("act_", "").replace("-", "")
    token = auth.meta_token(client)
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://graph.facebook.com/{config.META_API_VERSION}/act_{acct}"
    account = _backoff_request(lambda: requests.get(url, params={"fields": "timezone_name"},
                              headers=headers, timeout=120), "meta", client["client_slug"], "ads_7d")
    tz = str(account.get("timezone_name") or "")
    today = dt.datetime.now(ZoneInfo(tz)).date()
    since, until = str(today - dt.timedelta(days=7)), str(today - dt.timedelta(days=1))
    bs, be = str(today - dt.timedelta(days=30)), str(today - dt.timedelta(days=8))

    def read(start, end, recent):
        fields = "ad_id,ad_name,adset_id,campaign_id,date_start,date_stop,impressions,inline_link_clicks,spend"
        if recent:
            fields += ",reach,frequency,cpm"
        params = {"level": "ad", "fields": fields,
                  "time_range": json.dumps({"since": start, "until": end}),
                  "filtering": accounts.meta_filtering(
                      '[{"field":"impressions","operator":"GREATER_THAN","value":0}]', client), "limit": "500"}
        next_url, next_params, rows = url + "/insights", params, {}
        for _ in range(max_pages):
            body = _backoff_request(lambda u=next_url, p=next_params: requests.get(
                u, params=p, headers=headers, timeout=120), "meta", client["client_slug"], "ads_7d")
            if not isinstance(body.get("data"), list):
                raise ExtractError("meta", client["client_slug"], "ads_7d", "missing report data")
            for r in body["data"]:
                aid = str(r.get("ad_id") or "")
                if not aid or aid in rows or r.get("date_start") != start or r.get("date_stop") != end:
                    raise ExtractError("meta", client["client_slug"], "ads_7d", "duplicate ad, missing id, or mismatched report dates")
                rows[aid] = r
            next_url = (body.get("paging") or {}).get("next")
            if not next_url:
                return rows
            next_params = None
            time.sleep(1.5)
        raise ExtractError("meta", client["client_slug"], "ads_7d", "page cap reached; neither period published")

    import json
    recent = read(since, until, True)
    baseline = read(bs, be, False)
    run = uuid.uuid4().hex
    stamp = dt.datetime.now(dt.timezone.utc).isoformat()
    def number(r, key, absent_zero=False):
        value = r.get(key, 0 if absent_zero else None)
        if value is None:
            return None
        result = float(value)
        if not math.isfinite(result) or result < 0:
            raise ExtractError("meta", client["client_slug"], "ads_7d", "invalid report operand")
        return result
    out = []
    for aid, r in recent.items():
        base = baseline.get(aid, {"impressions": 0, "inline_link_clicks": 0, "spend": 0})
        out.append({"ad_id": aid, "ad_name": r.get("ad_name") or "", "adset_id": str(r.get("adset_id") or ""),
                    "campaign_id": str(r.get("campaign_id") or ""), "since": since, "until": until,
                    "impressions": number(r,"impressions"), "reach": number(r,"reach"), "frequency": number(r,"frequency"),
                    "link_clicks": number(r,"inline_link_clicks",True), "spend": number(r,"spend"), "cpm": number(r,"cpm"),
                    "baseline_since": bs, "baseline_until": be, "baseline_impressions": number(base,"impressions"),
                    "baseline_link_clicks": number(base,"inline_link_clicks",True), "baseline_spend": number(base,"spend"),
                    "report_timezone": tz, "report_run_id": run, "report_complete": True, "report_pulled_at": stamp})
    return out


def meta_window_totals(client: dict) -> list[dict]:
    """Exact account-level totals for the preset windows (7/28/90), current
    and prior period.

    Exists for the same reason as ga4_window_totals: reach and frequency are
    DEDUPLICATED metrics -- summing reach across campaign or day rows counts
    the same person once per row. The only correct range figure is the one
    Meta computes for the whole account over the whole range, which is what
    this pulls (one insights call per window+period, no level breakdown,
    no time_increment)."""
    acct = str(client["meta_ad_account_id"]).replace("act_", "").replace("-", "")
    token = auth.meta_token(client)
    url = f"https://graph.facebook.com/{config.META_API_VERSION}/act_{acct}/insights"
    # Round 130: a view scoped to some campaigns reads their deduplicated
    # totals; a whole account sends the parameters it always sent.
    scoped = accounts.meta_filtering(None, client)
    extra = {"filtering": scoped} if scoped else {}
    out = []
    for w in (7, 28, 90):
        for rng, since, until in (("current", _dstr(w), _dstr(1)),
                                  ("prior", _dstr(2 * w), _dstr(w + 1))):
            body = _backoff_request(
                lambda s_=since, u_=until: requests.get(url, params={
                    "level": "account",
                    "fields": "spend,impressions,clicks,inline_link_clicks,"
                              "reach,frequency",
                    "time_range": f'{{"since":"{s_}","until":"{u_}"}}',
                    **extra,
                }, headers={"Authorization": f"Bearer {token}"}, timeout=120),
                "meta", client["client_slug"], f"window_totals_{w}_{rng}",
            )
            rows = body.get("data", [])
            if not rows:
                continue
            r = rows[0]
            num = lambda k: float(r.get(k) or 0)  # noqa: E731
            out.append({"window_days": w, "range_name": rng,
                        "spend": num("spend"), "impressions": num("impressions"),
                        "clicks": num("clicks"),
                        "link_clicks": num("inline_link_clicks"),
                        "reach": num("reach"), "frequency": num("frequency")})
            time.sleep(0.6)
    return out



def meta_custom_conversions(client: dict) -> list[dict]:
    """id -> name for the account's custom conversions. Insights reports a
    custom conversion only as offsite_conversion.custom.<numeric id>; the
    name a human gave it ("Qualified Signup") lives on this endpoint. One
    small call per run keeps the dashboard's result-event dropdown speaking
    the client's language instead of Meta's ids."""
    acct = str(client["meta_ad_account_id"]).replace("act_", "").replace("-", "")
    token = auth.meta_token(client)

    def read(fields):
        return _backoff_request(
            lambda: requests.get(
                f"https://graph.facebook.com/{config.META_API_VERSION}/act_{acct}/customconversions",
                params={"fields": fields, "limit": "200"},
                headers={"Authorization": f"Bearer {token}"}, timeout=60),
            "meta", client["client_slug"], "custom_conversions",
        )
    # Round 115: the rule names the pixel event a custom conversion counts,
    # which ties a GTM pixel tag to Meta's result by fact. If the rule is
    # refused, the names still load and the rule is unread (None), not ''.
    try:
        body, rules = read("id,name,custom_event_type,rule"), True
    except ExtractError:
        body, rules = read("id,name"), False
    from . import measurement
    return [{"custom_id": str(r.get("id") or ""), "name": r.get("name") or "",
             "event_type": (r.get("custom_event_type") or "") if rules else None,
             "rule_event": measurement.rule_event(r.get("rule") or "") if rules else None,
             "rule_scope": "event_only_v1" if rules else None}
            for r in body.get("data", []) if r.get("id")]



def _creative_video_id(cr: dict) -> str:
    """The video id, wherever Meta happens to keep it for this ad: the
    creative's own field, the story spec's video_data, or the first video
    in an asset feed (Advantage+ / dynamic creative)."""
    vid = cr.get("video_id")
    if not vid:
        vid = (((cr.get("object_story_spec") or {}).get("video_data")
                or {}).get("video_id"))
    if not vid:
        vids = (cr.get("asset_feed_spec") or {}).get("videos") or []
        if vids and isinstance(vids[0], dict):
            vid = vids[0].get("video_id")
    return str(vid or "")


def meta_creatives(client: dict, max_pages: int = 20) -> list[dict]:
    """ad_id -> creative thumbnail/image URLs, paginated. Meta's thumbnail
    URLs EXPIRE, so this runs with every daily pull and the table is fully
    replaced -- the refresh IS the cache policy."""
    acct = str(client["meta_ad_account_id"]).replace("act_", "").replace("-", "")
    token = auth.meta_token(client)
    url = f"https://graph.facebook.com/{config.META_API_VERSION}/act_{acct}/ads"
    # A video ad's creative usually has NO top-level video_id -- the id
    # lives at object_story_spec.video_data.video_id, or inside
    # asset_feed_spec for Advantage+ / dynamic creatives. Asking only for
    # the top-level field is why durations came back empty and every drop
    # zone fell back to percent-only. Ask for all three paths; if the rich
    # expansion is refused for an account, fall back to the plain field set
    # so THUMBNAILS never regress just because a nested field was denied.
    RICH = ("id,preview_shareable_link,creative{id,thumbnail_url,image_url,"
            "video_id,object_story_spec{video_data{video_id}},"
            "asset_feed_spec{videos}}")
    PLAIN = ("id,preview_shareable_link,"
             "creative{id,thumbnail_url,image_url,video_id}")
    # Round 130: the /ads edge takes the same campaign filter as insights, so
    # a view scoped to some campaigns lists only their ads.
    scoped = accounts.meta_filtering(None, client)
    extra = {"filtering": scoped} if scoped else {}
    params = {"fields": RICH, "limit": "200", **extra}
    out, next_url, next_params = [], url, params
    for _ in range(max_pages):
        try:
            body = _backoff_request(
                lambda u=next_url, pr=next_params: requests.get(
                    u, params=pr, headers={"Authorization": f"Bearer {token}"},
                    timeout=120),
                "meta", client["client_slug"], "creatives",
            )
        except ExtractError:
            if next_params is None or next_params.get("fields") != RICH:
                raise
            next_params = {"fields": PLAIN, "limit": "200", **extra}
            body = _backoff_request(
                lambda u=next_url, pr=next_params: requests.get(
                    u, params=pr, headers={"Authorization": f"Bearer {token}"},
                    timeout=120),
                "meta", client["client_slug"], "creatives",
            )
        for ad in body.get("data", []):
            cr = ad.get("creative") or {}
            thumb = cr.get("thumbnail_url") or cr.get("image_url") or ""
            if ad.get("id") and thumb:
                out.append({"ad_id": str(ad["id"]),
                            "creative_id": str(cr.get("id") or ""),
                            "thumbnail_url": thumb,
                            "image_url": cr.get("image_url") or "",
                            "video_id": _creative_video_id(cr),
                            "video_len_s": 0.0,
                            "preview_link": ad.get("preview_shareable_link")
                            or ""})
        nxt = (body.get("paging") or {}).get("next")
        if not nxt:
            break
        next_url, next_params = nxt, None
        time.sleep(1.0)
    if nxt:
        raise ExtractError("meta", client["client_slug"], "creatives",
                           f"page cap {max_pages} reached with more pages available; "
                           f"{len(out)} rows not published")

    # Video durations, batched: the drop-zone display converts percent
    # segments into second ranges ONLY when the true length is known -- an
    # unknown length must never be guessed (the receipts rule), so a video
    # whose length fetch fails simply stays at 0.0 and the dashboard shows
    # percent-only zones for it. Round 317 (Meta 1a): Graph v26 rejects the
    # root ?ids= read (for every version from Oct 27 2026), so whatever the
    # library read misses is read one video at a time, at most
    # VIDEO_LENGTH_LOOKUPS of them.
    vids = sorted({r["video_id"] for r in out if r["video_id"]})[:500]
    lengths: dict[str, float] = {}
    # Primary source: the ad account's own video library, one paginated
    # call for every duration at once. Page-owned videos can refuse a
    # per-id read, so this covers more ground and costs less than 500
    # lookups; the per video reads below mop up whatever it missed.
    try:
        vurl = (f"https://graph.facebook.com/{config.META_API_VERSION}/"
                f"act_{acct}/advideos")
        vparams = {"fields": "id,length", "limit": "200"}
        vnext, vpar = vurl, vparams
        for _ in range(10):
            vbody = _backoff_request(
                lambda u=vnext, pr=vpar: requests.get(
                    u, params=pr, headers={"Authorization": f"Bearer {token}"},
                    timeout=60),
                "meta", client["client_slug"], "advideos",
            )
            for v in vbody.get("data", []):
                if v.get("id") and v.get("length"):
                    lengths[str(v["id"])] = float(v["length"])
            nx = (vbody.get("paging") or {}).get("next")
            if not nx:
                break
            vnext, vpar = nx, None
            time.sleep(0.6)
    except Exception:  # noqa: BLE001  the per video reads below are the fallback
        pass
    vids = [v for v in vids if v not in lengths and str(v).isdigit()][:VIDEO_LENGTH_LOOKUPS]
    began, fails = time.monotonic(), 0
    for vid in vids:
        if time.monotonic() - began > VIDEO_LENGTH_BUDGET_S or fails >= VIDEO_LENGTH_FAILS:
            break
        try:
            obj = _backoff_request(
                lambda v_=vid: requests.get(
                    f"https://graph.facebook.com/{config.META_API_VERSION}/{v_}",
                    params={"fields": "length"},
                    headers={"Authorization": f"Bearer {token}"}, timeout=(5, 15)),
                "meta", client["client_slug"], "video_lengths", max_attempts=1,
            )
            fails = 0
            if isinstance(obj, dict) and obj.get("length"):
                lengths[str(vid)] = float(obj["length"])
        except Exception as exc:  # noqa: BLE001  one unreadable video never kills creatives
            if _META_THROTTLE.search(str(exc)):
                break  # Meta is throttling: leave the quota for the reads that matter
            fails += 1
        time.sleep(0.2)
    for r in out:
        r["video_len_s"] = lengths.get(r["video_id"], 0.0)
    return out


def meta_placements(client: dict, max_pages: int = 20) -> list[dict]:
    """Daily spend/results by publisher_platform x platform_position.
    Ad set level with time_increment=1 so rows are daily and additive."""
    return _meta_adset_breakdown(client, "publisher_platform,platform_position", "placements", max_pages)


def meta_age_gender(client: dict, max_pages: int = 60) -> list[dict]:
    """Round 339 (Meta 3): daily spend/results per ad set by age x gender.
    Up to 21 slices per ad set per day, so a higher page cap than the
    placements; the cap still raises rather than publish a partial read."""
    return _meta_adset_breakdown(client, "age,gender", "age_gender", max_pages)


def meta_devices(client: dict, max_pages: int = 20) -> list[dict]:
    """Round 339 (Meta 3): daily spend/results per ad set by impression
    device (iphone, android_smartphone, desktop, ipad and so on)."""
    return _meta_adset_breakdown(client, "impression_device", "devices", max_pages)


def _meta_adset_breakdown(client: dict, breakdowns: str, report: str, max_pages: int) -> list[dict]:
    """One daily ad set level insights read split by `breakdowns`: the
    placements' read, generalized (round 339). Same window, scope filter,
    throttle handling and page cap for every breakdown."""
    acct = str(client["meta_ad_account_id"]).replace("act_", "").replace("-", "")
    token = auth.meta_token(client)
    url = f"https://graph.facebook.com/{config.META_API_VERSION}/act_{acct}/insights"
    params = {
        # Adset level so the dashboard can drill all -> campaign -> ad set;
        # every metric is additive, so each roll-up equals the sum of its
        # parts exactly.
        "level": "adset",
        "breakdowns": breakdowns,
        # account_id fills the tables' account column (round 339; it was
        # declared but never asked for, so it read empty).
        "fields": "account_id,campaign_id,campaign_name,adset_id,adset_name,"
                  "spend,impressions,inline_link_clicks,actions",
        "time_range": f'{{"since":"{_dstr(config.lookback("detail"))}","until":"{_dstr(1)}"}}',
        "time_increment": "1",
        "limit": "500",
    }
    scoped = accounts.meta_filtering(None, client)  # round 130: some campaigns only
    if scoped:
        params["filtering"] = scoped
    # The cap is sized for the 30 day detail window; a wider window (a
    # repair re-read, up to a year) gets proportionally more pages, so the
    # cap still catches a runaway read and not an ordinary long one.
    max_pages *= max(1, -(-config.lookback("detail") // 30))
    out, next_url, next_params = [], url, params
    for _ in range(max_pages):
        body = _backoff_request(
            lambda u=next_url, pr=next_params: requests.get(
                u, params=pr, headers={"Authorization": f"Bearer {token}"},
                timeout=120),
            "meta", client["client_slug"], report,
        )
        out.extend(body.get("data", []))
        nxt = (body.get("paging") or {}).get("next")
        if not nxt:
            break
        next_url, next_params = nxt, None
        time.sleep(1.0)
    if nxt:
        raise ExtractError("meta", client["client_slug"], report,
                           f"page cap {max_pages} reached with more pages available; "
                           f"{len(out)} rows not published")
    return out


# Round 341 (Meta 3, Pixel and events): Meta keeps a pixel's event counts
# seven days back, so each pull reads the last PIXEL_DAYS whole UTC days plus
# today and replaces exactly those days; older days stay as history.
PIXEL_DAYS = 6
PIXEL_MAX = 25
PIXEL_SOURCES = (("WEB_ONLY", "browser"), ("SERVER_ONLY", "server"))


class PixelDenied(ExtractError):
    """Round 341 (review R341-3): Meta answered that this sign in may not
    read one pixel's counts (permission codes 10 and 200). Only that: an
    expired or revoked sign in (190) stays an AuthFailure and fails the read."""


def _pixel_get(url: str, params: dict | None, token: str, slug: str):
    """One stats request. A permission answer becomes PixelDenied before
    _backoff_request can file it as a lost connection (it re-raises an
    ExtractError from here unchanged)."""
    resp = requests.get(url, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=120)
    try:
        err = (resp.json() or {}).get("error") if resp.status_code >= 400 or "error" in resp.text[:200] else None
    except Exception:  # noqa: BLE001 - not JSON: left to _backoff_request
        err = None
    if isinstance(err, dict) and err.get("code") in (10, 200) and "permission" in str(err.get("message", "")).lower():
        raise PixelDenied("meta", slug, "pixels", str(err.get("message", ""))[:200])
    return resp


def _meta_pages(first_url: str, params: dict, token: str, slug: str, report: str, max_pages: int,
                get=None) -> list[dict]:
    """Every page of one Meta read, or ExtractError at the cap (never a
    partial list). `get(url, params)` replaces the plain request."""
    out, next_url, next_params, nxt = [], first_url, params, None
    get = get or (lambda u, pr: requests.get(u, params=pr, headers={"Authorization": f"Bearer {token}"},
                                             timeout=120))
    for _ in range(max_pages):
        body = _backoff_request(lambda u=next_url, pr=next_params: get(u, pr), "meta", slug, report)
        out.extend(body.get("data") or [])
        nxt = (body.get("paging") or {}).get("next")
        if not nxt:
            return out
        next_url, next_params = nxt, None
        time.sleep(0.2)
    raise ExtractError("meta", slug, report, f"page cap {max_pages} reached with more pages available; "
                                             f"{len(out)} rows not published")


def meta_pixels(client: dict, days: int = PIXEL_DAYS, max_pixels: int = PIXEL_MAX) -> list[dict]:
    """Round 341 (Meta 3): the ad account's pixels and, per pixel, its events
    by name for the last `days` whole UTC days and today, read once from the
    browser pixel (WEB_ONLY) and once from the Conversions API (SERVER_ONLY).

    Rows of two kinds: kind "pixel", one per pixel (name, last fired, whether
    Meta marks it unavailable, and whether its counts could be read), and
    kind "event", one per pixel, hour, event and source as Meta returns them;
    transform rolls the hours into days. A pixel the sign in may list but not
    read (shared from another business) keeps its pixel row with
    stats_access "denied" and no events; any other failure raises, so a
    partial read is never published. More than `max_pixels` pixels, or an id
    that is not a number, raises rather than read a part of the account.

    Pixels belong to the whole ad account, not to campaigns, so a client
    limited to some campaigns of an account is never read here (review
    R341-1): its pixels may be another client's."""
    slug = client["client_slug"]
    if accounts.campaign_ids_of(client, "meta"):
        raise ExtractError("meta", slug, "pixels", "pixels belong to the whole ad account; not read for a client "
                                                   "limited to some campaigns")
    acct = str(client["meta_ad_account_id"]).replace("act_", "").replace("-", "")
    token = auth.meta_token(client)
    base = f"https://graph.facebook.com/{config.META_API_VERSION}"
    pixels = _meta_pages(f"{base}/act_{acct}/adspixels",
                         {"fields": "id,name,last_fired_time,is_unavailable,creation_time", "limit": "50"},
                         token, slug, "pixels", 5)
    if len(pixels) > max_pixels:
        raise ExtractError("meta", slug, "pixels", f"{len(pixels)} pixels on the account, more than the "
                                                   f"{max_pixels} read per pull; none published")
    since = date.today() - timedelta(days=days)
    out = []
    for px in pixels:
        pid = str(px.get("id") or "")
        if not re.fullmatch(r"[0-9]{1,20}", pid):
            raise ExtractError("meta", slug, "pixels", "a pixel without a numeric id; none published")
        access, events = "ok", []
        try:
            for src, word in PIXEL_SOURCES:
                for bucket in _meta_pages(f"{base}/{pid}/stats",
                                          {"aggregation": "event", "event_source": src, "limit": "500",
                                           "start_time": f"{since.isoformat()}T00:00:00+0000"},
                                          token, slug, "pixels", 20,
                                          get=lambda u, pr: _pixel_get(u, pr, token, slug)):
                    for d in bucket.get("data") or []:
                        events.append({"kind": "event", "account_id": acct, "pixel_id": pid,
                                       "start_time": str(bucket.get("start_time") or ""),
                                       "event": str(d.get("value") or ""), "source": word,
                                       "count": d.get("count")})
        except PixelDenied:
            # Listed but not readable with this sign in: said, never guessed.
            access, events = "denied", []
        out.append({"kind": "pixel", "account_id": acct, "pixel_id": pid, "pixel_name": str(px.get("name") or ""),
                    "last_fired_time": str(px.get("last_fired_time") or ""),
                    "is_unavailable": "yes" if px.get("is_unavailable") is True else "no",
                    "creation_time": str(px.get("creation_time") or ""), "stats_access": access})
        out.extend(events)
    return out


# Round 343 (Meta 4a): the settings the Meta audit judges, read whole each
# pull: each ad set's optimization goal, learning stage, attribution setting,
# bid strategy and Advantage+ audience, and each campaign's objective, bid
# strategy and Advantage+ type. Meta's default edges leave out deleted and
# archived items.
META_ADSET_FIELDS = ("id,name,campaign_id,effective_status,optimization_goal,billing_event,bid_strategy,"
                     "learning_stage_info,attribution_spec,promoted_object,targeting{targeting_automation}")
META_CAMPAIGN_FIELDS = "id,name,effective_status,objective,bid_strategy,smart_promotion_type,advantage_state_info"
# Review R343-1: if Meta refuses a nested field, the read retries once with
# the plain fields, so one refused field never costs the whole read nightly.
META_ADSET_PLAIN = "id,name,campaign_id,effective_status,optimization_goal,billing_event,bid_strategy"
META_CAMPAIGN_PLAIN = "id,name,effective_status,objective,bid_strategy"


def meta_config(client: dict, max_pages: int = 25) -> list[dict]:
    """Round 343 (Meta 4a): rows of kind "campaign" and "adset" with the
    settings above, for the whole account, or for a client limited to some
    campaigns only those campaigns and their ad sets (filtered here, before
    anything leaves this function). Every page or ExtractError at the cap."""
    slug = client["client_slug"]
    acct = str(client["meta_ad_account_id"]).replace("act_", "").replace("-", "")
    token = auth.meta_token(client)
    base = f"https://graph.facebook.com/{config.META_API_VERSION}/act_{acct}"
    only = {str(i) for i in accounts.campaign_ids_of(client, "meta")}
    # Review R343-3: a scoped client's ad set read asks Meta for its
    # campaigns only (the same filter as every scoped read); the filter below
    # stays as the guard.
    scoped = accounts.meta_filtering(None, client)
    extra = {"filtering": scoped} if scoped else {}
    plain = []

    def read(edge, rich, simple, params):
        try:
            return _meta_pages(f"{base}/{edge}", {"fields": rich, "limit": "200", **params}, token, slug, "config",
                               max_pages)
        except AuthFailure:
            raise
        except ExtractError as e:
            if "page cap" in str(e):
                raise
            plain.append(edge)
            return _meta_pages(f"{base}/{edge}", {"fields": simple, "limit": "200", **params}, token, slug,
                               "config", max_pages)
    camps = read("campaigns", META_CAMPAIGN_FIELDS, META_CAMPAIGN_PLAIN, {})
    sets = read("adsets", META_ADSET_FIELDS, META_ADSET_PLAIN, extra)
    out = [{"kind": "note", "plain": edge} for edge in plain]
    for c in camps:
        cid = str(c.get("id") or "")
        if not cid or (only and cid not in only):
            continue
        out.append({"kind": "campaign", "account_id": acct, "campaign_id": cid,
                    "campaign_name": str(c.get("name") or ""), "effective_status": str(c.get("effective_status") or ""),
                    "objective": str(c.get("objective") or ""), "bid_strategy": str(c.get("bid_strategy") or ""),
                    "smart_promotion_type": str(c.get("smart_promotion_type") or ""),
                    # Review R343-2: the Advantage+ campaign setup's own state.
                    "advantage_state": str(((c.get("advantage_state_info") or {}) if isinstance(
                        c.get("advantage_state_info"), dict) else {}).get("advantage_state") or "")})
    for a in sets:
        cid = str(a.get("campaign_id") or "")
        if not a.get("id") or (only and (not cid or cid not in only)):
            continue
        out.append(dict(a, kind="adset", account_id=acct))
    return out


# ---------------------------------------------------------------------- GA4

GA4_REPORTS: dict[str, dict] = {
    # keyEvents, not conversions: post-rename schema. Old names -> INVALID_ARGUMENT.
    "traffic": {
        "dimensions": ["date", "sessionDefaultChannelGroup", "sessionSourceMedium"],
        "metrics": ["sessions", "totalUsers", "newUsers", "engagedSessions", "engagementRate",
                    "averageSessionDuration", "keyEvents", "ecommercePurchases", "purchaseRevenue"],
    },
    "landing_pages": {
        # sessionSourceMedium is here so landing pages can be filtered to PAID
        # traffic. Without it every landing-page number is blended, and a page
        # that converts beautifully for organic while leaking every paid click
        # looks fine -- which is precisely the failure the post-click report
        # exists to catch. It costs cardinality (pages x sources), so watch the
        # row count on large sites; deviceCategory is the next one to add when
        # a mobile/desktop split starts driving decisions.
        "dimensions": ["date", "landingPagePlusQueryString", "sessionSourceMedium",
                       "sessionCampaignName"],
        "metrics": ["sessions", "engagedSessions", "engagementRate", "bounceRate",
                    "averageSessionDuration", "keyEvents", "purchaseRevenue",
                    # Round 492 (H11.1): a rate GA4 works out per session
                    # (weighted by sessions when rows are merged) and a
                    # duration that sums across days, unlike the average.
                    "sessionKeyEventRate", "userEngagementDuration"],
        # The two new columns are added on the first pull after the ship.
        "ensure_table": True,
    },
    "campaigns": {
        "dimensions": ["date", "sessionSource", "sessionMedium", "sessionCampaignName"],
        "metrics": ["sessions", "engagedSessions", "keyEvents", "ecommercePurchases", "purchaseRevenue"],
    },
    "key_events": {
        "dimensions": ["date", "eventName"],
        "metrics": ["eventCount", "keyEvents", "eventValue", "totalUsers"],
    },
    # The same events, split by channel. A SEPARATE report rather than extra
    # dimensions on the one above, deliberately: this is date x channelGroup x
    # sourceMedium x eventName, which is the highest cardinality pull in the
    # system and the one most likely to hit the 100k row limit on a large
    # account. Keeping it separate means that if it ever truncates, the flat
    # key_events report is untouched and the funnel degrades to blended
    # instead of the whole GA4 run failing.
    #
    # This is what makes a per channel funnel possible at all. Without it the
    # event steps can only ever be blended, and a blended funnel cannot answer
    # the only question worth asking: which channel leaks, and where.
    "key_events_by_channel": {
        "dimensions": ["date", "sessionDefaultChannelGroup", "sessionSourceMedium",
                       "eventName"],
        "metrics": ["eventCount", "keyEvents"],
    },
    # The same events by campaign name, so a campaign page can show the
    # exact configured result event on the GA4 side (the client's
    # Qualified_Signup, not "key events" in general) beside Meta's count of
    # the same act. Separate report for the same reason as above: its
    # cardinality (campaigns x events) must never take the flat read down.
    "key_events_by_campaign": {
        "dimensions": ["date", "sessionCampaignName", "eventName"],
        "metrics": ["eventCount", "keyEvents"],
    },
    # Round 264 (Key events page, This visit / First visit): the same events
    # by the channel that FIRST brought each user (firstUserDefaultChannelGroup),
    # against the session's own channel above. Separate for the same reason,
    # and its table creates itself on the first pull (ensure_table), so the
    # ship needs no /setup.
    "key_events_by_first_channel": {
        "dimensions": ["date", "firstUserDefaultChannelGroup", "eventName"],
        "metrics": ["eventCount", "keyEvents"],
        "ensure_table": True,
    },
    # Geography. Country AND city in one pull so the dashboard can toggle
    # between them without a second report; city is the cardinality risk, so
    # this stays a separate report -- if a global client ever truncates it,
    # traffic and funnel are untouched.
    # Round 491 (H6, Jefe Oct 22 2026): purchases and revenue by area, so
    # the Region view and a geo holdout can read money, not only visits.
    # Both are event scoped and allowed beside country, region and city.
    # Added metrics never add rows (rows are the dimension combinations).
    # ensure_table: the two new ga4_geo columns are added on the first pull
    # after the ship (additive, nullable; never a drop or a retype), so the
    # ship needs no /setup. Rows written before the backfill hold null in
    # both: unknown, never zero.
    "geo": {
        "dimensions": ["date", "country", "region", "city"],
        "metrics": ["totalUsers", "newUsers", "sessions", "keyEvents",
                    "ecommercePurchases", "purchaseRevenue"],
        "ensure_table": True,
    },
    # Round 112 (Codex R11): the goal event itself by city, so a geo holdout
    # reads the business's outcome rather than every key event. Limited to
    # the same event list as the overview events cube.
    "geo_events": {
        "dimensions": ["date", "city", "eventName"],
        "metrics": ["eventCount", "keyEvents"],
        "event_filter": True,
    },
    # Round 492 (H11.1, landing pages campaign journey): what happens on each
    # page during a campaign's sessions. Two reports, each in its own table
    # on the detail window, so a truncation degrades only itself. pagePath,
    # not the query string, so one page is one row (the owner's grain).
    # These are events on a page by a campaign's sessions, not events by
    # sessions that entered on that page; GA4's Data API has no session
    # paths (those need the BigQuery export).
    "campaign_page_events": {
        "dimensions": ["date", "sessionCampaignName", "pagePath", "eventName"],
        "metrics": ["eventCount", "keyEvents"],
        "window": "detail",
        "ensure_table": True,
    },
    "campaign_page_engagement": {
        "dimensions": ["date", "sessionCampaignName", "pagePath"],
        "metrics": ["screenPageViews", "userEngagementDuration", "activeUsers"],
        "window": "detail",
        "ensure_table": True,
    },
    # Day-of-week x hour-of-day. 168 cells answer "WHEN do people convert" --
    # the ad-scheduling question -- for the cost of a tiny pull.
    "hourly": {
        "dimensions": ["date", "dayOfWeek", "hour"],
        "metrics": ["sessions", "keyEvents"],
    },
    # Journey edges: which page was viewed FROM which page. pageReferrer on a
    # pageview is the previous URL, so each row is one edge of the on-site
    # journey. This is an adjacency approximation, not a true ordered path --
    # the Data API does not expose session sequences; real path analysis needs
    # the GA4 BigQuery export linked per property. Edges are what can be had
    # today, and "where do people go next from this page" is the question the
    # journey view actually answers.
    # Channel and campaign ride on every edge, so the journey can be scoped
    # to "people this campaign paid for" instead of everyone. This is the
    # highest-cardinality pull in the system (channel x campaign x page-pair);
    # it is isolated in its own report so a truncation here never touches
    # traffic or the funnel.
    "journeys": {
        "dimensions": ["date", "sessionSourceMedium", "sessionCampaignName",
                       "pageReferrer", "pagePathPlusQueryString"],
        "metrics": ["screenPageViews", "keyEvents"],
        "window": "detail",
    },
    # Age and gender. These dimensions exist only when Google Signals is on
    # for the property, and they are the most aggressively thresholded data
    # GA4 serves -- expect withheld rows on small accounts. The confidence
    # flags (dataLossFromOtherRow) matter more here than anywhere else.
    "demographics": {
        "dimensions": ["date", "userAgeBracket", "userGender"],
        "metrics": ["totalUsers", "sessions", "keyEvents"],
    },
    "devices": {
        "dimensions": ["date", "deviceCategory"],
        "metrics": ["sessions", "engagedSessions", "engagementRate", "keyEvents", "purchaseRevenue"],
    },
    # Round 111: the GA4 Overview (portal/ga4_overview.py). Jefe liked the
    # Looker template because one filter bar drives every tile; channel,
    # country and device only filter together if they sit on the same rows,
    # and no report above carries two of the three. These three cubes are
    # separate reports for the same reason the funnel reports are: if one
    # ever truncates, it degrades alone and the flat reads are untouched.
    # userEngagementDuration is a SUM (seconds), so average engagement time
    # can be recomputed per filter; averageSessionDuration cannot be summed.
    "overview": {
        "dimensions": ["date", "sessionDefaultChannelGroup", "country", "deviceCategory"],
        # Round 112 (Codex R07): sessionKeyEventRate, so the Overview's key
        # event rate is sessions that held a key event (sessions x rate is
        # additive), never occurrences over sessions.
        "metrics": ["sessions", "totalUsers", "newUsers", "engagedSessions",
                    "userEngagementDuration", "keyEvents", "ecommercePurchases",
                    "purchaseRevenue", "sessionKeyEventRate"],
    },
    "overview_pages": {
        "dimensions": ["date", "landingPage", "sessionDefaultChannelGroup",
                       "deviceCategory", "country"],
        "metrics": ["sessions", "engagedSessions", "keyEvents", "purchaseRevenue",
                    "sessionKeyEventRate"],
        "window": "overview",
    },
    # Events by the same three dimensions, limited to the events a funnel is
    # built from: GA4's recommended funnel events, the property's own key
    # events and the client's configured funnel steps. Without the limit this
    # is every event name times every channel, country and device per day.
    "overview_events": {
        "dimensions": ["date", "eventName", "sessionDefaultChannelGroup",
                       "deviceCategory", "country"],
        "metrics": ["eventCount", "keyEvents"],
        "window": "overview",
        "event_filter": True,
    },
    # Round 112: what each product does on the site, by the channel the
    # session came from (paid search, paid social, organic, direct, email).
    # GA4 only allows some session dimensions beside item metrics, so the
    # channel is kept only when GA4 says the pair is compatible
    # (checkCompatibility); otherwise the rows carry '(not available)' and the
    # product view says the channel split is not offered for this property.
    "items": {
        "dimensions": ["date", "itemId", "itemName", "itemCategory",
                       "sessionDefaultChannelGroup"],
        "metrics": ["itemsViewed", "itemsAddedToCart", "itemsPurchased", "itemRevenue"],
        "window": "overview",
        "optional_dimensions": ["sessionDefaultChannelGroup"],
    },
    # Round 158 (Jefe, Oct 8): revenue, items and orders per product by every
    # GA4 channel group as GA4 names it (no merged buckets), by session source
    # / medium and by session campaign. transactionId makes transactions a
    # true distinct count per group. The two Google Ads account dimensions and
    # transactionId itself are kept only when checkCompatibility says GA4 can
    # read them beside item metrics; a dropped one is carried as
    # '(not available)' and the page says so. GA4's own flags (rows rolled
    # into (other), thresholding, sampling) are stamped on every row
    # (row_flags), because this table is read without the run log.
    "items_attribution": {
        "dimensions": ["date", "itemName", "transactionId", "sessionDefaultChannelGroup",
                       "sessionSourceMedium", "sessionCampaignName",
                       "sessionGoogleAdsCustomerId", "sessionGoogleAdsAccountName"],
        "metrics": ["itemsPurchased", "itemRevenue"],
        "window": "overview",
        "optional_dimensions": ["transactionId", "sessionCampaignName", "sessionGoogleAdsCustomerId",
                                "sessionGoogleAdsAccountName"],
        # Dropped first when the whole set is refused, so a refused account
        # dimension does not cost the order id (a second check runs without
        # them).
        "drop_first": ["sessionGoogleAdsCustomerId", "sessionGoogleAdsAccountName"],
        "row_flags": True,
    },
    # Round 158: the order level read the revenue check reconciles against:
    # purchase revenue per transaction id and event, with the session source
    # and campaign. Limited to revenue events (event_names) plus the
    # property's key events, so it stays small.
    "purchases_check": {
        "dimensions": ["date", "transactionId", "eventName", "sessionSourceMedium", "sessionCampaignName"],
        "metrics": ["eventCount", "purchaseRevenue", "totalRevenue", "ecommercePurchases", "refundAmount"],
        # A 400 from GA4 naming one of these reruns the report without it
        # (refunds then fall back to purchase revenue on refund events).
        "optional_metrics": ["refundAmount"],
        "window": "overview",
        "event_names": ["purchase", "refund", "in_app_purchase", "ad_impression"],
        "row_flags": True,
    },
}

# Round 111: mirrors portal/ga4_overview.STANDARD_FUNNEL_EVENTS (the pipeline
# image does not carry the portal).
OVERVIEW_FUNNEL_EVENTS = (
    "view_item_list", "view_item", "select_item", "add_to_cart",
    "view_cart", "begin_checkout", "add_shipping_info", "add_payment_info",
    "purchase", "generate_lead", "sign_up", "form_start", "form_submit",
    "complete_registration", "start_trial", "qualify_lead",
)


def report_window_days(spec: dict) -> int:
    """The pull and replace window for one GA4 report spec."""
    w = spec.get("window")
    return config.lookback(w if w in ("detail", "overview") else "summary")


def overview_event_names(client: dict) -> list[str]:
    """The event names the overview events cube keeps: recommended funnel
    events, the property's key events (passed in by the run as
    _ga4_key_events) and the client's configured funnel and KPI events."""
    names = set(OVERVIEW_FUNNEL_EVENTS)
    names.update(n for n in (client.get("_ga4_key_events") or []) if n)
    cfg = client.get("report_config") or {}
    for step in cfg.get("funnel_steps") or []:
        if (step or {}).get("source") == "event" and (step or {}).get("ref"):
            names.add(str(step["ref"]))
    # Round 119: ga4_event is the config's key; "event" is kept as a fallback.
    kpi = (cfg.get("primary_kpi") or {}).get("ga4_event") or (cfg.get("primary_kpi") or {}).get("event")
    if kpi:
        names.add(str(kpi))
    return sorted(n for n in names if isinstance(n, str) and n.strip())[:200]


# Absolute per-report row ceiling across ALL pages. Not GA4's limit -- ours,
# to bound memory. A report that genuinely exceeds this is a cardinality
# problem to fix at the dimension list, not a reason to buffer half a million
# rows in a 1Gi container.
GA4_MAX_ROWS = 300_000


def ga4_run_report(client: dict, report: str) -> dict:
    """One GA4 report, ALL of it.

    GA4 caps a single response at 100k rows; before this paginated, a report
    at exactly 100,000 rows was a truncated report wearing a plausible row
    count -- the journeys backfill hit precisely that. Pages are fetched until
    rowCount is satisfied and merged into one response shape, so callers and
    transforms are unchanged.
    """
    spec = GA4_REPORTS[report]
    prop = str(client["ga4_property_id"]).strip()
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{prop}:runReport"
    dims = list(spec["dimensions"])
    metrics = list(spec["metrics"])
    if spec.get("optional_dimensions"):
        keep = ga4_compatible_dimensions(client, dims, metrics, report=report)
        dropped = [d for d in spec["optional_dimensions"] if d not in keep]
        first = [d for d in spec.get("drop_first") or [] if d in dropped]
        if first and [d for d in dropped if d not in first]:
            # Round 158 corrections (S3): one refused dimension can make GA4
            # refuse the others beside it. Ask again without the ones dropped
            # first, and keep what GA4 then allows.
            trial = [d for d in dims if d not in first]
            keep2 = ga4_compatible_dimensions(client, trial, metrics, report=report)
            dropped = first + [d for d in spec["optional_dimensions"] if d not in first and d not in keep2]
        dims = [d for d in dims if d not in dropped]
    else:
        dropped = []
    dropped_metrics: list = []
    # High-churn diagnostic reports (journeys: page-pair x channel x campaign)
    # use the short window: 30 days of journey edges answers "where do people
    # go next" as well as 90 and at a third of the cardinality.
    days = report_window_days(spec)

    merged: dict = {}
    offset = 0
    while True:
        body = {
            "dateRanges": [{"startDate": _dstr(days), "endDate": _dstr(1)}],
            "dimensions": [{"name": n} for n in dims],
            "metrics": [{"name": n} for n in metrics],
            "limit": 100000,
            "offset": offset,
            "keepEmptyRows": False,
            "returnPropertyQuota": True,
        }
        if spec.get("event_filter"):
            body["dimensionFilter"] = {"filter": {
                "fieldName": "eventName",
                "inListFilter": {"values": overview_event_names(client),
                                 "caseSensitive": True}}}
        elif spec.get("event_names"):
            body["dimensionFilter"] = {"filter": {
                "fieldName": "eventName",
                "inListFilter": {"values": report_event_names(client, spec),
                                 "caseSensitive": True}}}
        try:
            page = _backoff_request(
                lambda: requests.post(url, headers={"Authorization": f"Bearer {auth.ga4_access_token(client)}",
                                                    "Content-Type": "application/json"},
                                      json=body, timeout=120),
                "ga4", client["client_slug"], report,
            )
        except ExtractError as exc:
            # Round 158 corrections (S3): GA4 refused an optional metric by
            # name; read the report without it, from the first page.
            named = [m for m in spec.get("optional_metrics") or [] if m in metrics and m in str(exc)]
            if not named or isinstance(exc, AuthFailure) or offset:
                raise
            dropped_metrics += named
            metrics = [m for m in metrics if m not in named]
            merged, offset = {}, 0
            continue
        rows = page.get("rows", [])
        if not merged:
            merged = page
        else:
            merged.setdefault("rows", []).extend(rows)
        got = len(merged.get("rows", []))
        total = int(page.get("rowCount") or 0)
        if not rows or got >= total or got >= GA4_MAX_ROWS:
            if total > GA4_MAX_ROWS:
                # Louder than a log line: the transform carries it into run_log.
                merged.setdefault("metadata", {})["septTruncatedAt"] = GA4_MAX_ROWS
            break
        offset = got
    if dropped_metrics:
        merged.setdefault("metadata", {})["septDroppedMetrics"] = dropped_metrics
    if dropped:
        # Carry the dropped dimension as an explicit '(not available)' so the
        # table shape never changes and nobody reads a blank as a channel.
        merged.setdefault("metadata", {})["septDroppedDimensions"] = dropped
        headers = merged.get("dimensionHeaders") or [{"name": n} for n in dims]
        merged["dimensionHeaders"] = list(headers) + [{"name": n} for n in dropped]
        for row in merged.get("rows") or []:
            row["dimensionValues"] = list(row.get("dimensionValues") or []) + [
                {"value": "(not available)"} for _ in dropped]
    return merged


def report_event_names(client: dict, spec: dict) -> list[str]:
    """Round 158: the event names a report with `event_names` keeps: its own
    list plus the property's key events (passed in by the run as
    _ga4_key_events), sorted and capped like the overview list."""
    names = set(spec.get("event_names") or [])
    names.update(n for n in (client.get("_ga4_key_events") or []) if n)
    return sorted(n for n in names if isinstance(n, str) and n.strip())[:200]


def optional_dimensions_of(report: str | None, dims: list) -> list:
    """The optional dimensions of the report being run (round 158: no longer
    always the items report's). With no report named, every report's
    optional dimensions that appear in `dims` count, so a failed check can
    never keep an optional dimension by accident."""
    if report and report in GA4_REPORTS:
        return list(GA4_REPORTS[report].get("optional_dimensions") or [])
    out = []
    for spec in GA4_REPORTS.values():
        out += [d for d in spec.get("optional_dimensions") or [] if d in dims and d not in out]
    return out


def ga4_compatible_dimensions(client: dict, dims: list, metrics: list, report: str | None = None) -> list:
    """The dimensions GA4 says can be read beside these metrics, from its own
    checkCompatibility call. A failed check keeps only the required
    dimensions (the optional ones of the report being run are dropped),
    never guesses."""
    prop = str(client["ga4_property_id"]).strip()
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{prop}:checkCompatibility"
    body = {"dimensions": [{"name": n} for n in dims], "metrics": [{"name": n} for n in metrics],
            "compatibilityFilter": "COMPATIBLE"}
    try:
        got = _backoff_request(
            lambda: requests.post(url, headers={"Authorization": f"Bearer {auth.ga4_access_token(client)}",
                                                "Content-Type": "application/json"},
                                  json=body, timeout=60),
            "ga4", client["client_slug"], "compatibility")
    except Exception:  # noqa: BLE001 - optional dimensions are dropped
        optional = optional_dimensions_of(report, dims)
        return [d for d in dims if d not in optional]
    ok = {((c.get("dimensionMetadata") or {}).get("apiName")) for c in got.get("dimensionCompatibilities") or []}
    return [d for d in dims if d in ok or d == "date"]


def gtm_live_container(client: dict) -> dict | None:
    """The LIVE published version of a client's GTM container, read as the
    client's connected Google identity or the service account (Tag Manager
    API v2, tagmanager.readonly). Never a
    workspace: the draft is what someone is working on, the live version
    is what actually fires, and a report on a draft would be a fabricated
    statement about production. Returns None when the client has no
    container configured; raises ExtractError on a refused or failed read
    so the run logs it and the previous map stands."""
    acct = str(client.get("gtm_account_id") or "").strip()
    cont = str(client.get("gtm_container_id") or "").strip()
    if not acct or not cont:
        return None
    slug = client["client_slug"]
    # The identity that reads GA4 for this client reads its container too:
    # the connected Google login (client or user mode, one refresh token
    # carrying tagmanager.readonly) or, with no connected identity, the
    # service account the client added with Read.
    token = auth.gtm_access_token(client)
    r = requests.get(
        f"https://tagmanager.googleapis.com/tagmanager/v2/accounts/{acct}/containers/{cont}/versions:live",
        headers={"Authorization": f"Bearer {token}"}, timeout=60)
    if r.status_code == 403:
        if auth.resolve_gtm_identity(client) is None:   # round 733: the identity that actually read
            raise ExtractError("gtm", slug, "live_container",
                               "the service account has no Read access on this container; add it in GTM under Admin, "
                               "User Management, with Read permission, or connect Google for this client")
        raise ExtractError("gtm", slug, "live_container",
                           "the connected Google login cannot read this container: it has no access in GTM, or it "
                           "was connected before Tag Manager read was part of the consent; reconnect Google for "
                           "this client and pick the container")
    if r.status_code >= 400:
        raise ExtractError("gtm", slug, "live_container", f"HTTP {r.status_code}: {r.text[:200]}")
    body = r.json()
    if not isinstance(body, dict) or "containerVersionId" not in body:
        raise ExtractError("gtm", slug, "live_container", "no live version in the response")
    return body


def ga4_list_key_events(client: dict) -> list[str] | None:
    """The property's CURRENTLY configured key events, from the Admin API.

    This is configuration, not history: the moment someone stars or un-stars
    an event in GA4, this list reflects it. The 90-day keyEvents metric lags
    such a change by up to the whole window, which made the Studio's KEY
    badges disagree with what GA4's own settings page showed -- a badge that
    contradicts the console it summarises teaches people to ignore badges.

    Returns None on failure (unknown), [] when the property genuinely has no
    key events configured. Callers must treat those differently: None means
    fall back to inference, [] means "none, and that is the truth".
    """
    prop = str(client.get("ga4_property_id") or "").strip()
    if not prop:
        return None
    try:
        r = requests.get(
            f"https://analyticsadmin.googleapis.com/v1beta/properties/{prop}/keyEvents",
            headers={"Authorization": f"Bearer {auth.ga4_access_token(client)}"},
            params={"pageSize": 100}, timeout=30)
        if r.status_code >= 400:
            return None
        return [k.get("eventName") for k in r.json().get("keyEvents", [])
                if k.get("eventName")]
    except Exception:  # noqa: BLE001
        return None


def ga4_property_currency(client: dict) -> str | None:
    """The GA4 property's reporting currency (Admin API currencyCode), so
    revenue figures carry their unit instead of borrowing the ad account's
    (round 113, Codex N04). None when it could not be read."""
    prop = str(client.get("ga4_property_id") or "").strip()
    if not prop:
        return None
    try:
        r = requests.get(f"https://analyticsadmin.googleapis.com/v1beta/properties/{prop}",
                         headers={"Authorization": f"Bearer {auth.ga4_access_token(client)}"}, timeout=30)
        if r.status_code >= 400:
            return None
        code = str(r.json().get("currencyCode") or "").strip().upper()
        return code if len(code) == 3 and code.isalpha() else None
    except Exception:  # noqa: BLE001
        return None


def ga4_window_totals(client: dict) -> list[dict]:
    """Exact, undimensioned property totals for the preset windows (7/28/90),
    current AND prior period in one call each.

    Exists because of a reconciliation failure: the dashboard's Users tile
    summed totalUsers across channel rows and ran 35% hot against GA4's own
    number -- a unique-user count CANNOT be summed across any dimension
    (channels, days, anything); a user seen in two rows is one user counted
    twice. The only correct range-unique figure is the one GA4 computes for
    the whole range, undimensioned, which is what this pulls. The headline
    tiles read these rows; dimensioned tables keep powering the sections.
    """
    prop = str(client.get("ga4_property_id") or "").strip()
    if not prop:
        return []
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{prop}:runReport"
    out = []
    for w in (7, 28, 90):
        body = {
            "dateRanges": [
                {"startDate": _dstr(w), "endDate": _dstr(1), "name": "current"},
                {"startDate": _dstr(2 * w), "endDate": _dstr(w + 1), "name": "prior"},
            ],
            "metrics": [{"name": n} for n in
                        ("totalUsers", "newUsers", "sessions",
                         "engagedSessions", "keyEvents")],
            "keepEmptyRows": True,
        }
        page = _backoff_request(
            lambda: requests.post(url, headers={
                "Authorization": f"Bearer {auth.ga4_access_token(client)}",
                "Content-Type": "application/json"}, json=body, timeout=60),
            "ga4", client["client_slug"], f"window_totals_{w}",
        )
        for row in page.get("rows", []):
            vals = [float(m.get("value") or 0) for m in row.get("metricValues", [])]
            rng = (row.get("dimensionValues") or [{}])[0].get("value") or "current"
            out.append({"window_days": w, "range_name": rng,
                        "totalUsers": vals[0], "newUsers": vals[1],
                        "sessions": vals[2], "engagedSessions": vals[3],
                        "keyEvents": vals[4]})
    return out


def ga4_window_rates(client: dict) -> list[dict]:
    """Round 262 (GA4 Key events page): GA4's user key event rate for the
    preset windows (7/28/90), current and prior, undimensioned. A rate of
    users is exact only for the whole range GA4 computes it over, so it is
    pulled here, beside the window totals, and never summed or averaged.
    Its own small call, so a refusal never costs the window totals."""
    prop = str(client.get("ga4_property_id") or "").strip()
    if not prop:
        return []
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{prop}:runReport"
    out = []
    for w in (7, 28, 90):
        body = {
            "dateRanges": [
                {"startDate": _dstr(w), "endDate": _dstr(1), "name": "current"},
                {"startDate": _dstr(2 * w), "endDate": _dstr(w + 1), "name": "prior"},
            ],
            "metrics": [{"name": "userKeyEventRate"}],
            "keepEmptyRows": True,
        }
        page = _backoff_request(
            lambda: requests.post(url, headers={
                "Authorization": f"Bearer {auth.ga4_access_token(client)}",
                "Content-Type": "application/json"}, json=body, timeout=60),
            "ga4", client["client_slug"], f"window_rates_{w}",
        )
        for row in page.get("rows", []):
            vals = row.get("metricValues") or [{}]
            raw = vals[0].get("value")
            rng = (row.get("dimensionValues") or [{}])[0].get("value")
            if rng not in ("current", "prior"):
                continue  # review R262-3: a row without its range is never taken as the current one
            try:
                rate = float(raw) if raw not in (None, "") else None
            except (TypeError, ValueError):
                rate = None
            out.append({"window_days": w, "range_name": rng, "userKeyEventRate": rate})
    return out


# ------------------------------------------------------------------ Shopify
# Round 182: the order fields the Shopify read asks for, enough for the
# shopify_orders and shopify_order_lines tables (contract of Oct 9 2026).
# Deliberately never the customer object, email, phone, an address,
# contact_email, browser_ip or note: what is never requested is never
# stored. line_items is requested whole because Shopify only lets the
# fields filter name top level keys.
SHOPIFY_ORDER_FIELDS = (
    "id", "name", "created_at", "total_price", "subtotal_price", "total_discounts",
    "total_tax", "total_shipping_price_set", "source_name", "landing_site",
    "financial_status", "confirmed", "currency", "test", "refunds", "line_items",
)


CALLRAIL_WINDOW_DAYS = 30   # round 520: lead status and tags change after the call


def callrail_calls(client: dict, *, key: str, account_id: str, start: str, end: str, get=None,
                   sleep=None) -> dict:
    """Round 520 (CallRail round A; Jefe, Oct 24 2026): every call of the
    client's CallRail company in [start, end], read with the agency's key
    (src/callrail_api.read_calls: relative pages, the page cap, a bounded
    wait on 429). Returns {"rows", "dropped"}. A refused key raises
    callrail_api.CallRailAuthError; anything else CallRailError. The key is
    passed in by the run and never logged."""
    from . import callrail_api as CR
    company = str(client.get("callrail_company_id") or "").strip()
    kw = {"key": key}
    if sleep is not None:
        kw["sleep"] = sleep
    return CR.read_calls(get or requests.get, account_id, company, start, end, **kw)


TIKTOK_WINDOW_DAYS = 30   # round 536: TikTok counts conversions late; each night reads the last 30 days again


def _num(v):
    """A Decimal or int from tiktok_api to what BigQuery's FLOAT keeps; None stays None."""
    return None if v is None else float(v)


def tiktok_read(client: dict, *, token: str, advertiser_id: str, start: str, end: str, get=None,
                sleep=None) -> dict:
    """Round 536 (TikTok round C; Jefe, Oct 22 2026: build with fakes, no live
    connect until a TikTok client exists): one advertiser's campaign and ad
    rows per day over [start, end], with names, status and parents from the
    object lists. Returns {"campaigns", "ads", "skipped"}. The token is
    passed in by the run, sent only in TikTok's Access-Token header and never
    logged. Raises tiktok_api.TiktokError (or TiktokSetupError)."""
    from . import tiktok_api as T
    kw = {} if sleep is None else {"sleep": sleep}
    g = get or requests.get
    waits = [0]
    skipped: dict = {}
    camp = T.read_report(g, token, advertiser_id, "campaign", start, end, waits=waits, **kw)
    ads = T.read_report(g, token, advertiser_id, "ad", start, end, waits=waits, **kw)
    cobj = T.read_objects(g, token, advertiser_id, "campaign", waits=waits, **kw)
    aobj = T.read_objects(g, token, advertiser_id, "ad", waits=waits, **kw) if ads["rows"] else {}
    for part in (camp, ads):
        for k, v in part["skipped"].items():
            skipped[k] = skipped.get(k, 0) + v
    adv = T.record_id(advertiser_id)

    def metrics(r):
        return {"spend": _num(r.get("spend")), "impressions": _num(r.get("impressions")),
                "clicks": _num(r.get("clicks")), "conversions": _num(r.get("conversion")),
                "video_views": _num(r.get("video_play_actions")),
                "video_watched_2s": _num(r.get("video_watched_2s")),
                "video_watched_6s": _num(r.get("video_watched_6s"))}
    crow = []
    for r in camp["rows"]:
        o = cobj.get(r["campaign_id"]) or {}
        crow.append(dict({"date": r["date"], "advertiser_id": adv, "campaign_id": r["campaign_id"],
                          "campaign_name": o.get("name", ""), "campaign_status": o.get("status", ""),
                          "objective": o.get("goal", ""),
                          "budget": _num(o.get("budget"))}, **metrics(r)))
    arow = []
    for r in ads["rows"]:
        o = aobj.get(r["ad_id"]) or {}
        cid = o.get("campaign_id", "")
        arow.append(dict({"date": r["date"], "advertiser_id": adv, "ad_id": r["ad_id"], "ad_name": o.get("name", ""),
                          "ad_status": o.get("status", ""), "adgroup_id": o.get("adgroup_id", ""),
                          "campaign_id": cid,
                          "campaign_name": (cobj.get(cid) or {}).get("name", "") if cid else ""}, **metrics(r)))
    return {"campaigns": crow, "ads": arow, "skipped": skipped}


def _tiktok_now():
    """Round 539: the instant the bundle is read (a seam for tests)."""
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc)


def tiktok_bundle(client: dict, *, token: str, advertiser_id: str, names: dict | None = None,
                  get=None, sleep=None, now=None) -> dict:
    """Round 539 (TikTok round E1): one advertiser's seven day ad bundle for
    the fatigue policy (portal/fatigue.py evaluate), the TikTok side of
    meta_ads_7d. The account day is counted in the advertiser's own time
    zone, read from TikTok first (review R539-B2: TikTok reports in it; a
    zone that cannot be read stops the read). The seven complete days before
    that day, and each ad's own days 8 to 30 before it, are read as two range
    reads by ad (tiktok_api.read_bundle), so reach and frequency are TikTok's
    own figures for the range.

    Returns {"rows", "skipped", "today", "zone"}: one row per ad that
    delivered in the seven days (review R539-B1: an ad whose impressions
    TikTok left empty is kept with that figure None, so the policy says it is
    missing; only a recorded zero is left out). An ad TikTok did not list in the baseline had no delivery there
    (zero, as meta_ads_7d does); a value TikTok left empty in the seven days
    stays None, so the policy says a required figure is missing instead of
    judging on a zero. report_complete is set only once both reads answered
    in full: a read that raised publishes nothing. `names` ({ad_id: {name,
    adgroup_id, campaign_id}}) comes from the daily read's object list, so no
    extra call is made. The token is sent only in TikTok's Access-Token
    header and never logged. Raises tiktok_api.TiktokError."""
    import uuid
    from . import tiktok_api as T
    kw = {} if sleep is None else {"sleep": sleep}
    g = get or requests.get
    # Review R539-N2: this read's own wait budget (30, 60, 90 s), apart from
    # the daily read's, so a client waits at most about six minutes in all.
    waits = [0]
    zone = T.read_advertiser_zone(g, token, advertiser_id, waits=waits, **kw)
    now = now or _tiktok_now()
    today = T.account_today(zone, now)
    w = T.bundle_windows(today)
    recent = T.read_bundle(g, token, advertiser_id, w["since"], w["until"], waits=waits, **kw)
    base = T.read_bundle(g, token, advertiser_id, w["baseline_since"], w["baseline_until"], waits=waits, **kw)
    skipped: dict = {}
    for part in (recent, base):
        for k, v in part["skipped"].items():
            skipped[k] = skipped.get(k, 0) + v
    run = uuid.uuid4().hex
    stamp = now.isoformat()
    adv = T.record_id(advertiser_id)
    names = names or {}
    out = []
    for aid in sorted(recent["rows"]):
        r = recent["rows"][aid]
        if r.get("impressions") == 0:
            # A recorded zero: no delivery in the seven days, nothing to judge
            # (Meta's read filters on impressions the same way).
            skipped["no_delivery"] = skipped.get("no_delivery", 0) + 1
            continue
        if r.get("impressions") is None:
            # Review R539-B1: missing evidence is not zero; the row is kept.
            skipped["no_impressions_figure"] = skipped.get("no_impressions_figure", 0) + 1
        b = base["rows"].get(aid) or {"impressions": 0, "clicks": 0, "spend": 0}
        n = names.get(aid) or {}
        out.append({"advertiser_id": adv, "ad_id": aid, "ad_name": str(n.get("name") or ""),
                    "adgroup_id": str(n.get("adgroup_id") or ""), "campaign_id": str(n.get("campaign_id") or ""),
                    "since": w["since"], "until": w["until"],
                    "impressions": _num(r.get("impressions")), "reach": _num(r.get("reach")),
                    "frequency": _num(r.get("frequency")), "clicks": _num(r.get("clicks")),
                    "spend": _num(r.get("spend")), "video_views": _num(r.get("video_play_actions")),
                    "video_watched_2s": _num(r.get("video_watched_2s")),
                    "video_watched_6s": _num(r.get("video_watched_6s")),
                    "baseline_since": w["baseline_since"], "baseline_until": w["baseline_until"],
                    "baseline_impressions": _num(b.get("impressions")), "baseline_clicks": _num(b.get("clicks")),
                    "baseline_spend": _num(b.get("spend")),
                    "report_timezone": zone, "report_run_id": run,
                    "report_complete": True, "report_pulled_at": stamp})
    return {"rows": out, "skipped": skipped, "today": today, "zone": zone}


# Round 534 (CallRail round B, the report dataset): the grain of
# callrail_daily. The report builder only sums, so calls are counted here.
CALLRAIL_DAILY_KEY = ("date", "company_id", "direction", "source", "source_name", "medium", "campaign",
                      "lead_status")
CALLRAIL_DAILY_COUNTS = ("calls", "answered_calls", "first_calls", "leads")


def callrail_daily_rows(rows, *, client_slug: str, run_id: str) -> list[dict]:
    """Round 534: per call rows (callrail_api.call_row) to one row per day,
    company, direction, source, source name, medium, campaign and lead
    status, with whole counts of calls, answered calls, first calls and
    leads (callrail_api.is_lead, the one place the lead rule lives), the
    seconds of answered calls and the value CallRail holds for the calls.

    Never a tag, a tracking number or anything about the caller. A day with
    no calls has no row. duration_s is None (unknown) for a group where an
    answered call has no duration, so an average is never made from a
    partial sum; a call with no value adds nothing to value."""
    from . import callrail_api as CR
    out: dict = {}
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("date"):
            continue
        key = tuple(str(r.get(k) or "") for k in CALLRAIL_DAILY_KEY)
        g = out.get(key)
        if g is None:
            g = out[key] = dict(zip(CALLRAIL_DAILY_KEY, key), client_slug=client_slug,
                                **{k: 0 for k in CALLRAIL_DAILY_COUNTS}, duration_s=0, value=0.0, run_id=run_id)
        g["calls"] += 1
        g["answered_calls"] += r.get("answered") is True
        g["first_calls"] += r.get("first_call") is True
        g["leads"] += CR.is_lead(r)
        if r.get("answered") is True:
            dur = r.get("duration_s")
            if g["duration_s"] is None or not isinstance(dur, int) or isinstance(dur, bool) or dur < 0:
                g["duration_s"] = None
            else:
                g["duration_s"] += dur
        v = r.get("value")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            g["value"] = math.fsum((g["value"], float(v)))
    return [out[k] for k in sorted(out)]


def shopify_orders(client: dict, days: int = 60, max_pages: int = 200) -> list[dict]:
    """Orders from the client's Shopify store for the trailing window.

    Round 23 (Jefe: ecommerce clients connect Shopify and the customer
    economics populate themselves). Reads the Admin REST API with the
    per-client access token; paginates by Link header; test orders are
    dropped in the transform. Auth and shop errors raise ExtractError so
    the run log names what failed instead of publishing an empty day."""
    from . import auth
    slug = client["client_slug"]
    shop = str(client.get("shopify_shop") or "").strip()
    if not shop:
        raise ExtractError("shopify", slug, "orders", "no store domain on record")
    try:
        token = auth.get_secret(f"shopify-token-{slug}")
    except Exception as e:  # noqa: BLE001
        # Round 124: no stored token is the connection's failure, said
        # beside the connection (load_bq.connection_failed).
        raise AuthFailure("shopify", slug, "orders", f"no access token stored ({type(e).__name__})",
                          "No Shopify access token is stored for this store.") from e
    since = _dstr(days)
    url = (f"https://{shop}/admin/api/2025-01/orders.json"
           f"?status=any&limit=250&created_at_min={since}T00:00:00Z"
           f"&fields={','.join(SHOPIFY_ORDER_FIELDS)}")
    headers = {"X-Shopify-Access-Token": token}
    out: list[dict] = []
    for _page in range(max_pages):
        resp = None
        delay = 5
        for attempt in range(5):
            resp = requests.get(url, headers=headers, timeout=60)
            if resp.status_code == 429 or resp.status_code >= 500:
                try:
                    wait = float(resp.headers.get("Retry-After") or delay)
                except (TypeError, ValueError):
                    wait = delay
                time.sleep(min(wait, 60)); delay *= 2
                continue
            break
        if resp is None:
            raise ExtractError("shopify", slug, "orders", "no response")
        if resp.status_code in (401, 403):
            raise AuthFailure("shopify", slug, "orders",
                              f"the store refused the token (HTTP {resp.status_code}); "
                              f"reconnect Shopify with a current Admin API token",
                              "The store refused the access token.")
        if resp.status_code == 404:
            raise ExtractError("shopify", slug, "orders",
                               f"store {shop} not found; check the myshopify.com domain")
        if resp.status_code != 200:
            raise ExtractError("shopify", slug, "orders",
                               f"HTTP {resp.status_code}: {resp.text[:300]}")
        out.extend(resp.json().get("orders") or [])
        link = resp.headers.get("Link") or ""
        nxt = ""
        for part in link.split(","):
            if 'rel="next"' in part:
                nxt = part.split("<", 1)[-1].split(">", 1)[0]
        if not nxt:
            break
        url = nxt
    else:
        # Round 124 (Codex's full circle build, L74): the page cap is a cap,
        # not the end of the orders. What came back is part of the window,
        # and publishing it would replace complete days with partial ones,
        # so the run says so and the previous rows stand.
        if nxt:
            raise ExtractError("shopify", slug, "orders",
                               f"page cap {max_pages} reached with more orders to read; "
                               f"{len(out)} orders not published, previous rows kept")
    return out
