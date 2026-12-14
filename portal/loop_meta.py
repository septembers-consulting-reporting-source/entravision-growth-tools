"""Meta insights and Meta Manage changes as follow ups (round 132, WS-D's module: L11, L15, L16, L33).

  PRODUCERS  meta_result (L11): the Meta Manage cost rule (meta_manage.diagnose:
             cost per selected result more than 20 percent above the equal
             length period before) per campaign under a result lens, keyed
             "{campaign}|{lens}": another lens is another loop, and a change
             made under one lens is never recorded on another.
             placement (L15): a placement that takes a large share of a
             campaign's spend at a much higher cost per result, from the
             placement breakdown the Meta tab shows. Its fix is always an
             external task (Meta Manage edits status and name only, so no
             placement write is offered or faked); a person records the ad
             set they changed, and the ad set's targeting is read back.
             dual_lens (L16): a campaign that wins the feed and whose visitors
             engage far less than the site's own baseline (the Meta tab's
             promise against delivery read), per campaign.
  READBACKS  {"meta": read_meta}: a Graph GET of the changed node (status and
             name for a Meta Manage change; an item whose write answer was
             lost reads uncertain until the node read reconciles it), or of
             the ad set's targeting for a placement change.
  MEASURES   {"meta": measure_meta}: cost per result on the exact account,
             entity and result lens stored at apply, from the warehouse.

Every read here is a read: producers and measures use the warehouse rows the
Meta tab shows (this client's own rows only), readbacks one Graph GET, and a
client that reads only some campaigns of a shared account gets no live read
at all (src/accounts.write_refusal). Money stays in each ad account's own
currency and is never added across two. Aggregate agreement between Meta and
GA4 describes campaigns in total and is never person level proof.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import urllib.parse

try:
    import loops as LO
except ImportError:  # pragma: no cover - package layout
    from portal import loops as LO

WINDOW_DAYS = 28
MIN_RESULTS = 10            # each window, before a cost rule is read at all
PLACEMENT_MIN_RESULTS = 20  # the campaign's results, before its placements are judged
PLACEMENT_SHARE = 0.20      # of the campaign's spend
PLACEMENT_COST_X = 2.0      # times the campaign's blended cost per result
DUAL_MIN = 100              # link clicks and GA4 sessions, each
LENSES_MAX = 3
DEFAULT_TZ = "America/Los_Angeles"
AGGREGATE = ("Meta's clicks and GA4's sessions are two systems' totals joined by campaign name. They describe the "
             "campaign in aggregate and say nothing about any one person: agreement between them is not person "
             "level proof.")

RESULT_SPEC = {"metric": "cpr", "better": "lower", "window_days": 14, "lag_days": 7, "min_volume": MIN_RESULTS,
               "band": 0.10, "volume": "results"}
GAP_SPEC = {"metric": "gap_ratio", "label": "engagement against clicks ratio", "better": "higher", "window_days": 14,
            "lag_days": 3, "min_volume": DUAL_MIN, "band": 0.10, "volume": "GA4 sessions from Meta"}


# ------------------------------------------------------------------ shared helpers (loop_reports uses them too)


def placement_words(plat: str, pos: str) -> str:
    """A placement in words: "facebook reels", never "facebook facebook
    reels" (Meta names some positions with the platform in front, as
    facebook_reels under publisher facebook). Round 134, seen live."""
    plat = str(plat or "").strip()
    words = str(pos or "").replace("_", " ").strip()
    if plat and words.lower().startswith(plat.lower() + " "):
        words = words[len(plat) + 1:]
    return f"{plat} {words}".strip()


def tz_name(client: dict | None) -> str:
    return str((client or {}).get("tz") or DEFAULT_TZ)


def _zone(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - an unknown zone reads in UTC
        return dt.timezone.utc


def today(client: dict | None, now: dt.datetime) -> dt.date:
    return now.astimezone(_zone(tz_name(client))).date()


def window(client: dict | None, now: dt.datetime, days: int = WINDOW_DAYS) -> tuple:
    """The last `days` complete days in the client's reporting timezone."""
    end = today(client, now) - dt.timedelta(days=1)
    return end - dt.timedelta(days=days - 1), end


def prior(start: dt.date, end: dt.date) -> tuple:
    n = (end - start).days + 1
    return start - dt.timedelta(days=n), start - dt.timedelta(days=1)


def digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def change_href(slug: str, lid: str) -> str:
    """Where a person records a change made outside an approval path (the
    page, the tracking, the ad set in Ads Manager)."""
    return f"/c/{urllib.parse.quote(slug)}/loops/{urllib.parse.quote(lid)}/change"


def held(ctx: dict, slug: str, kinds, now=None) -> list:
    """This client's loops of these kinds, read once per pass (kept on the
    pass's own context, by the pass's clock). Unreadable is empty: nothing is
    cleared from it."""
    cache = ctx.setdefault("_wsd_loops", {}) if isinstance(ctx, dict) else {}
    ck = f"{slug}|{now.isoformat() if now else ''}"
    if ck not in cache:
        cache.clear()
        try:
            cache[ck] = LO.list_loops(ctx["db"], slug)
        except Exception:  # noqa: BLE001
            cache[ck] = None
    recs = cache.get(ck)
    if recs is None:
        return []
    return [r for r in recs if r.get("kind") in kinds]


def live_by_key(ctx: dict, slug: str, kind: str, now=None) -> dict:
    """{key: loop} for the loops of this kind that are not resolved or closed."""
    return {r.get("key"): r for r in held(ctx, slug, (kind,), now) if r.get("state") not in ("resolved", "closed")}


def in_flight(rec: dict) -> bool:
    """A change on this loop still waits for its readback or its mature
    result. A read that no longer shows the problem does not resolve the loop
    before that result lands: the readback and the mature result come first."""
    for c in (rec or {}).get("changes") or []:
        rb = (c.get("readback") or {}).get("state")
        m = (c.get("measurement") or {}).get("state")
        if rb in ("mismatch", "unverified"):
            continue
        if rb in ("pending", "uncertain") or m in ("waiting_readback", "scheduled", "provisional"):
            return True
    return False


