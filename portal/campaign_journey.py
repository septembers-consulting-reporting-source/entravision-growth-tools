"""Round 500 (H11.2): the GA4 landing pages campaign journey, builders and reads.

The owner picks one or more campaigns; H11.3 draws a treemap of the landing
pages those sessions entered on (size by sessions, color by conversion rate)
and a drill for one page: the events and key events on it, the average
engagement time and the next pages visited. This module holds the numbers;
it renders nothing.

Shape. Every read goes through the dashboard's own reader, passed in as
`dash` (dash._rows, dash._p, dash._parr, dash.GCP_PROJECT, dash.BQ_DATASET),
the way ga4_overview does, so the cache, budget and failure rules are the
dashboard's and a test can pass a fake. Every statement is scoped by
client_slug=@slug and date BETWEEN @start AND @end and carries every value
as a parameter. One statement per need, never one per page or campaign:

  read_campaigns      the picker: distinct campaigns with landing sessions
  read_treemap        landing pages for the chosen campaigns (+ one guarded
                      read of the KPI event when the client has one)
  read_page_drill     events, engagement and next pages for one page, three
                      statements, each isolated so one failing or capped
                      read degrades only itself (QA492-2)

Each read has a pure builder beside it (campaign_list, treemap_rows,
page_events, page_engagement, next_pages) that the tests feed hand computed
rows.

Folding, the same everywhere:
  * a campaign that GA4 left empty, NULL or "(not set)" is ONE campaign,
    "(not set)", and it can be picked like any other;
  * a page is its path: the query string and the fragment are cut off in the
    GROUPING (the SQL), not only for display, so /p, /p?gclid=1 and /p#top
    are one page with their sessions added (the rule fetch_funnel's journey
    read already follows). The builders fold again, so a row that reached
    them unfolded still lands on its page.

Unknown is never zero. Landing page rows written before round 492 hold NULL
in sessionKeyEventRate and userEngagementDuration; those sessions are left
out of the rate and the share of sessions the rate rests on is returned
beside it. A page with no sessions has no rate. A table that holds nothing
for this client yet is "not collected", never a row of zeros.
"""
from __future__ import annotations

import datetime as dt
import re

NOT_SET = "(not set)"
# The same threshold fetch_funnel uses for journey edges (a 1 view flow is
# noise wearing a row). tests/test_round500.py pins the two together.
MIN_EDGE_VIEWS = 5
NEXT_PAGES = 10

# SQL fragments. Constant text only; every value is a parameter.
_FOLD_CAMP = "IFNULL(NULLIF(NULLIF(TRIM({col}), ''), '(not set)'), '(not set)')"
_FOLD_PAGE = "IFNULL(NULLIF(REGEXP_REPLACE({col}, r'[?#].*$', ''), ''), '(not set)')"
_QS = re.compile(r"[?#].*$", re.S)


# ------------------------------------------------------------------ folding

def fold_campaign(name) -> str:
    s = str(name or "").strip()
    return s if s and s != NOT_SET else NOT_SET


def fold_page(path) -> str:
    s = _QS.sub("", str(path or "").strip())
    return s or NOT_SET


def _num(v):
    """A warehouse value as a float, or None when it was not read."""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _z(v) -> float:
    n = _num(v)
    return n if n is not None else 0.0


def _date(v):
    if v in (None, ""):
        return None
    if isinstance(v, dt.date):
        return v
    try:
        return dt.date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def chosen(campaigns) -> list[str]:
    """The picked campaigns, folded, unique, in a stable order. Empty means
    every campaign."""
    return sorted({fold_campaign(c) for c in (campaigns or [])})


# ------------------------------------------------------------- SQL helpers

def _table(dash, name: str) -> str:
    return f"`{dash.GCP_PROJECT}.{dash.BQ_DATASET}.{name}`"


def _base_params(dash, slug, start, end) -> list:
    return [dash._p("slug", slug), dash._p("start", start, "DATE"), dash._p("end", end, "DATE")]  # noqa: SLF001


