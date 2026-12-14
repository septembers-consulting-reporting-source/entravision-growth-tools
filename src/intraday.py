"""Today so far, hourly (round 111).

Jefe's request, recorded in the resources verdicts: "hourly for today's rows
only, full backfill stays 4 times a day". The reason is Signal Watch. The
Example Nonprofit blackout (Qualified Signup and the Meta custom conversion at zero
from Sep 9 while Meta kept spending) was found days later; with an hourly
read of today it is an alert the same afternoon.

What this is NOT: a complete Today. The platforms still lag and restate, so
the daily tables keep ending yesterday, the four daily pulls keep their
clocks, and nothing here writes into a daily table. These rows live in their
own table, carry the moment they were read (as_of), and every screen that
shows them says "so far today, as of" that moment.

One table, three writers, each scoped to its own platform's slice of today:

  intraday_today  (date, client_slug, platform, kind, campaign_id,
                   campaign_name, event, spend, impressions, clicks,
                   conversions, as_of, run_id)

  kind "delivery"  one row per campaign: spend, impressions, clicks and the
                   platform's own conversion count so far today
  kind "goal"      one row per conversion action (Google), action type
                   (Meta) or event name (GA4) with its count so far today

The same two loader rules as everywhere: an empty pull never deletes, and
the replacement is staged before the old slice is removed (_publish).
"""
from __future__ import annotations

import datetime as dt
import json

import requests

from . import accounts, auth, config, extract

TABLE = "intraday_today"
PLATFORMS = ("gads", "meta", "ga4", "msads")


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _row(slug, day, platform, kind, as_of, run_id, **kw) -> dict:
    return dict({"date": day, "client_slug": slug, "platform": platform, "kind": kind,
                 "campaign_id": "", "campaign_name": "", "event": "", "spend": 0.0,
                 "impressions": 0.0, "clicks": 0.0, "conversions": 0.0,
                 "as_of": as_of, "run_id": run_id}, **kw)


# ------------------------------------------------------------------ Google

GADS_DELIVERY = ("SELECT segments.date, campaign.id, campaign.name, metrics.cost_micros, "
                 "metrics.impressions, metrics.clicks, metrics.conversions "
                 "FROM campaign WHERE segments.date DURING TODAY AND metrics.impressions > 0")
GADS_GOALS = ("SELECT segments.date, segments.conversion_action_name, metrics.conversions "
              "FROM campaign WHERE segments.date DURING TODAY AND metrics.conversions > 0")


def _gads(client: dict, query: str, report: str) -> list[dict]:
    customer_id = str(client["gads_customer_id"]).replace("-", "")
    url = (f"https://googleads.googleapis.com/{config.GADS_API_VERSION}"
           f"/customers/{customer_id}/googleAds:searchStream")
    # Round 130: a view scoped to some campaigns reads only them.
    query = query + accounts.gaql_filter(client)
    body = extract._backoff_request(
        lambda: requests.post(url, headers=auth.google_ads_headers(client),
                              json={"query": query}, timeout=60),
        "google_ads", client["client_slug"], report)
    out = []
    for chunk in (body if isinstance(body, list) else [body]):
        out.extend(chunk.get("results", []))
    return out


def gads_rows(delivery: list, goals: list, slug: str, as_of: str, run_id: str) -> list[dict]:
    """Google's own DURING TODAY is the account's date, which is the date
    each row carries back; the rows are keyed by it, not the server's."""
    rows = []
    for r in delivery or []:
        c, m, s = r.get("campaign") or {}, r.get("metrics") or {}, r.get("segments") or {}
        rows.append(_row(slug, s.get("date"), "gads", "delivery", as_of, run_id,
                         campaign_id=str(c.get("id") or ""), campaign_name=c.get("name") or "",
                         spend=round(_f(m.get("costMicros")) / 1_000_000, 2),
                         impressions=_f(m.get("impressions")), clicks=_f(m.get("clicks")),
                         conversions=_f(m.get("conversions"))))
    per = {}
    for r in goals or []:
        s, m = r.get("segments") or {}, r.get("metrics") or {}
        key = (s.get("date"), s.get("conversionActionName") or "")
        per[key] = per.get(key, 0.0) + _f(m.get("conversions"))
    for (day, name), n in per.items():
        rows.append(_row(slug, day, "gads", "goal", as_of, run_id, event=name, conversions=n))
    return [r for r in rows if r["date"]]


