"""Transforms: raw API payloads -> fixed-schema row dicts for BigQuery.

Direct port of the JS transforms that were functionally tested in the n8n
build, with the same guarantees:

  - Google int64-as-string metrics coerced to numbers, IDs kept as strings
  - micros divided to currency units
  - Meta nested actions/action_values flattened to named columns
  - GA4 YYYYMMDD dates reformatted to ISO
"""

from __future__ import annotations

import datetime as _dt
import math
import re
from typing import Any

_SNAKE_RE = re.compile(r"([a-z0-9])([A-Z])")
_NUM_RE = re.compile(r"^-?\d+(\.\d+)?$")


def _round_half_up(x: float) -> float:
    """JS Math.round semantics. Python's round() banker-rounds (152.5 -> 152),
    which would make currency values differ from the n8n build by a cent."""
    return math.floor(x + 0.5)


def _num(v: Any) -> float:
    if v is None or v == "":
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _snake(s: str) -> str:
    return _SNAKE_RE.sub(r"\1_\2", s).lower()


def _flatten(obj: dict, prefix: str = "") -> dict:
    out: dict[str, Any] = {}
    for k, v in (obj or {}).items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(_flatten(v, key))
        elif isinstance(v, list):
            out[key] = " | ".join(str(x) for x in v)
        else:
            out[key] = v
    return out


def _col_name(path: str) -> str:
    parts = path.split(".")
    if parts and parts[0] in ("metrics", "segments"):
        parts = parts[1:]
    return _snake("_".join(parts))


# ---------------------------------------------------------------- Google Ads

def gads_rows(results: list[dict], client_slug: str) -> list[dict]:
    """Flatten GoogleAdsRow objects. Returns superset dicts; the loader
    selects the columns each table's schema declares."""
    out = []
    for r in results:
        flat = _flatten(r)
        rec: dict[str, Any] = {"client_slug": client_slug}
        for path, val in flat.items():
            col = _col_name(path)
            if col.endswith("_micros"):
                col = col[: -len("_micros")]
                val = _round_half_up(_num(val) / 10_000) / 100
            elif (
                isinstance(val, str)
                and _NUM_RE.match(val)
                and not re.search(r"(^|_)id$", col)
                and col != "date"
            ):
                val = float(val)
            rec[col] = val
        out.append(rec)
    return out


def gads_catalog_rows(results: list[dict], client_slug: str, parts: list[str], now: str) -> list[dict]:
    """The conversion catalog as gads_conversion_catalog rows. A part the
    query did not read is None in every row (unknown); a part it read and
    Google left out is its default (no snippet, not an import, secondary),
    because the REST encoding omits default values."""
    from . import measurement
    out = []
    for r in results:
        ca = r.get("conversionAction") or {}
        if not ca.get("name"):
            continue
        snippets = ca.get("tagSnippets") or []
        sends = []
        for sn in snippets:
            for st in measurement.send_to_in(sn.get("eventSnippet") or ""):
                if st not in sends:
                    sends.append(st)
        ga4 = ca.get("googleAnalytics4Settings") or {}
        out.append({
            "client_slug": client_slug, "conversion_action_id": str(ca.get("id") or ""),
            "name": ca.get("name") or "", "category": ca.get("category") or "", "type": ca.get("type") or "",
            "status": ca.get("status") or "", "primary_for_goal": bool(ca.get("primaryForGoal", False)),
            "counting_type": ca.get("countingType") or "",
            "send_to": ",".join(sends) if "snippets" in parts else None,
            "ga4_event_name": (ga4.get("eventName") or "") if "ga4" in parts else None,
            "ga4_property_id": str(ga4.get("propertyId") or "") if "ga4" in parts else None,
            "synced_at": now,
        })
    return out


def gads_normalized(results: list[dict], client_slug: str) -> list[dict]:
    out = []
    for r in results:
        m = r.get("metrics", {}) or {}
        c = r.get("customer", {}) or {}
        camp = r.get("campaign", {}) or {}
        out.append({
            "date": (r.get("segments", {}) or {}).get("date", ""),
            "client_slug": client_slug,
            "platform": "google_ads",
            "account_id": str(c.get("id", "")),
            "account_name": c.get("descriptiveName", ""),
            "campaign_id": str(camp.get("id", "")),
            "campaign_name": camp.get("name", ""),
            "objective": camp.get("advertisingChannelType", ""),
            "impressions": _num(m.get("impressions")),
            "clicks": _num(m.get("clicks")),
            "spend": _round_half_up(_num(m.get("costMicros")) / 10_000) / 100,
            "conversions": _num(m.get("conversions")),
            "conversion_value": _num(m.get("conversionsValue")),
            # None when Google was not asked (the field left the v25 query on
            # 2026-09-10): absence is never invented as a zero.
            "video_views": _num(m["videoViews"]) if "videoViews" in m else None,
            "engagements": _num(m.get("engagements")),
            "currency": c.get("currencyCode", ""),
        })
    return out