def fence(client: dict | None, account: str = "") -> str:
    """Why no live read of this Meta account is made for this client ("" when
    it may be): a client that reads only some campaigns of a shared account
    never reads the account live (round 130's fence)."""
    try:
        from src import accounts
    except ImportError:  # pragma: no cover - container layout
        import accounts  # type: ignore
    return accounts.write_refusal(client or {}, "meta", account)


def _f(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _money(v, cur: str) -> str:
    if v is None:
        return "unavailable"
    return f"{cur} {v:,.2f}" if cur else f"{v:,.2f} (currency not recorded)"


def _one_currency(curs) -> tuple:
    """(code, "") for one recorded currency, ("", why) for two or more."""
    found = sorted({c.strip().upper() for c in str(curs or "").split(",") if c.strip()})
    if len(found) > 1:
        return "", f"These rows report in {' and '.join(found)}; amounts in two currencies are never added."
    return (found[0] if found else ""), ""


def _lenses(ctx, slug, client, kind, now=None) -> list:
    """The result lenses read this pass: the client's pinned result event,
    then the lenses of live loops of this kind (at most LENSES_MAX)."""
    out = []
    primary = str((client or {}).get("meta_primary_action") or "").strip()
    if primary:
        out.append(primary)
    for r in held(ctx, slug, (kind,), now):
        lens = str((r.get("scope") or {}).get("lens") or "")
        if r.get("state") in LO.LIVE and lens and lens not in out:
            out.append(lens)
    return [x for x in out if re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", x)][:LENSES_MAX]


def _p(dash, name, value, kind="STRING"):
    return dash._p(name, value, kind)


def _complete(his: dict | None, end: dt.date, tables) -> bool:
    return bool(his) and all((his or {}).get(t) == end.isoformat() for t in tables)


# ------------------------------------------------------------------ L11: the result lens

def _cost_rule(row: dict) -> list:
    try:
        import meta_manage as MM
    except ImportError:  # pragma: no cover - package layout
        from portal import meta_manage as MM
    return MM.diagnose(row)


def _result_rows(dash, token, slug, lens, start, end):
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    ps, _pe = prior(start, end)
    sql = f"""
    WITH m AS (
      SELECT account_id, campaign_id, ANY_VALUE(campaign_name) AS name,
        STRING_AGG(DISTINCT UPPER(IFNULL(currency, '')), ',') AS curs,
        SUM(IF(date >= @start, spend, 0)) AS spend, SUM(IF(date < @start, spend, 0)) AS spend_p
      FROM `{p}.meta_campaigns`
      WHERE client_slug=@slug AND date BETWEEN @prior_start AND @end AND IFNULL(campaign_id, '') != ''
      GROUP BY account_id, campaign_id
    ),
    a AS (
      SELECT campaign_id, SUM(IF(date >= @start, actions, 0)) AS res, SUM(IF(date < @start, actions, 0)) AS res_p
      FROM `{p}.meta_actions`
      WHERE client_slug=@slug AND date BETWEEN @prior_start AND @end AND action_type = @lens
      GROUP BY campaign_id
    )
    SELECT m.account_id, m.campaign_id, m.name, m.curs, m.spend, m.spend_p, a.res, a.res_p
    FROM m LEFT JOIN a USING (campaign_id)
    ORDER BY m.spend DESC LIMIT 200
    """
    return dash._rows(sql, [_p(dash, "slug", slug), _p(dash, "start", start, "DATE"), _p(dash, "end", end, "DATE"),
                            _p(dash, "prior_start", ps, "DATE"), _p(dash, "lens", lens)], token)


def meta_result(ctx, slug, client, parts, now):
    kinds = ["meta_result"]
    account = digits((client or {}).get("meta_ad_account_id"))
    if not account:
        return {"read": "complete", "kinds": kinds, "sightings": [], "cleared": {}, "applicable": [],
                "retire_why": "Meta is not connected for this client, so its campaigns are not read."}
    lenses = _lenses(ctx, slug, client, "meta_result", now)
    if not lenses:
        return {"read": "unavailable", "kinds": kinds, "sightings": [],
                "why": "No result event is pinned for this client, so no lens can be read."}
    dash, token = ctx["dash"], ctx.get("token")
    start, end = window(client, now)
    ps, _pe = prior(start, end)
    his = dash.latest_days(slug, token, ("meta_campaigns", "meta_actions"), ps, end)
    complete = _complete(his, end, ("meta_campaigns", "meta_actions"))
    tz = tz_name(client)
    out = {"read": "complete" if complete else "partial", "kinds": kinds, "sightings": [], "cleared": {}}
    live = live_by_key(ctx, slug, "meta_result", now)
    for lens in lenses:
        try:
            rows = _result_rows(dash, token, slug, lens, start, end)
        except Exception as exc:  # noqa: BLE001 - this lens was not read; nothing concluded from it
            out["read"] = "partial"
            out.setdefault("why", f"The {lens} read failed ({type(exc).__name__}).")
            continue
        for r in rows or []:
            cid = str(r.get("campaign_id") or "")
            if not re.fullmatch(r"\d{1,30}", cid):
                continue
            cur, mixed = _one_currency(r.get("curs"))
            if mixed:
                continue
            key = f"{cid}|{lens}"
            spend, spend_p = _f(r.get("spend")), _f(r.get("spend_p"))
            # A campaign with no row of this lens holds a recorded zero only
            # on a complete read; otherwise its results are unknown.
            res = _f(r.get("res")) if r.get("res") is not None else (0.0 if complete else None)
            res_p = _f(r.get("res_p")) if r.get("res_p") is not None else (0.0 if complete else None)
            if res is None or res_p is None or res < MIN_RESULTS or res_p < MIN_RESULTS:
                continue  # thin or unread: nothing is concluded either way
            cpr = spend / res if spend is not None and res else None
            cpr_p = spend_p / res_p if spend_p is not None and res_p else None
            row = {"status": "read", "effective_status": "read",
                   "metrics": {"state": "reported", "spend": spend, "results": res, "cpr": cpr},
                   "previous": {"state": "reported", "spend": spend_p, "results": res_p, "cpr": cpr_p}}
            cost = [f for f in _cost_rule(row) if f.get("kind") == "cost"]
            name = str(r.get("name") or cid)
            acct = digits(r.get("account_id")) or account
            if not cost:
                if key in live and not in_flight(live[key]):
                    out["cleared"][key] = (f"{name}: cost per {lens} {_money(cpr, cur)} over {start} to {end} against "
                                           f"{_money(cpr_p, cur)} the {WINDOW_DAYS} days before, inside the cost rule.")
                continue
            href = (f"/c/{urllib.parse.quote(slug)}/meta/manage?" + urllib.parse.urlencode(
                {"event": lens, "campaign": cid, "origin_kind": "meta_result", "origin_key": key}))
            out["sightings"].append({
                "kind": "meta_result", "key": key, "severity": "medium",
                "title": f"{name}: cost per {lens} rose",
                "sentence": (f"{name} cost {_money(cpr, cur)} per {lens} over {start} to {end}, against "
                             f"{_money(cpr_p, cur)} the {WINDOW_DAYS} days before: {cpr / cpr_p - 1:.0%} higher, past "
                             "the Meta Manage cost rule of 20 percent."),
                "lines": [f"Spend {_money(spend, cur)} and {res:,.0f} {lens} now; {_money(spend_p, cur)} and "
                          f"{res_p:,.0f} before.",
                          f"Read under the result lens {lens}. Another lens is another follow up, and a change "
                          "recorded here is measured under this lens only.",
                          "These are diagnostic ratios, not causal attribution."],
                "facts": {"campaign_id": cid, "lens": lens, "currency": cur, "spend": spend, "spend_prior": spend_p,
                          "results": res, "results_prior": res_p, "cpr": cpr, "cpr_prior": cpr_p,
                          "start": str(start), "end": str(end)},
                "premise": {"rule": "cost", "campaign": cid, "lens": lens},
                "scope": {"platform": "meta", "account": acct, "timezone": tz, "campaign_ids": [cid], "lens": lens,
                          "currency": cur, "level": "campaign", "entity_id": cid},
                "measure": dict(RESULT_SPEC, label=f"cost per {lens}", currency=cur),
                "recommend": {"kind": "approved_path", "automatic": False, "path": "meta_manage",
                              "label": "Review the campaign in Meta Manage; an approved change is recorded here",
                              "href": href},
                "links": {"meta_manage": href, "meta": f"/c/{urllib.parse.quote(slug)}?tab=meta"}})
    return out


# ------------------------------------------------------------------ L15: placements

# How an Insights placement names itself, against the targeting field and
# value that include or exclude it. Anything not here cannot be mapped, and a
# readback that cannot map says so instead of guessing.
POSITION_FIELD = {
    ("facebook", "feed"): "feed", ("facebook", "facebook_reels"): "facebook_reels",
    ("facebook", "facebook_stories"): "story", ("facebook", "story"): "story",
    ("facebook", "marketplace"): "marketplace", ("facebook", "video_feeds"): "video_feeds",
    ("facebook", "right_hand_column"): "right_hand_column", ("facebook", "search"): "search",
    ("facebook", "instream_video"): "instream_video", ("facebook", "facebook_profile_feed"): "profile_feed",
    ("instagram", "feed"): "stream", ("instagram", "instagram_stories"): "story",
    ("instagram", "instagram_explore"): "explore", ("instagram", "instagram_explore_grid_home"): "explore_home",
    ("instagram", "instagram_reels"): "reels", ("instagram", "instagram_profile_feed"): "profile_feed",
    ("audience_network", "an_classic"): "classic", ("audience_network", "rewarded_video"): "rewarded_video",
    ("messenger", "messenger_inbox"): "messenger_home", ("messenger", "messenger_stories"): "story",
}


def excluded(targeting: dict | None, platform: str, position: str):
    """True when the ad set's targeting leaves this placement out, False
    when it includes it (automatic placements include everything), None when
    it cannot be told."""
    t = targeting if isinstance(targeting, dict) else None
    if t is None:
        return None
    plats = t.get("publisher_platforms")
    if isinstance(plats, list) and plats and platform not in plats:
        return True
    field = POSITION_FIELD.get((platform, position))
    positions = t.get(f"{platform}_positions")
    if isinstance(positions, list) and positions:
        if field is None:
            return None
        return field not in positions
    return False


def _placement_rows(dash, token, slug, lens, start, end):
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    sql = f"""
    WITH pl AS (
      SELECT account_id, campaign_id, ANY_VALUE(campaign_name) AS name, publisher_platform, platform_position,
        SUM(spend) AS spend
      FROM `{p}.meta_placements`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end AND IFNULL(campaign_id, '') != ''
      GROUP BY account_id, campaign_id, publisher_platform, platform_position
    ),
    lens AS (
      SELECT campaign_id, publisher_platform, platform_position, SUM(actions) AS res
      FROM `{p}.meta_placements_actions`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end AND action_type = @lens
      GROUP BY campaign_id, publisher_platform, platform_position
    ),
    cc AS (
      SELECT campaign_id, STRING_AGG(DISTINCT UPPER(IFNULL(currency, '')), ',') AS curs
      FROM `{p}.meta_campaigns`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
      GROUP BY campaign_id
    )
    SELECT pl.account_id, pl.campaign_id, pl.name, pl.publisher_platform, pl.platform_position, pl.spend,
      l.res, cc.curs
    FROM pl LEFT JOIN lens l USING (campaign_id, publisher_platform, platform_position)
      LEFT JOIN cc USING (campaign_id)
    WHERE pl.spend > 0
    ORDER BY pl.campaign_id, pl.spend DESC
    """
    return dash._rows(sql, [_p(dash, "slug", slug), _p(dash, "start", start, "DATE"), _p(dash, "end", end, "DATE"),
                            _p(dash, "lens", lens)], token)


def ads_manager(account: str, cid: str) -> str:
    return ("https://adsmanager.facebook.com/adsmanager/manage/adsets?" +
            urllib.parse.urlencode({"act": account, "selected_campaign_ids": cid}))


def placement(ctx, slug, client, parts, now):
    kinds = ["placement"]
    account = digits((client or {}).get("meta_ad_account_id"))
    if not account:
        return {"read": "complete", "kinds": kinds, "sightings": [], "cleared": {}, "applicable": [],
                "retire_why": "Meta is not connected for this client, so its placements are not read."}
    lenses = _lenses(ctx, slug, client, "placement", now)
    if not lenses:
        return {"read": "unavailable", "kinds": kinds, "sightings": [],
                "why": "No result event is pinned for this client, so placements cannot be judged by a result."}
    dash, token = ctx["dash"], ctx.get("token")
    start, end = window(client, now)
    his = dash.latest_days(slug, token, ("meta_placements", "meta_placements_actions"), start, end)
    complete = _complete(his, end, ("meta_placements", "meta_placements_actions"))
    tz = tz_name(client)
    out = {"read": "complete" if complete else "partial", "kinds": kinds, "sightings": [], "cleared": {}}
    live = live_by_key(ctx, slug, "placement", now)
    for lens in lenses:
        try:
            rows = _placement_rows(dash, token, slug, lens, start, end)
        except Exception as exc:  # noqa: BLE001
            out["read"] = "partial"
            out.setdefault("why", f"The placement read under {lens} failed ({type(exc).__name__}).")
            continue
        by_camp: dict = {}
        for r in rows or []:
            by_camp.setdefault(str(r.get("campaign_id") or ""), []).append(r)
        for cid, prow in by_camp.items():
            if not re.fullmatch(r"\d{1,30}", cid):
                continue
            cur, mixed = _one_currency(prow[0].get("curs"))
            if mixed:
                continue
            total = sum(_f(r.get("spend")) or 0.0 for r in prow)
            if not complete:
                continue  # results by placement are recorded zeros only on a complete read
            results = [(_f(r.get("res")) if r.get("res") is not None else 0.0) for r in prow]
            res_total = sum(results)
            if total <= 0 or res_total < PLACEMENT_MIN_RESULTS:
                continue  # thin: nothing is concluded for this campaign's placements
            blended = total / res_total
            name = str(prow[0].get("name") or cid)
            acct = digits(prow[0].get("account_id")) or account
            for r, res in zip(prow, results):
                plat = str(r.get("publisher_platform") or "")
                pos = str(r.get("platform_position") or "")
                key = f"{cid}|{plat}|{pos}|{lens}"
                spend = _f(r.get("spend")) or 0.0
                share = spend / total
                cost = spend / res if res else None
                bad = share >= PLACEMENT_SHARE and (
                    (cost is not None and cost >= PLACEMENT_COST_X * blended)
                    or (cost is None and spend >= PLACEMENT_COST_X * blended))
                where = placement_words(plat, pos)
                if not bad:
                    if key in live and not in_flight(live[key]):
                        at = f"at {_money(cost, cur)} per {lens}" if cost else f"with no {lens}"
                        out["cleared"][key] = (f"{name}: {where} took {share:.0%} of spend {at}, against "
                                               f"{_money(blended, cur)} blended; inside the placement rule.")
                    continue
                lid = LO.loop_id(slug, "placement", key)
                out["sightings"].append({
                    "kind": "placement", "key": key, "severity": "medium",
                    "title": f"{name}: {where} costs more per {lens}",
                    "sentence": (f"{where} took {share:.0%} of {name}'s spend ({_money(spend, cur)}) and returned "
                                 f"{res:,.0f} {lens}: " + (f"{_money(cost, cur)} each" if cost else "none")
                                 + f", against {_money(blended, cur)} blended for the campaign."),
                    "lines": [f"Read from the placement breakdown for {start} to {end} under the result lens {lens}.",
                              "Meta Manage edits status and name only, so the placement change is a task in Ads "
                              "Manager; record the ad set you changed here and its targeting is read back.",
                              "A placement's cost is a description of where money went, not a cause."],
                    "facts": {"campaign_id": cid, "platform": plat, "position": pos, "lens": lens, "currency": cur,
                              "spend": spend, "share": round(share, 4), "results": res, "cost": cost,
                              "blended": blended, "start": str(start), "end": str(end)},
                    "premise": {"campaign": cid, "placement": [plat, pos], "lens": lens},
                    "scope": {"platform": "meta", "account": acct, "timezone": tz, "campaign_ids": [cid],
                              "lens": lens, "currency": cur, "level": "campaign", "entity_id": cid,
                              "placement": {"platform": plat, "position": pos}},
                    "measure": dict(RESULT_SPEC, label=f"campaign cost per {lens}", currency=cur),
                    "recommend": {"kind": "external_task", "automatic": False,
                                  "label": "Change this placement in Ads Manager, then record the ad set here",
                                  "href": ads_manager(acct, cid)},
                    "links": {"ads_manager": ads_manager(acct, cid), "record_the_change": change_href(slug, lid),
                              "placements": f"/c/{urllib.parse.quote(slug)}?tab=meta&marea=delivery"}})
    return out


# ------------------------------------------------------------------ L16: the dual lens

def _dual_sql(p: str, one: bool) -> str:
    return f"""
    WITH site AS (
      SELECT SAFE_DIVIDE(SUM(engagedSessions), SUM(sessions)) AS er
      FROM `{p}.ga4_landing_pages`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    ),
    acct AS (
      SELECT SAFE_DIVIDE(SUM(link_clicks), SUM(impressions)) AS ctr
      FROM `{p}.meta_campaigns`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    ),
    m AS (
      SELECT campaign_name, ANY_VALUE(campaign_id) AS campaign_id, ANY_VALUE(account_id) AS account_id,
        COUNT(DISTINCT campaign_id) AS ids, SUM(spend) AS spend, SUM(impressions) AS impressions,
        SUM(link_clicks) AS link_clicks, SAFE_DIVIDE(SUM(link_clicks), SUM(impressions)) AS ctr
      FROM `{p}.meta_campaigns`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end{" AND campaign_id = @cid" if one else ""}
      GROUP BY campaign_name HAVING spend > 0
    ),
    g AS (
      SELECT sessionCampaignName AS campaign_name, SUM(sessions) AS sessions, SUM(engagedSessions) AS engaged,
        SAFE_DIVIDE(SUM(engagedSessions), SUM(sessions)) AS er
      FROM `{p}.ga4_landing_pages`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
        AND REGEXP_CONTAINS(LOWER(IFNULL(sessionSourceMedium, '')), r'(facebook|instagram|meta|fb|ig)')
      GROUP BY 1
    )
    SELECT m.*, g.sessions, g.engaged, g.er, (SELECT er FROM site) AS site_er, (SELECT ctr FROM acct) AS acct_ctr
    FROM m JOIN g USING (campaign_name)
    ORDER BY m.spend DESC LIMIT 40
    """


def dual_read(r: dict) -> dict:
    """One campaign's two lenses on one scale: the click rate against the
    account's own (before the click) and the engagement rate against the
    site's own (after it), and their ratio, the gap. None where a part was
    not read."""
    ctr, acct = _f(r.get("ctr")), _f(r.get("acct_ctr"))
    er, site = _f(r.get("er")), _f(r.get("site_er"))
    ctr_x = ctr / acct if ctr is not None and acct else None
    er_x = er / site if er is not None and site else None
    gap = er_x / ctr_x if er_x is not None and ctr_x else None
    return {"ctr_x": ctr_x, "er_x": er_x, "gap_ratio": gap, "sessions": _f(r.get("sessions")),
            "link_clicks": _f(r.get("link_clicks"))}


def dual_lens(ctx, slug, client, parts, now):
    kinds = ["dual_lens"]
    account = digits((client or {}).get("meta_ad_account_id"))
    if not account or not str((client or {}).get("ga4_property_id") or "").strip():
        return {"read": "complete", "kinds": kinds, "sightings": [], "cleared": {}, "applicable": [],
                "retire_why": "Meta and GA4 are not both connected, so the two lenses cannot be read together."}
    dash, token = ctx["dash"], ctx.get("token")
    start, end = window(client, now)
    his = dash.latest_days(slug, token, ("meta_campaigns", "ga4_landing_pages"), start, end)
    complete = _complete(his, end, ("meta_campaigns", "ga4_landing_pages"))
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    try:
        rows = dash._rows(_dual_sql(p, False), [_p(dash, "slug", slug), _p(dash, "start", start, "DATE"),
                                                 _p(dash, "end", end, "DATE")], token)
    except Exception as exc:  # noqa: BLE001
        return {"read": "unavailable", "kinds": kinds, "sightings": [], "why": type(exc).__name__}
    tz = tz_name(client)
    out = {"read": "complete" if complete else "partial", "kinds": kinds, "sightings": [], "cleared": {}}
    live = live_by_key(ctx, slug, "dual_lens", now)
    for r in rows or []:
        cid = str(r.get("campaign_id") or "")
        if not re.fullmatch(r"\d{1,30}", cid) or int(_f(r.get("ids")) or 0) != 1:
            continue  # a name shared by two campaigns cannot be joined to one of them
        d = dual_read(r)
        if None in (d["ctr_x"], d["er_x"], d["sessions"], d["link_clicks"]):
            continue
        if d["sessions"] < DUAL_MIN or d["link_clicks"] < DUAL_MIN:
            continue  # thin: nothing is concluded
        name = str(r.get("campaign_name") or cid)
        key = cid
        leak = d["ctr_x"] >= 1.25 and d["er_x"] < 0.5
        if not leak:
            if key in live and not in_flight(live[key]):
                out["cleared"][key] = (f"{name}: {d['ctr_x']:.2f} times the account's click rate and "
                                       f"{d['er_x']:.2f} times the site's engagement rate; the two lenses no "
                                       "longer show the high click, low engagement shape. " + AGGREGATE)
            continue
        lid = LO.loop_id(slug, "dual_lens", key)
        out["sightings"].append({
            "kind": "dual_lens", "key": key, "severity": "medium",
            "title": f"{name}: many clicks, low engagement after the click",
            "sentence": (f"{name} draws {d['ctr_x']:.2f} times the account's own click rate, and its visitors "
                         f"engage at {d['er_x']:.2f} times the site's own rate, over {start} to {end}."),
            "lines": [AGGREGATE,
                      f"{d['link_clicks']:,.0f} link clicks counted by Meta; {d['sessions']:,.0f} GA4 sessions from "
                      "Meta sources for this campaign name.",
                      "Where to look: the landing page, the consent banner, the tracking, or the ad's promise."],
            "facts": {"campaign_id": cid, "campaign_name": name, "ctr_x": d["ctr_x"], "er_x": d["er_x"],
                      "gap_ratio": d["gap_ratio"], "sessions": d["sessions"], "link_clicks": d["link_clicks"],
                      "start": str(start), "end": str(end)},
            "premise": {"campaign": cid, "shape": "high click, low engagement"},
            "scope": {"platform": "meta", "account": digits(r.get("account_id")) or account, "timezone": tz,
                      "campaign_ids": [cid], "campaign_name": name},
            "measure": dict(GAP_SPEC),
            "recommend": {"kind": "approved_path", "automatic": False, "path": "drawer_attestation",
                          "label": "Fix the page, the consent or the tracking, then record the change with its address",
                          "href": change_href(slug, lid)},
            "links": {"record_the_change": change_href(slug, lid),
                      "promise_vs_delivery": f"/c/{urllib.parse.quote(slug)}?tab=meta&marea=delivery"}})
    return out


def measure_gap(ctx, slug, client, rec, change, now):
    """L16: the gap ratio for the same campaign, before and after the
    recorded intervention (the scope fixed at apply)."""
    scope = change.get("scope") or {}
    cids = [str(x) for x in scope.get("campaign_ids") or [] if str(x).isdigit()]
    if len(cids) != 1:
        return {"state": "unavailable", "why": "The change names no single campaign to measure."}
    w = (change.get("measurement") or {}).get("windows") or {}
    dash, token = ctx["dash"], ctx.get("token")
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    t = today(client, now)
    got = {}
    for name in ("baseline", "followup"):
        s, e = dt.date.fromisoformat(w[name]["start"]), dt.date.fromisoformat(w[name]["end"])
        e = min(e, t - dt.timedelta(days=1))
        rows = dash._rows(_dual_sql(p, True), [_p(dash, "slug", slug), _p(dash, "start", s, "DATE"),
                                                _p(dash, "end", e, "DATE"), _p(dash, "cid", cids[0])], token)
        r = next((x for x in rows or [] if str(x.get("campaign_id") or "") == cids[0]), None)
        d = dual_read(r) if r else {"gap_ratio": None, "sessions": None, "ctr_x": None, "er_x": None}
        got[name] = {"start": str(s), "end": str(e), "gap_ratio": d["gap_ratio"], "volume": d["sessions"],
                     "ctr_x": d["ctr_x"], "er_x": d["er_x"]}
    full = got["followup"]["end"] == w["followup"]["end"]
    his = dash.latest_days(slug, token, ("meta_campaigns", "ga4_landing_pages"),
                           dt.date.fromisoformat(w["baseline"]["start"]), dt.date.fromisoformat(w["followup"]["end"]))
    ready = full and _complete(his, dt.date.fromisoformat(w["followup"]["end"]), ("meta_campaigns", "ga4_landing_pages"))
    mature = dt.date.fromisoformat((change.get("measurement") or {}).get("mature_on") or w["followup"]["end"])
    if not ready and t > mature:
        return {"state": "unavailable", "why": "The follow up window is not fully collected yet."}
    return {"state": "mature" if ready else "provisional", "baseline": got["baseline"], "followup": got["followup"],
            "why": f"The same campaign's two lenses before and after the recorded change. {AGGREGATE}"}


# ------------------------------------------------------------------ L33: readback and measurement

NODE_FIELDS = "id,account_id,campaign_id,status,effective_status,name,updated_time"
# Round 370 (Meta 5 E2): read with a budget or end time change only.
SCHEDULE_FIELDS = ("daily_budget", "lifetime_budget", "end_time")
# Round 381 (Meta 5 F2): the bid fields, read with a bid change only, and held
# by a lost answer the way the schedule fields are (HELD_FIELDS).
BID_FIELDS = ("bid_amount", "bid_constraints")
HELD_FIELDS = SCHEDULE_FIELDS + BID_FIELDS
READ_FIELDS = ("status", "name") + SCHEDULE_FIELDS + BID_FIELDS


def read_meta(ctx, slug, client, rec, change, now):
    """The live read of a Meta change: Graph GET only (ctx is read only)."""
    scope = change.get("scope") or {}
    account = digits(scope.get("account"))
    why = fence(client, account)
    if why:
        return {"state": "unreadable", "why": why}
    graph = ctx.get("graph")
    if not graph:
        return {"state": "unreadable", "why": "No Meta reader in this pass."}
    call = graph(client)
    if change.get("path") == "drawer_attestation" and rec.get("kind") == "placement":
        return _read_targeting(call, rec, change, account)
    if change.get("path") == "meta_manage":
        if (change.get("after") or {}).get("delivery") == "unknown":
            # Round 222 (review R222-2): the scheduled land pass is the one
            # settler of a lost Meta Manage edit it watches; this read takes
            # its verdict and writes no closing row of its own.
            got = _land_verdict(ctx, slug, change)
            if got is not None:
                return got
        return _read_node(call, change, account)
    return {"state": "unreadable", "why": "This Meta change has no reader."}


def _land_verdict(ctx, slug, change):
    try:
        try:
            import meta_land_pass as MLP
        except ImportError:  # pragma: no cover
            from portal import meta_land_pass as MLP
        ent = str((change.get("scope") or {}).get("entity_id") or (change.get("after") or {}).get("id") or "")
        v = MLP.verdict(ctx.get("db"), slug, str(change.get("run_id") or ""), ent)
    except Exception:  # noqa: BLE001 - no verdict: the node read as before
        return None
    if not v or v.get("state") in ("VOID",):
        return None
    if v.get("state") == "APPLIED":
        return {"state": "verified", "closed_elsewhere": True,
                "why": "Meta shows the change (its write answer had been lost; confirmed by the scheduled read)."}
    if v.get("state") in ("FAILED", "SUPERSEDED"):
        return {"state": "mismatch", "closed_elsewhere": True,
                "why": ("The change did not land: " + (v.get("why") or "it failed.")) if v.get("state") == "FAILED"
                else "A newer change was sent to this object."}
    return {"state": "uncertain", "closed_elsewhere": True,
            "why": "The write's answer was lost; the scheduled read is settling it, and nothing is sent again here."}


def _read_node(call, change, account):
    scope, after, before = change.get("scope") or {}, change.get("after") or {}, change.get("before") or {}
    unknown = after.get("delivery") == "unknown"
    ent = str(scope.get("entity_id") or after.get("id") or "")
    if not ent.isdigit():
        return {"state": "unreadable", "why": "The change names no Meta object."}
    try:
        extra = "".join("," + k for k in HELD_FIELDS if k in (after.get("fields") or ()) and k in after)
        node = call("GET", ent, {"fields": NODE_FIELDS + extra}) or {}
    except Exception as exc:  # noqa: BLE001 - a lost answer stays uncertain until a read lands
        return {"state": "uncertain" if unknown else "unreadable",
                "why": f"The object could not be read ({type(exc).__name__}); "
                       + ("the write's answer was lost, so it stays uncertain and is not sent again."
                          if unknown else "read again later.")}
    observed = {k: node.get(k) for k in ("id", "account_id", "status", "effective_status", "name", "updated_time")}
    observed.update({k: node.get(k) for k in HELD_FIELDS if k in node})
    if digits(node.get("account_id")) != account:
        return {"state": "mismatch", "observed": observed, "why": "The object belongs to another ad account."}
    fields = [k for k in (after.get("fields") or ("status", "name")) if k in READ_FIELDS and k in after]
    want = {k: after[k] for k in fields}
    if not want:
        return {"state": "unreadable", "observed": observed, "why": "The change names no field to read back."}
    seen = {k: node.get(k) for k in want}
    try:
        import meta_manage as MM
    except ImportError:  # pragma: no cover
        from portal import meta_manage as MM

    def norm(values):
        return {k: MM.read_value(k, v) for k, v in values.items()}
    seen, want = norm(seen), norm(want)
    if seen == want:
        return {"state": "verified", "observed": observed,
                "why": "Meta shows the change" + (" (its write answer had been lost)." if unknown else ".")}
    if seen == norm({k: before.get(k) for k in want}):
        return {"state": "mismatch", "observed": observed,
                "why": ("Meta shows the value from before: the write whose answer was lost did not land, so it may be "
                        "prepared again." if unknown else "Meta shows the value from before the change.")}
    return {"state": "mismatch", "observed": observed, "why": "Meta shows another value than the change set."}


def _read_targeting(call, rec, change, account):
    scope, after = change.get("scope") or {}, change.get("after") or {}
    adset = str(after.get("adset_id") or scope.get("adset_id") or "")
    pl = (scope.get("placement") or (rec.get("scope") or {}).get("placement") or {})
    plat, pos = str(pl.get("platform") or ""), str(pl.get("position") or "")
    if not adset.isdigit() or not plat:
        return {"state": "unreadable", "why": "The change names no ad set or placement to read back."}
    try:
        node = call("GET", adset, {"fields": "id,account_id,campaign_id,targeting"}) or {}
    except Exception as exc:  # noqa: BLE001
        return {"state": "unreadable", "why": f"The ad set could not be read ({type(exc).__name__})."}
    t = node.get("targeting") if isinstance(node.get("targeting"), dict) else {}
    observed = {"adset_id": adset, "campaign_id": str(node.get("campaign_id") or ""),
                "publisher_platforms": t.get("publisher_platforms"), f"{plat}_positions": t.get(f"{plat}_positions")}
    if digits(node.get("account_id")) != account:
        return {"state": "mismatch", "observed": observed, "why": "The ad set belongs to another ad account."}
    camps = {str(x) for x in scope.get("campaign_ids") or []}
    if camps and str(node.get("campaign_id") or "") not in camps:
        return {"state": "mismatch", "observed": observed, "why": "The ad set is in another campaign."}
    got = excluded(t, plat, pos)
    if got is True:
        return {"state": "verified", "observed": observed,
                "why": f"The ad set's targeting leaves out {plat} {pos.replace('_', ' ')}."}
    if got is False:
        return {"state": "mismatch", "observed": observed,
                "why": f"The ad set still targets {plat} {pos.replace('_', ' ')}."}
    return {"state": "unreadable", "observed": observed,
            "why": "The targeting could not be matched to this placement's name."}


LEVEL_TABLES = {"campaign": ("meta_campaigns", "meta_actions", "campaign_id"),
                "adset": ("meta_adsets", "meta_actions_ads", "adset_id"),
                "ad": ("meta_ads", "meta_actions_ads", "ad_id")}


def _entity_sql(p: str, level: str) -> str:
    spend_t, act_t, col = LEVEL_TABLES[level]
    return f"""
    WITH s AS (
      SELECT IF(date <= @b_end, 'b', 'f') AS per, SUM(spend) AS spend,
        STRING_AGG(DISTINCT UPPER(IFNULL(currency, '')), ',') AS curs
      FROM `{p}.{spend_t}`
      WHERE client_slug=@slug AND REGEXP_REPLACE(IFNULL(account_id, ''), r'[^0-9]', '') = @account
        AND {col} = @id AND ((date BETWEEN @b_start AND @b_end) OR (date BETWEEN @f_start AND @f_end))
      GROUP BY per
    ),
    a AS (
      SELECT IF(date <= @b_end, 'b', 'f') AS per, SUM(actions) AS res
      FROM `{p}.{act_t}`
      WHERE client_slug=@slug AND {col} = @id AND action_type = @lens
        AND ((date BETWEEN @b_start AND @b_end) OR (date BETWEEN @f_start AND @f_end))
      GROUP BY per
    )
    SELECT s.per, s.spend, s.curs, a.res FROM s LEFT JOIN a USING (per)
    """


def measure_meta(ctx, slug, client, rec, change, now):
    """Cost per result on the exact account, entity and lens stored on the
    change at apply (never the client's current pinned lens)."""
    scope = change.get("scope") or {}
    level, ent = str(scope.get("level") or ""), str(scope.get("entity_id") or "")
    account, lens = digits(scope.get("account")), str(scope.get("lens") or "")
    if level not in LEVEL_TABLES or not ent.isdigit() or not account or not lens:
        return {"state": "unavailable", "why": "The change holds no account, entity or result lens to measure."}
    m = change.get("measurement") or {}
    w = m.get("windows") or {}
    dash, token = ctx["dash"], ctx.get("token")
    t = today(client, now)
    b_s, b_e = dt.date.fromisoformat(w["baseline"]["start"]), dt.date.fromisoformat(w["baseline"]["end"])
    f_s, f_end = dt.date.fromisoformat(w["followup"]["start"]), dt.date.fromisoformat(w["followup"]["end"])
    f_e = min(f_end, t - dt.timedelta(days=1))
    spend_t, act_t, _col = LEVEL_TABLES[level]
    his = dash.latest_days(slug, token, (spend_t, act_t), b_s, f_end)
    if his is None:
        return {"state": "unavailable", "why": "The warehouse coverage could not be read."}
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    rows = dash._rows(_entity_sql(p, level), [
        _p(dash, "slug", slug), _p(dash, "account", account), _p(dash, "id", ent), _p(dash, "lens", lens),
        _p(dash, "b_start", b_s, "DATE"), _p(dash, "b_end", b_e, "DATE"), _p(dash, "f_start", f_s, "DATE"),
        _p(dash, "f_end", f_e, "DATE")], token)
    by = {str(r.get("per")): r for r in rows or []}
    covered = {name: (his.get(tbl) or "") >= f_e.isoformat() for name, tbl in (("spend", spend_t), ("act", act_t))}
    curs = ",".join(str((by.get(k) or {}).get("curs") or "") for k in ("b", "f"))
    cur, mixed = _one_currency(curs)
    if mixed:
        return {"state": "unavailable", "why": mixed}

    def one(k, s, e):
        r = by.get(k) or {}
        spend = _f(r.get("spend")) if r else (0.0 if covered["spend"] else None)
        res = _f(r.get("res")) if r.get("res") is not None else (0.0 if covered["act"] else None)
        cpr = spend / res if spend is not None and res else None
        return {"start": str(s), "end": str(e), "cpr": cpr, "volume": res, "spend": spend, "results": res,
                "currency": cur, "account": account, "entity": f"{level}:{ent}", "lens": lens}
    baseline, followup = one("b", b_s, b_e), one("f", f_s, f_e)
    ready = f_e == f_end and covered["spend"] and covered["act"]
    mature = dt.date.fromisoformat(m.get("mature_on") or w["followup"]["end"])
    if not ready and t > mature:
        return {"state": "unavailable", "why": "The follow up window is not fully collected yet."}
    return {"state": "mature" if ready else "provisional", "baseline": baseline, "followup": followup,
            "why": f"Cost per {lens} for {level} {ent} in ad account {account}, the entity and lens stored at apply."}


def _land_settled(db, slug, run_id, ent, schedule=False, now=None) -> bool:
    try:
        try:
            import meta_land_pass as MLP
        except ImportError:  # pragma: no cover
            from portal import meta_land_pass as MLP
        if not (bool(run_id) and bool(MLP.settled(db, slug, str(run_id), ent))):
            return False
        if schedule:
            # Round 370 (review R370-S3): a budget or end time send that failed
            # only because Meta did not show it yet (late, absent, unreadable)
            # may still land; a newer plan on the same ad set waits until the
            # send's own fail_after (six hours), so a late landing can never
            # silently overwrite a newer budget.
            W = MLP.W
            v = MLP.verdict(db, slug, str(run_id), ent) or {}
            if v.get("state") == W.FAILED and v.get("reason") in W.META_WATCH_REASONS:
                until = W._parse(v.get("fail_after"))
                if until is None or (now or dt.datetime.now(dt.timezone.utc)) < until:
                    return False
        return True
    except Exception:  # noqa: BLE001 - unread keeps it blocked
        return False


UNCHECKED = "Earlier sends to this ad set could not be checked. Try again shortly."


def _watch_hold(MLP, db, slug, d, now):
    """The hold one watch entry puts on its object (a sentence), or None."""
    W = MLP.W
    ent, nonce, land = str(d.get("item") or ""), str(d.get("nonce") or ""), d.get("land") or {}
    until = W._parse(land.get("fail_after"))
    if until is None and W._parse(land.get("sent_at")) is not None:
        until = W._parse(land.get("sent_at")) + W.FAIL_AFTER
    if d.get("state") == W.PENDING:
        when = "until it is read back"
    elif d.get("state") == W.FAILED and land.get("reason") in W.META_WATCH_REASONS:
        if until is not None and now >= until:
            return None
        when = "until " + (until.strftime("%Y-%m-%d %H:%M UTC") if until else "it is read back")
    else:
        return None
    try:
        _held, item = MLP._plan(db, slug, nonce, ent)
        # A plan that is missing or cannot be read keeps the hold.
        fields = set(item.get("change") or ()) if isinstance(item, dict) else set(SCHEDULE_FIELDS)
    except Exception:  # noqa: BLE001
        fields = set(SCHEDULE_FIELDS)
    if not fields & set(HELD_FIELDS):
        return None
    what = "a budget or end time change" if fields & set(SCHEDULE_FIELDS) else "a bid change"   # round 381
    return (f"Object {ent} has {what} that Meta may still apply (run {nonce[:12]}); "
            f"nothing else is sent to it {when}.")


def _watch_holds(db, slug, want, now) -> dict:
    """Round 375 (Codex C370-1): the six hour hold read from the watch
    entries themselves (meta_land_pass), whether or not a follow up holds
    the change and whatever its readback says. A budget or end time send
    still PENDING, or FAILED in a way a later read could overturn (absent,
    late, unreadable), holds its ad set until the send's fail_after. A plan
    that is missing or cannot be read keeps the hold, and so does an entry
    that cannot be understood (it holds its own object only). A watch store
    that cannot be listed raises: the caller holds every object."""
    try:
        import meta_land_pass as MLP
    except ImportError:  # pragma: no cover
        from portal import meta_land_pass as MLP
    out = {}
    for snap in db.collection("clients").document(str(slug)).collection(MLP.WATCH).stream():
        try:
            d = snap.to_dict() or {}
            ent = str(d.get("item") or "")
        except Exception:  # noqa: BLE001 - no object named: nothing to hold
            continue
        if ent not in want or ent in out:
            continue
        try:
            why = _watch_hold(MLP, db, slug, d, now)
        except Exception:  # noqa: BLE001 - review B1: a malformed entry holds its own object
            why = UNCHECKED
        if why:
            out[ent] = why
    return out


def uncertain_items(db, slug: str, ids, now=None, schedule=False) -> dict:
    """{object id: why} for Meta objects with a write whose answer was lost
    and that no node read has reconciled yet: they are not prepared again
    until the readback settles them (verified, or shown not to have landed).
    Read from the follow ups, from changes still waiting in the outbox and,
    for a budget or end time send, from its watch entry (round 375), and
    for a bid send the same way (round 381).
    An unreadable follow up store names nothing (the plan's own claim still
    refuses a second apply of the same plan); watches that cannot be listed
    hold every object when `schedule` says the new plan is a budget or end
    time change (review B1). A naive `now` is taken as UTC."""
    want = {str(i) for i in ids or []}
    now = now or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    out = {}

    def check(c, where):
        if not isinstance(c, dict) or c.get("kind") != "meta":
            return
        after = c.get("after") or {}
        if after.get("delivery") != "unknown":
            return
        rb = (c.get("readback") or {}).get("state") or "pending"
        if rb not in ("pending", "uncertain"):
            return
        ent = str((c.get("scope") or {}).get("entity_id") or after.get("id") or "")
        schedule = bool(set(after.get("fields") or ()) & set(HELD_FIELDS))   # round 381: bids too
        if ent in want and c.get("path") == "meta_manage" and _land_settled(db, slug, c.get("run_id"), ent, schedule,
                                                                            now):
            # Round 222: the scheduled pass settled it (APPLIED, or FAILED with
            # an alert), so it may be prepared again.
            return
        if ent in want:
            out[ent] = (f"Object {ent} has a change whose answer from Meta was lost ({where}); it is read back "
                        "before anything is sent to it again.")
    try:
        for r in LO.list_loops(db, slug):
            for c in r.get("changes") or []:
                check(c, "run " + str(c.get("run_id") or "")[:12])
    except Exception:  # noqa: BLE001
        pass
    try:
        for s in db.collection("clients").document(slug).collection("loop_change_outbox").stream():
            d = s.to_dict() or {}
            if d.get("state") not in ("refused",):
                check(d.get("change"), "waiting to be recorded")
    except Exception:  # noqa: BLE001
        pass
    try:
        for ent, why in _watch_holds(db, slug, want - set(out), now).items():
            out[ent] = why
    except Exception:  # noqa: BLE001 - review B1: unlisted watches hold a budget or end time plan
        if schedule:
            for ent in want - set(out):
                out[ent] = UNCHECKED
    return out


def run_hash(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:20]


PRODUCERS = (("meta_result", meta_result), ("placement", placement), ("dual_lens", dual_lens))
READBACKS = {"meta": read_meta}
MEASURES = {"meta": measure_meta}