def _camp_filter(dash, col: str, campaigns, folded: bool = False) -> tuple[str, list]:
    """The campaign condition and its parameter. With no campaign picked the
    condition is the constant TRUE (no empty array parameter, which some
    clients refuse). `folded`: `col` already holds the folded name."""
    names = chosen(campaigns)
    if not names:
        return "TRUE", []
    expr = col if folded else _FOLD_CAMP.format(col=col)
    return f"{expr} IN UNNEST(@camps)", [dash._parr("camps", names)]  # noqa: SLF001


def _events_guard_sql(dash) -> str:
    """Two extra rows for any read of ga4_campaign_page_events, in the same
    statement: the first day the table holds for this client ('first'), and
    the latest receipt when it was capped or flagged and reaches the window
    ('cap'). QA492-2: the events report has no event filter, so a very large
    property can reach GA4's row cap; a capped pull publishes nothing and the
    older rows stand, so the newest days are missing and what is read is a
    floor. The same receipt rule as the landing page key events card
    (dashboard, review R261-2, R269-1, R269-2)."""
    ev, cov = _table(dash, "ga4_campaign_page_events"), _table(dash, "ingest_coverage")
    return (f"UNION ALL SELECT 'first' AS kind, '' AS c, CAST(MIN(date) AS STRING) AS a, '' AS b, "
            f"NULL AS x, NULL AS y FROM {ev} WHERE client_slug=@slug "
            f"UNION ALL SELECT 'cap', '', IFNULL(quality, ''), IFNULL(quality_reasons, ''), NULL, NULL FROM ("
            f"SELECT quality, quality_reasons, start_date, end_date FROM {cov} "
            f"WHERE client_slug=@slug AND report='ga4_campaign_page_events' "
            f"AND (IFNULL(quality, 'exact') != 'failed' OR IFNULL(quality_reasons, '') LIKE '%truncated at%') "
            f"ORDER BY published_at DESC LIMIT 1) "
            f"WHERE ((quality='failed' AND quality_reasons LIKE '%truncated at%') OR quality='partial') "
            f"AND IFNULL(end_date, @end) >= @start AND IFNULL(start_date, @start) <= @end")


def events_state(rows, start) -> dict:
    """What the page events table can say for this window, from the 'first'
    and 'cap' rows: collected (any rows for this client at all), floor (a
    capped or flagged pull reaches the window, or the table begins after the
    window starts) and the plain words for each."""
    first, cap = None, None
    for r in rows or []:
        if r.get("kind") == "first":
            first = _date(r.get("a"))
        elif r.get("kind") == "cap":
            cap = (str(r.get("a") or ""), str(r.get("b") or ""))
    out = {"collected": first is not None, "floor": False, "first_day": first, "notes": []}
    if first is None:
        out["notes"].append("Events on this page are not collected for this client yet.")
        return out
    if cap is not None:
        out["floor"] = True
        if "truncated at" in cap[1]:
            out["notes"].append("The latest events read reached the row limit Google allows and was not saved, "
                                "so the newest days are missing. These counts are a floor.")
        else:
            out["notes"].append("Google flagged the latest events read (" + (cap[1] or "partial") + "), "
                                "so these counts are a floor.")
    if start is not None and first > start:
        out["floor"] = True
        out["notes"].append(f"Events are collected from {first.isoformat()}, after this window starts, "
                            "so these counts are a floor.")
    return out


# ------------------------------------------------------------ the picker

def campaigns_sql(dash) -> str:
    c = _FOLD_CAMP.format(col="sessionCampaignName")
    return (f"SELECT {c} AS c, SUM(sessions) AS s FROM {_table(dash, 'ga4_landing_pages')} "
            f"WHERE client_slug=@slug AND date BETWEEN @start AND @end GROUP BY c")


def campaign_list(rows) -> list[dict]:
    """Distinct campaigns, folded and merged, most sessions first, then by
    name. A campaign with no sessions in the window stays pickable at 0
    (its rows were read, so 0 is a read value here)."""
    acc: dict = {}
    for r in rows or []:
        name = fold_campaign(r.get("c"))
        acc[name] = acc.get(name, 0.0) + _z(r.get("s"))
    return [{"name": n, "sessions": s, "not_set": n == NOT_SET}
            for n, s in sorted(acc.items(), key=lambda kv: (-kv[1], kv[0]))]


def read_campaigns(dash, slug: str, token: str, start, end) -> list[dict] | None:
    try:
        rows = dash._rows(campaigns_sql(dash), _base_params(dash, slug, start, end), token)  # noqa: SLF001
    except Exception:  # noqa: BLE001 - the caller shows the picker as unavailable
        return None
    return campaign_list(rows)