# --------------------------------------------------------------------- Meta

_ACTION_KEYS = {
    "purchase": ["omni_purchase", "purchase", "offsite_conversion.fb_pixel_purchase"],
    "lead": ["lead", "offsite_conversion.fb_pixel_lead", "onsite_conversion.lead_grouped"],
    "atc": ["omni_add_to_cart", "add_to_cart", "offsite_conversion.fb_pixel_add_to_cart"],
    "ic": ["omni_initiated_checkout", "initiate_checkout", "offsite_conversion.fb_pixel_initiate_checkout"],
    "lpv": ["landing_page_view"],
    "engagement": ["post_engagement"],
    "video": ["video_view"],
}


def _action_map(arr) -> dict:
    return {a.get("action_type"): _num(a.get("value")) for a in (arr or [])}


def _pick(m: dict, keys: list[str]) -> float:
    for k in keys:
        if k in m:
            return m[k]
    return 0.0


def _primary_conversions(act: dict, primary_action: str) -> float:
    """The client's Meta result for one row. Round 420 (T417-3): a lead
    family result falls back to the rest of the lead family before
    purchases, so a Leads client whose account records
    offsite_conversion.fb_pixel_lead instead of "lead" never counts
    purchases. Any other result reads exactly as before."""
    return (_num(act.get(primary_action))
            or (_pick(act, _ACTION_KEYS["lead"]) if primary_action in _ACTION_KEYS["lead"] else 0.0)
            or _pick(act, _ACTION_KEYS["purchase"])
            or _pick(act, _ACTION_KEYS["lead"]))


def meta_enrich(r: dict, primary_action: str) -> dict:
    act = _action_map(r.get("actions"))
    val = _action_map(r.get("action_values"))
    thru_list = r.get("video_thruplay_watched_actions") or []
    thru = next(
        (_num(x.get("value")) for x in thru_list if x.get("action_type") == "video_view"),
        _num(thru_list[0].get("value")) if thru_list else 0.0,
    )
    return {
        "date": r.get("date_start", ""),
        "account_id": r.get("account_id", ""),
        "account_name": r.get("account_name", ""),
        "currency": r.get("account_currency", ""),
        "campaign_id": r.get("campaign_id", ""),
        "campaign_name": r.get("campaign_name", ""),
        "adset_id": r.get("adset_id", ""),
        "adset_name": r.get("adset_name", ""),
        "ad_id": r.get("ad_id", ""),
        "ad_name": r.get("ad_name", ""),
        "objective": r.get("objective", ""),
        "impressions": _num(r.get("impressions")),
        "reach": _num(r.get("reach")),
        "frequency": _num(r.get("frequency")),
        "spend": _num(r.get("spend")),
        "clicks": _num(r.get("clicks")),
        # inline_link_clicks is OMITTED by the Insights API when it is zero
        # (the same way actions are), so an absent field on a returned row
        # is a recorded zero, not missing evidence. Missing evidence is a
        # missing ROW (a day with no row), which the gallery's coverage
        # gate counts. The round 4j review proposed NULL here; that would
        # have turned every zero click day into "unavailable".
        "link_clicks": _num(r.get("inline_link_clicks")),
        "ctr": _num(r.get("ctr")),
        "cpc": _num(r.get("cpc")),
        "cpm": _num(r.get("cpm")),
        "landing_page_views": _pick(act, _ACTION_KEYS["lpv"]),
        "add_to_cart": _pick(act, _ACTION_KEYS["atc"]),
        "initiate_checkout": _pick(act, _ACTION_KEYS["ic"]),
        "leads": _pick(act, _ACTION_KEYS["lead"]),
        "purchases": _pick(act, _ACTION_KEYS["purchase"]),
        "purchase_value": _pick(val, _ACTION_KEYS["purchase"]),
        "post_engagement": _pick(act, _ACTION_KEYS["engagement"]),
        "video_views": _pick(act, _ACTION_KEYS["video"]),
        "thruplays": thru,
        "messaging_started": _num(act.get("onsite_conversion.messaging_conversation_started_7d")),
        "quality_ranking": r.get("quality_ranking", ""),
        "engagement_rate_ranking": r.get("engagement_rate_ranking", ""),
        "conversion_rate_ranking": r.get("conversion_rate_ranking", ""),
        "primary_conversions": _primary_conversions(act, primary_action),
        "primary_value": _num(val.get(primary_action)) or _pick(val, _ACTION_KEYS["purchase"]),
    }


