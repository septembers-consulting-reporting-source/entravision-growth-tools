"""Collection receipts: which days each report was really read (rounds 124, 125).

Codex's round 122 audit, F12: "A fresh table is not a reconciled selected
window." The daily verify run checks MAX(date); one fresh row said nothing
about the days before it. Since round 124 every windowed publication in the
pipeline writes a collection receipt into ingest_coverage in the same
transaction as its rows (load_bq.replace_window): the client, the report,
the first and last day it read, the account it read, how many rows. An
empty read writes one too ("empty": read, nothing came back, earlier rows
kept). Since round 125 a read that failed writes one as well ("failed":
attempted, nothing published, earlier rows kept), so a collector that never
succeeds is not invisible.

Round 125 (Codex's round 124 review, F02, F03, F07, F08) changed how a day
is judged:

  * A day holds whatever the LATEST publication covering it wrote (each
    publication replaces the client's rows over its window, whatever the
    account). So a day is judged by its latest publication only: a newer
    flagged or empty read overrules an older exact one, and a newer exact
    repair restores it. Publications at the same moment, or one whose time
    cannot be read, count only if every one of them agrees (F02).
  * That publication has to have read the client's CURRENT account. A day
    whose latest publication read another account holds that account's
    rows, and a day whose latest publication names no account cannot be
    checked; neither proves anything for this account (F07). This is also
    what a connection epoch would do: after an account switch and back, the
    days the other account last wrote are not this account's.
  * Every selected day is judged. A day before this account's first receipt
    is unknown (never claimed collected before receipts were kept), a recent
    day not read yet is unknown (not due, not collected), and a day inside
    the tracked span that no publication covers is missing (F03).
  * A platform is judged on every report its collector runs, not only on
    the reports that happened to leave a receipt (EXPECTED_REPORTS, F08). A
    report the collector runs that has never left any receipt while the
    platform has is absent: not collected.

States, per report and per platform, in this order of precedence (a known
problem is never hidden behind an unknown one):

  incomplete   a tracked day no publication covers ("gap" in the middle,
               "stale" at the end, "absent" for a report never collected)
  partial      every tracked day was read, some only by a flagged read (GA4
               sampling, rows rolled into other) or an empty one
  unknown      no receipt for this account, or days that cannot be judged:
               before receipts began, not read yet, or written under no
               account; never read as zero
  complete     every selected day was read, exactly, under this account

Freshness (the latest receipt) and completeness (every day) stay separate
statuses, and neither is reconciliation.

Pure except fetch(). A day is due once LAG_DAYS have passed: the pipeline's
reads end yesterday on the container's UTC date, so the day before
yesterday is the latest a healthy schedule has always covered.
"""
from __future__ import annotations

import datetime as dt

LAG_DAYS = 2
LOOKBACK_DAYS = 400
LEDGER_REPORTS = {"overview": "ga4", "overview_pages": "ga4", "overview_events": "ga4"}
PLATFORM_FIELD = {"gads": "gads_customer_id", "meta": "meta_ad_account_id", "ga4": "ga4_property_id",
                  "shopify": "shopify_shop", "msads": "msads_account_id",
                  # Round 520: CallRail reads one company per client.
                  "callrail": "callrail_company_id",
                  # Round 536: TikTok reads one advertiser per client.
                  "tiktok": "tiktok_advertiser_id"}
PLATFORM_LABEL = {"gads": "Google Ads", "meta": "Meta", "ga4": "Google Analytics", "shopify": "Shopify",
                  "msads": "Microsoft Ads", "callrail": "CallRail", "tiktok": "TikTok Ads"}
