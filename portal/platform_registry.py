"""Round 174: platform families, one skeleton per family (Jefe, Oct 8 2026).

"Meta needs its own version of this [Google Ads' Overview, Audit, Create
campaign, Manage campaign, Optimization], including all future ad platforms,
Microsoft, TikTok etc. We need skeletons that apply across the board ... but
we also need to cater and double down on the specification and the areas
that make it different. Microsoft and Google Ads are like sisters, similar to
Meta and TikTok." Design: claude/september-reporting-platform-families-2026-10-09.md.

One place lists the families, their sections in order, and for each platform
which sections are built and where they live. The rail draws every platform
from here, so a platform added later gets the same skeleton the day it is
listed. A section not built yet is "coming": shown to agency people only,
opening a page that says what it will do and what exists today. It never
shows made up data. Pure data and functions; nothing here reads an account.
"""
from __future__ import annotations

import urllib.parse

# The ad platform skeleton, in rail order.
AD_SECTIONS = (
    ("overview", "Overview"),
    ("audit", "Audit"),
    ("create", "Create campaign"),
    ("manage", "Manage campaign"),
    ("optimize", "Optimization"),
)

# Round 248 (Jefe, Option 1, round C): GA4's areas are its platform menu,
# in this order. Round 252: Key events (area=keyevents) is built, so it is
# the second Read page.
ANALYTICS_SECTIONS = (
    ("overview", "Overview"),
    ("keyevents", "Key events"),
    ("acquisition", "Acquisition"),
    ("audience", "Audience & location"),
    ("timing", "Timing"),
    ("funnel", "Funnel & actions"),
    ("pages", "Landing pages"),
    ("products", "Products"),
)

# Round 456 (CRM skeleton round B): the CRM family's sections, in rail order,
# as claude/september-reporting-platform-families-2026-10-09.md decided them.
CRM_SECTIONS = (
    ("overview", "Overview"),
    ("contacts", "Contacts and deals"),
    ("stages", "Stages and outcomes"),
    ("sendback", "Send back to ad platforms"),
    ("settings", "Settings"),
)

FAMILIES = {
    "ads": {"label": "Ad platforms", "sections": AD_SECTIONS},
    "analytics": {"label": "Analytics", "sections": ANALYTICS_SECTIONS},
    "crm": {"label": "CRM", "sections": CRM_SECTIONS},
}

# What each section is for, the same words on every platform's coming page.
SECTION_WORDS = {
    "overview": "Spend, results and cost per result for the account, against the prior period and the client's goal.",
    "audit": "The platform's checks, shared rules first and then its own, each with its evidence and a fix.",
    "create": "A campaign builder that checks everything before it is sent. Publishing stays off until it is "
              "switched on for this platform.",
    "manage": "Status, budget, bid and ad changes, each a draft a person approves, with the change history.",
    "optimize": "Recommendations from the platform's own data, each a draft a person approves.",
}

# Round 456: what a CRM section is for. A family with its own words uses
# them; every other family keeps SECTION_WORDS.
FAMILY_SECTION_WORDS = {
    "crm": {
        "overview": "The pipeline for the period: new deals or opportunities, won value, and how they compare "
                    "with the prior period.",
        "contacts": "The people behind the deals, by stage and source, with no names or phone numbers shown.",
        "stages": "How many reach each stage, how long it takes, and which campaigns brought the ones that won.",
        "sendback": "Stage changes sent back to Google Ads, Meta and Microsoft Ads as conversions, each send "
                    "checked first.",
        "settings": "How the CRM's stages map to the client's own stages, and which source fills the CRM numbers.",
    },
}
# The words the coming page closes with, per family: what the family is.
FAMILY_NOUN = {"crm": "CRM"}

# Sisters share their depth (search: keywords and search terms; social:
# creative first).
SISTERS = {"gads": "search", "msads": "search", "meta": "social", "tiktok": "social"}