def _video_metric(r: dict, field: str) -> float:
    """Pull one video checkpoint from its action-list shape. Meta wraps every
    video metric as [{"action_type": "video_view", "value": n}]; the video_view
    entry is the total, and a missing field is an honest zero."""
    arr = r.get(field) or []
    return next(
        (_num(x.get("value")) for x in arr if x.get("action_type") == "video_view"),
        _num(arr[0].get("value")) if arr else 0.0,
    )


def meta_video_rows(data: list[dict], client_slug: str) -> list[dict]:
    """Video retention checkpoints per (date, ad), from the SAME ads insights
    payload -- no extra API calls. Seven checkpoints (plays, 3s, ThruPlay,
    p25/50/75/95/100) are the entire survival curve Meta exposes for an ad;
    the dashboard's drop-zone read sums these counts over its window and
    recomputes rates from the sums (never from daily fragments). Rows with no
    video delivery at all are skipped so image ads do not pad the table."""
    out = []
    for r in data:
        plays = _video_metric(r, "video_play_actions")
        p25 = _video_metric(r, "video_p25_watched_actions")
        if plays <= 0 and p25 <= 0:
            continue
        act = _action_map(r.get("actions"))
        thru_list = r.get("video_thruplay_watched_actions") or []
        thru = next(
            (_num(x.get("value")) for x in thru_list
             if x.get("action_type") == "video_view"),
            _num(thru_list[0].get("value")) if thru_list else 0.0,
        )
        out.append({
            "date": r.get("date_start", ""),
            "client_slug": client_slug,
            "campaign_id": r.get("campaign_id", ""),
            "campaign_name": r.get("campaign_name", ""),
            "adset_id": r.get("adset_id", ""),
            "adset_name": r.get("adset_name", ""),
            "ad_id": r.get("ad_id", ""),
            "ad_name": r.get("ad_name", ""),
            "impressions": _num(r.get("impressions")),
            "plays": plays,
            "v3": _pick(act, _ACTION_KEYS["video"]),
            "thruplays": thru,
            "p25": p25,
            "p50": _video_metric(r, "video_p50_watched_actions"),
            "p75": _video_metric(r, "video_p75_watched_actions"),
            "p95": _video_metric(r, "video_p95_watched_actions"),
            "p100": _video_metric(r, "video_p100_watched_actions"),
            "avg_watch_s": _video_metric(r, "video_avg_time_watched_actions"),
        })
    return out


def meta_action_rows(data: list[dict], client_slug: str) -> list[dict]:
    """Every action type as its own row (long format), from the SAME campaign
    insights payload -- no extra API calls. This is what makes the result
    event a query-time choice instead of an extract-time bake: the dashboard
    can compute results/cost-per-result for ANY conversion action without a
    re-backfill, forever."""
    out = []
    for r in data:
        act = _action_map(r.get("actions"))
        val = _action_map(r.get("action_values"))
        for atype, n in act.items():
            if not atype or (not n and not val.get(atype)):
                continue
            out.append({
                "date": r.get("date_start", ""),
                "client_slug": client_slug,
                "campaign_id": r.get("campaign_id", ""),
                "campaign_name": r.get("campaign_name", ""),
                "adset_id": r.get("adset_id", ""),
                "adset_name": r.get("adset_name", ""),
                "ad_id": r.get("ad_id", ""),
                "ad_name": r.get("ad_name", ""),
                "action_type": atype,
                "actions": n,
                "value": val.get(atype, 0.0),
            })
    return out


def meta_pixel_rows(data: list[dict], client_slug: str, read_at: str) -> list[dict]:
    """Round 341 (Meta 3): one row per pixel (extract.meta_pixels' "pixel"
    rows). A pixel shared into several of the client's accounts is one pixel:
    the first account that listed it is kept, and its counts count as read
    when any account could read them."""
    out, seen = [], {}
    for r in data or []:
        if r.get("kind") != "pixel" or not r.get("pixel_id"):
            continue
        if r["pixel_id"] in seen:
            # Review R341-7: read through any account means read.
            if r.get("stats_access") == "ok":
                seen[r["pixel_id"]]["stats_access"] = "ok"
            continue
        seen[r["pixel_id"]] = row = {}
        out.append(row)
        row.update({"client_slug": client_slug, "account_id": str(r.get("account_id") or ""),
                    "pixel_id": str(r["pixel_id"]), "pixel_name": str(r.get("pixel_name") or ""),
                    "last_fired_time": str(r.get("last_fired_time") or ""),
                    "is_unavailable": str(r.get("is_unavailable") or ""),
                    "creation_time": str(r.get("creation_time") or ""),
                    "stats_access": str(r.get("stats_access") or ""), "read_at": read_at})
    return out