# ------------------------------------------------------------------ Meta

def meta_today(client: dict) -> tuple[str, list[dict]]:
    """(account date, campaign rows) for date_preset=today, which Meta
    resolves on the account's own timezone."""
    acct = str(client["meta_ad_account_id"]).replace("act_", "").replace("-", "")
    token = auth.meta_token(client)
    params = {"level": "campaign", "date_preset": "today", "limit": "500",
              "fields": "date_start,campaign_id,campaign_name,spend,impressions,"
                        "inline_link_clicks,actions",
              "action_attribution_windows": json.dumps(config.META_ATTRIBUTION_WINDOWS)}
    scoped = accounts.meta_filtering(None, client)  # round 130: some campaigns only
    if scoped:
        params["filtering"] = scoped
    url = f"https://graph.facebook.com/{config.META_API_VERSION}/act_{acct}/insights"
    data, next_url, next_params = [], url, params
    for _ in range(10):
        body = extract._backoff_request(
            lambda u=next_url, p=next_params: requests.get(
                u, params=p, headers={"Authorization": f"Bearer {token}"}, timeout=60),
            "meta", client["client_slug"], "intraday")
        data.extend(body.get("data") or [])
        nxt = (body.get("paging") or {}).get("next")
        if not nxt:
            break
        next_url, next_params = nxt, None
    else:
        raise ValueError("Meta intraday exceeded 10 pages; nothing was replaced.")
    day = next((r.get("date_start") for r in data if r.get("date_start")), "")
    return day, data


LEAD_FAMILY_EVENT = "lead_family"   # round 442: not a Meta action type


def meta_rows(data: list, slug: str, primary: str, as_of: str, run_id: str) -> list[dict]:
    """Round 442 (T420-6): today's Meta result counts the way the nightly
    pull counts it (src/transform._primary_conversions, src/main's default
    omni_purchase), so a Leads client whose account records
    offsite_conversion.fb_pixel_lead instead of "lead" is not zero today
    and whole tomorrow. The event keeps the client's own name for it.

    Review R442-1: for a lead family result, one more goal row, event
    LEAD_FAMILY_EVENT, carries the lead family count picked campaign by
    campaign (the result's own name first, then the rest of the family, the
    first one present), so the watch never mixes names across campaigns and
    never counts purchases as leads. Blackout and silence checks read goal
    rows, never the delivery row's conversions (review R442-4)."""
    from .transform import _primary_conversions, _ACTION_KEYS
    primary = primary or "omni_purchase"
    family = _ACTION_KEYS["lead"]
    order = [primary] + [k for k in family if k != primary] if primary in family else []
    rows, goals, picked = [], {}, {}
    for r in data or []:
        acts = {a.get("action_type"): _f(a.get("value")) for a in (r.get("actions") or [])
                if isinstance(a, dict)}
        rows.append(_row(slug, r.get("date_start"), "meta", "delivery", as_of, run_id,
                         campaign_id=str(r.get("campaign_id") or ""),
                         campaign_name=r.get("campaign_name") or "",
                         spend=_f(r.get("spend")), impressions=_f(r.get("impressions")),
                         clicks=_f(r.get("inline_link_clicks")),
                         conversions=_primary_conversions(acts, primary), event=primary))
        for k, v in acts.items():
            if k:
                key = (r.get("date_start"), k)
                goals[key] = goals.get(key, 0.0) + v
        here = next((k for k in order if k in acts), None)
        if here is not None:
            picked[r.get("date_start")] = picked.get(r.get("date_start"), 0.0) + acts[here]
    for (day, name), n in goals.items():
        rows.append(_row(slug, day, "meta", "goal", as_of, run_id, event=name, conversions=n))
    for day, n in picked.items():
        rows.append(_row(slug, day, "meta", "goal", as_of, run_id, event=LEAD_FAMILY_EVENT, conversions=n))
    return [r for r in rows if r["date"]]



