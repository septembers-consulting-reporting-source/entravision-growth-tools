"""BigQuery load layer.

Strategy per (client, table): DELETE the rolling window for that client, then
load the fresh pull. Same self-correcting semantics as the Sheets build
(restated conversions overwrite), but per client, so one client's failure
never touches another's rows.

Tables are partitioned by date and clustered by client_slug: Looker queries
for one client's last 28 days scan almost nothing, which is what keeps this
inside the BigQuery free tier.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import time
import uuid
import json

import requests
from google.cloud import bigquery

from . import config

_bq: bigquery.Client | None = None


def bq() -> bigquery.Client:
    global _bq
    if _bq is None:
        _bq = bigquery.Client(project=config.GCP_PROJECT)
    return _bq


def _s(name): return bigquery.SchemaField(name, "STRING")
def _f(name): return bigquery.SchemaField(name, "FLOAT64")
def _d(name): return bigquery.SchemaField(name, "DATE")


NORM_SCHEMA = [
    _d("date"), _s("client_slug"), _s("platform"), _s("account_id"), _s("account_name"),
    _s("campaign_id"), _s("campaign_name"), _s("objective"), _f("impressions"), _f("clicks"),
    _f("spend"), _f("conversions"), _f("conversion_value"), _f("video_views"),
    _f("engagements"), _s("currency"),
]

META_DETAIL_SCHEMA = [
    _d("date"), _s("client_slug"), _s("account_id"), _s("account_name"), _s("currency"),
    _s("campaign_id"), _s("campaign_name"), _s("adset_id"), _s("adset_name"), _s("ad_id"),
    _s("ad_name"), _s("objective"), _f("impressions"), _f("reach"), _f("frequency"), _f("spend"),
    _f("clicks"), _f("link_clicks"), _f("ctr"), _f("cpc"), _f("cpm"), _f("landing_page_views"),
    _f("add_to_cart"), _f("initiate_checkout"), _f("leads"), _f("purchases"), _f("purchase_value"),
    _f("post_engagement"), _f("video_views"), _f("thruplays"), _f("messaging_started"),
    _s("quality_ranking"), _s("engagement_rate_ranking"), _s("conversion_rate_ranking"),
    _f("primary_conversions"), _f("primary_value"),
]

SCHEMAS: dict[str, list] = {
    "norm_performance": NORM_SCHEMA,
    "gads_campaigns": [
        _d("date"), _s("client_slug"), _s("customer_id"), _s("customer_descriptive_name"),
        _s("customer_currency_code"), _s("campaign_id"), _s("campaign_name"), _s("campaign_status"),
        _s("campaign_advertising_channel_type"), _s("campaign_bidding_strategy_type"),
        _f("impressions"), _f("clicks"), _f("cost"), _f("conversions"), _f("conversions_value"),
        _f("all_conversions"), _f("ctr"), _f("average_cpc"), _f("average_cpm"),
        _f("search_impression_share"), _f("search_budget_lost_impression_share"),
        _f("video_views"), _f("engagements"),
    ],
    "gads_ad_groups": [
        _d("date"), _s("client_slug"), _s("campaign_id"), _s("campaign_name"), _s("ad_group_id"),
        _s("ad_group_name"), _s("ad_group_status"), _s("ad_group_type"), _f("impressions"),
        _f("clicks"), _f("cost"), _f("conversions"), _f("conversions_value"), _f("ctr"),
        _f("average_cpc"),
    ],
    "gads_keywords": [
        _d("date"), _s("client_slug"), _s("campaign_name"), _s("ad_group_name"),
        _s("ad_group_criterion_keyword_text"), _s("ad_group_criterion_keyword_match_type"),
        _s("ad_group_criterion_status"), _f("ad_group_criterion_quality_info_quality_score"),
        _f("impressions"), _f("clicks"), _f("cost"), _f("conversions"), _f("conversions_value"),
        _f("ctr"), _f("average_cpc"),
    ],
    "gads_search_terms": [
        _d("date"), _s("client_slug"), _s("campaign_name"), _s("ad_group_name"),
        _s("search_term_view_search_term"), _s("search_term_view_status"), _f("impressions"),
        _f("clicks"), _f("cost"), _f("conversions"), _f("conversions_value"), _f("ctr"),
    ],
    "gads_ads": [
        _d("date"), _s("client_slug"), _s("campaign_name"), _s("ad_group_name"),
        _s("ad_group_ad_ad_id"), _s("ad_group_ad_ad_name"), _s("ad_group_ad_ad_type"),
        _s("ad_group_ad_status"), _s("ad_group_ad_ad_final_urls"), _f("impressions"), _f("clicks"),
        _f("cost"), _f("conversions"), _f("conversions_value"), _f("ctr"),
    ],
    "gads_conversion_actions": [
        _d("date"), _s("client_slug"), _s("campaign_name"), _s("conversion_action_name"),
        _s("conversion_action_category"), _f("conversions"), _f("conversions_value"),
    ],
    "meta_campaigns": META_DETAIL_SCHEMA,
    "meta_adsets": META_DETAIL_SCHEMA,
    "meta_ads": META_DETAIL_SCHEMA,
    # The measurement map (src/measurement.py): what each event IS, read
    # from the live GTM container and GA4's own key event configuration.
    # Only the identity columns are effectively mandatory; provenance
    # paths legitimately differ (a GA4 admin row has no container id).
    "measurement_map": [
        _s("client_slug"), _s("source"), _s("event_name"), _s("canonical_act"),
        _s("provenance"), _s("confidence"), _s("same_act_group"),
        _s("tag_id"), _s("tag_name"), _s("tag_type"), _s("firing_trigger_ids"), _s("blocking_trigger_ids"),
        _s("trigger_types"), _s("trigger_names"), bigquery.SchemaField("dynamic_event_name", "BOOL"),
        bigquery.SchemaField("paused", "BOOL"), _s("container_public_id"), _s("version_id"),
        _d("first_seen"), _s("synced_at"), _s("updated_by"),
        # Round 116: groups whose triggers can never fire for the same event.
        _s("exclusive_groups"),
    ],
    # Round 115 (the identity cheat code): the Google Ads conversion catalog,
    # the account now. send_to ties a GTM Google Ads tag to its action;
    # ga4_event_name names the GA4 event an imported action IS. NULL means
    # the part was not read, never "none".
    "gads_conversion_catalog": [
        _s("client_slug"), _s("conversion_action_id"), _s("name"), _s("category"), _s("type"),
        _s("status"), bigquery.SchemaField("primary_for_goal", "BOOL"), _s("counting_type"),
        _s("send_to"), _s("ga4_event_name"), _s("ga4_property_id"), _s("synced_at"),
    ],
    "measurement_findings": [
        _s("client_slug"), _s("kind"), _s("severity"), _s("tag_id"), _s("tag_name"), _s("event_name"),
        _s("detail"), _s("container_public_id"), _s("version_id"), _s("found_at"),
    ],
    "ga4_traffic": [
        _d("date"), _s("client_slug"), _s("sessionDefaultChannelGroup"), _s("sessionSourceMedium"),
        _f("sessions"), _f("totalUsers"), _f("newUsers"), _f("engagedSessions"), _f("engagementRate"),
        _f("averageSessionDuration"), _f("keyEvents"), _f("ecommercePurchases"), _f("purchaseRevenue"),
    ],
    "ga4_landing_pages": [
        _d("date"), _s("client_slug"), _s("landingPagePlusQueryString"),
        _s("sessionSourceMedium"), _s("sessionCampaignName"), _f("sessions"),
        _f("engagedSessions"), _f("engagementRate"), _f("bounceRate"), _f("averageSessionDuration"),
        _f("keyEvents"), _f("purchaseRevenue"),
        # Round 492 (H11.1): appended last (additive, nullable).
        _f("sessionKeyEventRate"), _f("userEngagementDuration"),
    ],
    "ga4_campaigns": [
        _d("date"), _s("client_slug"), _s("sessionSource"), _s("sessionMedium"),
        _s("sessionCampaignName"), _f("sessions"), _f("engagedSessions"), _f("keyEvents"),
        _f("ecommercePurchases"), _f("purchaseRevenue"),
    ],
    "ga4_key_events": [
        _d("date"), _s("client_slug"), _s("eventName"), _f("eventCount"), _f("keyEvents"),
        _f("eventValue"), _f("totalUsers"),
    ],
    "ga4_key_events_by_channel": [
        _d("date"), _s("client_slug"), _s("sessionDefaultChannelGroup"),
        _s("sessionSourceMedium"), _s("eventName"), _f("eventCount"), _f("keyEvents"),
    ],
    "ga4_key_events_by_campaign": [
        _d("date"), _s("client_slug"), _s("sessionCampaignName"),
        _s("eventName"), _f("eventCount"), _f("keyEvents"),
    ],
    # Round 264: key events by the user's first channel (extract
    # key_events_by_first_channel); created on its first pull.
    "ga4_key_events_by_first_channel": [
        _d("date"), _s("client_slug"), _s("firstUserDefaultChannelGroup"),
        _s("eventName"), _f("eventCount"), _f("keyEvents"),
    ],
    "ga4_journeys": [
        _d("date"), _s("client_slug"), _s("sessionSourceMedium"),
        _s("sessionCampaignName"), _s("pageReferrer"),
        _s("pagePathPlusQueryString"), _f("screenPageViews"), _f("keyEvents"),
    ],
    # The seven day ad level read (extract.meta_ads_7d): one row per ad
    # per pull day over the trailing seven complete days. `date` is the
    # pull day; `since`/`until` are the period. Frequency here is Meta's
    # own deduplicated figure for the period, which daily rows cannot
    # produce. The primary fatigue signal reads the freshest row per ad.
    "meta_ads_7d": [
        _d("date"), _s("client_slug"), _s("ad_id"), _s("ad_name"), _s("adset_id"), _s("campaign_id"),
        _d("since"), _d("until"), _f("impressions"), _f("reach"), _f("frequency"),
        _f("link_clicks"), _f("spend"), _f("cpm"),
        _d("baseline_since"), _d("baseline_until"), _f("baseline_impressions"),
        _f("baseline_link_clicks"), _f("baseline_spend"), _s("report_timezone"),
        _s("report_run_id"), bigquery.SchemaField("report_complete", "BOOLEAN"), _s("report_pulled_at"),
    ],
    "meta_actions": [
        _d("date"), _s("client_slug"), _s("campaign_id"), _s("campaign_name"),
        _s("action_type"), _f("actions"), _f("value"),
    ],
    # Round 336 (Meta 2, the expected line): what each day was expected to
    # bring, per metric, from forecasts made before it (src/expected.py).
    # Replaced whole per client each night; created on its first run.
    "meta_expected": [
        _d("date"), _s("client_slug"), _s("metric"), _f("expected"), _f("lo"), _f("hi"),
        _d("origin"), _s("engine"), _d("made_on"),
    ],
    # Round 361 (decision 10 of Oct 14, slice 1): the long view, weekly
    # forecasts 13 weeks ahead per metric, or one "unknown" row with the
    # reason for the page's "?" (src/longview.py). Replaced whole per client.
    "meta_longview": [
        _d("date"), _s("client_slug"), _s("metric"), _s("status"), _s("tier"),
        _f("expected"), _f("lo"), _f("hi"), _s("engine"), _s("season"), _f("q4_lift"),
        _f("have_months"), _s("reason"), _d("origin"), _d("made_on"),
    ],
    # Round 361: every backtest miss on the last finished Q4, per client,
    # metric, tier and model, plus the agency verdict rows (client_slug _agency).
    "meta_longview_backtest": [
        _d("date"), _s("client_slug"), _s("metric"), _s("tier"), _s("model"),
        _f("miss"), _f("weeks"), _s("verdict"), _d("made_on"),
    ],
    "meta_actions_ads": [
        _d("date"), _s("client_slug"), _s("campaign_id"), _s("campaign_name"),
        _s("adset_id"), _s("adset_name"), _s("ad_id"), _s("ad_name"),
        _s("action_type"), _f("actions"), _f("value"),
    ],
    "meta_placements": [
        _d("date"), _s("client_slug"), _s("account_id"),
        _s("campaign_id"), _s("campaign_name"),
        _s("adset_id"), _s("adset_name"),
        _s("publisher_platform"), _s("platform_position"),
        _f("spend"), _f("impressions"), _f("link_clicks"),
        _f("primary_conversions"),
    ],
    # Every action type per placement, daily, from the same pull as
    # meta_placements: the placement table answers for whichever result
    # event the page is on (the lens), never only the pinned default.
    "meta_placements_actions": [
        _d("date"), _s("client_slug"), _s("campaign_id"), _s("campaign_name"),
        _s("adset_id"), _s("adset_name"),
        _s("publisher_platform"), _s("platform_position"),
        _s("action_type"), _f("actions"),
    ],
    # Round 339 (Meta 3): the same daily ad set read split by age x gender
    # and by impression device. Additive metrics only; created on the first
    # pull (load_bq.ensure_table), so no /setup is needed after a ship.
    "meta_age_gender": [
        _d("date"), _s("client_slug"), _s("account_id"),
        _s("campaign_id"), _s("campaign_name"),
        _s("adset_id"), _s("adset_name"),
        _s("age"), _s("gender"),
        _f("spend"), _f("impressions"), _f("link_clicks"),
        _f("primary_conversions"),
    ],
    "meta_devices": [
        _d("date"), _s("client_slug"), _s("account_id"),
        _s("campaign_id"), _s("campaign_name"),
        _s("adset_id"), _s("adset_name"),
        _s("impression_device"),
        _f("spend"), _f("impressions"), _f("link_clicks"),
        _f("primary_conversions"),
    ],
    # Round 346 (Meta 3): every action per age x gender slice and per device,
    # from the same read as the two tables above, so the page can show the
    # chosen event. Created on the first pull, like their parents.
    "meta_age_gender_actions": [
        _d("date"), _s("client_slug"), _s("campaign_id"), _s("campaign_name"),
        _s("adset_id"), _s("adset_name"),
        _s("age"), _s("gender"),
        _s("action_type"), _f("actions"),
    ],
    "meta_devices_actions": [
        _d("date"), _s("client_slug"), _s("campaign_id"), _s("campaign_name"),
        _s("adset_id"), _s("adset_name"),
        _s("impression_device"),
        _s("action_type"), _f("actions"),
    ],
    # Round 341 (Meta 3, Pixel and events): the account's pixels (a snapshot,
    # replaced whole) and their events per UTC day by source (browser pixel
    # or Conversions API server). Created on the first pull.
    "meta_pixels": [
        _s("client_slug"), _s("account_id"), _s("pixel_id"), _s("pixel_name"),
        _s("last_fired_time"), _s("is_unavailable"), _s("creation_time"),
        _s("stats_access"), _s("read_at"),
    ],
    "meta_pixel_events": [
        _d("date"), _s("client_slug"), _s("account_id"), _s("pixel_id"),
        _s("event"), _s("source"), _f("count"),
    ],
    # Round 343 (Meta 4a): the settings the Meta audit judges, a snapshot
    # replaced whole each pull. Created on the first pull.
    "meta_campaign_config": [
        _s("client_slug"), _s("account_id"), _s("campaign_id"), _s("campaign_name"),
        _s("effective_status"), _s("objective"), _s("bid_strategy"), _s("smart_promotion_type"),
        _s("advantage_state"), _s("read_at"),
    ],
    "meta_adset_config": [
        _s("client_slug"), _s("account_id"), _s("campaign_id"), _s("adset_id"), _s("adset_name"),
        _s("effective_status"), _s("optimization_goal"), _s("billing_event"), _s("bid_strategy"),
        _s("learning_status"), _f("learning_conversions"), _s("attribution"), _s("promoted_event"),
        _s("advantage_audience"), _s("read_at"),
        # Round 355: added after the table existed; ensure_table appends them.
        _s("promoted_pixel_id"), _s("promoted_custom_conversion_id"),
    ],
    "meta_creatives": [
        _s("client_slug"), _s("ad_id"), _s("creative_id"),
        _s("thumbnail_url"), _s("image_url"),
        _s("video_id"), _f("video_len_s"), _s("preview_link"),
        bigquery.SchemaField("updated_at", "TIMESTAMP"),
    ],
    # One row per (date, ad): the seven checkpoints Meta exposes on a video's
    # survival curve. Counts are additive -- the dashboard sums them over its
    # window and recomputes rates from the sums, which is what makes the
    # drop-zone read exact at every scope (ad, campaign, account baseline).
    "meta_video_retention": [
        _d("date"), _s("client_slug"),
        _s("campaign_id"), _s("campaign_name"),
        _s("adset_id"), _s("adset_name"), _s("ad_id"), _s("ad_name"),
        _f("impressions"), _f("plays"), _f("v3"), _f("thruplays"),
        _f("p25"), _f("p50"), _f("p75"), _f("p95"), _f("p100"),
        _f("avg_watch_s"),
    ],
    "meta_custom_conversions": [
        _d("date"), _s("client_slug"), _s("custom_id"), _s("name"),
        # Round 115: the pixel event the rule counts (None when unread).
        _s("event_type"), _s("rule_event"), _s("rule_scope"),
    ],
    "meta_window_totals": [
        _d("date"), _s("client_slug"),
        bigquery.SchemaField("window_days", "INT64"), _s("range_name"),
        _f("spend"), _f("impressions"), _f("clicks"), _f("link_clicks"),
        _f("reach"), _f("frequency"),
    ],
    "ga4_window_totals": [
        _d("date"), _s("client_slug"),
        bigquery.SchemaField("window_days", "INT64"), _s("range_name"),
        _f("totalUsers"), _f("newUsers"), _f("sessions"),
        _f("engagedSessions"), _f("keyEvents"),
    ],
    # Round 262: GA4's user key event rate per preset window (a fraction).
    "ga4_window_rates": [
        _d("date"), _s("client_slug"),
        bigquery.SchemaField("window_days", "INT64"), _s("range_name"), _f("userKeyEventRate"),
    ],
    # Round 492 (H11.1): the landing pages campaign journey reads.
    "ga4_campaign_page_events": [
        _d("date"), _s("client_slug"), _s("sessionCampaignName"), _s("pagePath"),
        _s("eventName"), _f("eventCount"), _f("keyEvents"),
    ],
    "ga4_campaign_page_engagement": [
        _d("date"), _s("client_slug"), _s("sessionCampaignName"), _s("pagePath"),
        _f("screenPageViews"), _f("userEngagementDuration"), _f("activeUsers"),
    ],
    "ga4_hourly": [
        _d("date"), _s("client_slug"), _s("dayOfWeek"), _s("hour"),
        _f("sessions"), _f("keyEvents"),
    ],
    # Round 491 (H6): purchases and revenue appended last (additive, nullable).
    "ga4_geo": [
        _d("date"), _s("client_slug"), _s("country"), _s("region"), _s("city"),
        _f("totalUsers"), _f("newUsers"), _f("sessions"), _f("keyEvents"),
        _f("ecommercePurchases"), _f("purchaseRevenue"),
    ],
    "ga4_demographics": [
        _d("date"), _s("client_slug"), _s("userAgeBracket"), _s("userGender"),
        _f("totalUsers"), _f("sessions"), _f("keyEvents"),
    ],
    "ga4_devices": [
        _d("date"), _s("client_slug"), _s("deviceCategory"), _f("sessions"), _f("engagedSessions"),
        _f("engagementRate"), _f("keyEvents"), _f("purchaseRevenue"),
    ],
    # Round 111: the GA4 Overview cubes (src/extract.py GA4_REPORTS).
    "ga4_overview": [
        _d("date"), _s("client_slug"), _s("sessionDefaultChannelGroup"), _s("country"),
        _s("deviceCategory"), _f("sessions"), _f("totalUsers"), _f("newUsers"),
        _f("engagedSessions"), _f("userEngagementDuration"), _f("keyEvents"),
        _f("ecommercePurchases"), _f("purchaseRevenue"), _f("sessionKeyEventRate"),
    ],
    "ga4_overview_pages": [
        _d("date"), _s("client_slug"), _s("landingPage"), _s("sessionDefaultChannelGroup"),
        _s("deviceCategory"), _s("country"), _f("sessions"), _f("engagedSessions"),
        _f("keyEvents"), _f("purchaseRevenue"), _f("sessionKeyEventRate"),
    ],
    # Round 111: today so far, hourly, per platform (src/intraday.py). Its
    # own table: nothing here is a finished day, and the daily tables keep
    # ending yesterday.
    "intraday_today": [
        _d("date"), _s("client_slug"), _s("platform"), _s("kind"), _s("campaign_id"),
        _s("campaign_name"), _s("event"), _f("spend"), _f("impressions"), _f("clicks"),
        _f("conversions"), bigquery.SchemaField("as_of", "TIMESTAMP"), _s("run_id"),
    ],
    # Round 112: the product graph. What each product does on the site by
    # the channel that brought the session (GA4 items), and what the ads
    # spent and returned on each product (Google Shopping and Performance Max).
    "ga4_items": [
        _d("date"), _s("client_slug"), _s("itemId"), _s("itemName"), _s("itemCategory"),
        _s("sessionDefaultChannelGroup"), _f("itemsViewed"), _f("itemsAddedToCart"),
        _f("itemsPurchased"), _f("itemRevenue"),
    ],
    # Round 158: revenue per product by channel group, source / medium,
    # campaign and (when GA4 offers it) Google Ads account, with the order id
    # so transactions are a distinct count; and the order level revenue read
    # the revenue check reconciles against. Both carry GA4's own flags on
    # every row.
    "ga4_items_attribution": [
        _d("date"), _s("client_slug"), _s("itemName"), _s("transactionId"),
        _s("sessionDefaultChannelGroup"), _s("sessionSourceMedium"), _s("sessionCampaignName"),
        _s("sessionGoogleAdsCustomerId"), _s("sessionGoogleAdsAccountName"),
        _f("itemsPurchased"), _f("itemRevenue"),
        bigquery.SchemaField("data_loss_other_row", "BOOL"),
        bigquery.SchemaField("subject_to_thresholding", "BOOL"),
        bigquery.SchemaField("sampled", "BOOL"), _s("dropped_dimensions"),
    ],
    "ga4_purchases_check": [
        _d("date"), _s("client_slug"), _s("transactionId"), _s("eventName"),
        _s("sessionSourceMedium"), _s("sessionCampaignName"),
        _f("eventCount"), _f("purchaseRevenue"), _f("totalRevenue"), _f("ecommercePurchases"),
        _f("refundAmount"),
        bigquery.SchemaField("data_loss_other_row", "BOOL"),
        bigquery.SchemaField("subject_to_thresholding", "BOOL"),
        bigquery.SchemaField("sampled", "BOOL"), _s("dropped_dimensions"),
    ],
    "gads_products": [
        _d("date"), _s("client_slug"), _s("product_item_id"), _s("product_title"),
        _s("product_brand"), _s("campaign_id"), _s("campaign_name"),
        _s("campaign_advertising_channel_type"), _f("impressions"), _f("clicks"), _f("cost"),
        _f("conversions"), _f("conversions_value"),
    ],
    "ga4_geo_events": [
        _d("date"), _s("client_slug"), _s("city"), _s("eventName"), _f("eventCount"), _f("keyEvents"),
    ],
    "ga4_overview_events": [
        _d("date"), _s("client_slug"), _s("eventName"), _s("sessionDefaultChannelGroup"),
        _s("deviceCategory"), _s("country"), _f("eventCount"), _f("keyEvents"),
    ],
    # GATE 1: conversions the CLIENT's CRM confirmed, joined by DATE.
    #
    # Date grain is not a limitation here, it is the privacy design. A daily
    # count cannot identify anybody, so this table can carry the one number
    # the ad platforms cannot supply -- what actually turned out to be real --
    # without ever holding a person. There is deliberately no email, phone,
    # name, address or zip column, and no room to add one by accident: the
    # importer only ever writes the columns named below.
    "crm_conversions": [
        _d("date"), _s("client_slug"), _f("count"), _f("value"),
        _s("campaign_name"), _s("campaign_id"),
        _s("source"),            # csv | webhook
        _s("label"),             # what this count IS, in the client's words
        bigquery.SchemaField("imported_at", "TIMESTAMP"),
        # GATE 1c. THE DECLARED RANGE -- the days this import speaks for,
        # taken from the file's own date column across every row it read,
        # including rows the status filter excluded. This is what makes
        # coverage knowable: inside the range a missing day is a real zero
        # (the file covered that day and reported nothing), outside it the
        # day is genuinely unknown. Without it, "every spending day has a
        # row" can never be true, because a CRM export does not emit a row
        # for a day that had no conversions.
        _d("covers_from"), _d("covers_to"),
        # Which import a number came from. A re-import legitimately changes
        # history; a receipt that cannot say which import it read is not
        # forge-proof, it is just confident.
        _s("file_hash"),
    ],
    # Round 182: Shopify order detail (contract of Oct 9 2026), one row per
    # order and one per line item, published beside crm_conversions over the
    # same declared range. There is deliberately no customer, email, phone,
    # name, address, zip or ip column: the order read never requests them
    # and the publication only ever writes the columns named here. Kept in
    # this literal so tests/test_round148p.py reads them from source.
    "shopify_orders": [
        _d("date"), _s("client_slug"), _s("order_id"), _s("order_name"),
        _s("order_hour"), _s("order_weekday"), _s("sales_channel"),
        _s("utm_source"), _s("utm_medium"), _s("utm_campaign"),
        _s("financial_status"), _s("confirmed"), _s("fully_paid"), _s("currency"),
        _f("orders"), _f("items"), _f("gross_sales"), _f("discounts"), _f("returns"),
        _f("net_sales"), _f("shipping"), _f("taxes"), _f("total_sales"),
        _d("covers_from"), _d("covers_to"),
        bigquery.SchemaField("imported_at", "TIMESTAMP"),
    ],
    "shopify_order_lines": [
        _d("date"), _s("client_slug"), _s("order_id"), _s("line_id"),
        _s("product_id"), _s("product_title"), _s("variant_title"), _s("sku"), _s("vendor"),
        _f("items_sold"), _f("line_sales"), _f("line_discounts"), _s("currency"),
        _d("covers_from"), _d("covers_to"),
        bigquery.SchemaField("imported_at", "TIMESTAMP"),
    ],
    # CRM PHASE 1: what the collector did NOT store. One row per redaction,
    # n=1, summed by the admin page. Layer 1 rows carry the matching token
    # (`ebt`), layer 2 rows the field name (`q3`); there is no column for a
    # value and no column named email, phone or name. Written by the
    # collector service, never by this pipeline; declared here so
    # ensure_tables owns creation (v6 build-day fix) and the collector's
    # DDL is held equal to it by tests/test_collector.py.
    "crm_redactions": [
        _d("date"), _s("client_slug"),
        bigquery.SchemaField("layer", "INT64"),
        _s("key"), _s("pattern"),
        bigquery.SchemaField("n", "INT64"),
        bigquery.SchemaField("ts", "TIMESTAMP"),
    ],
    # GATE 4: the Decision Timeline. Not a metric table -- a log of human
    # acts against the account, so its time column is `at`, not `date`, and it
    # is deliberately NOT partitioned by date below. `source` says where a mark
    # came from (manual today; meta_activity and write_log later) so a hand
    # entry can never be mistaken for something the platform confirmed.
    "decisions": [
        _d("at"), _s("client_slug"), _s("kind"), _s("title"), _s("detail"),
        _s("source"), _s("entity_id"), _s("plan_id"),
        # Identity and authorship. A timeline whose entries have no author is
        # a rumour, not an audit trail: every mark records who logged it and
        # when it was logged, which is a different fact from when it happened.
        _s("decision_id"), _s("created_by"),
        bigquery.SchemaField("created_at", "TIMESTAMP"),
    ],
    "meta_daily_publications": [
        _d("date"), _s("client_slug"), _s("account_id"), _s("report_timezone"),
        _s("currency"), _s("run_id"), _s("published_at"), _s("payload"),
        _s("primary_action"), _s("scope"),
    ],
    "run_log": [
        bigquery.SchemaField("ts", "TIMESTAMP"), _s("run_id"), _s("platform"), _s("client_slug"),
        _s("report"), bigquery.SchemaField("row_count", "INT64"), _s("status"), _s("message"),
        # Confidence, kept separate from status on purpose. A sampled run
        # SUCCEEDED; folding that into status conflates "did it work" with
        # "how much do we trust it", and then a run cannot be both healthy and
        # caveated -- which is the normal case.
        bigquery.SchemaField("sampled", "BOOL"),
        bigquery.SchemaField("data_loss", "BOOL"),
    ],
    # Round 113 (Codex R08): what each successful pull actually covered. A
    # report's rows prove nothing about the days between them; this ledger
    # does. One row per successful fetch and publish (an empty success
    # included): the client, the report, the first and last day of the
    # window the pull asked for, the rows it returned, and the filter it ran
    # under (the overview events cube is limited to a list of event names,
    # so its coverage is coverage of those names only).
    "ingest_coverage": [
        _s("client_slug"), _s("report"), bigquery.SchemaField("start_date", "DATE"),
        bigquery.SchemaField("end_date", "DATE"), bigquery.SchemaField("row_count", "INT64"),
        _s("filter"), _s("run_id"), bigquery.SchemaField("published_at", "TIMESTAMP"),
        # Round 115: exact | partial, and why. A partial read's rows are real;
        # the days and events it did not return are unknown, never zero.
        _s("quality"), _s("quality_reasons"),
    ],
}


# Round 149: Microsoft Ads, the Google Ads blueprint. Each msads_* table is
# its gads_* twin column for column (round 149 data map, section 13), so a
# reader swaps the table name and nothing else; money is plain currency in
# the columns Google fills after its micros division, percents are
# fractions. A few columns Microsoft adds come after Google's: the manager
# the read went through, ids Google's table leaves out, the three quality
# sub scores, the delivered match type and the goal's tracking status.
SCHEMAS.update({
    # Round 189: Microsoft's loss to ad rank is a report column (Google reads it live).
    "msads_campaigns": SCHEMAS["gads_campaigns"] + [_s("manager_customer_id"),
                                                    _f("search_rank_lost_impression_share")],
    "msads_ad_groups": list(SCHEMAS["gads_ad_groups"]),
    "msads_keywords": SCHEMAS["gads_keywords"] + [
        _s("ad_group_criterion_quality_info_search_predicted_ctr"),
        _s("ad_group_criterion_quality_info_creative_quality_score"),
        _s("ad_group_criterion_quality_info_post_click_quality_score"),
        _s("campaign_id"), _s("ad_group_id"), _s("ad_group_criterion_criterion_id")],
    "msads_search_terms": SCHEMAS["gads_search_terms"] + [
        _s("ad_group_criterion_keyword_text"), _s("search_term_match_type"), _s("campaign_id"), _s("ad_group_id")],
    "msads_ads": SCHEMAS["gads_ads"] + [_s("campaign_id"), _s("ad_group_id")],
    "msads_conversion_actions": SCHEMAS["gads_conversion_actions"] + [
        _s("conversion_action_id"), _s("campaign_id"), _f("all_conversions")],
    "msads_products": list(SCHEMAS["gads_products"]),
    "msads_conversion_catalog": SCHEMAS["gads_conversion_catalog"] + [_s("tracking_status")],
    # Round 194: Microsoft's own table (Google reads its network split live):
    # Microsoft's Network value as given, and in Google's words.
    "msads_campaign_networks": [
        _d("date"), _s("client_slug"), _s("customer_id"), _s("campaign_id"), _s("network"), _s("ad_network_type"),
        _f("impressions"), _f("clicks"), _f("cost"), _f("conversions")],
    # Round 278: each keyword's quality score on each day, as Microsoft
    # calculated it that day (Google reads its weekly history live).
    "msads_keyword_quality": [
        _d("date"), _s("client_slug"), _s("campaign_id"), _s("ad_group_id"), _s("ad_group_criterion_criterion_id"),
        _f("impressions"), _f("historical_quality_score"), _s("historical_search_predicted_ctr"),
        _s("historical_creative_quality_score"), _s("historical_landing_page_quality_score")],
})
# Round 194: Microsoft tables with no gads_* twin (Google reads these live).
MSADS_OWN = ("msads_campaign_networks", "msads_keyword_quality")
# Round 427: calls from call assets and call ads, per campaign day (src/main.py
# _sync_gads_calls). Google only for now; never added to conversions.
SCHEMAS["gads_calls"] = [
    _d("date"), _s("client_slug"), _s("campaign_id"), _s("campaign_name"),
    _f("phone_calls"), _f("phone_impressions"),
]
# Round 520 (CallRail round A; Jefe, Oct 24 2026): one row per call of the
# client's CallRail company (src/main.py run_callrail). Never the caller's
# number, name, city or recording; gclid only as present or not.
SCHEMAS["callrail_calls"] = [
    _d("date"), _s("client_slug"), _s("company_id"), _s("call_id"), _s("start_time"), _f("duration_s"),
    bigquery.SchemaField("answered", "BOOL"), bigquery.SchemaField("first_call", "BOOL"), _s("direction"),
    _s("source"), _s("source_name"), _s("medium"), _s("campaign"), bigquery.SchemaField("gclid_present", "BOOL"),
    _s("tracking_number"), _s("lead_status"), _f("value"), _s("tags"), _s("run_id"),
]
# Round 534 (CallRail round B): the calls counted per day for the report
# builder, which only sums (src/extract.py callrail_daily_rows). No tag, no
# tracking number, nothing about the caller.
SCHEMAS["callrail_daily"] = [
    _d("date"), _s("client_slug"), _s("company_id"), _s("direction"), _s("source"), _s("source_name"),
    _s("medium"), _s("campaign"), _s("lead_status"), _f("calls"), _f("answered_calls"), _f("first_calls"),
    _f("leads"), _f("duration_s"), _f("value"), _s("run_id"),
]
# Round 536 (TikTok round C): one row per campaign or ad and day of the
# client's picked advertiser (src/main.py run_tiktok). Additive numbers only;
# a ratio is worked out where it is shown. No audience or person data.
_TIKTOK_METRICS = [_f("spend"), _f("impressions"), _f("clicks"), _f("conversions"), _f("video_views"),
                   _f("video_watched_2s"), _f("video_watched_6s")]
SCHEMAS["tiktok_campaigns"] = [
    _d("date"), _s("client_slug"), _s("advertiser_id"), _s("campaign_id"), _s("campaign_name"),
    _s("campaign_status"), _s("objective"), _f("budget"), *_TIKTOK_METRICS, _s("run_id"),
]
SCHEMAS["tiktok_ads"] = [
    _d("date"), _s("client_slug"), _s("advertiser_id"), _s("ad_id"), _s("ad_name"), _s("ad_status"),
    _s("adgroup_id"), _s("campaign_id"), _s("campaign_name"), *_TIKTOK_METRICS, _s("run_id"),
]
# Round 539 (TikTok round E1): the seven day ad bundle the fatigue policy
# reads (src/extract.py tiktok_bundle), the TikTok side of meta_ads_7d. One
# row per ad per pull day; `date` is the pull day (the account day the read
# ran on). Reach and frequency are TikTok's own figures for the seven days.
SCHEMAS["tiktok_ads_7d"] = [
    _d("date"), _s("client_slug"), _s("advertiser_id"), _s("ad_id"), _s("ad_name"), _s("adgroup_id"),
    _s("campaign_id"), _d("since"), _d("until"), _f("impressions"), _f("reach"), _f("frequency"),
    _f("clicks"), _f("spend"), _f("video_views"), _f("video_watched_2s"), _f("video_watched_6s"),
    _d("baseline_since"), _d("baseline_until"), _f("baseline_impressions"), _f("baseline_clicks"),
    _f("baseline_spend"), _s("report_timezone"), _s("report_run_id"),
    bigquery.SchemaField("report_complete", "BOOLEAN"), _s("report_pulled_at"),
]
SHOPIFY_DETAIL_TABLES = ("shopify_orders", "shopify_order_lines")
MSADS_TABLES = ("msads_campaigns", "msads_ad_groups", "msads_keywords", "msads_search_terms", "msads_ads",
                "msads_conversion_actions", "msads_products", "msads_conversion_catalog", "msads_campaign_networks",
                "msads_keyword_quality")

def ensure_dataset_and_tables() -> None:
    ds_ref = bigquery.Dataset(f"{config.GCP_PROJECT}.{config.BQ_DATASET}")
    ds_ref.location = config.BQ_LOCATION
    bq().create_dataset(ds_ref, exists_ok=True)
    for name, schema in SCHEMAS.items():
        table = bigquery.Table(f"{config.GCP_PROJECT}.{config.BQ_DATASET}.{name}", schema=schema)
        # Partition by date only where the schema HAS a date. The old
        # hardcoded exclusion list broke the moment a dateless table was
        # added (measurement_map, measurement_findings): BigQuery refuses a
        # partition on a missing column and /setup 500s for every table
        # after it. Cluster by client_slug wherever the column exists.
        fields = {f.name for f in schema}
        if "date" in fields:
            table.time_partitioning = bigquery.TimePartitioning(field="date")
        if "client_slug" in fields:
            table.clustering_fields = ["client_slug"]
        table = bq().create_table(table, exists_ok=True)
        # create_table(exists_ok=True) returns the EXISTING table untouched, so
        # any column added to SCHEMAS after a dataset exists was silently never
        # created -- the next write would fail on an unknown field, far from the
        # edit that caused it. Patch additively: new nullable columns only,
        # never a drop or a retype.
        have = {f.name for f in table.schema}
        missing = [f for f in schema if f.name not in have]
        if missing:
            table.schema = list(table.schema) + missing
            bq().update_table(table, ["schema"])
            print(f"load_bq: {name} += {[f.name for f in missing]}")


_ENSURED: set = set()


def ensure_table(name: str) -> None:
    """Round 262: create one SCHEMAS table if it does not exist yet (date
    partitioned, clustered by client), the way ensure_dataset_and_tables
    does for all of them, so a table added after a dataset exists fills on
    its first pull without waiting for /setup. Never drops or retypes.
    Review R262-4: once per process, not once per client.
    Round 355: additive like ensure_dataset_and_tables. A table that exists
    gains the SCHEMAS columns it lacks (nullable, appended in SCHEMAS order,
    never a drop, retype or reorder). A failed create or update raises to
    the caller and the table is tried again on its next call.
    Review R355-1: when the update fails (another process changed the
    table first, a 412), the table is read again: nothing missing any more
    is a success; else the add is tried again on the fresh table, three
    attempts in all, then the last error raises.
    Known limit (review R355-2): columns are matched by name only. A live
    column with the same name and a different type is left alone, and a
    write that does not fit it fails at load time, not here."""
    if name in _ENSURED:
        return
    schema = SCHEMAS[name]
    table = bigquery.Table(f"{config.GCP_PROJECT}.{config.BQ_DATASET}.{name}", schema=schema)
    fields = {f.name for f in schema}
    if "date" in fields:
        table.time_partitioning = bigquery.TimePartitioning(field="date")
    if "client_slug" in fields:
        table.clustering_fields = ["client_slug"]
    got = bq().create_table(table, exists_ok=True)
    if getattr(got, "schema", None) is not None:
        _add_missing(name, schema, got)
    _ENSURED.add(name)


ADD_ATTEMPTS = 3
# Round 356 (D-355-1): seconds to wait before attempts 2 and 3, so a
# BigQuery limit on table updates is not used up in one second. A table
# whose add keeps failing costs 3 seconds on each call (it is not marked
# ensured, so each client's pull tries again): bounded and rare.
ADD_WAITS = (1.0, 2.0)
_sleep = time.sleep


def _add_missing(name: str, schema: list, got) -> None:
    """Append the SCHEMAS columns `got` lacks (by name), retrying on a fresh
    read of the table when the update fails (review R355-1)."""
    for attempt in range(1, ADD_ATTEMPTS + 1):
        have_schema = list(got.schema)
        have = {f.name for f in have_schema}
        missing = [f for f in schema if f.name not in have]
        if not missing:
            return
        got.schema = have_schema + missing
        try:
            bq().update_table(got, ["schema"])
        except Exception:
            got = bq().get_table(f"{config.GCP_PROJECT}.{config.BQ_DATASET}.{name}")
            fresh = {f.name for f in got.schema}
            if all(f.name in fresh for f in schema):
                print(f"load_bq: {name} columns {', '.join(f.name for f in missing)} were added by another process")
                return
            if attempt == ADD_ATTEMPTS:
                raise
            _sleep(ADD_WAITS[min(attempt, len(ADD_WAITS)) - 1])
            continue
        print(f"load_bq: {name} added columns {', '.join(f.name for f in missing)}")
        return


def _stage_name(table: str, client_slug: str, attempt: str = "") -> str:
    safe = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in client_slug)
    return f"{table}__stage_{safe}" + (f"_{attempt}" if attempt else "")


def _publish(table: str, client_slug: str, rows: list[dict], where: str,
             params: list, coverage: dict | None = None, authoritative: bool = False,
             client: bigquery.Client | None = None) -> int:
    """Stage, then publish. The replacement rows are loaded whole into a
    staging table first; only when that load succeeded does one multi
    statement transaction delete the old slice and insert the new one. A
    load that fails, times out or is cut off leaves the published table
    exactly as it was. The old order (delete, then load) left the slice
    empty whenever the load failed, and called that a successful load of
    zero rows.

    The stage belongs to ONE attempt (round 4i, H01). It used to be named
    by table and client only, so two publications for one client (Meta
    and Google Ads into norm_performance) shared a stage: each load
    truncated it, and the first transaction's INSERT read whatever the
    stage held at that moment, which could be the other platform's rows,
    while its DELETE was scoped to its own platform. Now the stage name
    carries a random attempt id nobody else can guess, the INSERT is
    constrained to the same slice the DELETE clears (a row outside the
    scope cannot enter the table through this door), every staged row is
    checked to belong to the client before anything is mutated, and only
    this attempt's stage is dropped, on success or failure.

    Round 114 (Codex C01, C02). With `coverage`, the ledger row that says
    what this publication read is written INSIDE the same transaction as
    the data: the table and the ledger change together or not at all, so
    coverage can never describe rows that were not published, and a
    publication that failed leaves the older coverage and the older rows
    standing together. With `coverage` and no rows, the publication is an
    authoritative empty snapshot: the window is cleared and the ledger
    says it was read and held nothing.

    Round 131: `authoritative` with no rows and no `coverage` clears the
    slice of a table that has never carried collection receipts (the
    normalized table, Meta's window totals, the seven day ad read, the
    creatives, the custom conversion names, the Google Ads conversion
    catalog). Only the several accounts and campaign scope path of
    src/main.py asks for it, after every account answered.

    Round 495: `client` is the warehouse client to use, for a caller that
    holds its own (the demo refresh); absent, the pipeline's shared one."""
    schema = SCHEMAS[table]
    cols = {f.name for f in schema}
    clean = [{k: v for k, v in r.items() if k in cols} for r in rows]
    foreign = [r for r in clean if r.get("client_slug") not in (None, client_slug)]
    if foreign:
        raise ValueError(f"{table}: {len(foreign)} staged row(s) carry another client's slug; "
                         f"refusing to publish under {client_slug}")
    attempt = uuid.uuid4().hex[:12]
    full = f"{config.GCP_PROJECT}.{config.BQ_DATASET}.{table}"
    stage = f"{config.GCP_PROJECT}.{config.BQ_DATASET}.{_stage_name(table, client_slug, attempt)}"
    names = ", ".join(f"`{f.name}`" for f in schema)
    cov_sql, cov_params = _coverage_statement(coverage)
    if not clean:
        # Empty never deletes, unless the read was authoritative and says so
        # in the ledger in the same transaction (_publish_empty), or the
        # caller says every account answered (round 131, see above).
        return _publish_empty(full, where, params, coverage, client=client) if (coverage or authoritative) else 0
    # Review TR495-2: the shared client is built only when there is something
    # to publish, exactly as before round 495.
    wh = client or bq()
    try:
        wh.load_table_from_json(
            clean, stage,
            job_config=bigquery.LoadJobConfig(schema=schema,
                                              write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE),
        ).result()
        _expire_stage(stage, client=wh)
        wh.query(
            f"BEGIN TRANSACTION; "
            f"DELETE FROM `{full}` WHERE {where}; "
            f"INSERT INTO `{full}` ({names}) SELECT {names} FROM `{stage}` WHERE {where}; "
            f"{cov_sql}"
            f"COMMIT TRANSACTION;",
            job_config=bigquery.QueryJobConfig(query_parameters=list(params) + cov_params),
        ).result()
    finally:
        try:
            wh.query(f"DROP TABLE IF EXISTS `{stage}`").result()
        except Exception:  # noqa: BLE001 - the expiry set above reaps it
            pass
    return len(clean)