# ------------------------------------------------------------- the treemap

def treemap_sql(dash, campaigns) -> tuple[str, list]:
    cond, extra = _camp_filter(dash, "sessionCampaignName", campaigns)
    c = _FOLD_CAMP.format(col="sessionCampaignName")
    page = _FOLD_PAGE.format(col="landingPagePlusQueryString")
    # b: sessions that held a key event (GA4's session key event rate times
    # the sessions it is a rate of, QA492-3: weighted by sessions, never an
    # average of rates). n: sessions whose rate was not read (rows from
    # before round 492): unknown, kept out of the rate, never counted as 0.
    sql = (f"SELECT {c} AS c, {page} AS page, SUM(IFNULL(sessions, 0)) AS s, "
           f"SUM(IF(sessionKeyEventRate IS NULL, 0, IFNULL(sessions, 0) * sessionKeyEventRate)) AS b, "
           f"SUM(IF(sessionKeyEventRate IS NULL, IFNULL(sessions, 0), 0)) AS n, "
           f"SUM(keyEvents) AS k "
           f"FROM {_table(dash, 'ga4_landing_pages')} "
           f"WHERE client_slug=@slug AND date BETWEEN @start AND @end AND {cond} "
           f"GROUP BY c, page")
    return sql, extra


def kpi_sql(dash, campaigns) -> tuple[str, list]:
    """The client's primary KPI event on each page for the chosen campaigns,
    from the page events table, with the 'first' and 'cap' guard rows."""
    cond, extra = _camp_filter(dash, "sessionCampaignName", campaigns)
    c = _FOLD_CAMP.format(col="sessionCampaignName")
    page = _FOLD_PAGE.format(col="pagePath")
    sql = (f"SELECT 'kpi' AS kind, {c} AS c, {page} AS a, '' AS b, SUM(keyEvents) AS x, SUM(eventCount) AS y "
           f"FROM {_table(dash, 'ga4_campaign_page_events')} "
           f"WHERE client_slug=@slug AND date BETWEEN @start AND @end AND eventName=@kpi AND {cond} "
           f"GROUP BY c, a " + _events_guard_sql(dash))
    return sql, extra


