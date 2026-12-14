"""A source and medium, read as the channel a client pays for.

The platforms report themselves under many names: paid Meta clicks land as
facebook / paid_social, ig / paid, fb / cpc or instagram / paid_social.
An fbclid alone only identifies Meta origin, not whether someone paid for
that click. Unknown paid status stays distinct from verified paid traffic. This
module is that reading, in one place, for the GA4 tab (sessions by
channel), the CRM (arrived via, signed up via), and the collector's
filters (which carry a copy of this file; the tests hold the two equal).

A channel is a grouping of what the sources said; it never invents a
source. The rules read, in order: an advertising-only click id names its
platform; an explicit unpaid medium is preserved; a paid
medium on a known platform source names that platform's ads; a paid
medium on any other source is other paid; then the unpaid reads (organic
search, organic social, email, referral, ai assistants), direct, and
not recorded. GA4's own default channel group is only a hint when the
source and medium alone cannot decide.
"""
from __future__ import annotations

import re

# (key, label), in the order a table lists them: the connected platforms
# first, then other paid, then the unpaid channels, then the two absences.
CHANNELS: list[tuple[str, str]] = [
    ("meta_ads", "Meta ads"),
    ("google_ads", "Google Ads"),
    ("microsoft_ads", "Microsoft Ads"),
    ("tiktok_ads", "TikTok Ads"),
    ("linkedin_ads", "LinkedIn Ads"),
    ("other_paid", "Other paid"),
    ("meta_origin", "Meta origin · paid status unknown"),
    ("organic_search", "Organic search"),
    ("organic_social", "Organic social"),
    ("email", "Email"),
    ("referral", "Referral"),
    ("ai", "AI assistants"),
    ("other", "Other"),
    ("direct", "Direct"),
    ("not_recorded", "Not recorded"),
]
LABEL = dict(CHANNELS)
PAID_KEYS = ("meta_ads", "google_ads", "microsoft_ads", "tiktok_ads", "linkedin_ads", "other_paid")

CLICK_KIND = {"gclid": "google_ads", "gbraid": "google_ads", "wbraid": "google_ads",
              "ttclid": "tiktok_ads", "msclkid": "microsoft_ads", "li_fat_id": "linkedin_ads"}

# Sources, lowercased, with a leading www. / l. / lm. / m. removed.
PLATFORM_SOURCES = {
    "meta_ads": ("facebook", "fb", "instagram", "ig", "meta", "facebook.com", "instagram.com", "fb.com",
                 "an", "audience_network", "messenger", "msg", "meta_ads", "facebook_ads", "fbig", "fb_ig"),
    "google_ads": ("google", "google.com", "youtube", "youtube.com", "adwords", "google_ads", "googleads", "gdn", "dv360"),
    "microsoft_ads": ("bing", "bing.com", "microsoft", "msn", "bingads", "microsoft_ads"),
    "tiktok_ads": ("tiktok", "tiktok.com", "tiktok_ads"),
    "linkedin_ads": ("linkedin", "linkedin.com", "lnkd.in", "linkedin_ads"),
}
PAID_MEDIA = ("paid_social", "paidsocial", "paid-social", "paid social", "social_paid", "social-paid",
              "cpc", "ppc", "paid", "cpm", "cpv", "cpa", "paid_ad", "paid_ads", "ads", "ad", "display",
              "retargeting", "remarketing", "paid_video", "paid_search", "paidsearch", "paid-search",
              "video", "pmax", "performance_max", "shopping", "paid_shopping", "cross-network", "cross_network")
SEARCH_SOURCES = ("google", "bing", "yahoo", "duckduckgo", "ecosia", "yandex", "baidu", "brave", "startpage")
SOCIAL_SOURCES = ("facebook", "fb", "instagram", "ig", "x", "twitter", "t.co", "linkedin", "tiktok", "youtube",
                  "reddit", "pinterest", "nextdoor", "snapchat", "threads")
AI_SOURCES = ("chatgpt", "chat.openai.com", "chatgpt.com", "perplexity", "perplexity.ai", "gemini", "claude", "claude.ai", "copilot")
# GA4's own groups, as the hint of last resort.
GA4_PAID_GROUPS = ("paid search", "paid social", "paid shopping", "paid video", "paid other", "display", "cross-network")

_PREFIX = re.compile(r"^(www|l|lm|m)\.")


def norm_source(source: str | None) -> str:
    s = (source or "").strip().lower()
    return _PREFIX.sub("", s)