def _publish_empty(full: str, where: str, params: list, coverage: dict | None,
                   client: bigquery.Client | None = None) -> int:
    """Round 114 (Codex C01). An authoritative empty read: the window is
    cleared and the ledger row saying it was read and held nothing is
    written in the same transaction. Reached only with a ledger row, or
    (round 131) with an explicit authoritative publication of a table that
    carries no receipts; an empty list with neither never deletes."""
    cov_sql, cov_params = _coverage_statement(coverage)
    (client or bq()).query(
        f"BEGIN TRANSACTION; DELETE FROM `{full}` WHERE {where}; {cov_sql}COMMIT TRANSACTION;",
        job_config=bigquery.QueryJobConfig(query_parameters=list(params) + cov_params),
    ).result()
    return 0


def _coverage_statement(coverage: dict | None) -> tuple:
    """The ledger INSERT that rides inside a publication's transaction
    (round 114), and its parameters. ('', []) without coverage."""
    if not coverage:
        return "", []
    sql = (f"INSERT INTO `{config.GCP_PROJECT}.{config.BQ_DATASET}.ingest_coverage` "
           f"(client_slug, report, start_date, end_date, row_count, `filter`, run_id, published_at, "
           f"quality, quality_reasons) "
           f"VALUES (@cov_slug, @cov_report, @cov_start, @cov_end, @cov_rows, @cov_filter, @cov_run, "
           f"CURRENT_TIMESTAMP(), @cov_quality, @cov_reasons); ")
    params = [bigquery.ScalarQueryParameter("cov_slug", "STRING", coverage["client_slug"]),
              bigquery.ScalarQueryParameter("cov_report", "STRING", coverage["report"]),
              bigquery.ScalarQueryParameter("cov_start", "DATE", coverage["start"]),
              bigquery.ScalarQueryParameter("cov_end", "DATE", coverage["end"]),
              bigquery.ScalarQueryParameter("cov_rows", "INT64", int(coverage["row_count"])),
              bigquery.ScalarQueryParameter("cov_filter", "STRING", str(coverage.get("filter") or "")[:4000]),
              bigquery.ScalarQueryParameter("cov_run", "STRING", str(coverage.get("run_id") or "")),
              bigquery.ScalarQueryParameter("cov_quality", "STRING", str(coverage.get("quality") or "exact")),
              bigquery.ScalarQueryParameter("cov_reasons", "STRING", "; ".join(coverage.get("reasons") or [])[:500])]
    return sql, params