def treemap_rows(rows, kpi_event: str = "", kpi_rows=None, start=None) -> dict:
    """Landing page tiles for the chosen campaigns.

    rows: (c, page, s, b, n, k) per campaign and page, from treemap_sql.
    kpi_rows: kpi_sql's rows, or None when there is no KPI event or its read
    failed.

    Conversion rate, per the owner's decision: the client's primary KPI event
    when one is set, otherwise sessions with any key event.
      * any key event: sum(sessions x sessionKeyEventRate) / sessions whose
        rate was read. GA4's own session rate, weighted by sessions, so it
        never passes 100%. rate_known is the share of the page's sessions it
        rests on; below 1 means older rows had no rate.
      * KPI event: the KPI's key events recorded on the page by the chosen
        campaigns' sessions, per landing session on that page. GA4's landing
        page report does not split sessions by event, so this counts events,
        not converting sessions, and an event on the page may come from a
        session that entered elsewhere. It can pass 100%, and the basis says
        so. When the events read is a floor the rate is too.
    """
    pages: dict = {}
    for r in rows or []:
        page = fold_page(r.get("page"))
        g = pages.setdefault(page, {"page": page, "sessions": 0.0, "with_key_event": 0.0, "rate_unknown": 0.0,
                                    "key_events": 0.0, "campaigns": set()})
        s = _z(r.get("s"))
        g["sessions"] += s
        g["with_key_event"] += _z(r.get("b"))
        g["rate_unknown"] += min(_z(r.get("n")), s) if s else 0.0
        g["key_events"] += _z(r.get("k"))
        if s > 0:
            g["campaigns"].add(fold_campaign(r.get("c")))

    kpi_event = str(kpi_event or "").strip()
    basis, state, kpi = "any_key_event", None, {}
    notes = []
    if kpi_event and kpi_rows is not None:
        state = events_state(kpi_rows, start)
        if state["collected"]:
            basis = "kpi_event"
            for r in kpi_rows:
                if r.get("kind") == "kpi":
                    p = fold_page(r.get("a"))
                    kpi[p] = kpi.get(p, 0.0) + _z(r.get("x"))
            notes.append(f"Conversion rate is {kpi_event} per landing session: {kpi_event} events on the page by "
                         "these campaigns' sessions, divided by the sessions that entered on it. It counts events, "
                         "not sessions, so it can pass 100%.")
            notes += state["notes"]
        else:
            notes.append(f"The conversion event {kpi_event} is not collected per page yet, so conversion rate "
                         "is sessions with any key event.")
    elif kpi_event:
        notes.append(f"The conversion event {kpi_event} could not be read per page just now, so conversion "
                     "rate is sessions with any key event.")
    if basis == "any_key_event":
        notes.append("Conversion rate is the share of sessions with any key event, from GA4.")

    out_rows, zero, partial = [], [], False
    for g in pages.values():
        s = g["sessions"]
        if s <= 0:
            zero.append(g["page"])
            continue
        known = s - g["rate_unknown"]
        row = {"page": g["page"], "sessions": s, "key_events": g["key_events"],
               "campaigns": sorted(g["campaigns"]), "rate_known": known / s,
               "any_rate": (g["with_key_event"] / known) if known > 0 else None}
        if basis == "kpi_event":
            row["kpi_events"] = kpi.get(g["page"], 0.0)
            row["rate"] = row["kpi_events"] / s
            row["rate_floor"] = bool(state and state["floor"])
        else:
            row["rate"] = row["any_rate"]
            row["rate_floor"] = False
            partial = partial or known < s
        out_rows.append(row)
    out_rows.sort(key=lambda r: (-r["sessions"], r["page"]))
    if partial:
        notes.append("Some days were collected before GA4's session key event rate was read; those sessions "
                     "are left out of the rate, never counted as zero.")
    return {"rows": out_rows, "basis": basis, "kpi_event": kpi_event if basis == "kpi_event" else "",
            "total_sessions": sum(r["sessions"] for r in out_rows), "zero_session_pages": sorted(zero),
            "rate_floor": bool(basis == "kpi_event" and state and state["floor"]), "notes": notes}


def read_treemap(dash, slug: str, token: str, start, end, campaigns=None, kpi_event: str = "") -> dict | None:
    """Two statements at most: the landing pages, and (only with a KPI
    event) the KPI on each page. The KPI read is guarded on its own: when it
    fails the tiles stay and the rate falls back to any key event, saying so."""
    base = _base_params(dash, slug, start, end)
    sql, extra = treemap_sql(dash, campaigns)
    try:
        rows = dash._rows(sql, base + extra, token)  # noqa: SLF001
    except Exception:  # noqa: BLE001 - the caller shows the treemap as unavailable
        return None
    kpi_rows = None
    kpi_event = str(kpi_event or "").strip()
    if kpi_event:
        ksql, kextra = kpi_sql(dash, campaigns)
        try:
            kpi_rows = dash._rows(ksql, base + [dash._p("kpi", kpi_event)] + kextra, token)  # noqa: SLF001
        except Exception:  # noqa: BLE001 - only the KPI rate degrades
            kpi_rows = None
    out = treemap_rows(rows, kpi_event, kpi_rows, start)
    out["campaigns"] = chosen(campaigns)
    return out


# ------------------------------------------------------------ the page drill

def events_sql(dash, campaigns) -> tuple[str, list]:
    cond, extra = _camp_filter(dash, "sessionCampaignName", campaigns)
    page = _FOLD_PAGE.format(col="pagePath")
    sql = (f"SELECT 'ev' AS kind, '' AS c, IFNULL(NULLIF(eventName, ''), '(not set)') AS a, '' AS b, "
           f"SUM(eventCount) AS x, SUM(keyEvents) AS y "
           f"FROM {_table(dash, 'ga4_campaign_page_events')} "
           f"WHERE client_slug=@slug AND date BETWEEN @start AND @end AND {page}=@page AND {cond} "
           f"GROUP BY a " + _events_guard_sql(dash))
    return sql, extra