# ------------------------------------------------------------------ Microsoft Ads
#
# Round 149: Google's DURING TODAY has no Microsoft twin, so "today" is the
# account's own date (its TimeZoneType mapped to IANA, src/msads_api.py),
# asked for as a custom one day range with ReportTimeZone set to the same
# zone. Microsoft's clicks lag up to two hours and conversions three, the
# same caveat every "so far today" screen already prints.
#   https://learn.microsoft.com/en-us/advertising/guides/reports?view=bingads-13

MSADS_DELIVERY = {"type": "CampaignPerformanceReportRequest",
                  "columns": ["TimePeriod", "CampaignId", "CampaignName", "Spend", "Impressions", "Clicks",
                              "ConversionsQualified"]}
MSADS_GOALS = {"type": "ConversionPerformanceReportRequest",
               "columns": ["TimePeriod", "Goal", "ConversionsQualified"]}


def msads_today(client: dict, now: dt.datetime | None = None) -> tuple[str, list, list]:
    """(account date, delivery rows, goal rows) for the account's today."""
    from . import msads_api as M
    cache: dict = {}
    zone = str(client.get("msads_time_zone") or "")
    if not zone:
        ctx = extract._ms_call(client, "intraday", lambda: extract.msads_context(client, cache))
        zone = extract._ms_call(client, "intraday", lambda: M.get_account(ctx["token"], ctx["provider"],
                                                                           ctx["account_id"])["time_zone"])
    day = M.account_today(zone, now)
    delivery = extract.msads_rows(client, "intraday", day, day, cache=cache, time_zone=zone, spec=MSADS_DELIVERY)
    goals = extract.msads_rows(client, "intraday_goals", day, day, cache=cache, time_zone=zone, spec=MSADS_GOALS)
    return day.isoformat(), delivery, goals


def msads_rows(delivery: list, goals: list, slug: str, as_of: str, run_id: str) -> list[dict]:
    """intraday_today rows, platform "msads", the shape gads_rows writes."""
    from . import msads_api as M
    rows = []
    for r in delivery or []:
        imps = M.integer(r.get("Impressions")) or 0
        if imps <= 0:
            continue   # Google's delivery read keeps impressions > 0
        spend = M.money(r.get("Spend"))
        rows.append(_row(slug, M.iso_date(r.get("TimePeriod")), "msads", "delivery", as_of, run_id,
                         campaign_id=M.digits(r.get("CampaignId")), campaign_name=r.get("CampaignName") or "",
                         spend=float(spend) if spend is not None else 0.0, impressions=float(imps),
                         clicks=float(M.integer(r.get("Clicks")) or 0),
                         conversions=float(M.number(r.get("ConversionsQualified")) or 0)))
    per = {}
    for r in goals or []:
        n = M.number(r.get("ConversionsQualified")) or 0.0
        if n <= 0:
            continue
        key = (M.iso_date(r.get("TimePeriod")), r.get("Goal") or "")
        per[key] = per.get(key, 0.0) + n
    for (day, name), n in per.items():
        rows.append(_row(slug, day, "msads", "goal", as_of, run_id, event=name, conversions=n))
    return [r for r in rows if r["date"]]

# ------------------------------------------------------------------ GA4