def publish_read_window(table: str, client_slug: str, rows: list[dict], window_days: int, *,
                        report: str, run_id: str = "", filter_: str = "",
                        authoritative: bool = False, today: dt.date | None = None,
                        quality: str = "", reasons: list | None = None) -> dict:
    """Round 114 (Codex C01, C02). A windowed replacement that records what
    it read in the same transaction.

    rows present          the window is replaced and the ledger row written
                          together.
    no rows, authoritative the source answered completely and held nothing
                          (a well formed GA4 report with no rows): the window
                          is cleared and the ledger says it was read, so the
                          chart shows zeros that are true.
    no rows, not authoritative  nothing changes: the older rows AND their
                          older ledger row stand, so the page keeps showing
                          when those rows were really read. Nothing claims a
                          fresh read.

    Round 115: `quality` rides in the ledger row. "partial" (a flagged GA4
    report: sampled, thresholded, rolled into (other), restricted) publishes
    its real rows, and the reader treats a day or event it did not return
    as unknown instead of zero.

    Returns {published: bool, rows, start, end, empty}."""
    today = today or dt.date.today()
    start = (today - dt.timedelta(days=window_days)).isoformat()
    end = (today - dt.timedelta(days=1)).isoformat()
    if not rows and not authoritative:
        return {"published": False, "rows": 0, "start": start, "end": end, "empty": True}
    coverage = {"client_slug": client_slug, "report": report, "start": start, "end": end,
                "row_count": len(rows), "filter": with_replace(filter_, REPLACE_FROM), "run_id": run_id,
                "quality": quality or "exact", "reasons": list(reasons or [])}
    n = _publish(table, client_slug, rows, "client_slug = @slug AND date >= @start",
                 [bigquery.ScalarQueryParameter("slug", "STRING", client_slug),
                  bigquery.ScalarQueryParameter("start", "DATE", start)], coverage=coverage)
    return {"published": True, "rows": n, "start": start, "end": end, "empty": not rows}