def page_events(rows, start=None) -> dict:
    """Events and key events on the page, most frequent first. A floor when
    the events read was capped or flagged, and the notes say so."""
    state = events_state(rows, start)
    acc: dict = {}
    for r in rows or []:
        if r.get("kind") != "ev":
            continue
        name = str(r.get("a") or NOT_SET)
        e = acc.setdefault(name, {"event": name, "count": 0.0, "key_events": 0.0})
        e["count"] += _z(r.get("x"))
        e["key_events"] += _z(r.get("y"))
    events = sorted(acc.values(), key=lambda e: (-e["count"], e["event"])) if state["collected"] else []
    return {"available": True, "collected": state["collected"], "floor": state["floor"],
            "events": events, "total": sum(e["count"] for e in events),
            "key_events": sum(e["key_events"] for e in events), "notes": state["notes"]}


def engagement_sql(dash, campaigns) -> tuple[str, list]:
    cond, extra = _camp_filter(dash, "sessionCampaignName", campaigns)
    c = _FOLD_CAMP.format(col="sessionCampaignName")
    page = _FOLD_PAGE.format(col="pagePath")
    # One row per day and campaign: activeUsers is a distinct count and is
    # only meaningful inside the cell GA4 counted it in (QA492-3). The
    # builder decides what may be said once cells are combined.
    sql = (f"SELECT CAST(date AS STRING) AS d, {c} AS c, SUM(screenPageViews) AS v, "
           f"SUM(userEngagementDuration) AS e, SUM(activeUsers) AS u, "
           f"COUNTIF(userEngagementDuration IS NULL OR activeUsers IS NULL) AS nn, COUNT(*) AS rr "
           f"FROM {_table(dash, 'ga4_campaign_page_engagement')} "
           f"WHERE client_slug=@slug AND date BETWEEN @start AND @end AND {page}=@page AND {cond} "
           f"GROUP BY d, c")
    return sql, extra


def page_engagement(rows) -> dict:
    """Average engagement time on the page.

    QA492-3: activeUsers is a distinct count. GA4 counts a person once per
    day and campaign cell; over several days or campaigns the same person is
    in several cells, so sum(activeUsers) over cells is larger than the
    distinct users of the window, and nothing in the table gives the latter.

    What is said, and why:
      * per_view_s = sum(userEngagementDuration) / sum(screenPageViews).
        Both are additive, so this is exact for any window and any set of
        campaigns.
      * per_user_s = sum(userEngagementDuration) / sum(activeUsers) over the
        cells (the ratio of each day and campaign weighted by its users).
        Exact when the window is one cell (one day, one campaign, one page
        row): that is GA4's own figure. Otherwise it is average engagement
        per user per day, and because distinct users can only be fewer than
        the summed ones, GA4's figure for the whole window is at least this:
        a floor, returned with per_user_exact False and a note. A weighted
        average of daily averages by views was considered and not used: it
        mixes two denominators and is neither GA4's number nor a bound on it.
    Cells with a NULL duration or user count are left out of both sums and
    flagged (unknown, never zero).
    """
    e = v = u = ev = 0.0
    cells = raw = 0
    unknown = False
    for r in rows or []:
        if _z(r.get("nn")) > 0:
            unknown = True
        dur, views, users = _num(r.get("e")), _num(r.get("v")), _num(r.get("u"))
        if dur is None:
            unknown = True
            continue
        cells += 1
        raw += int(_z(r.get("rr")) or 1)
        if views is not None and views > 0:
            v += views
            ev += dur
        if users is not None and users > 0:
            u += users
            e += dur
    if not cells:
        return {"available": True, "collected": False, "per_view_s": None, "per_user_s": None,
                "per_user_exact": False, "views": 0.0, "notes": ["Engagement on this page is not collected for "
                                                                 "these campaigns in this window."]}
    exact = cells == 1 and raw == 1 and not unknown
    notes = []
    if u > 0 and not exact:
        notes.append("Average engagement time per user is per user per day: GA4 counts a person once a day in "
                     "each campaign, so over this window the true average is at least this.")
    if unknown:
        notes.append("Some days have no engagement time recorded; they are left out, never counted as zero.")
    return {"available": True, "collected": True, "views": v,
            "per_view_s": (ev / v) if v > 0 else None,
            "per_user_s": (e / u) if u > 0 else None,
            "per_user_exact": bool(exact and u > 0), "notes": notes}