# For each platform: its label and, per built section, (url template, rail
# tab id, agency only). {s} is the client's slug, quoted.
PLATFORMS = {
    "gads": {"label": "Google Ads", "family": "ads", "built": {
        "overview": ("/c/{s}/ads/gads", "ads-overview", True),
        "audit": ("/c/{s}/ads/gads/audit", "ads-audit", True),
        "create": ("/c/{s}/studio", "create", False),
        "manage": ("/c/{s}/manage", "manage", False),
        "optimize": ("/c/{s}/optimize", "optimize", False),
    }, "coming": {}},
    "msads": {"label": "Microsoft Ads", "family": "ads", "built": {
        "overview": ("/c/{s}/ads/msads", "msads-overview", True),
        "audit": ("/c/{s}/ads/msads/audit", "msads-audit", True),
        # Round 226 (M2a): Manage reads Microsoft's figures; its changes come in later M2 rounds.
        "manage": ("/c/{s}/ads/msads/manage", "msads-manage", True),
    }, "coming": {
        "create": "Search campaigns first, on the same builder as Google Ads. Microsoft has no test send, so the "
                  "campaign is made paused, read back and checked before anything goes live.",
        "optimize": "Search terms and negatives on the same engine as Google Ads. Microsoft takes exact and "
                    "phrase negatives only.",
    }},
    # Round 248: GA4's areas, each the tab's own address (dashboard.GA4_AREAS).
    "ga4": {"label": "GA4", "family": "analytics", "built": {
        k: ("/c/{s}?tab=ga4&area=" + k, "ga4-" + k, False) for k, _l in ANALYTICS_SECTIONS
    }, "coming": {}},
    "meta": {"label": "Meta", "family": "ads", "built": {
        "overview": ("/c/{s}?tab=meta", "meta", False),
        "manage": ("/c/{s}/meta/manage", "meta-manage", False),
        # Round 358 (Meta 4d): the audit, the agency's.
        "audit": ("/c/{s}/ads/meta/audit", "meta-audit", True),
        # Round 365 (Meta 5 slice B1): Optimization, the agency's.
        "optimize": ("/c/{s}/ads/meta/optimize", "meta-optimize", True),
        # Round 401 (Meta create round E): Create campaign, the agency's; owners and admins create.
        "create": ("/c/{s}/meta/create", "meta-create", True),
    }, "coming": {}},
    # Round 537 (TikTok round D1): the Overview, the agency's, read from the
    # rows the nightly read publishes. Shown only for a client whose
    # advertiser was picked (ads_platforms.connected); the rest is coming.
    "tiktok": {"label": "TikTok Ads", "family": "ads", "built": {
        "overview": ("/c/{s}/ads/tiktok", "tiktok-overview", True),
    }, "coming": {
        "audit": "The shared checks first, then TikTok's own: creative fatigue, learning phase and pixel events.",
        "create": "Campaigns on the same builder as Meta, checked before anything is sent. Publishing stays off.",
        "manage": "Status and budget changes as drafts a person approves, read from the nightly rows first.",
        "optimize": "Creative and audience recommendations from TikTok's own numbers, each a draft a person approves.",
    }},
    # Round 456 (CRM round B): HubSpot and GoHighLevel. Not connected and not
    # on any client's rail (the rail lists only workspace.PLATFORMS). The two
    # built doors are the CRM pages that exist today; the rest is coming,
    # agency people only, and reads nothing.
    "hubspot": {"label": "HubSpot", "family": "crm", "built": {
        "contacts": ("/c/{s}/crm", "crm-people", True),
        "sendback": ("/c/{s}/crm/conversions", "crm-sendback", True),
    }, "coming": {
        "overview": "Read each night from HubSpot deals into the CRM numbers Overview and Measurement already use, "
                    "once HubSpot can be connected.",
        "stages": "Built on the deal stages HubSpot reports, mapped to the client's own stages.",
        "settings": "The stage mapping and the one source that fills the CRM numbers, chosen by the agency owner.",
    }},
    "gohighlevel": {"label": "GoHighLevel", "family": "crm", "built": {
        "contacts": ("/c/{s}/crm", "crm-people", True),
        "sendback": ("/c/{s}/crm/conversions", "crm-sendback", True),
    }, "coming": {
        "overview": "Read each night from GoHighLevel opportunities into the CRM numbers Overview and Measurement "
                    "already use, once GoHighLevel can be connected.",
        "stages": "Built on the pipeline stages GoHighLevel reports, mapped to the client's own stages.",
        "settings": "The stage mapping and the one source that fills the CRM numbers, chosen by the agency owner.",
    }},
}


def q(v) -> str:
    return urllib.parse.quote(str(v), safe="")


def entries(platform: str, slug: str, *, agency: bool) -> list:
    """[(section, label, url, tab, built)] in the skeleton's order, for the
    rail. Agency only entries (and every coming one) only for agency people."""
    p = PLATFORMS.get(platform)
    if not p:
        return []
    out = []
    for key, label in FAMILIES[p["family"]]["sections"]:
        if key in p["built"]:
            url, tab, agency_only = p["built"][key]
            if agency_only and not agency:
                continue
            out.append((key, label, url.replace("{s}", q(slug)), tab, True))
        elif key in p["coming"] and agency:
            out.append((key, label, f"/c/{q(slug)}/coming/{platform}/{key}", f"coming-{platform}-{key}", False))
    return out


def moved(platform: str, section: str, slug: str):
    """Round 358 review (R358-N3): the address of a section that was coming
    and is now built, so an old coming link lands on the page; else None."""
    built = ((PLATFORMS.get(platform) or {}).get("built") or {}).get(section)
    return built[0].replace("{s}", q(slug)) if built else None


def coming(platform: str, section: str):
    """(platform label, section label, what it will do, what exists today)
    for a coming section, or None."""
    p = PLATFORMS.get(platform)
    if not p or section not in p["coming"]:
        return None
    label = dict(FAMILIES[p["family"]]["sections"]).get(section, section)
    today = [dict(FAMILIES[p["family"]]["sections"])[k] for k in p["built"]]
    words = FAMILY_SECTION_WORDS.get(p["family"], SECTION_WORDS)
    return p["label"], label, words.get(section, ""), p["coming"][section], today


def family_noun(platform: str) -> str:
    """Round 456: what the coming page calls the platform's kind ("ad
    platform" for ads and analytics, as before; "CRM" for the CRM family)."""
    return FAMILY_NOUN.get((PLATFORMS.get(platform) or {}).get("family"), "ad platform")