def _expire_stage(stage: str, hours: int = 6, client: bigquery.Client | None = None) -> None:
    """An orphaned stage (a worker killed between load and publish, a
    drop that failed) expires on its own; nothing else ever drops a stage
    it did not create. Best effort: a warehouse without table metadata
    (the test fakes) simply skips it."""
    try:
        wh = client or bq()
        t = wh.get_table(stage)
        t.expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)
        wh.update_table(t, ["expires"])
    except Exception:  # noqa: BLE001
        pass


def replace_window(table: str, client_slug: str, rows: list[dict], window_days: int, *,
                   receipt: dict | None = None, authoritative: bool = False) -> int:
    """Idempotent per-client window replace.

    ABSENCE OF EVIDENCE NEVER DESTROYS EVIDENCE. An empty rows list returns
    without touching the table: a throttled or partial Meta response is not
    proof the client stopped running ads, and the delete-then-load pattern
    would otherwise erase the whole window on one bad pull. This mirrors the
    doctrine already applied to extract FAILURES (skip delete+load, keep
    yesterday's correct data); an empty SUCCESS is the same situation
    wearing a different hat. Callers log the empty case as WARN so it is
    visible in run_log instead of silent.

    A non empty replacement is staged and then published in one
    transaction (see _publish): the DELETE FROM the window runs only once
    the new rows are safely loaded.

    Round 124 (Codex's full circle build, L05 and F12). With `receipt`
    ({run_id, account, and optionally report, end, quality, reasons}) the
    publication writes its collection receipt into ingest_coverage in the
    same transaction: which client, which report, which days, which
    account, how many rows. A day no receipt covers was never collected,
    however fresh the table's latest row is, which is what lets the portal
    tell a missing middle day from a fresh table. An empty read publishes
    nothing (the rule above) and leaves a receipt that says so ("empty"),
    so a quiet account is not reported as a collection hole, and not as a
    complete one either.

    Round 131: `authoritative` (default False, so every caller that does not
    pass it is unchanged) is for a read the caller knows answered completely
    for every account it covers: the several accounts and campaign scope
    path of src/main.py. There an empty read is published as an
    authoritative empty snapshot: the window is cleared, and with `receipt`
    the ledger says in the same transaction that the days were read and
    held nothing. Otherwise a client that went from a whole account to some
    campaigns of it would keep the whole account's rows, other clients'
    campaigns included, wherever its scoped read comes back empty.
    """
    start = (dt.date.today() - dt.timedelta(days=window_days)).isoformat()
    if not rows:
        if authoritative:
            cov = None
            if receipt:
                said = dict(receipt)
                said.setdefault("reasons", ["every account answered and held no rows in these days; the earlier rows "
                                            "were cleared"])
                cov = _receipt_coverage(table, client_slug, start, 0, said, REPLACE_FROM)
            return _publish(table, client_slug, [], "client_slug = @slug AND date >= @start",
                            [bigquery.ScalarQueryParameter("slug", "STRING", client_slug),
                             bigquery.ScalarQueryParameter("start", "DATE", start)],
                            coverage=cov, authoritative=True)
        if receipt:
            _receipt_empty(table, client_slug, start, receipt)
        return 0
    return _publish(table, client_slug, rows, "client_slug = @slug AND date >= @start",
                    [bigquery.ScalarQueryParameter("slug", "STRING", client_slug),
                     bigquery.ScalarQueryParameter("start", "DATE", start)],
                    coverage=_receipt_coverage(table, client_slug, start, len(rows), receipt, REPLACE_FROM)
                    if receipt else None)