def next_pages_sql(dash, campaigns) -> tuple[str, list]:
    """Next pages from ga4_journeys referrer edges, the way fetch_funnel
    reads them (dashboard.py, its journey edges read): the query string and
    fragment are stripped in the grouping, the site's own host is the modal
    referrer host over the whole site (nothing hardcoded), and only internal
    edges from @page to a different page count. Unlike fetch_funnel this
    returns each chosen campaign's edges unthresholded; the 5 view rule is
    applied once the chosen campaigns are merged (next_pages), so two
    campaigns with 3 views each make one real flow of 6. fetch_funnel itself
    is unchanged."""
    cond, extra = _camp_filter(dash, "c", campaigns, folded=True)
    c = _FOLD_CAMP.format(col="sessionCampaignName")
    sql = (f"WITH raw AS ("
           f"SELECT NET.HOST(pageReferrer) AS host, {c} AS c, "
           f"REGEXP_REPLACE(REGEXP_REPLACE(pageReferrer, r'^https?://[^/]+', ''), r'[?#].*$', '') AS frm, "
           f"REGEXP_REPLACE(pagePathPlusQueryString, r'[?#].*$', '') AS nxt, "
           f"SUM(screenPageViews) AS v "
           f"FROM {_table(dash, 'ga4_journeys')} "
           f"WHERE client_slug=@slug AND date BETWEEN @start AND @end AND pageReferrer LIKE 'http%' "
           f"GROUP BY host, c, frm, nxt), "
           f"own AS (SELECT host FROM raw GROUP BY host ORDER BY SUM(v) DESC LIMIT 1) "
           f"SELECT 'host' AS kind, '' AS c, host AS nxt, 0 AS v FROM own "
           f"UNION ALL SELECT 'edge', c, nxt, SUM(v) FROM raw "
           f"WHERE host = (SELECT host FROM own) AND frm = @page AND nxt != '' AND nxt != frm "
           f"AND {cond} "
           f"GROUP BY c, nxt")
    return sql, extra


def next_pages(rows, page: str, limit: int = NEXT_PAGES) -> dict:
    """The pages viewed next from `page`, merged over the chosen campaigns,
    most views first. Edges under MIN_EDGE_VIEWS after the merge are dropped
    and their views returned as small_views. Referrer edges, not session
    paths: an edge counts every view whose previous page was this one,
    whether or not the session entered here."""
    page = fold_page(page)
    host, acc = None, {}
    for r in rows or []:
        if r.get("kind") == "host":
            host = str(r.get("nxt") or "") or None
            continue
        if r.get("kind") != "edge":
            continue
        nxt = fold_page(r.get("nxt"))
        if nxt == page or nxt == NOT_SET:
            continue
        acc[nxt] = acc.get(nxt, 0.0) + _z(r.get("v"))
    kept = sorted(((n, v) for n, v in acc.items() if v >= MIN_EDGE_VIEWS), key=lambda kv: (-kv[1], kv[0]))
    small = sum(v for v in acc.values() if v < MIN_EDGE_VIEWS)
    return {"available": True, "site_host": host,
            "next": [{"page": n, "views": v} for n, v in kept[:limit]],
            "more_views": sum(v for _n, v in kept[limit:]), "small_views": small,
            "notes": ["Next pages come from the page each view was referred from, not from whole visits."]}


def read_page_drill(dash, slug: str, token: str, start, end, page: str, campaigns=None) -> dict:
    """Three statements for one page, each guarded on its own: a failed one
    is {"available": False} and the other two stand."""
    page = fold_page(page)
    base = _base_params(dash, slug, start, end) + [dash._p("page", page)]  # noqa: SLF001
    out = {"page": page, "campaigns": chosen(campaigns)}
    for key, sql_fn, build in (("events", events_sql, lambda rows: page_events(rows, start)),
                               ("engagement", engagement_sql, page_engagement),
                               ("next", next_pages_sql, lambda rows: next_pages(rows, page))):
        sql, extra = sql_fn(dash, campaigns)
        try:
            out[key] = build(dash._rows(sql, base + extra, token))  # noqa: SLF001
        except Exception:  # noqa: BLE001 - this part is unavailable, the rest stands
            out[key] = {"available": False, "notes": ["This could not be read just now."]}
    return out