def ga4_today(client: dict) -> dict:
    prop = str(client["ga4_property_id"]).strip()
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{prop}:runReport"
    body = {"dateRanges": [{"startDate": "today", "endDate": "today"}],
            "dimensions": [{"name": "date"}, {"name": "eventName"}],
            "metrics": [{"name": "eventCount"}], "limit": 10000, "keepEmptyRows": False}
    got = extract._backoff_request(
        lambda: requests.post(url, headers={"Authorization": f"Bearer {auth.ga4_access_token(client)}",
                                            "Content-Type": "application/json"},
                              json=body, timeout=60),
        "ga4", client["client_slug"], "intraday")
    # Round 112 (Codex): one day of event names is small, but a response that
    # holds fewer rows than GA4 says exist is incomplete and is refused, so a
    # cut off read can never publish as today's complete count.
    total = int((got or {}).get("rowCount") or 0)
    if total > len((got or {}).get("rows") or []):
        raise ValueError(f"GA4 intraday returned {len(got.get('rows') or [])} of {total} rows; "
                         f"nothing was replaced")
    return got


def ga4_rows(body: dict, slug: str, as_of: str, run_id: str) -> list[dict]:
    rows = []
    for r in (body or {}).get("rows") or []:
        dims = [d.get("value") for d in r.get("dimensionValues") or []]
        mets = [m.get("value") for m in r.get("metricValues") or []]
        if len(dims) < 2 or not mets or not dims[0] or len(dims[0]) != 8:
            continue
        day = f"{dims[0][:4]}-{dims[0][4:6]}-{dims[0][6:]}"
        rows.append(_row(slug, day, "ga4", "goal", as_of, run_id, event=dims[1] or "",
                         conversions=_f(mets[0])))
    return rows


# ------------------------------------------------------------------ run

def publish(load_bq, slug: str, platform: str, rows: list[dict]) -> int:
    """This platform's slice of the account's today, nothing else. One date
    per pull; a pull that straddles midnight is refused rather than split."""
    if not rows:
        return 0
    days = {r["date"] for r in rows}
    if len(days) != 1:
        raise ValueError(f"intraday {platform}: rows span {sorted(days)}; nothing was replaced")
    day = days.pop()
    dt.date.fromisoformat(day)
    from google.cloud import bigquery
    return load_bq._publish(TABLE, slug, rows,
                            "client_slug = @slug AND platform = @plat AND date = @day",
                            [bigquery.ScalarQueryParameter("slug", "STRING", slug),
                             bigquery.ScalarQueryParameter("plat", "STRING", platform),
                             bigquery.ScalarQueryParameter("day", "DATE", day)])