def meta_pixel_event_rows(data: list[dict], client_slug: str, since: str = "") -> list[dict]:
    """Round 341 (Meta 3): Meta's hourly event counts rolled into one row per
    UTC day, pixel, event and source (browser or server). The same pixel hour
    read through two accounts counts once. Days before `since` (an ISO date)
    are left out, so only the days the pull replaces are published; an hour
    with no readable date is left out, never guessed."""
    sums, acct, seen = {}, {}, set()
    for r in data or []:
        if r.get("kind") != "event":
            continue
        day = str(r.get("start_time") or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or (since and day < since):
            continue
        hour = (r.get("pixel_id"), r.get("start_time"), r.get("event"), r.get("source"))
        if hour in seen:
            continue
        seen.add(hour)
        key = (day, str(r.get("pixel_id") or ""), str(r.get("event") or ""), str(r.get("source") or ""))
        sums[key] = sums.get(key, 0.0) + _num(r.get("count"))
        acct.setdefault(key[1], str(r.get("account_id") or ""))
    return [{"date": d, "client_slug": client_slug, "account_id": acct.get(p, ""), "pixel_id": p,
             "event": e, "source": s, "count": n} for (d, p, e, s), n in sorted(sums.items())]


def _attribution_words(spec) -> str:
    """Meta's attribution_spec ([{event_type, window_days}]) as one short
    sorted string, "CLICK_THROUGH:7,VIEW_THROUGH:1"; empty when not set."""
    parts = []
    for x in spec if isinstance(spec, list) else []:
        if isinstance(x, dict) and x.get("event_type"):
            days = _num(x.get("window_days"))
            parts.append(f"{x['event_type']}:{int(days) if math.isfinite(days) else 0}")
    return ",".join(sorted(parts))


def _promoted_id(promoted, key: str) -> str:
    """Round 355: one id from an ad set's promoted_object as text: a string
    stripped, an int as its decimal text, anything else (absent, a bool, a
    float, a nested value) empty."""
    v = promoted.get(key) if isinstance(promoted, dict) else None
    if isinstance(v, bool):
        return ""
    if isinstance(v, int):
        return str(v)
    return v.strip() if isinstance(v, str) else ""


def meta_config_rows(data: list[dict], client_slug: str, read_at: str) -> tuple[list[dict], list[dict]]:
    """Round 343 (Meta 4a): (campaign rows, ad set rows) for meta_campaign_config
    and meta_adset_config from extract.meta_config. One row per id: an item
    read through two of the client's accounts is kept once."""
    camps, sets, seen = [], [], set()
    for r in data or []:
        key = (r.get("kind"), str((r.get("campaign_id") if r.get("kind") == "campaign" else r.get("id")) or ""))
        if not key[1] or key in seen:
            continue
        seen.add(key)
        if r.get("kind") == "campaign":
            camps.append({"client_slug": client_slug, "account_id": str(r.get("account_id") or ""),
                          "campaign_id": key[1], "campaign_name": str(r.get("campaign_name") or ""),
                          "effective_status": str(r.get("effective_status") or ""),
                          "objective": str(r.get("objective") or ""), "bid_strategy": str(r.get("bid_strategy") or ""),
                          "smart_promotion_type": str(r.get("smart_promotion_type") or ""),
                          "advantage_state": str(r.get("advantage_state") or ""), "read_at": read_at})
        elif r.get("kind") == "adset":
            learn = r.get("learning_stage_info") if isinstance(r.get("learning_stage_info"), dict) else {}
            promoted = r.get("promoted_object") if isinstance(r.get("promoted_object"), dict) else {}
            auto = ((r.get("targeting") or {}).get("targeting_automation") or {}) \
                if isinstance(r.get("targeting"), dict) else {}
            adv = auto.get("advantage_audience") if isinstance(auto, dict) else None
            sets.append({"client_slug": client_slug, "account_id": str(r.get("account_id") or ""),
                         "campaign_id": str(r.get("campaign_id") or ""), "adset_id": key[1],
                         "adset_name": str(r.get("name") or ""), "effective_status": str(r.get("effective_status") or ""),
                         "optimization_goal": str(r.get("optimization_goal") or ""),
                         "billing_event": str(r.get("billing_event") or ""),
                         "bid_strategy": str(r.get("bid_strategy") or ""),
                         "learning_status": str(learn.get("status") or ""),
                         "learning_conversions": _num(learn.get("conversions"))
                         if math.isfinite(_num(learn.get("conversions"))) else 0.0,
                         "attribution": _attribution_words(r.get("attribution_spec")),
                         "promoted_event": str(promoted.get("custom_event_type") or ""),
                         "advantage_audience": "" if adv is None else ("on" if str(adv) in ("1", "True", "true") else "off"),
                         "read_at": read_at,
                         # Round 355: which pixel and custom conversion the ad
                         # set optimizes for (MP01 and MS02 in the Meta audit).
                         "promoted_pixel_id": _promoted_id(promoted, "pixel_id"),
                         "promoted_custom_conversion_id": _promoted_id(promoted, "custom_conversion_id")})
    return camps, sets


def meta_placement_action_rows(data: list[dict], client_slug: str) -> list[dict]:
    """One row per (day, campaign, ad set, platform, position, action type):
    the whole `actions` list Meta returns for each placement row, so the
    portal can count any result event by placement. Absent actions are
    absent rows (the Insights API omits zero fields); nothing is invented."""
    return _meta_action_rows(data, client_slug, ("publisher_platform", "platform_position"))


def meta_age_gender_action_rows(data: list[dict], client_slug: str) -> list[dict]:
    """Round 346: every action per (day, ad set, age, gender) from the same
    rows as meta_age_gender (meta_age_gender_actions)."""
    return _meta_action_rows(data, client_slug, ("age", "gender"))


def meta_device_action_rows(data: list[dict], client_slug: str) -> list[dict]:
    """Round 346: every action per (day, ad set, impression device) from the
    same rows as meta_devices (meta_devices_actions)."""
    return _meta_action_rows(data, client_slug, ("impression_device",))


def _meta_action_rows(data: list[dict], client_slug: str, dims: tuple) -> list[dict]:
    """Round 346: one row per (day, campaign, ad set, breakdown slice, action
    type), shared by the placement, age and gender, and device action tables.
    An action without a type is skipped; a slice Meta does not name reads
    "unknown"; absent actions are absent rows."""
    out = []
    for r in data:
        for a in r.get("actions") or []:
            if not a.get("action_type"):
                continue
            out.append({
                "date": r.get("date_start", ""),
                "client_slug": client_slug,
                "campaign_id": r.get("campaign_id", ""),
                "campaign_name": r.get("campaign_name", ""),
                "adset_id": r.get("adset_id", ""),
                "adset_name": r.get("adset_name", ""),
                **{d: r.get(d, "unknown") for d in dims},
                "action_type": a["action_type"],
                "actions": _num(a.get("value")),
            })
    return out


def meta_placement_rows(data: list[dict], client_slug: str,
                        primary_action: str) -> list[dict]:
    """Placement breakdown rows, with the SAME primary-action resolution as
    every other Meta row (meta_enrich's chain) -- one definition of what a
    result is, everywhere."""
    return _meta_breakdown_rows(data, client_slug, primary_action,
                                ("publisher_platform", "platform_position"))


def meta_age_gender_rows(data: list[dict], client_slug: str, primary_action: str) -> list[dict]:
    """Round 339: age x gender rows per ad set and day (meta_age_gender)."""
    return _meta_breakdown_rows(data, client_slug, primary_action, ("age", "gender"))


def meta_device_rows(data: list[dict], client_slug: str, primary_action: str) -> list[dict]:
    """Round 339: impression device rows per ad set and day (meta_devices)."""
    return _meta_breakdown_rows(data, client_slug, primary_action, ("impression_device",))


def _meta_breakdown_rows(data: list[dict], client_slug: str, primary_action: str,
                         dims: tuple) -> list[dict]:
    """One row per (day, ad set, breakdown slice): the additive metrics and
    the result under the shared primary action chain. A slice Meta does not
    name reads "unknown"."""
    out = []
    for r in data:
        act = _action_map(r.get("actions"))
        out.append({
            "date": r.get("date_start", ""),
            "client_slug": client_slug,
            "account_id": r.get("account_id", ""),
            "campaign_id": r.get("campaign_id", ""),
            "campaign_name": r.get("campaign_name", ""),
            "adset_id": r.get("adset_id", ""),
            "adset_name": r.get("adset_name", ""),
            **{d: r.get(d, "unknown") for d in dims},
            "spend": _num(r.get("spend")),
            "impressions": _num(r.get("impressions")),
            "link_clicks": _num(r.get("inline_link_clicks")),
            "primary_conversions": _primary_conversions(act, primary_action),   # review T420-5
        })
    return out


def meta_rows(data: list[dict], client_slug: str, primary_action: str) -> list[dict]:
    out = []
    for r in data:
        e = meta_enrich(r, primary_action)
        e["client_slug"] = client_slug
        out.append(e)
    return out


def meta_normalized(data: list[dict], client_slug: str, primary_action: str) -> list[dict]:
    out = []
    for r in data:
        e = meta_enrich(r, primary_action)
        out.append({
            "date": e["date"],
            "client_slug": client_slug,
            "platform": "meta",
            "account_id": e["account_id"],
            "account_name": e["account_name"],
            "campaign_id": e["campaign_id"],
            "campaign_name": e["campaign_name"],
            "objective": e["objective"],
            "impressions": e["impressions"],
            "clicks": e["clicks"],
            "spend": e["spend"],
            "conversions": e["primary_conversions"],
            "conversion_value": e["primary_value"],
            "video_views": e["video_views"],
            "engagements": e["post_engagement"],
            "currency": e["currency"],
        })
    return out


# ---------------------------------------------------------------------- GA4

_GA4_DATE_RE = re.compile(r"^\d{8}$")


def ga4_rows(body: dict, client_slug: str) -> tuple[list[dict], bool, bool]:
    """Zip GA4 parallel header/value arrays into row dicts.

    Returns (rows, sampled, data_loss).

    Both flags live only in the API response. Once a run finishes without
    recording them they cannot be recovered -- you would have to re-query the
    same window and hope GA4 answers identically, which for thresholding it
    will not. So they are captured here and persisted per report, not inferred
    later:

      sampled    metadata.samplingMetadatas is present -> the query was sampled.
      data_loss  metadata.dataLossFromOtherRow -> dimension combinations were
                 rolled into '(other)' in the aggregate table. This is not
                 the separate subjectToThresholding flag. Coverage publication
                 checks both flags in main._ga4_report_complete.
    """
    dim_headers = [h["name"] for h in body.get("dimensionHeaders", [])]
    met_headers = [h["name"] for h in body.get("metricHeaders", [])]
    meta = body.get("metadata") or {}
    sampled = bool(meta.get("samplingMetadatas"))
    data_loss = bool(meta.get("dataLossFromOtherRow"))

    rows = []
    for r in body.get("rows", []):
        rec: dict[str, Any] = {"client_slug": client_slug}
        for i, d in enumerate(r.get("dimensionValues", [])):
            v = d.get("value", "")
            if dim_headers[i] == "date" and _GA4_DATE_RE.match(v):
                v = f"{v[0:4]}-{v[4:6]}-{v[6:8]}"
            rec[dim_headers[i]] = v
        for i, m in enumerate(r.get("metricValues", [])):
            rec[met_headers[i]] = _num(m.get("value"))
        rows.append(rec)
    return rows, sampled, data_loss


def stamp_ga4_flags(rows: list[dict], body: dict) -> list[dict]:
    """Round 158: GA4's response flags written onto every row of a report
    whose table is read without the run log (items_attribution,
    purchases_check), so the page can say a breakdown had rows rolled into
    (other), was subject to thresholding or was sampled, and which optional
    dimensions GA4 refused."""
    meta = (body or {}).get("metadata") or {}
    flags = {"data_loss_other_row": bool(meta.get("dataLossFromOtherRow")),
             "subject_to_thresholding": bool(meta.get("subjectToThresholding")),
             "sampled": bool(meta.get("samplingMetadatas")),
             "dropped_dimensions": ",".join(meta.get("septDroppedDimensions") or [])}
    for r in rows:
        r.update(flags)
    return rows


# ------------------------------------------------------------------ Shopify
def _shopify_refunded(o: dict) -> float:
    """The one refund rule every Shopify table uses: successful refund or
    void transactions on the order's refunds, summed. A transaction with no
    status counts as successful; an unreadable amount counts as nothing."""
    refunded = 0.0
    for refund in o.get("refunds") or []:
        for t in refund.get("transactions") or []:
            if str(t.get("kind") or "") in ("refund", "void") and \
                    str(t.get("status") or "success") == "success":
                try:
                    refunded += float(t.get("amount") or 0)
                except (TypeError, ValueError):
                    pass
    return refunded


def shopify_daily(orders: list[dict], slug: str, covers_from: str,
                  covers_to: str, run_id: str) -> list[dict]:
    """Shopify orders -> the crm_conversions daily shape.

    Round 23. The v5 contract verbatim: net revenue is orders LESS
    recorded refunds, counted once, by the order's own created date.
    Test orders are dropped. A day inside the pulled range with no
    orders is a REAL zero only through the declared covers range --
    exactly the CSV import's own coverage rule, because these rows land
    in the same table under the same discipline."""
    days: dict[str, dict] = {}
    for o in orders or []:
        if o.get("test"):
            continue
        created = str(o.get("created_at") or "")[:10]
        if not created or created < covers_from or created > covers_to:
            continue
        try:
            gross = float(o.get("total_price") or 0)
        except (TypeError, ValueError):
            gross = 0.0
        refunded = _shopify_refunded(o)
        held = days.setdefault(created, {"count": 0.0, "value": 0.0})
        held["count"] += 1.0
        held["value"] += gross - refunded
    return [{"date": d, "client_slug": slug, "count": v["count"],
             "value": round(v["value"], 2), "campaign_name": "",
             "campaign_id": "", "source": "shopify",
             "label": "Shopify orders",
             "imported_at": _dt.datetime.utcnow().isoformat() + "Z",
             "covers_from": covers_from, "covers_to": covers_to,
             "file_hash": f"shopify-{run_id}"[:64]}
            for d, v in sorted(days.items())]


# Round 182: Shopify order detail (contract of Oct 9 2026). Two tables,
# shopify_orders (one row per order) and shopify_order_lines (one row per
# line item), kept by exactly shopify_daily's rules: test orders dropped,
# the order's own created date (store local, created_at[:10]) inside the
# covers range. Nothing about a person is ever read into a row: no
# customer, email, phone, name, address, zip, browser_ip, note or token.
_SHOPIFY_CHANNELS = {"web": "Online Store", "pos": "Point of Sale",
                     "shopify_draft_order": "Draft orders",
                     "iphone": "Shopify app", "android": "Shopify app"}
_SHOPIFY_FINANCIAL = {"paid": "Paid", "pending": "Pending",
                      "partially_paid": "Partially paid", "refunded": "Refunded",
                      "partially_refunded": "Partially refunded",
                      "authorized": "Authorized", "voided": "Voided"}
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
             "Saturday", "Sunday")