READS = ("exact", "partial", "empty")
FAILED = "failed"
# Round 125 (F08): the reports each collector runs for every connected
# account (src/main.py run_gads, run_meta, run_ga4, run_shopify), each of
# which leaves one receipt per run whatever happened: exact, partial, empty
# or failed. Not every report a platform could offer: only what this
# collector reads. tests/test_round125.py ties this list to the collector's
# own report lists, so the two cannot drift apart.
INVENTORY_VERSION = "collector-2026-09-26"
# Round 194: reports the collector runs that are not expected yet. A new
# report has no receipt until the first run after a ship, and an expected
# report with none reads as days not collected (a high loop that re-reads the
# platform's whole history). Once it has a receipt it is listed anyway (a
# report with receipts always shows); it moves into EXPECTED_REPORTS after
# its first production run.
EXPECTED_LATER = {"msads": ("msads_campaign_networks", "msads_keyword_quality"),
                  # Round 520 (CallRail round A): calls of the client's company.
                  "callrail": ("callrail_calls",
                               # Round 534 (CallRail round B): the calls counted per day.
                               "callrail_daily"),
                  # Round 536 (TikTok round C): campaigns and ads per day.
                  "tiktok": ("tiktok_campaigns", "tiktok_ads",
                             # Round 539 (TikTok round E1): the seven day ad bundle for fatigue.
                             "tiktok_ads_7d"),
                  # Round 427 (section 8, connector 1 round A): calls from ads.
                  "gads": ("gads_calls",),
                  # Round 264: key events by the user's first channel.
                  "ga4": ("ga4_key_events_by_first_channel",
                          # Round 492 (H11.1): the campaign page reads.
                          "ga4_campaign_page_events", "ga4_campaign_page_engagement"),
                  # Round 339 (Meta 3): age and gender, and device, per ad set.
                  "meta": ("meta_age_gender", "meta_devices",
                           # Round 346: every action per age and gender slice and per device.
                           "meta_age_gender_actions", "meta_devices_actions",
                           # Round 341 (Meta 3): Pixel and events.
                           "meta_pixel_events")}
EXPECTED_REPORTS = {
    "gads": ("gads_campaigns", "gads_ad_groups", "gads_keywords", "gads_search_terms", "gads_ads",
             "gads_conversion_actions", "gads_products"),
    "meta": ("meta_campaigns", "meta_adsets", "meta_ads", "meta_actions", "meta_actions_ads",
             "meta_video_retention", "meta_placements", "meta_placements_actions"),
    "ga4": ("ga4_traffic", "ga4_landing_pages", "ga4_campaigns", "ga4_key_events", "ga4_key_events_by_channel",
            "ga4_key_events_by_campaign", "ga4_geo", "ga4_geo_events", "ga4_hourly", "ga4_journeys",
            "ga4_demographics", "ga4_devices", "overview", "overview_pages", "overview_events", "ga4_items",
            "ga4_items_attribution", "ga4_purchases_check"),
    # Round 182: the order detail tables carry their own receipt.
    "shopify": ("shopify_orders", "shopify_order_detail"),
    # Round 149: src/main.py run_msads, the Google Ads list one for one.
    "msads": ("msads_campaigns", "msads_ad_groups", "msads_keywords", "msads_search_terms", "msads_ads",
              "msads_conversion_actions", "msads_products"),
}
# What a person reads for a report's name. Anything else reads as its table.
REPORT_LABEL = {
    "gads_campaigns": "Google Ads campaigns", "gads_ad_groups": "Google Ads ad groups",
    "gads_keywords": "Google Ads keywords", "gads_search_terms": "Google Ads search terms",
    "gads_ads": "Google Ads ads", "gads_conversion_actions": "Google Ads conversion actions",
    "gads_products": "Google Ads products", "gads_calls": "Google Ads calls from ads",
    "meta_campaigns": "Meta campaigns", "meta_adsets": "Meta ad sets", "meta_ads": "Meta ads",
    "meta_actions": "Meta results", "meta_actions_ads": "Meta ad results",
    "meta_video_retention": "Meta video retention", "meta_placements": "Meta placements",
    "meta_placements_actions": "Meta placement results",
    "meta_age_gender": "Meta age and gender", "meta_devices": "Meta devices",
    "meta_age_gender_actions": "Meta age and gender results", "meta_devices_actions": "Meta device results",
    "meta_pixels": "Meta pixels", "meta_pixel_events": "Meta pixel events",
    "meta_campaign_config": "Meta campaign settings", "meta_adset_config": "Meta ad set settings",
    "ga4_traffic": "GA4 traffic", "ga4_landing_pages": "GA4 landing pages", "ga4_campaigns": "GA4 campaigns",
    "ga4_key_events": "GA4 key events", "ga4_key_events_by_channel": "GA4 key events by channel",
    "ga4_key_events_by_campaign": "GA4 key events by campaign", "ga4_geo": "GA4 geography",
    "ga4_key_events_by_first_channel": "GA4 key events by first channel",
    "ga4_geo_events": "GA4 geography events",
    "ga4_campaign_page_events": "GA4 campaign page events",
    "ga4_campaign_page_engagement": "GA4 campaign page engagement", "ga4_hourly": "GA4 hourly", "ga4_journeys": "GA4 journeys",
    "ga4_demographics": "GA4 demographics", "ga4_devices": "GA4 devices", "ga4_items": "GA4 items",
    "ga4_items_attribution": "GA4 product revenue by source", "ga4_purchases_check": "GA4 purchase check",
    "overview": "GA4 overview", "overview_pages": "GA4 overview pages", "overview_events": "GA4 overview events",
    "shopify_orders": "Shopify orders", "shopify_order_detail": "Shopify order detail",
    "msads_campaigns": "Microsoft Ads campaigns", "msads_ad_groups": "Microsoft Ads ad groups",
    "msads_keywords": "Microsoft Ads keywords", "msads_search_terms": "Microsoft Ads search terms",
    "msads_ads": "Microsoft Ads ads", "msads_conversion_actions": "Microsoft Ads conversion actions",
    "msads_products": "Microsoft Ads products",
    # Round 194: campaign results split by network.
    "msads_campaign_networks": "Microsoft Ads results by network",
    # Round 278: each keyword's quality score on each day.
    "msads_keyword_quality": "Microsoft Ads quality score history",
    # Round 520: CallRail round A.
    "callrail_calls": "CallRail calls",
    # Round 534: CallRail round B.
    "callrail_daily": "CallRail calls by day",
    # Round 536: TikTok round C.
    "tiktok_campaigns": "TikTok Ads campaigns", "tiktok_ads": "TikTok Ads ads",
    # Round 539: TikTok round E1.
    "tiktok_ads_7d": "TikTok Ads seven day ad read",
}