def replace_window_campaigns(table: str, client_slug: str, rows: list[dict], window_days: int,
                             campaign_ids, *, receipt: dict | None = None) -> int:
    """Round 152b: the window replace of SOME accounts of a client that reads
    several Microsoft Ads accounts, when another of its accounts could not be
    read this run. Only the rows of `campaign_ids` (the campaigns of the
    accounts that answered; Microsoft campaign ids are unique across
    accounts) are deleted and replaced, so the unread account's earlier rows
    stand. The receipt (quality "partial", its reasons naming the unread
    account) rides in the same transaction, so the portal never shows the
    days as complete. Every msads_* table carries campaign_id.

    Empty never deletes: no rows, or no campaign named, publishes nothing
    and writes an empty receipt. A staged row outside the named campaigns
    never enters the table (the INSERT carries the same predicate)."""
    ids = sorted({str(i) for i in (campaign_ids or ()) if str(i or "").strip()})
    start = (dt.date.today() - dt.timedelta(days=window_days)).isoformat()
    if not rows or not ids:
        if receipt:
            _receipt_empty(table, client_slug, start, receipt)
        return 0
    if "campaign_id" not in {f.name for f in SCHEMAS[table]}:
        raise ValueError(f"{table} has no campaign_id; a partial publication cannot be scoped")
    return _publish(table, client_slug, rows,
                    "client_slug = @slug AND date >= @start AND campaign_id IN UNNEST(@camps)",
                    [bigquery.ScalarQueryParameter("slug", "STRING", client_slug),
                     bigquery.ScalarQueryParameter("start", "DATE", start),
                     bigquery.ArrayQueryParameter("camps", "STRING", ids)],
                    coverage=_receipt_coverage(table, client_slug, start, len(rows), receipt, REPLACE_FROM)
                    if receipt else None)