_SHOP_NOT_SET = "(not set)"


def _shop_num(v) -> float:
    """A Shopify number, or 0.0 for anything unreadable. Never raises."""
    try:
        f = float(v if v not in (None, "") else 0)
    except (TypeError, ValueError):
        return 0.0
    return f if math.isfinite(f) else 0.0


def _shop_str(v) -> str:
    return "" if v is None else str(v).strip()


def _shop_kept(orders, covers_from: str, covers_to: str):
    """(order, date) for every order shopify_daily would count."""
    for o in orders or []:
        if not isinstance(o, dict) or o.get("test"):
            continue
        created = str(o.get("created_at") or "")[:10]
        if not created or created < covers_from or created > covers_to:
            continue
        yield o, created


def _shop_hour_weekday(created_at: str, date: str) -> tuple[str, str]:
    """The store's own clock: Shopify returns created_at with the store's
    offset, so the hour is read as written, never moved to UTC."""
    hour, weekday = _SHOP_NOT_SET, _SHOP_NOT_SET
    hh = created_at[11:13]
    if len(created_at) >= 13 and created_at[10] in "T " and hh.isdigit() and int(hh) < 24:
        hour = f"{int(hh):02d}:00"
    try:
        weekday = _WEEKDAYS[_dt.date.fromisoformat(date).weekday()]
    except ValueError:
        pass
    return hour, weekday