def platform_of(report: str) -> str:
    r = str(report or "")
    if r in LEDGER_REPORTS:
        return LEDGER_REPORTS[r]
    if r in ("shopify_orders", "shopify_order_detail"):
        return "shopify"
    for p in ("gads", "meta", "ga4", "msads", "callrail", "tiktok"):
        if r.startswith(p + "_"):
            return p
    return ""


def msads_account(account_id, scope) -> str:
    """How a Microsoft Ads receipt names its read (src/main.py
    _msads_receipt_account builds the same string): the account number, or
    with a campaign scope "<account>:c<digest of the sorted ids>", or
    "<account>:cx" for a scope that cannot be read."""
    import hashlib
    import re as _re
    from src import accounts as _acc
    d = _re.sub(r"[^0-9]", "", str(account_id or ""))
    try:
        ids = sorted(_acc.campaign_scope(scope), key=lambda s: (len(s), s))
    except _acc.ScopeError:
        return f"{d}:cx"
    return d if not ids else f"{d}:c{hashlib.sha256(','.join(ids).encode()).hexdigest()[:8]}"


def account_of(client: dict, platform: str) -> str:
    """The client's current account, named as the pipeline's receipts name
    it (src/main.py _account). Round 130: a client that reads several
    accounts of a platform, or some campaigns of one, is named by its
    account set, as src/accounts.receipt_account builds it for the receipts
    of such a read; one whole account keeps exactly the name it had."""
    c = client or {}
    if platform == "msads":
        if not str(c.get("msads_account_id") or "").strip():
            return ""
        if c.get("msads_accounts"):
            # Round 152b: several Microsoft Ads accounts, named by their
            # account set as src/main.py _msads_receipt_account names them.
            from src import accounts as _accounts
            return _accounts.receipt_account(c, "msads")
        return msads_account(c.get("msads_account_id"), c.get("msads_campaign_ids"))
    if platform in ("gads", "meta") and (c.get(f"{platform}_accounts") or c.get(f"{platform}_campaign_ids")):
        from src import accounts as _accounts
        return _accounts.receipt_account(c, platform)
    return str(c.get(PLATFORM_FIELD.get(platform, "")) or "").strip() \
        .replace("act_", "").replace("-", "")