def account_filter(account, events: str | None = None) -> str:
    """How a collection receipt names the account it read (the `filter`
    column: the read ran under that account). Round 125 (Codex F07): the
    GA4 overview events cube also names the events it asked for, after the
    account ("account:<property>|events:<a,b>"); the portal reads both
    parts (coverage.split_filter, ga4_overview)."""
    a = str(account or "").strip()
    out = f"account:{a}" if a else ""
    if events:
        out = (out + "|" if out else "") + f"events:{events}"
    return out


# Round 126 (Codex's round 125 review, R125-07): a receipt also says what its
# publication did to the client's rows, because the portal decides which
# publication governs a day from it (coverage.receipt_mode). "from": every
# row of the client from the first day on was deleted (DELETE date >= @start);
# "range": only the publication's own days (BETWEEN @start AND @end); "none":
# nothing was deleted (an empty or failed read keeps the older rows).
REPLACE_FROM, REPLACE_RANGE, REPLACE_NONE = "from", "range", "none"


def with_replace(filter_: str, mode: str) -> str:
    """`filter_` with "replace:<mode>" in it, once. It goes before any events
    part: a round 125 portal takes the last unprefixed part as the event list,
    so it still reads the right one while a ship rolls out."""
    if mode not in (REPLACE_FROM, REPLACE_RANGE, REPLACE_NONE):
        raise ValueError(f"unknown replacement mode {mode!r}")
    parts = [x for x in str(filter_ or "").split("|") if x and not x.startswith("replace:")]
    at = next((i for i, x in enumerate(parts) if x.startswith("events:")), len(parts))
    parts.insert(at, f"replace:{mode}")
    return "|".join(parts)