def _shop_utm(landing_site) -> dict:
    """utm_source, utm_medium and utm_campaign from the landing page's query
    string, decoded, trimmed and lowercased; "(not set)" when absent."""
    from urllib.parse import parse_qs, urlsplit
    out = {"utm_source": _SHOP_NOT_SET, "utm_medium": _SHOP_NOT_SET, "utm_campaign": _SHOP_NOT_SET}
    text = _shop_str(landing_site)
    if "?" not in text:
        return out
    try:
        query = parse_qs(urlsplit(text).query or text.split("?", 1)[1].split("#", 1)[0])
    except ValueError:
        return out
    for key in out:
        vals = [v.strip().lower() for v in query.get(key) or [] if v and v.strip()]
        if vals:
            out[key] = vals[0]
    return out


def _shop_line_money(line: dict) -> tuple[float, float, float]:
    """(quantity, price times quantity, discount allocations) for one line."""
    qty = _shop_num(line.get("quantity"))
    sales = _shop_num(line.get("price")) * qty
    disc = 0.0
    for a in line.get("discount_allocations") or []:
        if isinstance(a, dict):
            disc += _shop_num(a.get("amount"))
    return qty, sales, disc


def _shop_lines(o: dict) -> list[dict]:
    return [li for li in (o.get("line_items") or []) if isinstance(li, dict)]


