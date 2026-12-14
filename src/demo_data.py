"""Demo data for the two sample workspaces, one date at a time.

Round 494 (H9.1, R1). The round 91 seeder drew every number from one random
stream per slug, consumed day by day across a 90 day window ending
yesterday, and its season() read the day's POSITION in that window. So a
rerun on a later day moved every date that already existed: the same
2026-09-01 read one figure on Monday and another on Tuesday. Jefe wants the
demo refreshed daily by appending new days and never replacing history, and
that only works if a date's rows are a function of the date alone.

Here they are. rows_for_dates(slug, dates) returns {table: [rows]} where

  * each date's rows come from random streams seeded by the slug, the date's
    ISO string and a per table salt (_rng below), so nothing about today,
    the window or the other dates asked for can move them. Asking for
    [d1..d5] or for [d3] alone gives identical rows for d3;
  * the trend and the bad week are tied to the calendar, not the window:
    the trend is a slow 52 week swing measured in days since EPOCH
    (2026-01-01) around the old seeder's average lift, and the bad week is
    the 15th to the 21st of February, May, August and November, one 7 day
    dip a quarter, which is the old seeder's one dip in 90 days;
  * the weekday lift is the date's own weekday, as before;
  * ids are stable digests (stable_id), not Python's hash(), which is
    salted per process and so never gave the same campaign id twice.

Pure standard library at import. It does not import src.load_bq (that
needs the Google client) at module level; the tests check the columns
against SCHEMAS instead. Round 495 (H9.2) adds refresh(), the daily append
writer, at the bottom: it imports the Google client and load_bq inside the
function only.

NOT here, because they are not per day; they stay in
scripts/seed_sample_clients.py for now:
  client documents, meta_pixels and meta_pixel_events, meta_creatives,
  meta_ads_7d (a snapshot on the latest day, built from these rows),
  run_log, ingest_coverage (refresh() writes the overview cubes' rows),
  gads_conversion_catalog. intraday_today is in both: the seeder's for a
  reseed, intraday_rows() here for the daily refresh.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import math
import random

SLUGS = ("meridian", "tidewater")
EPOCH = dt.date(2026, 1, 1)
# The trend swing. Its long run mean, 1.11, is the old seeder's mean lift
# over a window (1 + 0.22 / 2); the phase puts the rising crossing in early
# September 2026, so the 90 days the demo showed before this round read about
# the same as they did. 0.11 over a 364 day period is at most 0.17 a quarter,
# a little gentler than the old 0.22.
TREND_MEAN, TREND_SWING, TREND_PERIOD, TREND_PHASE = 1.11, 0.11, 364, 250
DIP_MONTHS, DIP_DAYS, DIP_LIFT = (2, 5, 8, 11), (15, 21), 0.61

PERSONAS = {
    "meridian": {
        "name": "Meridian Cloud",
        "model": "saas",
        "currency": "USD",
        "gads_id": "7412095583",
        "meta_id": "act_4820017734551209",
        "ga4_property": "419220087",
        "goal_event": "qualified_lead",
        "goal_cost": 180.0,          # cost per qualified lead, the SaaS KPI
        "close_rate": 0.15,          # qualified lead to closed won
        "acv": (4200.0, 9600.0),     # annual contract value on a closed deal
        # A lead funnel. Each stage is a fraction of the one above it.
        # Measured against how B2B actually behaves, not how a funnel diagram
        # wishes it did: under one percent of sessions become a qualified lead.
        "funnel": [("session_start", 1.0), ("view_pricing", 0.26),
                   ("start_trial", 0.031), ("qualified_lead", 0.0082),
                   ("demo_booked", 0.0039), ("closed_won", 0.0012)],
        "daily_spend": (1450.0, 2700.0),
        "gads_campaigns": [
            ("Brand", "SEARCH", 0.16), ("Competitor", "SEARCH", 0.14),
            ("Category Broad", "SEARCH", 0.31), ("PMax Pipeline", "PERFORMANCE_MAX", 0.24),
            ("Retargeting Display", "DISPLAY", 0.15)],
        "meta_campaigns": [
            ("Prospecting | Ops leaders", "OUTCOME_LEADS", 0.44),
            ("Retargeting | Trial abandon", "OUTCOME_LEADS", 0.27),
            ("Whitepaper | Cold", "OUTCOME_LEADS", 0.29)],
        "channels": [("Paid Search", "google / cpc", 0.27),
                     ("Paid Social", "facebook / paid_social", 0.21),
                     ("Organic Search", "google / organic", 0.24),
                     ("Direct", "(direct) / (none)", 0.14),
                     ("Email", "hubspot / email", 0.09),
                     ("Referral", "g2.example / referral", 0.05)],
        # Round 94. Ads under each Meta campaign, named the way an account
        # actually names them. The share is of the campaign, and the last
        # number is a fatigue bias: above 1.0 the ad has been running long
        # enough to wear out, which is what gives the fatigue gate something
        # real to find on a demo rather than an all-green board.
        "ads": [("Prospecting | Ops leaders", "Ops leaders | Founder VO | 9x16", 0.41, 1.34),
                ("Prospecting | Ops leaders", "Ops leaders | Dashboard demo | 1x1", 0.34, 0.88),
                ("Prospecting | Ops leaders", "Ops leaders | Customer quote | 4x5", 0.25, 0.95),
                ("Retargeting | Trial abandon", "Trial abandon | 14 days left | 1x1", 0.57, 1.21),
                ("Retargeting | Trial abandon", "Trial abandon | Setup in 6 min | 9x16", 0.43, 0.91),
                ("Whitepaper | Cold", "Whitepaper | Benchmark report | 4x5", 0.62, 0.84),
                ("Whitepaper | Cold", "Whitepaper | Cost of manual ops | 1x1", 0.38, 1.07)],
        "landing_pages": [("/demo", 0.21), ("/pricing", 0.18),
                          ("/platform/reporting", 0.16), ("/", 0.24),
                          ("/resources/benchmark-report", 0.13),
                          ("/compare/spreadsheets", 0.08)],
        "search_terms": [
            ("Brand", "meridian cloud", 0.52, 1.6), ("Brand", "meridian cloud login", 0.29, 0.2),
            ("Brand", "meridian pricing", 0.19, 1.3),
            ("Competitor", "tapclicks alternative", 0.44, 1.1),
            ("Competitor", "supermetrics vs windsor", 0.33, 0.7),
            ("Competitor", "best reporting tool for agencies", 0.23, 0.9),
            ("Category Broad", "client reporting software", 0.31, 1.0),
            ("Category Broad", "marketing dashboard tool", 0.27, 0.8),
            ("Category Broad", "free excel dashboard template", 0.24, 0.0),
            ("Category Broad", "how to build a kpi report", 0.18, 0.1),
            ("PMax Pipeline", "agency reporting platform", 0.58, 1.2),
            ("PMax Pipeline", "automated client reports", 0.42, 0.9),
            ("Retargeting Display", "meridian cloud demo", 1.0, 1.4)],
        "geo": [("United States", "California", "Los Angeles", 0.22),
                ("United States", "New York", "New York", 0.19),
                ("United States", "Texas", "Austin", 0.14),
                ("United States", "Illinois", "Chicago", 0.11),
                ("Canada", "Ontario", "Toronto", 0.09),
                ("United Kingdom", "England", "London", 0.25)],
    },
    "tidewater": {
        "name": "Tidewater Goods",
        "model": "ecommerce",
        "currency": "USD",
        "gads_id": "3308871264",
        "meta_id": "act_9155402288613077",
        "ga4_property": "387440916",
        "goal_event": "purchase",
        "goal_cost": 34.0,           # cost per purchase, the DTC KPI
        # Round 112: (id, name, category, price, daily views, view to cart,
        # cart to buy, revenue mix over Paid Search, Paid Social, Paid
        # Shopping, Organic Search, Direct, Email, share of the product ad
        # budget, return on that spend).
        "products": [
            ("TW-THROW", "Harbor Linen Throw", "Throws", 118.0, 900, 0.11, 0.38,
             (0.14, 0.20, 0.24, 0.16, 0.16, 0.10), 0.34, 4.1),
            ("TW-LAMP", "Dune Ceramic Lamp", "Lighting", 146.0, 620, 0.07, 0.30,
             (0.20, 0.26, 0.32, 0.08, 0.10, 0.04), 0.38, 1.6),
            ("TW-CANDLE", "Salt Air Candle", "Candles", 38.0, 700, 0.16, 0.44,
             (0.02, 0.03, 0.0, 0.42, 0.33, 0.20), 0.0, 0.0),
            ("TW-RUG", "Coastal Jute Rug", "Rugs", 212.0, 1100, 0.018, 0.34,
             (0.18, 0.22, 0.25, 0.15, 0.14, 0.06), 0.14, 1.9),
            ("TW-PILLOW", "Linen Pillow Pair", "Pillows", 74.0, 520, 0.14, 0.42,
             (0.12, 0.14, 0.20, 0.24, 0.18, 0.12), 0.05, 6.8),
            ("TW-TRAY", "Driftwood Serving Tray", "Kitchen", 58.0, 300, 0.10, 0.36,
             (0.15, 0.18, 0.22, 0.20, 0.17, 0.08), 0.09, 2.9),
        ],
        "close_rate": 1.0,           # a purchase is the outcome
        "acv": (62.0, 138.0),        # order value
        "funnel": [("session_start", 1.0), ("view_item", 0.46),
                   ("add_to_cart", 0.094), ("begin_checkout", 0.052),
                   ("purchase", 0.027)],
        "daily_spend": (980.0, 2350.0),
        "gads_campaigns": [
            ("Brand", "SEARCH", 0.11), ("Shopping | All products", "SHOPPING", 0.29),
            ("PMax | Catalog", "PERFORMANCE_MAX", 0.37),
            ("Non brand | Category", "SEARCH", 0.15),
            ("Retargeting Display", "DISPLAY", 0.08)],
        "meta_campaigns": [
            ("Advantage+ Shopping", "OUTCOME_SALES", 0.48),
            ("Prospecting | Broad", "OUTCOME_SALES", 0.28),
            ("Retargeting | ATC 14d", "OUTCOME_SALES", 0.24)],
        "channels": [("Paid Social", "facebook / paid_social", 0.31),
                     ("Paid Search", "google / cpc", 0.22),
                     ("Organic Search", "google / organic", 0.17),
                     ("Direct", "(direct) / (none)", 0.16),
                     ("Email", "klaviyo / email", 0.11),
                     ("Referral", "blog.example / referral", 0.03)],
        "ads": [("Advantage+ Shopping", "AAS | Catalog broad | 1x1", 0.38, 0.92),
                ("Advantage+ Shopping", "AAS | Bestsellers carousel | 4x5", 0.33, 1.28),
                ("Advantage+ Shopping", "AAS | UGC unboxing | 9x16", 0.29, 0.86),
                ("Prospecting | Broad", "Cold | Founder story | 9x16", 0.44, 1.31),
                ("Prospecting | Broad", "Cold | Problem solution | 4x5", 0.31, 0.94),
                ("Prospecting | Broad", "Cold | Review wall | 1x1", 0.25, 1.02),
                ("Retargeting | ATC 14d", "ATC | Free shipping | 1x1", 0.55, 1.19),
                ("Retargeting | ATC 14d", "ATC | Size guide | 4x5", 0.45, 0.89)],
        "landing_pages": [("/collections/all", 0.23),
                          ("/products/harbor-throw", 0.19),
                          ("/products/dune-lamp", 0.15), ("/", 0.21),
                          ("/collections/new-arrivals", 0.14),
                          ("/pages/shipping-returns", 0.08)],
        "search_terms": [
            ("Brand", "tidewater goods", 0.61, 1.5), ("Brand", "tidewater goods returns", 0.22, 0.1),
            ("Brand", "tidewater throw blanket", 0.17, 1.4),
            ("Shopping | All products", "linen throw blanket", 0.34, 1.2),
            ("Shopping | All products", "ceramic table lamp", 0.28, 1.0),
            ("Shopping | All products", "coastal home decor", 0.21, 0.6),
            ("Shopping | All products", "cheap throw blanket", 0.17, 0.1),
            ("PMax | Catalog", "modern living room decor", 0.55, 1.1),
            ("PMax | Catalog", "neutral home accessories", 0.45, 0.8),
            ("Non brand | Category", "best throw blankets 2026", 0.48, 0.7),
            ("Non brand | Category", "how to style a console table", 0.31, 0.0),
            ("Non brand | Category", "linen vs cotton blanket", 0.21, 0.2),
            ("Retargeting Display", "tidewater goods sale", 1.0, 1.3)],
        "geo": [("United States", "California", "Los Angeles", 0.24),
                ("United States", "New York", "Brooklyn", 0.18),
                ("United States", "Florida", "Miami", 0.16),
                ("United States", "Washington", "Seattle", 0.13),
                ("United States", "Massachusetts", "Boston", 0.11),
                ("Canada", "British Columbia", "Vancouver", 0.18)],
    },
}


# Every table this module writes, one row set per date. The seeder adds the
# tables that are not per day (see the docstring) to the same dict.
TABLES = (
    "gads_campaigns", "gads_search_terms", "gads_conversion_actions",
    "meta_campaigns", "meta_adsets", "meta_ads",
    "meta_actions", "meta_window_totals", "meta_actions_ads",
    "meta_placements", "meta_placements_actions", "meta_video_retention",
    "meta_age_gender", "meta_devices", "meta_age_gender_actions", "meta_devices_actions",
    "ga4_traffic", "ga4_window_totals", "ga4_key_events_by_channel",
    "ga4_key_events_by_first_channel",
    "ga4_key_events", "ga4_key_events_by_campaign", "ga4_campaigns",
    "ga4_landing_pages", "ga4_journeys", "ga4_devices", "ga4_geo",
    "ga4_demographics", "ga4_hourly",
    "ga4_overview", "ga4_overview_pages", "ga4_overview_events",
    "ga4_geo_events", "ga4_items", "gads_products",
    "ga4_items_attribution", "ga4_purchases_check",
    "norm_performance", "crm_conversions")

GA4_DEVICES = (("mobile", 0.63, 0.78), ("desktop", 0.29, 1.34), ("tablet", 0.08, 0.91))
HOUR_CURVE = (0.012, 0.008, 0.006, 0.005, 0.006, 0.011, 0.022, 0.038,
              0.055, 0.068, 0.072, 0.070, 0.066, 0.063, 0.060, 0.058,
              0.057, 0.059, 0.062, 0.064, 0.058, 0.044, 0.028, 0.018)


def stable_id(text: str, digits: int) -> str:
    """A numeric id that is the same in every process (hash() is not)."""
    return str(int(hashlib.sha256(text.encode()).hexdigest(), 16) % 10 ** digits)


def campaign_id(cname: str) -> str:
    return stable_id(cname, 10)


def meta_campaign_id(cname: str) -> str:
    return stable_id("m" + cname, 15)


def ad_id(aname: str) -> str:
    return stable_id("a" + aname, 16)


def _rng(slug: str, day: dt.date, salt: str = "") -> random.Random:
    """The random stream for one slug, one date and one table group. A string
    seed is hashed with SHA512 by random.Random, so it is the same on every
    machine and every run."""
    return random.Random(f"september-sample-{slug}-{day.isoformat()}" + (f"-{salt}" if salt else ""))


def in_dip(day: dt.date) -> bool:
    return day.month in DIP_MONTHS and DIP_DAYS[0] <= day.day <= DIP_DAYS[1]


def season(day: dt.date) -> float:
    """Weekday lift, a slow trend and one believable bad week a quarter, all
    read from the calendar date."""
    weekday = 1.0 if day.weekday() < 5 else 0.72
    n = (day - EPOCH).days
    trend = TREND_MEAN + TREND_SWING * math.sin(2 * math.pi * (n - TREND_PHASE) / TREND_PERIOD)
    dip = DIP_LIFT if in_dip(day) else 1.0
    return weekday * trend * dip


def rows_for_dates(slug, dates):
    """Every per day warehouse row for one persona over the given dates."""
    if slug not in SLUGS:
        raise ValueError(f"refusing: {slug} is not a sample client")
    out = {t: [] for t in TABLES}
    for day in sorted(set(dates)):
        _one_day(slug, PERSONAS[slug], day, out)
    return out


def _one_day(slug, p, day, out):
    d = day.isoformat()
    ecom = p["model"] == "ecommerce"
    lo, hi = p["daily_spend"]
    vlo, vhi = p["acv"]
    goal = p["goal_cost"]
    conv_rate = dict(p["funnel"])[p["goal_event"]]
    gads_share = 0.55 if p["model"] == "saas" else 0.46
    act = "lead" if p["model"] == "saas" else "purchase"

    rnd = _rng(slug, day, "day")
    mult = season(day)
    spend_total = rnd.uniform(lo, hi) * mult
    # The day's goal events come from spend and the day's cost per result,
    # not from a click rate (a click rate first gave a 440x MER). Efficiency
    # wanders around the goal so some campaigns beat it and some miss.
    day_cpa = goal * rnd.uniform(0.78, 1.34) / mult ** 0.5
    goal_events = max(1.0, spend_total / day_cpa)
    sessions = int(goal_events / conv_rate * rnd.uniform(0.92, 1.08))

    # ---- Google Ads, one row per campaign per day
    rnd = _rng(slug, day, "gads")
    for cname, ctype, share in p["gads_campaigns"]:
        spend = spend_total * gads_share * share
        clicks = max(1, int(spend / rnd.uniform(1.9, 6.4)))
        impr = int(clicks / rnd.uniform(0.03, 0.09))
        # The platform claims a little more than the business confirms; that
        # gap is the reconciliation the product exists to show.
        convs = round(goal_events * gads_share * share * rnd.uniform(1.05, 1.34), 2)
        value = round(convs * p["close_rate"] * rnd.uniform(vlo, vhi), 2)
        cid = campaign_id(cname)
        out["gads_campaigns"].append({
            "date": d, "client_slug": slug,
            "customer_id": p["gads_id"], "customer_descriptive_name": p["name"],
            "customer_currency_code": p["currency"],
            "campaign_id": cid,
            "campaign_name": cname, "campaign_status": "ENABLED",
            "campaign_advertising_channel_type": ctype,
            "campaign_bidding_strategy_type":
                "MAXIMIZE_CONVERSIONS" if p["model"] == "saas" else "MAXIMIZE_CONVERSION_VALUE",
            "impressions": float(impr), "clicks": float(clicks),
            "cost": round(spend, 2), "conversions": convs,
            "conversions_value": value, "all_conversions": convs,
            "ctr": round(clicks / impr, 4) if impr else 0.0,
            "average_cpc": round(spend / clicks, 2) if clicks else 0.0,
            "average_cpm": round(spend / impr * 1000, 2) if impr else 0.0,
            "search_impression_share": round(rnd.uniform(0.31, 0.78), 4)
                if ctype == "SEARCH" else None,
            "search_budget_lost_impression_share": round(rnd.uniform(0.02, 0.21), 4)
                if ctype == "SEARCH" else None,
            "video_views": None, "engagements": None})
        if convs:
            out["gads_conversion_actions"].append({
                "date": d, "client_slug": slug, "campaign_name": cname,
                "conversion_action_name": p["goal_event"],
                "conversion_action_category": "PURCHASE" if ecom else "SIGNUP",
                "conversions": convs, "conversions_value": value})
        # Search terms; the zero conversion queries are deliberately the
        # informational ones, so the negative keyword board finds something.
        for st_camp, term, tshare, tconv in p["search_terms"]:
            if st_camp != cname:
                continue
            t_clicks = max(1, int(clicks * tshare * rnd.uniform(0.82, 1.18)))
            t_impr = int(t_clicks / rnd.uniform(0.03, 0.12))
            out["gads_search_terms"].append({
                "date": d, "client_slug": slug, "campaign_name": cname,
                "ad_group_name": cname + (" | Exact" if ctype == "SEARCH" else " | Auto"),
                "search_term_view_search_term": term,
                "search_term_view_status": "ADDED" if tconv > 1.0 else "NONE",
                "impressions": float(t_impr), "clicks": float(t_clicks),
                "cost": round(spend * tshare, 2),
                "conversions": round(convs * tshare * tconv, 2),
                "conversions_value": round(value * tshare * tconv, 2),
                "ctr": round(t_clicks / t_impr, 4) if t_impr else 0.0})
        out["norm_performance"].append({
            "date": d, "client_slug": slug, "platform": "gads",
            "account_id": p["gads_id"], "account_name": p["name"],
            "campaign_id": cid, "campaign_name": cname,
            "objective": ctype, "impressions": float(impr), "clicks": float(clicks),
            "spend": round(spend, 2), "conversions": convs,
            "conversion_value": value, "video_views": None, "engagements": None,
            "currency": p["currency"]})

    # ---- Meta
    rnd = _rng(slug, day, "meta")
    m_spend_day = spend_total * (1 - gads_share)
    m_tot = {"spend": 0.0, "impr": 0.0, "clicks": 0.0, "link": 0.0, "reach": 0.0}
    for cname, obj, share in p["meta_campaigns"]:
        spend = m_spend_day * share
        impr = int(spend / rnd.uniform(0.012, 0.031))
        clicks = int(impr * rnd.uniform(0.008, 0.022))
        link = int(clicks * rnd.uniform(0.55, 0.8))
        reach = int(impr / rnd.uniform(1.6, 3.4))
        convs = round(goal_events * (1 - gads_share) * share * rnd.uniform(1.08, 1.42), 2)
        value = round(convs * p["close_rate"] * rnd.uniform(vlo, vhi), 2)
        cid = meta_campaign_id(cname)
        out["meta_campaigns"].append({
            "date": d, "client_slug": slug,
            "account_id": p["meta_id"], "account_name": p["name"],
            "currency": p["currency"], "campaign_id": cid,
            "campaign_name": cname, "adset_id": None, "adset_name": None,
            "ad_id": None, "ad_name": None, "objective": obj,
            "impressions": float(impr), "reach": float(reach),
            "frequency": round(impr / reach, 2) if reach else 0.0,
            "spend": round(spend, 2), "clicks": float(clicks),
            "link_clicks": float(link),
            "ctr": round(clicks / impr, 4) if impr else 0.0,
            "cpc": round(spend / clicks, 2) if clicks else 0.0,
            "cpm": round(spend / impr * 1000, 2) if impr else 0.0,
            "landing_page_views": float(int(link * 0.86)),
            "add_to_cart": float(int(link * 0.19)) if ecom else None,
            "initiate_checkout": float(int(link * 0.1)) if ecom else None,
            "leads": convs if not ecom else None,
            "purchases": convs if ecom else None,
            "purchase_value": value if ecom else None,
            "post_engagement": float(int(clicks * 2.6)),
            "video_views": float(int(impr * 0.21)),
            "thruplays": float(int(impr * 0.041)), "messaging_started": None,
            "quality_ranking": rnd.choice(["ABOVE_AVERAGE", "AVERAGE", "BELOW_AVERAGE_35"]),
            "engagement_rate_ranking": rnd.choice(["ABOVE_AVERAGE", "AVERAGE"]),
            "conversion_rate_ranking": rnd.choice(["ABOVE_AVERAGE", "AVERAGE"]),
            "primary_conversions": convs, "primary_value": value})
        out["meta_actions"].append({
            "date": d, "client_slug": slug, "campaign_id": cid, "campaign_name": cname,
            "action_type": act, "actions": convs, "value": value})
        out["meta_actions"].append({
            "date": d, "client_slug": slug, "campaign_id": cid, "campaign_name": cname,
            "action_type": "landing_page_view", "actions": float(int(link * 0.86)), "value": None})
        out["norm_performance"].append({
            "date": d, "client_slug": slug, "platform": "meta",
            "account_id": p["meta_id"], "account_name": p["name"],
            "campaign_id": cid, "campaign_name": cname, "objective": obj,
            "impressions": float(impr), "clicks": float(clicks),
            "spend": round(spend, 2), "conversions": convs,
            "conversion_value": value, "video_views": float(int(impr * 0.21)),
            "engagements": float(int(clicks * 2.6)), "currency": p["currency"]})
        m_tot["spend"] += spend
        m_tot["impr"] += impr
        m_tot["clicks"] += clicks
        m_tot["link"] += link
        m_tot["reach"] += reach

        # ---- Ads. One set of ad identities shared by the action rows, the
        # creatives, the video retention read and the seven day read.
        adset = {"adset_id": cid + "1", "adset_name": cname + " | Broad"}
        mine = []
        for c_of, aname, ashare, fatigue in p["ads"]:
            if c_of != cname:
                continue
            aid = ad_id(aname)
            a_spend = spend * ashare
            a_impr = int(impr * ashare * fatigue)
            a_link = int(link * ashare / fatigue)
            a_clicks = int(clicks * ashare / fatigue)
            a_conv = round(convs * ashare / fatigue, 2)
            a_val = round(value * ashare / fatigue, 2)
            a_reach = max(1, int(a_impr / (1.3 + fatigue)))
            row = dict({
                "date": d, "client_slug": slug,
                "account_id": p["meta_id"], "account_name": p["name"],
                "currency": p["currency"], "campaign_id": cid,
                "campaign_name": cname}, **adset, **{
                "ad_id": aid, "ad_name": aname, "objective": obj,
                "impressions": float(a_impr), "reach": float(a_reach),
                "frequency": round(a_impr / a_reach, 2),
                "spend": round(a_spend, 2), "clicks": float(a_clicks),
                "link_clicks": float(a_link),
                "ctr": round(a_clicks / a_impr, 4) if a_impr else 0.0,
                "cpc": round(a_spend / a_clicks, 2) if a_clicks else 0.0,
                "cpm": round(a_spend / a_impr * 1000, 2) if a_impr else 0.0,
                "landing_page_views": float(int(a_link * 0.86)),
                "add_to_cart": float(int(a_link * 0.19)) if ecom else None,
                "initiate_checkout": float(int(a_link * 0.1)) if ecom else None,
                "leads": a_conv if not ecom else None,
                "purchases": a_conv if ecom else None,
                "purchase_value": a_val if ecom else None,
                "post_engagement": float(int(a_clicks * 2.6)),
                "video_views": float(int(a_impr * 0.21)),
                "thruplays": float(int(a_impr * 0.041)),
                "messaging_started": None,
                # A worn ad is what Meta itself ranks below average.
                "quality_ranking": "BELOW_AVERAGE_35" if fatigue > 1.2
                    else rnd.choice(["ABOVE_AVERAGE", "AVERAGE"]),
                "engagement_rate_ranking": "BELOW_AVERAGE_35" if fatigue > 1.2
                    else rnd.choice(["ABOVE_AVERAGE", "AVERAGE"]),
                "conversion_rate_ranking": rnd.choice(["ABOVE_AVERAGE", "AVERAGE"]),
                "primary_conversions": a_conv, "primary_value": a_val})
            out["meta_ads"].append(row)
            mine.append(row)
            abase = dict({"date": d, "client_slug": slug, "campaign_id": cid,
                          "campaign_name": cname}, **adset, ad_id=aid, ad_name=aname)
            out["meta_actions_ads"].append(dict(abase, action_type=act, actions=a_conv, value=a_val))
            out["meta_actions_ads"].append(dict(abase, action_type="landing_page_view",
                                                actions=float(int(a_link * 0.86)), value=None))
            # Video retention; the hook is worse on the worn ads.
            plays = int(a_impr * rnd.uniform(0.17, 0.26))
            hook = rnd.uniform(0.44, 0.71) / fatigue
            out["meta_video_retention"].append(dict(
                abase, impressions=float(a_impr), plays=float(plays),
                v3=float(int(plays * hook)), thruplays=float(int(plays * hook * 0.38)),
                p25=float(int(plays * hook)), p50=float(int(plays * hook * 0.61)),
                p75=float(int(plays * hook * 0.42)), p95=float(int(plays * hook * 0.31)),
                p100=float(int(plays * hook * 0.27)),
                avg_watch_s=round(rnd.uniform(2.1, 9.4) / fatigue, 1)))

        # ---- The ad set, summed from its ads so the two levels reconcile.
        if mine:
            si = sum(r["impressions"] for r in mine)
            sc = sum(r["clicks"] for r in mine)
            ss = sum(r["spend"] for r in mine)
            sl = sum(r["link_clicks"] for r in mine)
            sr = sum(r["reach"] for r in mine)
            sv = sum(r["primary_conversions"] for r in mine)
            svv = sum(r["primary_value"] for r in mine)
            out["meta_adsets"].append(dict({
                "date": d, "client_slug": slug,
                "account_id": p["meta_id"], "account_name": p["name"],
                "currency": p["currency"], "campaign_id": cid,
                "campaign_name": cname}, **adset, **{
                "ad_id": None, "ad_name": None, "objective": obj,
                "impressions": si, "reach": sr,
                "frequency": round(si / sr, 2) if sr else 0.0,
                "spend": round(ss, 2), "clicks": sc, "link_clicks": sl,
                "ctr": round(sc / si, 4) if si else 0.0,
                "cpc": round(ss / sc, 2) if sc else 0.0,
                "cpm": round(ss / si * 1000, 2) if si else 0.0,
                "landing_page_views": float(int(sl * 0.86)),
                "add_to_cart": float(int(sl * 0.19)) if ecom else None,
                "initiate_checkout": float(int(sl * 0.1)) if ecom else None,
                "leads": sv if not ecom else None,
                "purchases": sv if ecom else None,
                "purchase_value": round(svv, 2) if ecom else None,
                "post_engagement": float(int(sc * 2.6)),
                "video_views": float(int(si * 0.21)),
                "thruplays": float(int(si * 0.041)),
                "messaging_started": None,
                "quality_ranking": "AVERAGE", "engagement_rate_ranking": "AVERAGE",
                "conversion_rate_ranking": "AVERAGE",
                "primary_conversions": sv, "primary_value": round(svv, 2)}))

        # ---- Placements. Audience Network buys cheap impressions that
        # convert badly, which is the finding a placement board exists for.
        for plat, pos, pshare in (("facebook", "feed", 0.34), ("instagram", "feed", 0.26),
                                  ("instagram", "story", 0.21), ("audience_network", "classic", 0.19)):
            eff = 0.34 if plat == "audience_network" else rnd.uniform(0.92, 1.24)
            pl_conv = round(convs * pshare * eff, 2)
            out["meta_placements"].append(dict({
                "date": d, "client_slug": slug, "account_id": p["meta_id"],
                "campaign_id": cid, "campaign_name": cname}, **adset, **{
                "publisher_platform": plat, "platform_position": pos,
                "spend": round(spend * pshare, 2),
                "impressions": float(int(impr * pshare * (2.4 if plat == "audience_network" else 1.0))),
                "link_clicks": float(int(link * pshare * eff)),
                "primary_conversions": pl_conv}))
            out["meta_placements_actions"].append(dict({
                "date": d, "client_slug": slug, "campaign_id": cid, "campaign_name": cname}, **adset,
                publisher_platform=plat, platform_position=pos, action_type=act, actions=pl_conv))

        # ---- Age and gender, and device, per ad set, with fixed shares.
        base = dict({"date": d, "client_slug": slug, "account_id": p["meta_id"],
                     "campaign_id": cid, "campaign_name": cname}, **adset)
        abase = {k: v for k, v in base.items() if k != "account_id"}
        for age, gender, ashare, aeff in (("18-24", "female", 0.10, 0.7), ("18-24", "male", 0.08, 0.6),
                                          ("25-34", "female", 0.20, 1.2), ("25-34", "male", 0.15, 1.0),
                                          ("35-44", "female", 0.16, 1.15), ("35-44", "male", 0.11, 0.95),
                                          ("45-54", "female", 0.09, 0.9), ("45-54", "male", 0.06, 0.8),
                                          ("55-64", "female", 0.03, 0.7), ("55-64", "male", 0.02, 0.6)):
            out["meta_age_gender"].append(dict(
                base, age=age, gender=gender, spend=round(spend * ashare, 2),
                impressions=float(int(impr * ashare)), link_clicks=float(int(link * ashare * aeff)),
                primary_conversions=round(convs * ashare * aeff, 2)))
            out["meta_age_gender_actions"].append(dict(
                abase, age=age, gender=gender, action_type=act, actions=round(convs * ashare * aeff, 2)))
        for device, dshare, deff in (("iphone", 0.46, 1.1), ("android_smartphone", 0.38, 0.85),
                                     ("desktop", 0.10, 1.2), ("ipad", 0.06, 0.9)):
            out["meta_devices"].append(dict(
                base, impression_device=device, spend=round(spend * dshare, 2),
                impressions=float(int(impr * dshare)), link_clicks=float(int(link * dshare * deff)),
                primary_conversions=round(convs * dshare * deff, 2)))
            out["meta_devices_actions"].append(dict(
                abase, impression_device=device, action_type=act, actions=round(convs * dshare * deff, 2)))

    out["meta_window_totals"].append({
        "date": d, "client_slug": slug, "window_days": 1,
        "range_name": "day", "spend": round(m_tot["spend"], 2),
        "impressions": m_tot["impr"], "clicks": m_tot["clicks"],
        "link_clicks": m_tot["link"], "reach": m_tot["reach"],
        "frequency": round(m_tot["impr"] / m_tot["reach"], 2) if m_tot["reach"] else 0.0})

    # ---- GA4 traffic by channel, and key events by channel and first channel
    rnd = _rng(slug, day, "ga4_traffic")
    for group, sm, share in p["channels"]:
        s = int(sessions * share)
        eng = int(s * rnd.uniform(0.48, 0.71))
        ke = int(s * conv_rate * rnd.uniform(0.86, 1.16))
        rev = round(ke * rnd.uniform(vlo, vhi), 2) if ecom else 0.0
        out["ga4_traffic"].append({
            "date": d, "client_slug": slug,
            "sessionDefaultChannelGroup": group, "sessionSourceMedium": sm,
            "sessions": float(s), "totalUsers": float(int(s * 0.82)),
            "newUsers": float(int(s * 0.58)), "engagedSessions": float(eng),
            "engagementRate": round(eng / s, 4) if s else 0.0,
            "averageSessionDuration": round(rnd.uniform(48, 210), 1),
            "keyEvents": float(ke),
            "ecommercePurchases": float(ke) if ecom else 0.0,
            "purchaseRevenue": rev})
        for ev, frac in p["funnel"]:
            n = int(s * frac)
            out["ga4_key_events_by_channel"].append({
                "date": d, "client_slug": slug,
                "sessionDefaultChannelGroup": group, "sessionSourceMedium": sm,
                "eventName": ev, "eventCount": float(n),
                "keyEvents": float(n) if ev == p["goal_event"] else 0.0})
            # Returning users often first came from search, so some of each
            # channel's key events move to Organic Search by first channel.
            first = n if group == "Organic Search" else int(n * 0.8)
            for g2, n2 in ((group, first), ("Organic Search", n - first)):
                if n2 or g2 == group:
                    out["ga4_key_events_by_first_channel"].append({
                        "date": d, "client_slug": slug,
                        "firstUserDefaultChannelGroup": g2, "eventName": ev,
                        "eventCount": float(n2),
                        "keyEvents": float(n2) if ev == p["goal_event"] else 0.0})

    # ---- GA4 account wide events: the table the overview counts the KPI from.
    rnd = _rng(slug, day, "ga4_key_events")
    for ev, frac in p["funnel"]:
        n = int(sessions * frac)
        out["ga4_key_events"].append({
            "date": d, "client_slug": slug,
            "eventName": ev, "eventCount": float(n),
            "keyEvents": float(n) if ev == p["goal_event"] else 0.0,
            "eventValue": round(n * rnd.uniform(vlo, vhi), 2)
                if (ev == p["goal_event"] and ecom) else 0.0,
            "totalUsers": float(int(n * rnd.uniform(0.86, 0.97)))})

    # ---- GA4 by campaign, the platform versus site reconciliation.
    rnd = _rng(slug, day, "ga4_campaigns")
    camps = ([(c, "google", "cpc") for c, _, _ in p["gads_campaigns"]]
             + [(c, "facebook", "paid_social") for c, _, _ in p["meta_campaigns"]]
             + [("(organic)", "google", "organic")])
    c_share = 1.0 / len(camps)
    for cname, csrc, cmed in camps:
        cs = int(sessions * c_share * rnd.uniform(0.62, 1.38))
        cke = int(cs * conv_rate * rnd.uniform(0.81, 1.19))
        out["ga4_campaigns"].append({
            "date": d, "client_slug": slug,
            "sessionSource": csrc, "sessionMedium": cmed,
            "sessionCampaignName": cname, "sessions": float(cs),
            "engagedSessions": float(int(cs * rnd.uniform(0.48, 0.71))),
            "keyEvents": float(cke),
            "ecommercePurchases": float(cke) if ecom else 0.0,
            "purchaseRevenue": round(cke * rnd.uniform(vlo, vhi), 2) if ecom else 0.0})
        # Three stages per campaign: the top, the stage above the goal, the goal.
        for ev in (p["funnel"][0][0], p["funnel"][-2][0], p["goal_event"]):
            n = int(cs * dict(p["funnel"])[ev])
            out["ga4_key_events_by_campaign"].append({
                "date": d, "client_slug": slug,
                "sessionCampaignName": cname, "eventName": ev,
                "eventCount": float(n),
                "keyEvents": float(n) if ev == p["goal_event"] else 0.0})

    # ---- GA4 landing pages. THE CAMPAIGN NAME IS LOAD BEARING: the promise
    # versus delivery board joins meta_campaigns.campaign_name to this
    # table's sessionCampaignName on social rows, and paid search rows must
    # name Google campaigns.
    def utm(sm, n):
        if "paid_social" in sm:
            pool = [c for c, _o, _s in p["meta_campaigns"]]
        elif "cpc" in sm:
            pool = [c for c, _t, _s in p["gads_campaigns"]]
        else:
            return "(not set)"
        return pool[n % len(pool)]

    rnd = _rng(slug, day, "ga4_landing_pages")
    top3 = p["channels"][:3]
    top3_total = sum(c[2] for c in top3)
    for li, (path, lshare) in enumerate(p["landing_pages"]):
        ls = int(sessions * lshare * rnd.uniform(0.88, 1.12))
        for group, sm, cshare in top3:
            seg = int(ls * cshare / top3_total)
            if seg < 1:
                continue
            e = int(seg * rnd.uniform(0.41, 0.78))
            k = int(seg * conv_rate * rnd.uniform(0.7, 1.4))
            asd = round(rnd.uniform(31, 240), 1)
            out["ga4_landing_pages"].append({
                "date": d, "client_slug": slug,
                "landingPagePlusQueryString": path,
                "sessionSourceMedium": sm,
                "sessionCampaignName": utm(sm, li),
                "sessions": float(seg), "engagedSessions": float(e),
                "engagementRate": round(e / seg, 4),
                "bounceRate": round(1 - (e / seg), 4),
                "averageSessionDuration": asd,
                "keyEvents": float(k),
                "purchaseRevenue": round(k * rnd.uniform(vlo, vhi), 2) if ecom else 0.0,
                # Rounds 491 and 492: a session holds at most one counted
                # key event, and engagement time is engaged sessions times
                # the average.
                "sessionKeyEventRate": round(min(k, seg) / seg, 4),
                "userEngagementDuration": round(e * asd, 1)})

    # ---- GA4 journeys: which referrer sent a session to which page.
    rnd = _rng(slug, day, "ga4_journeys")
    refs = {"google / cpc": "https://www.google.com/",
            "facebook / paid_social": "https://l.facebook.com/",
            "google / organic": "https://www.google.com/"}
    for li, (path, lshare) in enumerate(p["landing_pages"]):
        for group, sm, cshare in top3:
            js = int(sessions * lshare * cshare * rnd.uniform(0.85, 1.15))
            if js < 1:
                continue
            out["ga4_journeys"].append({
                "date": d, "client_slug": slug,
                "sessionSourceMedium": sm,
                "sessionCampaignName": utm(sm, li),
                "pageReferrer": refs.get(sm, "(not set)"),
                "pagePathPlusQueryString": path,
                "screenPageViews": float(int(js * rnd.uniform(1.2, 2.4))),
                "keyEvents": float(int(js * conv_rate * rnd.uniform(0.7, 1.3)))})

    # ---- GA4 devices. Desktop converts better than mobile on both personas.
    rnd = _rng(slug, day, "ga4_devices")
    for dev, dshare, drate in GA4_DEVICES:
        ds = int(sessions * dshare)
        out["ga4_devices"].append({
            "date": d, "client_slug": slug,
            "deviceCategory": dev, "sessions": float(ds),
            "engagedSessions": float(int(ds * rnd.uniform(0.44, 0.74))),
            "engagementRate": round(rnd.uniform(0.44, 0.74), 4),
            "keyEvents": float(int(ds * conv_rate * drate)),
            "purchaseRevenue": round(ds * conv_rate * drate * rnd.uniform(vlo, vhi), 2) if ecom else 0.0})

    # ---- GA4 geo, and the goal event by city (the geo holdout reads it).
    rnd = _rng(slug, day, "ga4_geo")
    for country, region, city, gshare in p["geo"]:
        gs = int(sessions * gshare * rnd.uniform(0.85, 1.15))
        gke = float(int(gs * conv_rate * rnd.uniform(0.7, 1.3)))
        # Round 491: purchases and revenue by area, for the store only.
        gbuy = gke if ecom else 0.0
        out["ga4_geo"].append({
            "date": d, "client_slug": slug,
            "country": country, "region": region, "city": city,
            "totalUsers": float(int(gs * 0.82)),
            "newUsers": float(int(gs * 0.58)), "sessions": float(gs),
            "keyEvents": gke, "ecommercePurchases": gbuy,
            "purchaseRevenue": round(gbuy * (vlo + vhi) / 2, 2)})
        goal_n = float(int(gs * conv_rate * rnd.uniform(0.7, 1.3)))
        if goal_n:
            out["ga4_geo_events"].append({
                "date": d, "client_slug": slug, "city": city,
                "eventName": p["goal_event"], "eventCount": goal_n, "keyEvents": goal_n})

    # ---- GA4 Overview cubes: channel x country x device on one row.
    rnd = _rng(slug, day, "ga4_overview")
    countries: dict = {}
    for country, _region, _city, gshare in p["geo"]:
        countries[country] = countries.get(country, 0.0) + gshare
    ctot = sum(countries.values()) or 1.0
    ch_total = sum(c[2] for c in p["channels"])
    funnel = dict(p["funnel"])
    for group, _sm, cshare in p["channels"]:
        cw = cshare / ch_total
        for country, gsh in countries.items():
            for dev, dshare, drate in GA4_DEVICES:
                cs_ = int(sessions * cw * (gsh / ctot) * dshare * rnd.uniform(0.85, 1.15))
                if cs_ < 1:
                    continue
                eng = int(cs_ * rnd.uniform(0.44, 0.74))
                kev = int(cs_ * conv_rate * drate * rnd.uniform(0.7, 1.3))
                buy = kev if ecom else 0
                base = {"date": d, "client_slug": slug, "sessionDefaultChannelGroup": group,
                        "country": country, "deviceCategory": dev}
                out["ga4_overview"].append(dict(
                    base, sessions=float(cs_), totalUsers=float(int(cs_ * 0.82)),
                    newUsers=float(int(cs_ * 0.58)), engagedSessions=float(eng),
                    userEngagementDuration=float(int(eng * rnd.uniform(40, 140))),
                    keyEvents=float(kev), ecommercePurchases=float(buy),
                    purchaseRevenue=round(buy * rnd.uniform(vlo, vhi), 2) if ecom else 0.0,
                    sessionKeyEventRate=round(min(1.0, kev / cs_ * 0.92), 4)))
                for path, lshare in p["landing_pages"][:4]:
                    ps_ = int(cs_ * lshare * rnd.uniform(0.8, 1.2))
                    if ps_ < 1:
                        continue
                    out["ga4_overview_pages"].append({
                        "date": d, "client_slug": slug,
                        "landingPage": path.split("?")[0],
                        "sessionDefaultChannelGroup": group,
                        "deviceCategory": dev, "country": country,
                        "sessions": float(ps_),
                        "engagedSessions": float(int(ps_ * rnd.uniform(0.44, 0.74))),
                        "keyEvents": float(int(ps_ * conv_rate * rnd.uniform(0.7, 1.3))),
                        "purchaseRevenue": 0.0,
                        "sessionKeyEventRate": round(min(1.0, conv_rate * 0.9), 4)})
                for ev_name, frac in p["funnel"]:
                    n_ = int(cs_ * funnel[ev_name] * rnd.uniform(0.8, 1.2))
                    if n_ < 1:
                        continue
                    out["ga4_overview_events"].append({
                        "date": d, "client_slug": slug, "eventName": ev_name,
                        "sessionDefaultChannelGroup": group,
                        "deviceCategory": dev, "country": country,
                        "eventCount": float(n_),
                        "keyEvents": float(n_) if ev_name == p["goal_event"] else 0.0})

    # ---- GA4 age and gender
    rnd = _rng(slug, day, "ga4_demographics")
    for bracket, bshare in (("25-34", 0.31), ("35-44", 0.28), ("45-54", 0.22), ("55-64", 0.19)):
        for gender, gsh in (("female", 0.54), ("male", 0.46)):
            bs = int(sessions * bshare * gsh)
            out["ga4_demographics"].append({
                "date": d, "client_slug": slug,
                "userAgeBracket": bracket, "userGender": gender,
                "totalUsers": float(int(bs * 0.82)), "sessions": float(bs),
                "keyEvents": float(int(bs * conv_rate * rnd.uniform(0.7, 1.3)))})

    # ---- GA4 by hour: a morning shoulder, a midday peak, an evening peak.
    rnd = _rng(slug, day, "ga4_hourly")
    for hour in range(24):
        hs = int(sessions * HOUR_CURVE[hour] * rnd.uniform(0.86, 1.14))
        if hs < 1:
            continue
        out["ga4_hourly"].append({
            "date": d, "client_slug": slug,
            "dayOfWeek": str(day.weekday()), "hour": f"{hour:02d}",
            "sessions": float(hs),
            "keyEvents": float(int(hs * conv_rate * rnd.uniform(0.6, 1.4)))})

    out["ga4_window_totals"].append({
        "date": d, "client_slug": slug, "window_days": 1,
        "range_name": "day", "totalUsers": float(int(sessions * 0.82)),
        "newUsers": float(int(sessions * 0.58)), "sessions": float(sessions),
        "engagedSessions": float(int(sessions * 0.59)),
        "keyEvents": float(int(sessions * conv_rate))})

    # ---- Confirmed outcomes, the source of truth line: always fewer than
    # the platforms claim.
    #
    # THE CARRY. The old seeder carried the fraction of a closed deal to the
    # next day, so a date's count depended on every date before it in the
    # window. Here the fraction is rounded on the date itself: the date's own
    # "crm" stream draws u in [0, 1) and the day closes one more deal when u
    # is below the fraction. The expected count is unchanged (a SaaS still
    # reports about 1.3 closes a day, not int() of it, which threw most of
    # them away), and the date needs nothing but itself.
    rnd = _rng(slug, day, "crm")
    exact = goal_events * p["close_rate"] * rnd.uniform(0.86, 0.99)
    confirmed = int(exact) + (1 if rnd.random() < exact - int(exact) else 0)
    out["crm_conversions"].append({
        "date": d, "client_slug": slug,
        "count": float(confirmed),
        "value": round(confirmed * rnd.uniform(vlo, vhi), 2),
        "campaign_name": None, "campaign_id": None, "source": "sample",
        "label": "Closed won" if p["model"] == "saas" else "Shopify orders",
        # Fixed per date, not the clock: imported the next morning, and each
        # row covers its own date. The portal reads MIN(covers_from) and
        # MAX(covers_to), so a window of rows still covers the window.
        "imported_at": f"{(day + dt.timedelta(days=1)).isoformat()}T09:00:00+00:00",
        "covers_from": d, "covers_to": d,
        "file_hash": f"sample-{slug}"})

    if p.get("products"):
        _products(slug, p, day, out)


def _products(slug, p, day, out):
    """Round 112 and 158, the store persona's product graph and order read.
    Each product shows one thing the graph can find: a best seller, one the
    ads over push, an organic hero nobody advertises, a page that leaks, one
    under advertised at a better return. The old seeder wrote these for the
    last 60 days of its window; per date there is no window, so every date
    asked for carries them."""
    d = day.isoformat()
    rnd = _rng(slug, day, "products")
    mix_groups = ("Paid Search", "Paid Social", "Paid Shopping", "Organic Search", "Direct", "Email")
    for pid, pname, pcat, price, views, v2c, c2b, mix, ad_share, roas in p["products"]:
        vw = views * rnd.uniform(0.8, 1.2)
        ca = vw * v2c * rnd.uniform(0.85, 1.15)
        pu = ca * c2b * rnd.uniform(0.85, 1.15)
        for grp, share in zip(mix_groups, mix):
            if share <= 0:
                continue
            out["ga4_items"].append({
                "date": d, "client_slug": slug, "itemId": pid, "itemName": pname,
                "itemCategory": pcat, "sessionDefaultChannelGroup": grp,
                "itemsViewed": float(int(vw * share)), "itemsAddedToCart": float(int(ca * share)),
                "itemsPurchased": float(int(pu * share)),
                "itemRevenue": round(int(pu * share) * price, 2)})
        if ad_share:
            spend = p["daily_spend"][0] * ad_share * rnd.uniform(0.85, 1.15)
            value = spend * roas * rnd.uniform(0.85, 1.15)
            for cname, ctype, cshare in (("Shopping | All products", "SHOPPING", 0.45),
                                         ("PMax | Catalog", "PERFORMANCE_MAX", 0.55)):
                out["gads_products"].append({
                    "date": d, "client_slug": slug, "product_item_id": pid,
                    "product_title": pname, "product_brand": p["name"],
                    "campaign_id": campaign_id(cname), "campaign_name": cname,
                    "campaign_advertising_channel_type": ctype,
                    "impressions": float(int(spend * cshare * 55)), "clicks": float(int(spend * cshare / 1.4)),
                    "cost": round(spend * cshare, 2),
                    "conversions": round(value * cshare / price, 2),
                    "conversions_value": round(value * cshare, 2)})

    # Orders. The old seeder dropped the items of every 40th order and sent
    # every 50th twice by a counter running across the window; per date the
    # same rates come from the date's own stream, and the transaction id
    # carries the date so two dates never share one.
    rnd = _rng(slug, day, "attribution")
    sources = (("Paid Search", "google / cpc", "Search | Brand"), ("Paid Social", "facebook / paid", "Prospecting"),
               ("Cross-network", "google / cpc", "PMax | Catalog"), ("Organic Search", "google / organic", "(organic)"),
               ("Direct", "(direct) / (none)", "(direct)"), ("Email", "newsletter / email", "Weekly"))
    flags = {"data_loss_other_row": False, "subject_to_thresholding": False, "sampled": False,
             "dropped_dimensions": ""}
    n = 0
    for pid, pname, pcat, price, views, v2c, c2b, mix, ad_share, roas in p["products"]:
        for _k in range(rnd.randint(0, 3)):
            n += 1
            ch, sm, cp = sources[rnd.randrange(len(sources))]
            tx = f"S{slug[:3].upper()}{day:%Y%m%d}{n:03d}"
            qty = float(rnd.randint(1, 2))
            rv = round(price * qty, 2)
            times = 2 if rnd.random() < 1 / 50 else 1
            if rnd.random() >= 1 / 40:
                out["ga4_items_attribution"].append(dict(flags, **{
                    "date": d, "client_slug": slug, "itemName": pname, "transactionId": tx,
                    "sessionDefaultChannelGroup": ch, "sessionSourceMedium": sm, "sessionCampaignName": cp,
                    "sessionGoogleAdsCustomerId": "", "sessionGoogleAdsAccountName": "",
                    "itemsPurchased": qty, "itemRevenue": rv}))
            out["ga4_purchases_check"].append(dict(flags, **{
                "date": d, "client_slug": slug, "transactionId": tx, "eventName": "purchase",
                "sessionSourceMedium": sm, "sessionCampaignName": cp, "eventCount": float(times),
                "purchaseRevenue": rv * times, "totalRevenue": rv * times,
                "ecommercePurchases": float(times), "refundAmount": 0.0}))


# ---------------------------------------------------------------- the daily append

# Round 495 (H9.2, R2). Jefe, Oct 22: the demo is refreshed DAILY by appending
# the days that are missing, and history is never replaced. refresh() below
# is the writer; nothing calls it on a schedule yet (that is H9.3). The full
# reseed (scripts/seed_sample_clients.py --apply --reseed) still exists for
# a first seed or a deliberate restart, and it does replace history.

FIRST_DAYS = 90          # a table with no rows for the slug starts this far back
MAX_APPEND_DAYS = 400    # the most days one refresh ever writes into one table
INTRADAY_TABLE = "intraday_today"
# The GA4 overview cubes are read against the coverage ledger: a day outside
# every recorded window is unknown, whatever rows exist. So their appended
# days carry a ledger row in the same transaction, as the seeder's do.
COVERAGE_REPORTS = {"ga4_overview": "overview", "ga4_overview_pages": "overview_pages",
                    "ga4_overview_events": "overview_events"}


class RefreshRefused(ValueError):
    """The refresh would have written somewhere it must never write."""


DEMO_TZ = "America/Los_Angeles"


def local_today(tz: str | None = None, now: dt.datetime | None = None) -> dt.date:
    """Review TR495-1: today in the client's time zone (Pacific when unset),
    the same way the pipeline counts days, never the host clock's date. On a
    UTC host after 5pm Pacific the host date is already tomorrow."""
    from zoneinfo import ZoneInfo
    try:
        zone = ZoneInfo(tz or DEMO_TZ)
    except Exception:  # noqa: BLE001 - an unknown zone reads as Pacific
        zone = ZoneInfo(DEMO_TZ)
    now = now or dt.datetime.now(dt.timezone.utc)
    return now.astimezone(zone).date()


def _real_today() -> dt.date:
    """The real date, for the guard against a refresh dated in the future."""
    return local_today()


def _is_sample(doc) -> bool:
    return isinstance(doc, dict) and doc.get("sample") in (True, "true", "True")


def check_refresh(slug, today, doc):
    """Every guard, before any query. Raises RefreshRefused."""
    if slug not in SLUGS:
        raise RefreshRefused(f"refusing: {slug!r} is not a sample client; this only ever writes "
                             f"{', '.join(SLUGS)}")
    if not _is_sample(doc):
        raise RefreshRefused(f"refusing: the client document for {slug} does not say sample: true")
    if doc.get("slug") not in (None, "", slug):
        raise RefreshRefused(f"refusing: the client document is for {doc.get('slug')!r}, not {slug}")
    if not isinstance(today, dt.date) or isinstance(today, dt.datetime):
        raise RefreshRefused(f"refusing: today must be a date, got {type(today).__name__}")
    real = _real_today()
    if today > real + dt.timedelta(days=1):
        raise RefreshRefused(f"refusing: today {today} is more than one day after the real date {real}")


def plan_dates(last, yesterday):
    """(start, end) of the days to append after `last` (a date or None), or
    None when there is nothing to write. Never starts on or before `last`."""
    if last is None:
        start = yesterday - dt.timedelta(days=FIRST_DAYS - 1)
    else:
        start = max(last + dt.timedelta(days=1), yesterday - dt.timedelta(days=MAX_APPEND_DAYS - 1))
    if start > yesterday:
        return None
    return start, yesterday


def _as_date(v):
    if v is None or v == "":
        return None
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    return dt.date.fromisoformat(str(v)[:10])


def _scalar(client, sql, slug, bigquery, extra=()):
    job = client.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("slug", "STRING", slug), *extra]))
    for row in job.result():
        try:
            return row["v"]
        except (KeyError, TypeError, IndexError):
            return row[0]
    return None


def intraday_rows(slug, today, as_of):
    """Today so far for one persona, about half a day in: the same shape as
    the seeder's, drawn from a stream seeded by the slug and today's date."""
    if slug not in SLUGS:
        raise ValueError(f"refusing: {slug} is not a sample client")
    p = PERSONAS[slug]
    rnd = _rng(slug, today, "intraday")
    lo, hi = p["daily_spend"]
    goal, part = p["goal_cost"], 0.5
    act = "lead" if p["model"] == "saas" else "purchase"
    d, run = today.isoformat(), f"sample-{slug}-intraday"
    out = []
    for plat, camps in (("gads", p["gads_campaigns"]), ("meta", p["meta_campaigns"])):
        goal_total = 0.0
        for cname, _kind, share in camps:
            spend = rnd.uniform(lo, hi) * part * share * (0.55 if plat == "gads" else 0.45)
            conv = round(spend / (goal * rnd.uniform(0.8, 1.3)), 2)
            goal_total += conv
            out.append({"date": d, "client_slug": slug, "platform": plat, "kind": "delivery",
                        "campaign_id": campaign_id(cname), "campaign_name": cname,
                        "event": act if plat == "meta" else "", "spend": round(spend, 2),
                        "impressions": float(int(spend * 90)), "clicks": float(int(spend / 3.1)),
                        "conversions": conv, "as_of": as_of, "run_id": run})
        out.append({"date": d, "client_slug": slug, "platform": plat, "kind": "goal",
                    "campaign_id": "", "campaign_name": "",
                    "event": p["goal_event"] if plat == "gads" else act, "spend": 0.0,
                    "impressions": 0.0, "clicks": 0.0, "conversions": round(goal_total, 2),
                    "as_of": as_of, "run_id": run})
    out.append({"date": d, "client_slug": slug, "platform": "ga4", "kind": "goal",
                "campaign_id": "", "campaign_name": "", "event": p["goal_event"], "spend": 0.0,
                "impressions": 0.0, "clicks": 0.0,
                "conversions": float(int(rnd.uniform(lo, hi) * part / goal)),
                "as_of": as_of, "run_id": run})
    return out


def refresh(slug, client, today, *, doc=None, run_id=""):
    """Append the missing days for one demo slug, never replacing history.

    For each per day table: one parameterized read of MAX(date) for this
    slug, then the days from the day after it through yesterday (capped at
    MAX_APPEND_DAYS; a table with no rows starts FIRST_DAYS back), published
    through load_bq.replace_date_range: staged, then one transaction that
    deletes and inserts only BETWEEN those days for this slug. Because the
    rows of a date depend on the date alone, a rerun the same day finds
    nothing to write, and a run that stopped part way is finished by the
    next one. No row dated on or before a table's last date is touched.
    Tables that are not per day are left alone; intraday_today is replaced
    for today only, and only when today has no rows yet.

    `client` is a google.cloud.bigquery.Client (or a fake with the same
    surface). `doc` is the client document; absent, it is read from the
    control plane. Returns {table: {"last", "start", "end", "rows"}}.
    """
    if slug not in SLUGS:   # before even reading the document
        check_refresh(slug, today, doc or {})
    if doc is None:
        from . import store  # lazily: Firestore
        doc = store.get(slug)
    check_refresh(slug, today, doc)

    from google.cloud import bigquery  # lazily: this module stays importable without it
    from . import config, load_bq

    yesterday = today - dt.timedelta(days=1)
    base = f"{config.GCP_PROJECT}.{config.BQ_DATASET}"
    report = {}
    plans = {}
    for table in TABLES:
        last = _as_date(_scalar(client, f"SELECT MAX(date) AS v FROM `{base}.{table}` WHERE client_slug = @slug",
                                slug, bigquery))
        span = plan_dates(last, yesterday)
        if last is not None and last > yesterday:
            # Review TR495-3: a row dated after yesterday stops this table;
            # say so instead of staying quiet.
            print(f"demo refresh: {table} for {slug} has a row dated {last}, after {yesterday}; "
                  f"nothing added until that day passes")
        report[table] = {"last": last.isoformat() if last else None,
                         "start": span[0].isoformat() if span else None,
                         "end": span[1].isoformat() if span else None, "rows": 0}
        if span:
            plans[table] = span

    if plans:
        first = min(s for s, _ in plans.values())
        rows = {t: [] for t in plans}
        day = first
        while day <= yesterday:   # one day at a time, keeping only what each table needs
            got = rows_for_dates(slug, [day])
            for t, (s, e) in plans.items():
                if s <= day <= e:
                    rows[t].extend(got[t])
            day += dt.timedelta(days=1)
        run = run_id or f"sample-{slug}-refresh-{today.isoformat()}"
        for t, (s, e) in plans.items():
            if not rows[t]:
                continue   # nothing generated for these days; empty never deletes
            receipt = ({"report": COVERAGE_REPORTS[t], "start": s.isoformat(), "run_id": run}
                       if t in COVERAGE_REPORTS else None)
            report[t]["rows"] = load_bq.replace_date_range(t, slug, rows[t], s.isoformat(), e.isoformat(),
                                                           receipt=receipt, client=client)

    have = _scalar(client, f"SELECT COUNT(*) AS v FROM `{base}.{INTRADAY_TABLE}` "
                           f"WHERE client_slug = @slug AND date = @day", slug, bigquery,
                   [bigquery.ScalarQueryParameter("day", "DATE", today.isoformat())])
    report[INTRADAY_TABLE] = {"last": None, "start": today.isoformat(), "end": today.isoformat(), "rows": 0}
    if not have:
        as_of = dt.datetime.now(dt.timezone.utc).isoformat()
        report[INTRADAY_TABLE]["rows"] = load_bq.replace_date_range(
            INTRADAY_TABLE, slug, intraday_rows(slug, today, as_of), today.isoformat(), today.isoformat(),
            client=client)
    return report