def receipt_links(doc: dict, links: dict) -> dict:
    """{platform: account} from a raw client record's links (what
    latest_reads compares receipts against), with Google Ads and Meta named
    as their receipts name them when the record reads several accounts or
    some campaigns (account_of)."""
    out = dict(links or {})
    from src import accounts as _acc
    # Round 131: a stored scope or accounts value that cannot be read is
    # never taken for one whole account (accounts.reads_several).
    blocks = [p for p in ("gads", "meta") if p in out and _acc.reads_several((doc or {}).get(p) or {})]
    ms = (doc or {}).get("msads") if isinstance((doc or {}).get("msads"), dict) else None
    if "msads" in out and ms is not None and ms.get("accounts") is not None \
            and not (isinstance(ms.get("accounts"), (list, tuple)) and not ms.get("accounts")):
        # Round 152b: a record that lists other Microsoft Ads accounts (or an
        # accounts value that cannot be read) is named as its receipts name it.
        from src import store as _store
        flat = _store._flatten(dict(doc, slug=str((doc or {}).get("slug") or "")))  # noqa: SLF001
        out["msads"] = account_of({**flat, "msads_account_id": flat.get("msads_account_id") or out["msads"]},
                                  "msads")
    elif "msads" in out and ms is not None and ms.get("campaign_ids") is not None:
        out["msads"] = msads_account(ms.get("account_id") or out["msads"], ms.get("campaign_ids"))
    if blocks:
        from src import store as _store
        flat = _store._flatten(dict(doc, slug=str((doc or {}).get("slug") or "")))  # noqa: SLF001
        for p in blocks:
            out[p] = account_of(flat, p)
    return out


def connected(client: dict) -> list[str]:
    """The platforms the pipeline reads for this client (registry.for_platform)."""
    c = client or {}
    out = []
    for p in ("gads", "meta", "ga4", "msads"):
        if str(c.get(f"{p}_enabled") or "").strip().lower() in ("true", "1", "yes") and account_of(c, p):
            out.append(p)
    if account_of(c, "shopify"):
        out.append("shopify")
    # Round 520: CallRail, when a person turned it on and picked a company.
    if str(c.get("callrail_enabled") or "").strip().lower() in ("true", "1", "yes") and account_of(c, "callrail"):
        out.append("callrail")
    # Round 536: TikTok, when an advertiser was picked from the client's own
    # agency's sign in list (registry.for_platform's rule).
    if str(c.get("tiktok_enabled") or "").strip().lower() in ("true", "1", "yes") and account_of(c, "tiktok") \
            and str(c.get("tiktok_agency_org") or "").strip():
        out.append("tiktok")
    return out


def fetch(dash, slug: str, token: str, today: dt.date, lookback: int = LOOKBACK_DAYS) -> list[dict]:
    """The client's collection receipts ending within the lookback."""
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    sql = (f"SELECT report, CAST(start_date AS STRING) AS s, CAST(end_date AS STRING) AS e, "
           f"IFNULL(row_count, 0) AS n, IFNULL(quality, 'exact') AS q, IFNULL(`filter`, '') AS f, "
           f"IFNULL(run_id, '') AS run_id, CAST(published_at AS STRING) AS `at`, "
           f"IFNULL(quality_reasons, '') AS why "
           f"FROM `{p}.ingest_coverage` WHERE client_slug=@slug AND end_date >= @since")
    since = today - dt.timedelta(days=lookback)
    return dash._rows(sql, [dash._p("slug", slug), dash._p("since", since.isoformat(), "DATE")], token)  # noqa: SLF001


def latest_reads(dash, slugs, token: str, *, accounts: dict) -> dict:
    """Latest nonfailed collection entry for each CURRENT account.

    This is activity history, not the coverage verdict. Use evaluate() for
    completeness, gaps and replacement boundaries. Chunk every authorized
    client instead of silently dropping clients after 200.
    """
    slugs = list(dict.fromkeys(str(s) for s in slugs or [] if s))
    out: dict[str, dict] = {s: {} for s in slugs}
    if not slugs:
        return out
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    extract = "REGEXP_EXTRACT(IFNULL(`filter`, ''), r'(?:^|\\|)account:([^|]+)')"
    sql = (f"SELECT client_slug AS slug, report, CAST(end_date AS STRING) AS e, "
           f"CAST(published_at AS STRING) AS `at`, {extract} AS account "
           f"FROM `{p}.ingest_coverage` WHERE client_slug IN UNNEST(@slugs) "
           f"AND IFNULL(quality, 'exact') != 'failed' "
           f"QUALIFY ROW_NUMBER() OVER (PARTITION BY client_slug, report, {extract} "
           f"ORDER BY published_at DESC, end_date DESC) = 1")
    chosen = {}
    for offset in range(0, len(slugs), 200):
        rows = dash._rows(sql, [dash._parr("slugs", slugs[offset:offset + 200])], token)  # noqa: SLF001
        for r in rows or []:
            plat = platform_of(str(r.get("report") or ""))
            day, at = _d(r.get("e")), _at(r.get("at"))
            slug = str(r.get("slug") or "")
            want = str((accounts.get(slug) or {}).get(plat) or "").strip().replace("act_", "").replace("-", "")
            got = str(r.get("account") or "").strip().replace("act_", "").replace("-", "")
            if slug not in out or not plat or not day or not at or not want or got != want:
                continue
            key, rank = (slug, plat), (at, day)
            if key not in chosen or rank > chosen[key]:
                chosen[key] = rank
                out[slug][plat] = day.isoformat()
    return out