def shopify_orders_detail(orders: list[dict], slug: str, covers_from: str,
                          covers_to: str) -> list[dict]:
    """Shopify orders -> the shopify_orders table, one row per kept order.

    Money follows the contract: gross sales is line price times quantity,
    net sales is gross less discounts less returns (the same refund rule as
    shopify_daily), total sales is net plus shipping plus taxes. Every
    amount is rounded to 2 places and an unreadable one is 0.0."""
    imported_at = _dt.datetime.utcnow().isoformat() + "Z"
    rows = []
    for o, date in _shop_kept(orders, covers_from, covers_to):
        created_at = str(o.get("created_at") or "")
        hour, weekday = _shop_hour_weekday(created_at, date)
        source = _shop_str(o.get("source_name"))
        status = _shop_str(o.get("financial_status"))
        confirmed = o.get("confirmed")
        confirmed = confirmed is True or _shop_str(confirmed).lower() == "true"
        items = gross = 0.0
        for li in _shop_lines(o):
            qty, sales, _disc = _shop_line_money(li)
            items += qty
            gross += sales
        shipping_set = o.get("total_shipping_price_set")
        shop_money = shipping_set.get("shop_money") if isinstance(shipping_set, dict) else None
        shipping = _shop_num(shop_money.get("amount")) if isinstance(shop_money, dict) else 0.0
        gross = round(gross, 2)
        discounts = round(_shop_num(o.get("total_discounts")), 2)
        returns = round(_shopify_refunded(o), 2)
        net = round(gross - discounts - returns, 2)
        shipping = round(shipping, 2)
        taxes = round(_shop_num(o.get("total_tax")), 2)
        row = {"date": date, "client_slug": slug,
               "order_id": _shop_str(o.get("id")), "order_name": _shop_str(o.get("name")),
               "order_hour": hour, "order_weekday": weekday,
               "sales_channel": _SHOPIFY_CHANNELS.get(source.lower(), source) if source else _SHOP_NOT_SET,
               "financial_status": _SHOPIFY_FINANCIAL.get(status.lower(), status) if status else _SHOP_NOT_SET,
               "confirmed": "Confirmed" if confirmed else "Not confirmed",
               "fully_paid": "Fully paid" if status.lower() == "paid" else "Not fully paid",
               "currency": _shop_str(o.get("currency")),
               "orders": 1.0, "items": round(items, 2), "gross_sales": gross,
               "discounts": discounts, "returns": returns, "net_sales": net,
               "shipping": shipping, "taxes": taxes,
               "total_sales": round(net + shipping + taxes, 2),
               "covers_from": covers_from, "covers_to": covers_to,
               "imported_at": imported_at}
        row.update(_shop_utm(o.get("landing_site")))
        rows.append(row)
    return rows


def shopify_order_lines(orders: list[dict], slug: str, covers_from: str,
                        covers_to: str) -> list[dict]:
    """Shopify orders -> the shopify_order_lines table, one row per line
    item of an order shopify_orders_detail keeps."""
    imported_at = _dt.datetime.utcnow().isoformat() + "Z"
    rows = []
    for o, date in _shop_kept(orders, covers_from, covers_to):
        for li in _shop_lines(o):
            qty, sales, disc = _shop_line_money(li)
            rows.append({"date": date, "client_slug": slug,
                         "order_id": _shop_str(o.get("id")), "line_id": _shop_str(li.get("id")),
                         "product_id": _shop_str(li.get("product_id")),
                         "product_title": _shop_str(li.get("title")) or _SHOP_NOT_SET,
                         "variant_title": _shop_str(li.get("variant_title")),
                         "sku": _shop_str(li.get("sku")), "vendor": _shop_str(li.get("vendor")),
                         "items_sold": round(qty, 2), "line_sales": round(sales, 2),
                         "line_discounts": round(disc, 2),
                         "currency": _shop_str(o.get("currency")),
                         "covers_from": covers_from, "covers_to": covers_to,
                         "imported_at": imported_at})
    return rows