def channel_of(source: str | None, medium: str | None = None, click_kind: str | None = None, group: str | None = None) -> str:
    """Classify evidence, retaining explicit unpaid media and unknown Meta origin.

    fbclid is deliberately absent from CLICK_KIND: organic Facebook links
    also carry it. GA4's group is a fallback only when the medium is absent.
    """
    ck = (click_kind or "").strip().lower()
    src, med = norm_source(source), (medium or "").strip().lower()
    grp = (group or "").strip().lower()
    if ck in CLICK_KIND:
        return CLICK_KIND[ck]
    if med == "email":
        return "email"
    if med == "ai":
        return "ai"
    if med == "organic":
        return "organic_search"
    if med in ("social", "organic_social", "organic-social"):
        return "organic_social"
    if med == "referral":
        return "referral"
    absent_medium = med in ("", "(none)", "(not set)", "unknown", "(unknown)")
    paid = med in PAID_MEDIA or (absent_medium and grp in GA4_PAID_GROUPS)
    for key, names in PLATFORM_SOURCES.items():
        if src in names and paid:
            return key
    if ck == "fbclid" and paid:
        return "meta_ads"
    if paid:
        return "other_paid"
    if absent_medium and grp == "email":
        return "email"
    if src in AI_SOURCES:
        return "ai"
    if absent_medium and grp == "organic search":
        return "organic_search"
    if absent_medium and grp == "organic social":
        return "organic_social"
    if absent_medium and grp == "referral":
        return "referral"
    if ck == "fbclid":
        return "meta_origin"
    if not src or src in ("(unknown)", "(not set)"):
        return "not_recorded"
    if src == "(direct)" or (src == "direct" and absent_medium):
        return "direct"
    return "other"


def _sql_list(values: tuple) -> str:
    return ", ".join("'" + v.replace("'", "\\'") + "'" for v in values)


def sql_case(source_col: str, medium_col: str, click_kind_col: str | None = None, group_col: str | None = None) -> str:
    """Equivalent BigQuery grouping for collector filters and counts."""
    s = f"REGEXP_REPLACE(LOWER(TRIM(IFNULL({source_col}, ''))), r'^(www|l|lm|m)\\.', '')"
    m = f"LOWER(TRIM(IFNULL({medium_col}, '')))"
    k = f"LOWER(TRIM(IFNULL({click_kind_col}, '')))" if click_kind_col else "''"
    g = f"LOWER(TRIM(IFNULL({group_col}, '')))" if group_col else "''"
    absent = f"{m} IN ('', '(none)', '(not set)', 'unknown', '(unknown)')"
    paid = f"({m} IN ({_sql_list(PAID_MEDIA)}) OR ({absent} AND {g} IN ({_sql_list(GA4_PAID_GROUPS)})))"
    out = ["CASE"]
    for kind, key in CLICK_KIND.items():
        out.append(f"WHEN {k} = '{kind}' THEN '{key}'")
    for med, key in (("email", "email"), ("ai", "ai"), ("organic", "organic_search"),
                     ("social", "organic_social"), ("organic_social", "organic_social"),
                     ("organic-social", "organic_social"), ("referral", "referral")):
        out.append(f"WHEN {m} = '{med}' THEN '{key}'")
    for key, names in PLATFORM_SOURCES.items():
        out.append(f"WHEN {s} IN ({_sql_list(names)}) AND {paid} THEN '{key}'")
    out.append(f"WHEN {k} = 'fbclid' AND {paid} THEN 'meta_ads'")
    out.append(f"WHEN {paid} THEN 'other_paid'")
    out.append(f"WHEN {absent} AND {g} = 'email' THEN 'email'")
    out.append(f"WHEN {s} IN ({_sql_list(AI_SOURCES)}) THEN 'ai'")
    for group, key in (("organic search", "organic_search"), ("organic social", "organic_social"), ("referral", "referral")):
        out.append(f"WHEN {absent} AND {g} = '{group}' THEN '{key}'")
    out.append(f"WHEN {k} = 'fbclid' THEN 'meta_origin'")
    out.append(f"WHEN {s} IN ('', '(unknown)', '(not set)') THEN 'not_recorded'")
    out.append(f"WHEN {s} = '(direct)' OR ({s} = 'direct' AND {absent}) THEN 'direct'")
    out.append("ELSE 'other' END")
    return " ".join(out)


def label(key: str | None) -> str:
    return LABEL.get(key or "", "Other")