def split_filter(value) -> tuple:
    """(account, event list) from a receipt's `filter`. Round 124 receipts
    say "account:<id>"; round 125 adds "|events:<a,b>" for the GA4 overview
    events cube, whose older receipts carry the bare event list; round 126
    adds "|replace:<mode>" (receipt_mode). account is None when the receipt
    names none (it cannot be checked)."""
    account, events = None, ""
    for part in str(value or "").split("|"):
        if part.startswith("account:"):
            account = part[len("account:"):]
        elif part.startswith("events:"):
            events = part[len("events:"):]
        elif part.startswith("replace:"):
            continue
        elif part:
            events = part  # a receipt from before round 125: the event list alone
    return account, events


# Round 126 (Codex's round 125 review, R125-07). What a publication did to the
# rows, beside what it read. replace_window and publish_read_window delete
# every row of the client from their first day on (DELETE date >= @start), so
# a day after such a publication's last read day was deleted and not read
# again; replace_date_range deletes only its own span; an empty or failed read
# deletes nothing and keeps the older rows. Receipts written from round 126 on
# say which in their filter ("replace:from", "replace:range", "replace:none");
# an older receipt is read by the writer that made it, so nothing written
# before is reinterpreted.
REPLACE_FROM, REPLACE_RANGE, REPLACE_NONE = "from", "range", "none"
REPLACE_MODES = (REPLACE_FROM, REPLACE_RANGE, REPLACE_NONE)
BOUNDED_REPORTS = ("shopify_orders", "shopify_order_detail")  # load_bq.replace_date_range


def receipt_mode(row: dict) -> str:
    """How a receipt's publication changed the client's rows: from (deleted
    every day from its first on), range (only its own days) or none."""
    for part in str((row or {}).get("f") or "").split("|"):
        if part.startswith("replace:") and part[len("replace:"):] in REPLACE_MODES:
            return part[len("replace:"):]
    if _quality(row or {}) in ("empty", FAILED):
        return REPLACE_NONE
    if str((row or {}).get("report") or "") in BOUNDED_REPORTS:
        return REPLACE_RANGE
    return REPLACE_FROM


def _d(v) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(v or "")[:10])
    except ValueError:
        return None