def record_failed(report: str, client_slug: str, window_days: int = 0, *, account: str = "", run_id: str = "",
                  why: str = "", start: str | None = None, end: str | None = None) -> None:
    """Round 125 (Codex F08): the receipt of a read that failed. Nothing was
    published and nothing deleted; the ledger says the report was tried over
    this window, under this account, and why it did not work, so a collector
    that never succeeds is in the ledger instead of invisible (the portal
    counts it as tried, never as read). Best effort: a missing receipt reads
    as a hole anyway, which is the safe side."""
    today = dt.date.today()
    s = start or (today - dt.timedelta(days=max(1, int(window_days or 1)))).isoformat()
    e = end or (today - dt.timedelta(days=1)).isoformat()
    try:
        record_coverage(report, client_slug, s, e, 0, filter_=with_replace(account_filter(account), REPLACE_NONE),
                        run_id=run_id, quality="failed", reasons=[str(why or "the read failed")[:300]])
    except Exception:  # noqa: BLE001
        pass


def _receipt_coverage(table: str, client_slug: str, start: str, n: int, receipt: dict, mode: str) -> dict:
    end = str(receipt.get("end") or (dt.date.today() - dt.timedelta(days=1)).isoformat())
    return {"client_slug": client_slug, "report": str(receipt.get("report") or table),
            "start": max(start, str(receipt.get("start") or start)), "end": end, "row_count": int(n),
            "filter": with_replace(account_filter(receipt.get("account")), mode),
            "run_id": str(receipt.get("run_id") or ""),
            "quality": str(receipt.get("quality") or "exact"), "reasons": list(receipt.get("reasons") or [])}


def _receipt_empty(table: str, client_slug: str, start: str, receipt: dict) -> None:
    """The receipt of a read that returned no rows: nothing was published,
    and the ledger says the days were read and came back empty. Best effort:
    a missing receipt reads as a hole, which is the safe side."""
    try:
        cov = _receipt_coverage(table, client_slug, start, 0, receipt, REPLACE_NONE)
        record_coverage(cov["report"], client_slug, cov["start"], cov["end"], 0, filter_=cov["filter"],
                        run_id=cov["run_id"], quality="empty",
                        reasons=["the source returned no rows; earlier rows kept"])
    except Exception:  # noqa: BLE001
        pass


def replace_all(table: str, client_slug: str, rows: list[dict], *, authoritative: bool = False) -> int:
    """Full per-client replace for tables WITHOUT a date column (lookup
    tables like meta_creatives). replace_window's windowed delete needs a
    date; this one replaces the client's rows wholesale, which is the right
    semantic for a mapping that is refreshed complete every run. Same
    rule: empty never deletes; the DELETE FROM the client's rows runs only
    after the replacement is staged. Round 131: `authoritative` (the several
    accounts and campaign scope path only, after every account answered)
    clears the client's rows on an empty read, as replace_window does."""
    if not rows:
        if authoritative:
            return _publish(table, client_slug, [], "client_slug = @slug",
                            [bigquery.ScalarQueryParameter("slug", "STRING", client_slug)], authoritative=True)
        return 0                      # same rule: empty never deletes
    return _publish(table, client_slug, rows, "client_slug = @slug",
                    [bigquery.ScalarQueryParameter("slug", "STRING", client_slug)])


def record_coverage(report: str, client_slug: str, start: str, end: str, row_count: int,
                    filter_: str = "", run_id: str = "", quality: str = "exact",
                    reasons: list | None = None) -> None:
    """Round 113 (Codex R08). Superseded in round 114 for the GA4 overview
    reports by publish_read_window, which writes the ledger row inside the
    publication's own transaction (Codex C01, C02). Kept for callers that
    record a read with no windowed publication; round 124 records an empty
    read's receipt through it (quality "empty"), round 125 a failed one
    ("failed", record_failed)."""
    errors = bq().insert_rows_json(
        f"{config.GCP_PROJECT}.{config.BQ_DATASET}.ingest_coverage",
        [{"client_slug": client_slug, "report": report, "start_date": start, "end_date": end,
          "row_count": int(row_count), "filter": filter_[:4000], "run_id": run_id,
          "published_at": dt.datetime.utcnow().isoformat() + "Z", "quality": quality or "exact",
          "quality_reasons": "; ".join(reasons or [])[:500]}])
    if errors:
        raise RuntimeError(f"coverage not recorded for {report}: {str(errors)[:200]}")


def log_run(run_id: str, platform: str, client_slug: str, report: str,
            row_count: int, status: str, message: str = "",
            sampled: bool = False, data_loss: bool = False) -> None:
    bq().insert_rows_json(
        f"{config.GCP_PROJECT}.{config.BQ_DATASET}.run_log",
        [{"ts": dt.datetime.utcnow().isoformat() + "Z", "run_id": run_id, "platform": platform,
          "client_slug": client_slug, "report": report, "row_count": row_count,
          "status": status, "message": message[:800],
          "sampled": bool(sampled), "data_loss": bool(data_loss)}],
    )


PORTAL_URL = os.environ.get("SEPT_PORTAL_URL", "https://reports.septembersconsulting.com").rstrip("/")