def run(platform: str, clients: list[dict], run_id: str, load_bq, registry) -> list[str]:
    if platform not in PLATFORMS:
        return [f"intraday/{platform}: not an intraday platform"]
    as_of = dt.datetime.now(dt.timezone.utc).isoformat()
    lines = []
    if platform == "msads":
        # Round 149: the Microsoft Ads clients (an enabled msads block that
        # names an account); everyone else is skipped, as for Google.
        from . import msads_api
        chosen = msads_api.clients(clients)
    else:
        chosen = registry.for_platform(clients, platform)
    for c in chosen:
        slug = c["client_slug"]
        # Round 692 (B590-1, circles audit Oct 31, data loop break 5): the
        # account view being read when a read fails, so a client that reads
        # accounts beside its main one is marked when the MAIN account's sign
        # in fails, as the daily read marks it.
        reading: dict = {}
        try:
            if platform == "msads":
                if c.get("msads_accounts"):
                    # Round 152b: several accounts, Google's rule here: every
                    # account is read on its own day, then the rows are
                    # published once; any account that fails leaves this
                    # morning's rows as they were.
                    rows = []
                    for v in accounts.views(c, "msads"):
                        reading["view"] = v
                        _day, delivery, goals = msads_today(v)
                        rows += msads_rows(delivery, goals, slug, as_of, run_id)
                else:
                    _day, delivery, goals = msads_today(c)
                    rows = msads_rows(delivery, goals, slug, as_of, run_id)
            elif platform in accounts.PLATFORMS and accounts.several(c, platform):
                # Round 130: several accounts, or some campaigns of one. Every
                # account is read, then the rows are published once: any
                # account that fails leaves this morning's rows as they were.
                rows = []
                for v in accounts.views(c, platform):
                    reading["view"] = v
                    if platform == "gads":
                        rows += gads_rows(_gads(v, GADS_DELIVERY, "intraday"),
                                          _gads(v, GADS_GOALS, "intraday_goals"), slug, as_of, run_id)
                    else:
                        rows += meta_rows(meta_today(v)[1], slug, c.get("meta_primary_action") or "", as_of, run_id)
            elif platform == "gads":
                rows = gads_rows(_gads(c, GADS_DELIVERY, "intraday"),
                                 _gads(c, GADS_GOALS, "intraday_goals"), slug, as_of, run_id)
            elif platform == "meta":
                _day, data = meta_today(c)
                rows = meta_rows(data, slug, c.get("meta_primary_action") or "", as_of, run_id)
            else:
                rows = ga4_rows(ga4_today(c), slug, as_of, run_id)
            reading.clear()
            n = publish(load_bq, slug, platform, rows)
            # Round 590 (circles audit Oct 24, rank 1): a read that worked
            # says the sign in works, as the daily read does. Round 692: with
            # accounts beside the main one, the rows are published only when
            # every account was read, so the main sign in works too (the
            # daily read clears it the same way; an extra account's own
            # Microsoft Ads mark is still the daily read's).
            _connection_ok(load_bq, c, platform)
            status = "OK" if n else "WARN"
            load_bq.log_run(run_id, platform, slug, "intraday", n, status,
                            "" if n else "empty pull; this morning's rows kept")
            lines.append(f"intraday/{platform}/{slug}: {n}")
        except Exception as e:  # noqa: BLE001 - one client's failure is its own
            try:
                load_bq.log_run(run_id, platform, slug, "intraday", 0, "ERROR",
                                f"{type(e).__name__}: {str(e)[:300]}; previous rows kept")
            except Exception:  # noqa: BLE001
                pass
            if isinstance(e, extract.SetupFailure):
                # Round 149 corrections (Sec N4): September's app credential;
                # its own channel is told once, no client is marked.
                from . import msads_api
                msads_api.alert_setup(e)
            elif _marks_main(c, platform, reading.get("view")) and _connection_failed(load_bq, c, platform, e):
                # Round 590 (circles audit Oct 24, rank 1): an hourly read
                # that finds the sign in gone marks it and tells the agency
                # the same way the daily read does (once per failure spell),
                # instead of only an error row nobody reads. B590-1, closed
                # by round 692: with accounts beside the main one, only the
                # main account's failure marks the main connection; an extra
                # account's failure never does (round 152b) and stays the
                # error row it was, for the daily read to decide.
                lines.append(f"intraday/{platform}/{slug}: ERROR (the sign in failed; reconnect)")
                continue
            lines.append(f"intraday/{platform}/{slug}: ERROR ({type(e).__name__})")
    return lines


def _marks_main(c: dict, platform: str, view) -> bool:
    """Round 692 (B590-1): may this failure mark the client's main
    connection? Yes for a client that reads one account (some campaigns of
    one included), as round 590 did. With accounts beside the main one, yes
    only while the main account itself was being read: never for an extra
    account, nor for a failure outside any account's read (publishing, an
    unreadable account list), which the daily read decides."""
    if not c.get(f"{platform}_accounts"):
        return True
    return isinstance(view, dict) and view.get("_account_role") == "primary"


# The daily read's names for the platforms (load_bq._PLATFORM_KEY).
_DAILY_NAME = {"gads": "google_ads", "meta": "meta", "ga4": "ga4", "msads": "microsoft_ads"}


def _connection_failed(load_bq, c: dict, platform: str, exc: BaseException) -> bool:
    """load_bq.connection_failed for an hourly read. Never raises."""
    try:
        fn = getattr(load_bq, "connection_failed", None)
        return bool(fn and fn(c, _DAILY_NAME[platform], exc, "intraday"))
    except Exception:  # noqa: BLE001
        return False


def _connection_ok(load_bq, c: dict, platform: str) -> None:
    try:
        fn = getattr(load_bq, "connection_ok", None)
        if fn:
            fn(c, _DAILY_NAME[platform])
    except Exception:  # noqa: BLE001
        pass