def _at(v) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(v or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _ranges(days) -> list[tuple[str, str]]:
    out: list[list[dt.date]] = []
    for d in sorted(days):
        if out and (d - out[-1][1]).days == 1:
            out[-1][1] = d
        else:
            out.append([d, d])
    return [(a.isoformat(), b.isoformat()) for a, b in out]


def ranges_text(ranges) -> str:
    """"Sep 3, Sep 7 to Sep 9" for a person."""
    def fmt(s):
        d = _d(s)
        return d.strftime("%b %-d") if d else str(s)
    parts = [fmt(a) if a == b else f"{fmt(a)} to {fmt(b)}" for a, b in ranges]
    return ", ".join(parts[:6]) + (f" and {len(parts) - 6} more" if len(parts) > 6 else "")


def _quality(row: dict) -> str:
    q = str(row.get("q") or "exact").strip().lower()
    return q if q in READS + (FAILED,) else "partial"  # an unknown kind is never read as exact


def _day_verdict(cands: list[dict], account: str, day: dt.date | None = None) -> str:
    """What the latest publication(s) governing one day say for `account`:
    exact | flagged | empty | foreign (another account's rows) | unverified
    (a publication that names no account) | deleted (it removed the day and
    did not read it again)."""
    if day is not None and any(day > _d(r["e"]) for r in cands):
        return "deleted"
    accts = [split_filter(r.get("f"))[0] for r in cands]
    if all(a == account for a in accts):
        qs = {_quality(r) for r in cands}
        if qs == {"exact"}:
            return "exact"
        return "empty" if qs == {"empty"} else "flagged"
    if any(a is not None and a != account for a in accts):
        return "foreign"
    return "unverified"


def governing(reads: list[dict], lo: dt.date, hi: dt.date) -> dict:
    """{day: the publications that decide it} for every day in [lo, hi] any
    publication governs. A publication governs the days its change reached:
    from its first day on for a replacement from its start, its own days
    otherwise (receipt_mode). The latest publication decides a day; ones at
    the same moment decide together, and one whose time cannot be read might
    be the latest, so it joins every day it governs and has to agree.

    Newest first, and each day is decided once, so the cost follows the days
    and the receipts rather than their product (round 125 scanned every
    receipt for every day, which grows with every pull)."""
    if hi < lo:
        return {}
    size = (hi - lo).days + 1
    nxt = list(range(size + 1))  # the next undecided day at or after i

    def find(i):
        root = i
        while nxt[root] != root:
            root = nxt[root]
        while nxt[i] != root:
            nxt[i], i = root, nxt[i]
        return root

    def span(r):
        s_, e_ = _d(r["s"]), _d(r["e"])
        a = max(0, (s_ - lo).days)
        b = size - 1 if receipt_mode(r) == REPLACE_FROM else min(size - 1, (e_ - lo).days)
        return a, b
    dated: dict[dt.datetime, list[dict]] = {}
    undated = []
    for r in reads:
        t = _at(r.get("at"))
        if t is None:
            undated.append(r)
        else:
            dated.setdefault(t, []).append(r)
    out: dict[dt.date, list[dict]] = {}
    for t in sorted(dated, reverse=True):
        decided = []
        for r in dated[t]:
            a, b = span(r)
            i = find(a) if a <= b else size
            while i <= b:
                out.setdefault(lo + dt.timedelta(days=i), []).append(r)
                decided.append(i)
                i = find(i + 1)
        # A tie decides its days together: they close only after every
        # publication at this moment has had them.
        for i in decided:
            nxt[i] = i + 1
    # An undated publication joins only the days it read. Past its last day
    # it cannot be ordered against anything, and treating it as a deleter
    # there would call every later day deleted forever, whatever was read
    # after it. (Our writers always stamp the time; this is for older rows.)
    for r in undated:
        a = max(0, (_d(r["s"]) - lo).days)
        b = min(size - 1, (_d(r["e"]) - lo).days)
        for i in range(a, b + 1):
            out.setdefault(lo + dt.timedelta(days=i), []).append(r)
    return out


def days_read(report: dict) -> bool:
    """Every judged day of a report was read under this account, even if
    some reads were flagged or empty: the proof a follow up about unread days
    needs before it closes (Codex's round 125 review, R125-03). A partial
    state can sit beside unknown days; this cannot."""
    return (str((report or {}).get("state") or "") in ("complete", "partial")
            and not any((report or {}).get(k) for k in ("missing", "unverified", "unknown_before", "unknown_after")))


# Round 427 (review T427-1 and T427-7): reports where an empty read is the
# normal answer (an account with no call assets has no calls from ads), so an
# empty day counts as read in full, never as partial.
QUIET_EMPTY = frozenset({"gads_calls",
                         # Round 520: a company with no calls on a day is the normal answer.
                         "callrail_calls",
                         # Round 534: the same calls counted per day.
                         "callrail_daily"})


def report_state(rows: list[dict], today: dt.date, *, account: str = "", lag: int = LAG_DAYS,
                 start: dt.date | None = None, end: dt.date | None = None, quiet_empty: bool = False) -> dict:
    """One report's receipts judged over [start, end] (default: from this
    account's first receipt to the due day). `rows` are every receipt of the
    report for the client, whatever the account. Returns {state,
    tracking_from, latest_end, missing, partial, flagged, empty, unverified
    (ranges), receipts, kind, missing_days, unknown_before, unknown_after,
    last_failed}."""
    valid = [r for r in rows or [] if _d(r.get("s")) and _d(r.get("e")) and _d(r["s"]) <= _d(r["e"])]
    account = str(account or "").strip()
    mine = [r for r in valid if split_filter(r.get("f"))[0] == account] if account else []
    due = today - dt.timedelta(days=lag)
    blank = {"state": "unknown", "tracking_from": None, "latest_end": None, "missing": [], "partial": [],
             "flagged": [], "empty": [], "unverified": [], "receipts": len(mine), "kind": "", "missing_days": 0,
             "unknown_before": None, "unknown_after": None, "last_failed": None}
    if not account:
        return dict(blank, why="No account to check the receipts against.")
    if not mine:
        return dict(blank, why="No collection receipt yet for this account.")
    tracking = min(_d(r["s"]) for r in mine)
    my_reads = [r for r in mine if _quality(r) != FAILED]
    latest = max((_d(r["e"]) for r in my_reads), default=None)
    lo, hi = start or tracking, end or due
    reads = [r for r in valid if _quality(r) != FAILED]
    verdicts = {day: _day_verdict(cands, account, day) for day, cands in governing(reads, lo, hi).items()}
    want = [lo + dt.timedelta(days=i) for i in range(max(0, (hi - lo).days + 1))]
    missing, before, after, unverified, flagged, empty, exact = [], [], [], [], [], [], []
    for day in want:
        v = verdicts.get(day)
        if v in (None, "foreign", "deleted"):
            (before if day < tracking else after if day > due else missing).append(day)
        elif v == "unverified":
            unverified.append(day)
        elif v == "flagged":
            flagged.append(day)
        elif v == "empty" and not quiet_empty:
            empty.append(day)
        else:
            exact.append(day)
    failed = sorted((r for r in mine if _quality(r) == FAILED), key=lambda r: _at(r.get("at")) or
                    dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    last_failed = None
    if failed:
        f = failed[-1]
        newest_read = max((_at(r.get("at")) for r in my_reads if _at(r.get("at"))), default=None)
        if newest_read is None or (_at(f.get("at")) and _at(f.get("at")) > newest_read):
            last_failed = {"at": str(f.get("at") or ""), "why": str(f.get("why") or "")[:300]}
    partial = flagged + empty
    if missing:
        tail = latest is None or all(d > latest for d in missing)
        state, kind = "incomplete", ("stale" if tail else "gap")
        if latest is None:
            kind = "failed" if failed else "stale"
    elif partial:
        state, kind = "partial", ""
    elif before or after or unverified or not want:
        state, kind = "unknown", ""
    else:
        state, kind = "complete", ""
    return {"state": state, "tracking_from": tracking.isoformat(),
            "latest_end": latest.isoformat() if latest else None,
            "missing": _ranges(missing), "partial": _ranges(partial), "flagged": _ranges(flagged),
            "empty": _ranges(empty), "unverified": _ranges(unverified), "receipts": len(mine), "kind": kind,
            "missing_days": len(missing), "unknown_before": tracking.isoformat() if before else None,
            "unknown_after": after[0].isoformat() if after else None, "last_failed": last_failed}


def evaluate(rows: list[dict], client: dict, today: dt.date, *, lag: int = LAG_DAYS) -> dict:
    """Every connected platform's reports, judged. Returns {platform: {state,
    reports: {report: report_state}, missing_days, first_missing,
    days_needed, sentence, inventory}} for connected platforms only. A
    platform with no receipt for its current account yet is unknown."""
    by_report: dict[str, list[dict]] = {}
    for r in rows or []:
        by_report.setdefault(str(r.get("report") or ""), []).append(r)
    out = {}
    for p in connected(client):
        acct = account_of(client, p)
        names = list(EXPECTED_REPORTS.get(p, ())) + sorted(
            k for k in by_report if platform_of(k) == p and k not in EXPECTED_REPORTS.get(p, ()))
        judged = {rep: report_state(by_report.get(rep, []), today, account=acct, lag=lag,
                                    quiet_empty=rep in QUIET_EMPTY) for rep in names}
        tracked = [v["tracking_from"] for v in judged.values() if v["tracking_from"]]
        platform_from = _d(min(tracked)) if tracked else None
        reports = {}
        for rep, v in judged.items():
            if v["receipts"] or by_report.get(rep):
                reports[rep] = v
            elif platform_from and rep in EXPECTED_REPORTS.get(p, ()):
                # The collector runs this report for every account and it has
                # never left a receipt while the platform has: not collected.
                due = today - dt.timedelta(days=lag)
                days = [platform_from + dt.timedelta(days=i) for i in range(max(0, (due - platform_from).days + 1))]
                reports[rep] = dict(v, state="incomplete" if days else "unknown", kind="absent" if days else "",
                                    tracking_from=platform_from.isoformat(), missing=_ranges(days),
                                    missing_days=len(days), why="The collector runs this report and it has never "
                                                                "left a receipt.")
        bad = {k: v for k, v in reports.items() if v["state"] == "incomplete"}
        first = min((v["missing"][0][0] for v in bad.values() if v["missing"]), default=None)
        states = {v["state"] for v in reports.values()}
        if not tracked:
            state = "unknown"
        elif bad:
            state = "incomplete"
        elif "partial" in states:
            state = "partial"
        elif "unknown" in states:
            state = "unknown"
        else:
            state = "complete"
        days_needed = ((today - _d(first)).days + 1) if first else 0
        out[p] = {"state": state, "read_complete": bool(reports) and all(days_read(v) for v in reports.values()),
                  "reports": reports, "first_missing": first,
                  "missing_days": sum(v.get("missing_days") or 0 for v in bad.values()),
                  "days_needed": days_needed, "inventory": INVENTORY_VERSION,
                  "sentence": sentence(p, state, bad, reports)}
    return out


def sentence(platform: str, state: str, bad: dict, reports: dict) -> str:
    label = PLATFORM_LABEL.get(platform, platform)
    if state == "unknown":
        if not any(v.get("receipts") for v in reports.values()):
            return f"No collection receipt for {label} yet; the next scheduled read writes the first."
        return (f"{label} cannot be judged complete yet: some days were written under no account, or come "
                "before this account's receipts began, or have not been read yet.")
    if state == "complete":
        return f"Every {label} report was read for every day since its receipts began."
    if state == "partial":
        partly = [REPORT_LABEL.get(k, k) for k, v in sorted(reports.items()) if v["state"] == "partial"]
        if not reports or not all(days_read(v) for v in reports.values()):
            # Round 126 (R125-03): partial outranks unknown in the headline,
            # so the sentence must not claim every day was read.
            return (f"Some {label} days had only a flagged or empty read, and other days cannot be checked yet "
                    "(written under no account, before this account's receipts began, or not read yet). "
                    "The records do not show that every day was read.")
        return (f"Every day of {label} was read; some days only by a flagged or empty read, so they are not "
                f"claimed complete ({', '.join(partly[:5])}).")
    names = []
    for rep, v in sorted(bad.items()):
        what = ("never collected" if v.get("kind") == "absent" else
                "no read has worked yet" if v.get("kind") == "failed" else ranges_text(v["missing"]))
        names.append(f"{REPORT_LABEL.get(rep, rep)} ({what})")
    stale = all(v.get("kind") in ("stale", "failed") for v in bad.values())
    lead = (f"{label} has not been read recently" if stale else f"{label} has days no read covered")
    return f"{lead}: " + "; ".join(names[:5]) + (f"; and {len(names) - 5} more reports" if len(names) > 5 else "") + "."


def window_state(rows: list[dict], client: dict, reports, start, end, today: dt.date,
                 platform: str = "meta") -> dict:
    """What a view of one window can say about its own days: every report it
    reads, judged over exactly those calendar days. {state (incomplete |
    partial | unknown | complete, in that precedence), missing, partial,
    unverified: [(a, b)], unknown_before, unknown_after, reports}."""
    s, e = _d(start), _d(end)
    empty = {"state": "unknown", "missing": [], "partial": [], "unverified": [], "unknown_before": None,
             "unknown_after": None, "reports": {}}
    if not s or not e or e < s:
        return empty
    acct = account_of(client, platform)
    per = {}
    for rep in reports:
        rs = [r for r in rows or [] if str(r.get("report") or "") == rep]
        per[rep] = report_state(rs, today, account=acct, start=s, end=e, quiet_empty=rep in QUIET_EMPTY)
    states = [v["state"] for v in per.values()]
    before = [v.get("unknown_before") for v in per.values() if v.get("unknown_before")]
    after = [v.get("unknown_after") for v in per.values() if v.get("unknown_after")]
    if "incomplete" in states:
        state = "incomplete"
    elif "partial" in states:
        state = "partial"
    elif not per or "unknown" in states:
        state = "unknown"
    else:
        state = "complete"

    def merged(key):
        return sorted({tuple(m) for v in per.values() for m in v.get(key) or []})
    return {"state": state, "read_complete": bool(per) and all(days_read(v) for v in per.values()),
            "missing": merged("missing"), "partial": merged("partial"),
            "unverified": merged("unverified"), "unknown_before": max(before) if before else None,
            "unknown_after": min(after) if after else None,
            "reports": {k: {x: v.get(x) for x in ("state", "tracking_from", "latest_end", "missing", "partial",
                                                   "unverified", "unknown_before", "unknown_after", "kind")}
                        for k, v in per.items()}}