def _alert_text(text: str, client: dict | None = None) -> str:
    from . import notify

    # Round 122: one chat can carry many accounts (a tier 1 chat), so every
    # alert about a client starts with the client's name, after any emoji.
    name = str((client or {}).get("client_name") or "").strip()
    if name and not notify.plain(text).startswith(name):
        lead = re.match(r"(?::[a-z0-9_+-]+:\s*)*", text).group(0)
        text = f"{lead}{name}: {text[len(lead):]}"
    # Round 119: an alert says where the fix is. The Connections tab is where
    # a reconnect happens; the agency admin session opens it without a key.
    slug = str((client or {}).get("client_slug") or "")
    if slug:
        text = f"{text}\nFix it on Connections: {PORTAL_URL}/c/{slug}?tab=connections"
    return text


def slack_alert(text: str, client: dict | None = None) -> None:
    """Deprecated name, kept so call sites do not churn. Delivery is decided by
    src/notify.py, which fans out to whichever channels are configured and to
    whichever channel this client chose. Never raises."""
    from . import notify
    notify.send(_alert_text(text, client), client)


_PLATFORM_KEY = {"google_ads": "gads", "gads": "gads", "meta": "meta", "ga4": "ga4", "shopify": "shopify",
                 "microsoft_ads": "msads", "msads": "msads"}
_PLATFORM_LABEL = {"gads": "Google Ads", "meta": "Meta", "ga4": "Google Analytics", "shopify": "Shopify",
                   "msads": "Microsoft Ads"}


def connection_failed(client: dict, platform: str, exc: BaseException, report: str = "") -> bool:
    """Round 120 (circles audit, loop closer 2). True when exc is the
    connection failing rather than this read: the failure is written beside
    the client's connection (store.mark_auth), so the Connections tab says so
    instead of healthy, and the agency is told once, when it changes, not on
    every report of every run. The caller stops reading that platform for
    that client this run; every other report would fail the same way. Never
    raises."""
    try:
        from . import extract
        slug = str((client or {}).get("client_slug") or "")
        failed = extract.auth_failure_of(platform, slug, report, exc)
        key = _PLATFORM_KEY.get(platform)
        if failed is None or not key or not slug:
            return False
        was = str((client or {}).get(f"{key}_auth_failed_at") or "")
        since = str((client or {}).get(f"{key}_auth_failed_since") or "")
        if not was:
            # Round 123: this failure begins now; its start names its alert.
            since = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        try:
            from . import store
            store.mark_auth(slug, key, str(failed)[:400], since=since if not was else "")
        except Exception:  # noqa: BLE001 - the alert still goes
            pass
        client[f"{key}_auth_failed_at"] = client.get(f"{key}_auth_failed_at") or "this run"
        client[f"{key}_auth_failed_since"] = since
        if since:
            # Round 123 (Codex F01): through the outbox, offered on every
            # failing run, so a destination that missed it is tried again
            # and none gets it twice. A failure from before round 123 (no
            # start on record) was told then and is left alone.
            from . import notify
            name = str((client or {}).get("client_name") or slug)
            text = (f":rotating_light: {name}: the {_PLATFORM_LABEL[key]} sign in stopped working, so "
                    f"nothing new is being read. {getattr(failed, 'reason', '')} Reconnect it.\n{failed}")
            notify.offer(auth_event(slug, key, since), _alert_text(text, client), client, kind="connection")
        return True
    except Exception:  # noqa: BLE001 - alerting must never break a run
        return False


def auth_event(slug: str, key: str, since: str) -> str:
    """The outbox id of one sign in failure's alert."""
    from . import notify
    return "auth-" + notify.event_id(slug, key, since)


def connection_ok(client: dict, platform: str) -> None:
    """A read worked, so a sign in marked as failed works again. Only a
    change is written. Never raises."""
    try:
        key = _PLATFORM_KEY.get(platform)
        slug = str((client or {}).get("client_slug") or "")
        if key and slug and str((client or {}).get(f"{key}_auth_failed_at") or ""):
            since = str((client or {}).get(f"{key}_auth_failed_since") or "")
            from . import store
            store.mark_auth(slug, key, "")
            client[f"{key}_auth_failed_at"] = ""
            client[f"{key}_auth_failed_since"] = ""
            if since:
                # Round 123: whoever was told it stopped is told it works
                # again, in the same thread.
                from . import notify
                name = str((client or {}).get("client_name") or slug)
                parent = auth_event(slug, key, since)
                notify.offer(parent + "-ok", f":white_check_mark: {name}: the {_PLATFORM_LABEL[key]} sign in "
                             f"works again, so reading has resumed.", client, kind="recovery", reply_to=parent)
    except Exception:  # noqa: BLE001
        pass


def replace_date_range(table: str, client_slug: str, rows: list[dict],
                       start: str, end: str, *, receipt: dict | None = None,
                       client: bigquery.Client | None = None) -> int:
    """Round 23 (Shopify): idempotent per-client DATE RANGE replace.

    The pulled range is authoritative for its span -- the same
    discipline as the CSV import's declared range. The delete covers
    every source in the range so two writers can never double-count the
    same days; last authoritative writer wins, and the covers columns on
    the rows say exactly which span this publication speaks for. Empty
    never deletes, same as everywhere."""
    if not rows:
        if receipt:
            _receipt_empty(table, client_slug, start, dict(receipt, end=end))
        return 0
    return _publish(table, client_slug, rows,
                    "client_slug = @slug AND date BETWEEN @start AND @end",
                    [bigquery.ScalarQueryParameter("slug", "STRING", client_slug),
                     bigquery.ScalarQueryParameter("start", "DATE", start),
                     bigquery.ScalarQueryParameter("end", "DATE", end)],
                    coverage=_receipt_coverage(table, client_slug, start, len(rows), dict(receipt, end=end),
                                               REPLACE_RANGE)
                    if receipt else None, client=client)


def meta_daily_publication_rows(data, slug, receipt, run_id, primary_action):
    """One complete snapshot per account day, including genuinely empty days.

    Receipt and facts are in the SAME row/transaction. A later legacy table
    write cannot invalidate a zero certified against this immutable payload.
    Missing fields within a returned ad remain missing.
    """
    from zoneinfo import ZoneInfo
    if receipt.get("complete") is not True:
        raise ValueError("Daily extraction did not complete; publication refused.")
    start, end = (dt.date.fromisoformat(receipt[k]) for k in ("start", "end"))
    if not 0 <= (end-start).days < 366:
        raise ValueError("Daily publication must cover between 1 and 366 days.")
    if end >= dt.datetime.now(ZoneInfo(receipt["timezone"])).date():
        raise ValueError("Daily publication includes an incomplete account day.")
    if not receipt.get("account_id") or not receipt.get("currency") or not run_id or not primary_action:
        raise ValueError("Daily publication is missing account, currency, run or action identity.")
    if len(data) > 100000:
        raise ValueError("Daily publication exceeds the 100,000 ad-day budget.")
    days = {str(start+dt.timedelta(days=i)): [] for i in range((end-start).days+1)}
    seen = set()
    allowed = {"account_id", "ad_id", "ad_name", "campaign_id", "campaign_name", "adset_id", "adset_name",
               "date_start", "date_stop", "impressions", "spend", "actions"}
    for row in data:
        day, aid = row.get("date_start"), row.get("ad_id")
        if (not aid or str(row.get("account_id")) != str(receipt["account_id"])
                or day not in days or row.get("date_stop") != day or (day, aid) in seen):
            raise ValueError("Daily publication has an invalid identity, date or duplicate ad day.")
        seen.add((day, aid))
        days[day].append({k: v for k, v in row.items() if k in allowed})
    stamp = dt.datetime.now(dt.timezone.utc).isoformat()
    result = []
    for day, items in days.items():
        payload = json.dumps(items, allow_nan=False)
        if len(payload.encode()) > 4000000:
            raise ValueError("Daily publication exceeds the 4 MB per-day budget.")
        result.append(dict(date=day, client_slug=slug, account_id=str(receipt["account_id"]),
                           report_timezone=receipt["timezone"], currency=receipt["currency"],
                           run_id=run_id, published_at=stamp, primary_action=primary_action,
                           scope="impressions_gt_zero_daily_v1", payload=payload))
    return result


def publish_meta_daily(data, slug, receipt, run_id, primary_action):
    rows = meta_daily_publication_rows(data, slug, receipt, run_id, primary_action)
    # Empty API data still produces one certified empty snapshot per day.
    return _publish("meta_daily_publications", slug, rows,
                    "client_slug=@slug AND account_id=@account AND date BETWEEN @start AND @end",
                    [bigquery.ScalarQueryParameter("slug", "STRING", slug),
                     bigquery.ScalarQueryParameter("account", "STRING", receipt["account_id"]),
                     bigquery.ScalarQueryParameter("start", "DATE", receipt["start"]),
                     bigquery.ScalarQueryParameter("end", "DATE", receipt["end"])])
