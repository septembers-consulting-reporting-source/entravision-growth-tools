"""GA4 Overview: the first GA4 sub-tab (round 111).

Jefe, 2026-09-24, after reviewing DRIP's Looker Studio GA4 template: "I like
how the looker template is set up though for GA4 that is very smooth ... I
dont want you to remove what we have for ga4 entirely but if the first google
tab can look like that it would be great."

So this is one screen in that shape, placed FIRST, with every existing GA4
sub-tab (Acquisition, Funnel & actions, Landing pages, Timing, Audience &
location) kept exactly as it was behind it:

  1. one filter bar (channel, country, device, key event) that drives every
     tile below it, beside the date control the page already has;
  2. two KPI rows, traffic and outcomes, each number with its change against
     the equal length prior period;
  3. one trend chart that draws this period and the prior period on the same
     axes, with the change log's dated entries marked on it;
  4. channel, device and country side by side;
  5. the funnel and the landing page table on the first screen, each landing
     page metric with its own change column.

What it keeps from ours and the template lacks: exact unique users when GA4's
own undimensioned total exists for the window (summed users wear "approx"),
the key event picker, the change log markers, and the rule that a number that
was not read is shown as unavailable, never as zero.

Data. The template filters channel, country and device together; no existing
table carries two of those three dimensions (ga4_traffic has channel,
ga4_geo country, ga4_devices device). The pipeline therefore adds three
reports in this round: ga4_overview (date x channel group x country x device),
ga4_overview_pages (the same plus landing page, 60 days) and
ga4_overview_events (the same plus event name, 60 days, limited to the
client's key events and funnel events). Until the first sync fills them the
Overview renders from the tables the tab already reads, with the filters
visibly switched off and a line saying why, never an empty page.

Pure module: every warehouse read goes through the dashboard's own reader,
passed in, so the cache, budget and failure rules are the dashboard's.
"""
from __future__ import annotations

import datetime as dt
import re
import html
import math
import urllib.parse

try:  # round 963: the cube, the ledger, pages and events read at once
    from read_together import together
except ImportError:  # pragma: no cover - package import
    from portal.read_together import together

# (query param, internal name, label)
FILTERS = (("ovc", "channel", "Channel"), ("ovg", "country", "Country"),
           ("ovd", "device", "Device"))
TREND_METRICS = (("sessions", "Sessions"), ("users", "Users"),
                 ("key_events", "Key events"), ("revenue", "Revenue"))
PAGE_ROWS = 12
GEO_ROWS = 8

# The standard GA4 recommended events a funnel is usually built from. The
# events report is limited to these plus the client's own key events and
# configured funnel events, which is what keeps it inside GA4's row limits.
STANDARD_FUNNEL_EVENTS = (
    "view_item_list", "view_item", "select_item", "add_to_cart",
    "view_cart", "begin_checkout", "add_shipping_info", "add_payment_info",
    "purchase", "generate_lead", "sign_up", "form_start", "form_submit",
    "complete_registration", "start_trial", "qualify_lead",
)

# Round 167 (docket Oct 8, item 4): until these bars use our own grouping,
# they say whose groups they are.
GA4_GROUPS_NOTE = ("These are GA4&#39;s own channel groups. How we group your traffic, on the "
                   "GA4 tab, shows our grouping with its reasons.")
CSS_CLASS = "ov"


def clean_filters(args) -> dict:
    """The three filters from the request, bounded. Empty means all."""
    out = {}
    for param, name, _label in FILTERS:
        v = (args.get(param) or "").strip()[:80]
        out[name] = v
    return out


def active(filters: dict) -> bool:
    return any((filters or {}).get(n) for _p, n, _l in FILTERS)


def prior_window(start: dt.date, end: dt.date):
    window = (end - start).days + 1
    prior_end = start - dt.timedelta(days=1)
    prior_start = prior_end - dt.timedelta(days=window - 1)
    return window, prior_start, prior_end


def _md(d: dt.date, year: bool) -> str:
    return f"{d.strftime('%b')} {d.day}" + (f", {d.year}" if year else "")


def prior_label(start, end):
    """Queue H4: the prior range named next to every change, once per render.
    (short, full): short is "vs Oct 4 to Oct 12", with a year only on a prior
    date that falls in another year than the selected range ends in; full
    carries both years for the title. None without both dates."""
    start, end = _as_date(start), _as_date(end)
    if not start or not end or end < start:
        return None
    _w, ps, pe = prior_window(start, end)
    short = f"vs {_md(ps, ps.year != end.year)} to {_md(pe, pe.year != end.year)}"
    full = f"Compared with {_md(ps, True)} to {_md(pe, True)}"
    return short, full


COMPARE_NOTE_MAX = 3      # round 486: changes named in the comparison note


def comparison_marks(marks, start, end) -> list:
    """Round 486 (queue H2, Jefe on Example Nonprofit): the logged changes that fall
    between the first day of the equal length prior range and the last day
    of the current one, as [(date, title)], newest first (same day: the
    later logged first). Any kind counts: a measurement fix moves a number
    as surely as a pause does."""
    start, end = _as_date(start), _as_date(end)
    if not start or not end or end < start:
        return []
    _w, ps, _pe = prior_window(start, end)
    hits = []
    for n, m in enumerate(marks or []):
        if not isinstance(m, dict):
            continue
        d = _as_date(str(m.get("date") or m.get("at") or "")[:10])
        if d and ps <= d <= end:
            hits.append((d, n, " ".join(str(m.get("title") or "").split()) or "A change"))
    hits.sort(reverse=True)
    return [(d, t) for d, _n, t in hits]


def _clip(text: str, n: int = 90) -> str:
    text = text.rstrip(" .;")
    if len(text) <= n:
        return text
    cut = text[:n].rsplit(" ", 1)[0] or text[:n]
    return cut.rstrip(" ,;") + "\u2026"


def comparison_note(marks, start, end) -> str:
    """Round 486: one short line near the changes when a logged change sits
    inside the comparison, so a week over week read that crosses it says
    so. At most COMPARE_NOTE_MAX named, then "and N more". Empty when none."""
    hits = comparison_marks(marks, start, end)
    if not hits:
        return ""
    end = _as_date(end)
    shown = hits[:COMPARE_NOTE_MAX]
    named = "; ".join(f"{_md(d, d.year != end.year)}, {html.escape(_clip(t))}" for d, t in shown)
    more = len(hits) - len(shown)
    if more:
        named += f" and {more} more"
    if len(hits) == 1:
        text = (f"A logged change falls inside this comparison: {named}. "
                "Moves across it may come from that change.")
    else:
        text = (f"Logged changes fall inside this comparison: {named}. "
                "Moves across it may come from those changes.")
    return f"<p class='ov-cmpnote' role='note' data-cmp-note>{text}</p>"


def _vs_parts(vs) -> tuple:
    if not vs:
        return "", ""
    short, full = vs
    return (f" title='{html.escape(full, quote=True)}'",
            f" <small class='ov-vs'>{html.escape(short)}</small>")


def _f(v) -> float:
    try:
        return float(v) if v not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


# ------------------------------------------------------------------ reads

def fetch(dash, slug: str, token: str, start: dt.date, end: dt.date,
          filters: dict, property_id: str | None = None,
          sections: tuple = ("pages", "events")) -> dict | None:
    """The cube read. None when the overview tables are missing or have no
    rows for this window: the caller then builds the fallback from the data
    the tab already read. A failure is never rendered as zero.

    Round 126 (Codex's round 125 review, R125-08): `property_id` is the
    client's current GA4 property, named the way receipts name it
    (coverage.account_of). A day is read for this view only when the
    publication in force for it read this property (covered)."""
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    window, prior_start, _prior_end = prior_window(start, end)
    params = [dash._p("slug", slug), dash._p("start", start, "DATE"),
              dash._p("end", end, "DATE"),
              dash._p("prior_start", prior_start, "DATE"),
              dash._p("ch", filters.get("channel", "")),
              dash._p("co", filters.get("country", "")),
              dash._p("dv", filters.get("device", ""))]
    # Round 112 (Codex R07): sessions that held a key event, from GA4's own
    # session key event rate, so the rate can never pass 100%. Rows written
    # before the column existed make it unknown (kn > 0), never a guess.
    metrics = ("SUM(sessions) AS a, SUM(totalUsers) AS b, SUM(newUsers) AS c, "
               "SUM(engagedSessions) AS d, SUM(userEngagementDuration) AS e, "
               "SUM(keyEvents) AS g, SUM(ecommercePurchases) AS h, "
               "SUM(purchaseRevenue) AS i, "
               "SUM(sessions * sessionKeyEventRate) AS k, "
               "COUNTIF(sessionKeyEventRate IS NULL AND sessions > 0) AS kn")
    sql = f"""
    WITH base AS (
      SELECT date, IFNULL(sessionDefaultChannelGroup, '(not set)') AS ch,
             IFNULL(country, '(not set)') AS co,
             IFNULL(deviceCategory, '(not set)') AS dv,
             sessions, totalUsers, newUsers, engagedSessions,
             userEngagementDuration, keyEvents, ecommercePurchases,
             purchaseRevenue, sessionKeyEventRate
      FROM `{p}.ga4_overview`
      WHERE client_slug = @slug AND date BETWEEN @prior_start AND @end{{SKIP_OV}}
    ),
    f AS (
      SELECT *, IF(date >= @start, 'cur', 'pri') AS per FROM base
      WHERE (@ch = '' OR ch = @ch) AND (@co = '' OR co = @co)
        AND (@dv = '' OR dv = @dv)
    )
    SELECT 'kpi' AS kind, per AS k1, '' AS k2, {metrics} FROM f GROUP BY per
    UNION ALL SELECT 'day', per, CAST(date AS STRING), {metrics} FROM f GROUP BY per, date
    UNION ALL SELECT 'chan', per, ch, {metrics} FROM f GROUP BY per, ch
    UNION ALL SELECT 'dev', per, dv, {metrics} FROM f GROUP BY per, dv
    UNION ALL SELECT 'geo', per, co, {metrics} FROM f GROUP BY per, co
    UNION ALL SELECT 'opt', 'ch', ch, {metrics} FROM base WHERE date >= @start GROUP BY ch
    UNION ALL SELECT 'opt', 'co', co, {metrics} FROM base WHERE date >= @start GROUP BY co
    UNION ALL SELECT 'opt', 'dv', dv, {metrics} FROM base WHERE date >= @start GROUP BY dv
    """
    _failed = object()

    def _cube(skip_from: dict):
        try:
            return dash._rows(sql_for(skip_from), _with_skip(dash, params, skip_from, "ov"), token)
        except Exception:  # noqa: BLE001 - missing table or failed read: fall back
            return _failed

    def sql_for(skip_from: dict) -> str:
        return sql.replace("{SKIP_OV}", _skip(skip_from, "ov"))

    # Round 963: the ledger, the cube, pages and events read at once. Before,
    # the cube waited on the ledger (with a property known), and pages and
    # events waited on the cube, four reads deep. Each is read first as if no
    # day were another property's, which is the statement and the parameters
    # used whenever the ledger names no such day (almost always). A table the
    # ledger does name days for is read again with those days left out, as
    # before, and its first answer is dropped. The answers are used exactly as
    # before: a failed or empty cube still returns None, pages and events
    # still only count when the cube answered.
    # Review R963-2: each early answer, or what it raised, is held and only
    # taken where the read used to happen, so nothing raises that the old
    # order would never have read.
    def _held(read):
        def run():
            try:
                return True, read()
            except Exception as exc:  # noqa: BLE001 - raised by _take where the read used to be
                return False, exc
        return run

    def _take(held):
        ok, value = held
        if not ok:
            raise value
        return value

    want_pg, want_ev = "pages" in sections, "events" in sections
    reads = [_held(lambda: _fetch_coverage(dash, p, params, token)), lambda: _cube({})]
    if want_pg:
        reads.append(_held(lambda: _fetch_pages(dash, p, list(params), token, "")))
    if want_ev:
        reads.append(_held(lambda: _fetch_events(dash, p, list(params), token, "")))
    got = together(*reads)
    cov_held, rows = got[0], got[1]
    pages0 = got[2] if want_pg else None
    events0 = got[2 + want_pg] if want_ev else None
    other = {}
    if property_id is not None:
        coverage = _take(cov_held)
        other = other_property_days(coverage, str(property_id or "").strip(), prior_start, end)
    # Round 126 (R125-08): with the current property known, the days whose
    # standing rows were read from another property are left out of every
    # sum: they are that property's numbers.
    if other.get("ov"):
        rows = _cube(other)
    if rows is _failed:
        return None
    opts = [r for r in rows if r.get("kind") == "opt"]
    if not opts:
        return None
    out = shape(rows, start, end)
    out["source"] = "cube"
    out["coverage"] = _take(cov_held)
    if property_id is not None:
        out["property"] = str(property_id or "").strip()
        out["other_property_days"] = other
    # Round 132: a watched segment (loop_reports) reads only what its metric
    # needs; the page reads both, exactly as before.
    if want_pg:
        out["pages"] = (_fetch_pages(dash, p, _with_skip(dash, params, other, "pg"), token, _skip(other, "pg"))
                        if other.get("pg") else _take(pages0))
    if want_ev:
        out["events"] = (_fetch_events(dash, p, _with_skip(dash, params, other, "ev"), token, _skip(other, "ev"))
                         if other.get("ev") else _take(events0))
    return out


def other_property_days(coverage, prop: str, lo: dt.date, hi: dt.date) -> dict:
    """{table: [day]} for the days in [lo, hi] whose standing rows were read
    from a GA4 property other than `prop` (the publication in force for the
    day names another property and read the day). An accountless
    publication is not another property: its days stay, as unknown."""
    out = {}
    recs_by = (coverage or {}).get("records") if isinstance((coverage or {}).get("records"), dict) else {}
    if not prop or not recs_by:
        return out
    for table, recs in recs_by.items():
        days, d = [], lo
        while d <= hi:
            day = d.isoformat()
            rec = governing(recs, day)
            if rec is not None and day <= rec["end"] and rec.get("account") not in (None, prop):
                days.append(day)
            d += dt.timedelta(days=1)
        if days:
            out[table] = days
    return out


def _skip(other: dict, table: str) -> str:
    """The SQL clause leaving another property's days out, or nothing."""
    return " AND date NOT IN UNNEST(@xdays)" if (other or {}).get(table) else ""


def _with_skip(dash, params: list, other: dict, table: str) -> list:
    days = (other or {}).get(table)
    return list(params) + ([dash._parr("xdays", days, "DATE")] if days else [])


TABLE_KEYS = {"from": "ov", "to": "ov", "pages_from": "pg", "pages_to": "pg", "events_from": "ev",
              "events_to": "ev"}
LEDGER_REPORTS = {"overview": "ov", "overview_pages": "pg", "overview_events": "ev"}


def _merge(intervals: list) -> list:
    out = []
    for s_, e_, f_ in sorted(intervals, key=lambda x: (x[2], x[0])):
        if out and out[-1][2] == f_ and s_ <= _next_day(out[-1][1]):
            if e_ > out[-1][1]:
                out[-1] = (out[-1][0], e_, f_)
        else:
            out.append((s_, e_, f_))
    return out


def _next_day(d: str) -> str:
    try:
        return (dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat()
    except ValueError:
        return d


def _fetch_coverage(dash, p: str, params: list, token: str) -> dict:
    """Round 113 (Codex R08, reopened). What the pipeline actually read:
    the successful pull windows recorded in `ingest_coverage`, merged, with
    the holes between them kept. A day inside a recorded window with no row
    is a real zero; a day outside every window is unknown, whatever rows
    exist around it. The events cube's windows carry the event list they
    were pulled under, so an event is covered only by the windows that
    asked for it. With no ledger rows yet, every day without a row is
    unknown (no first and last day inference)."""
    # Round 115: the whole row as JSON, so the read works before and after
    # the pipeline's setup adds the quality columns (a row written before
    # them reads as exact, which is what it was published as).
    sql = f"""
    SELECT TO_JSON_STRING(t) AS j
    FROM `{p}.ingest_coverage` t
    WHERE client_slug = @slug AND report IN ('overview', 'overview_pages', 'overview_events')
    ORDER BY published_at
    """
    try:
        rows = dash._rows(sql, [x for x in params if x.get("name") == "slug"], token)
    except Exception as exc:  # noqa: BLE001 - unknown coverage is stated, not assumed
        return {"error": f"{type(exc).__name__}"}
    raw = {"ov": [], "pg": [], "ev": []}
    recs = {"ov": [], "pg": [], "ev": []}
    for i, r in enumerate(rows):
        r = _ledger_row(r)
        key = LEDGER_REPORTS.get(r.get("report"))
        if str(r.get("quality") or "").lower() == "failed":
            # Round 125: a failed read leaves a receipt in the same ledger
            # (load_bq.record_failed). It published nothing and replaced
            # nothing, so it never governs a day and never makes a zero.
            continue
        if key and r.get("s") and r.get("e"):
            # Round 125: a receipt's filter also names the property it read
            # ("account:<id>|events:<a,b>"); only the event list decides
            # which events a window covered here.
            events = _events_of(r.get("f") or "")
            raw[key].append((r["s"][:10], r["e"][:10], events))
            # Round 126 (R125-08): the property the publication read stays
            # in the proof, so a day read under another property is never
            # certified for this one (covered).
            recs[key].append({"start": r["s"][:10], "end": r["e"][:10], "filter": events,
                              "account": _account_in(r.get("f") or ""),
                              "at": str(r.get("at") or ""), "order": i, "rows": int(_f(r.get("n"))),
                              "quality": (r.get("quality") or "exact"),
                              "reasons": str(r.get("quality_reasons") or "")})
    # Round 114 (Codex C02): each publication replaced EVERY row from its
    # start day on, whatever its event list, so a day belongs to the latest
    # publication that started on or before it. `records` keeps them in
    # publication order; `intervals` is the merged view, for display only.
    return {"intervals": {k: _merge(v) for k, v in raw.items()},
            # ORDER BY published_at in SQL is the publication order; the
            # string form of a timestamp is display only.
            "records": {k: sorted(v, key=lambda x: x["order"]) for k, v in recs.items()}}


def _events_of(value: str) -> str:
    """The event list a coverage receipt asked for: "events:<a,b>" after
    round 125, the bare list before it, "" for none (every event). Round
    126 receipts also say how they replaced rows ("replace:<mode>"), which
    is not an event list."""
    out = ""
    for part in str(value or "").split("|"):
        if part.startswith("events:"):
            out = part[len("events:"):]
        elif part and not part.startswith(("account:", "replace:")):
            out = part
    return out


def _account_in(value: str) -> str | None:
    """The property a receipt read ("account:<id>"), or None when it names
    none (written before round 125)."""
    for part in str(value or "").split("|"):
        if part.startswith("account:"):
            return part[len("account:"):]
    return None


def _ledger_row(r: dict) -> dict:
    """One ledger row as {report, s, e, f, at, n, quality, quality_reasons},
    from the JSON form the query returns or the already flat form."""
    if isinstance(r, dict) and r.get("j"):
        import json as _json
        try:
            d = _json.loads(r["j"])
        except (TypeError, ValueError):
            return {}
        return {"report": d.get("report"), "s": str(d.get("start_date") or ""), "e": str(d.get("end_date") or ""),
                "f": d.get("filter") or "", "at": str(d.get("published_at") or ""), "n": d.get("row_count") or 0,
                "quality": d.get("quality") or "exact", "quality_reasons": d.get("quality_reasons") or ""}
    return r or {}


def _fetch_pages(dash, p: str, params: list, token: str, skip: str = ""):
    sql = f"""
    SELECT IF(date >= @start, 'cur', 'pri') AS per,
           IFNULL(landingPage, '(not set)') AS page,
           SUM(sessions) AS a, SUM(engagedSessions) AS d,
           SUM(keyEvents) AS g, SUM(purchaseRevenue) AS i,
           SUM(sessions * sessionKeyEventRate) AS k,
           COUNTIF(sessionKeyEventRate IS NULL AND sessions > 0) AS kn
    FROM `{p}.ga4_overview_pages`
    WHERE client_slug = @slug AND date BETWEEN @prior_start AND @end{skip}
      AND (@ch = '' OR IFNULL(sessionDefaultChannelGroup, '(not set)') = @ch)
      AND (@co = '' OR IFNULL(country, '(not set)') = @co)
      AND (@dv = '' OR IFNULL(deviceCategory, '(not set)') = @dv)
    GROUP BY per, page
    """
    try:
        rows = dash._rows(sql, params, token)
    except Exception:  # noqa: BLE001 - the page table degrades alone
        return None
    return shape_pages(rows)


def _fetch_events(dash, p: str, params: list, token: str, skip: str = ""):
    sql = f"""
    SELECT IF(date >= @start, 'cur', 'pri') AS per, CAST(date AS STRING) AS day,
           eventName AS ev, SUM(eventCount) AS a, SUM(keyEvents) AS g
    FROM `{p}.ga4_overview_events`
    WHERE client_slug = @slug AND date BETWEEN @prior_start AND @end{skip}
      AND (@ch = '' OR IFNULL(sessionDefaultChannelGroup, '(not set)') = @ch)
      AND (@co = '' OR IFNULL(country, '(not set)') = @co)
      AND (@dv = '' OR IFNULL(deviceCategory, '(not set)') = @dv)
    GROUP BY per, day, ev
    """
    try:
        rows = dash._rows(sql, params, token)
    except Exception:  # noqa: BLE001
        return None
    return shape_events(rows)


def _maybe(v):
    """A value that was read, or None when it was not. Never a zero for
    something nobody measured."""
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ke_sessions(r):
    """Sessions that held a key event, or None when any contributing row
    predates the column (kn > 0) or the read did not carry it."""
    if "k" not in r or _f(r.get("kn")) > 0:
        return None
    return _maybe(r.get("k"))


def _metric_dict(r) -> dict:
    sessions = _f(r.get("a"))
    return {"sessions": sessions, "users": _f(r.get("b")),
            "new_users": _f(r.get("c")), "engaged": _f(r.get("d")),
            "engagement_s": _f(r.get("e")), "key_events": _f(r.get("g")),
            "purchases": _f(r.get("h")), "revenue": _f(r.get("i")),
            "key_event_sessions": _ke_sessions(r)}


def shape(rows: list, start: dt.date, end: dt.date) -> dict:
    """Rows of the union read into the overview shape. Pure; tested."""
    out = {"start": start, "end": end, "current": {}, "prior": {},
           "days": {"cur": {}, "pri": {}}, "channels": {}, "devices": {},
           "countries": {}, "options": {"ch": [], "co": [], "dv": []},
           "users_exact": False}
    buckets = {"chan": "channels", "dev": "devices", "geo": "countries"}
    for r in rows:
        kind = r.get("kind")
        m = _metric_dict(r)
        if kind == "kpi":
            out["current" if r.get("k1") == "cur" else "prior"] = m
        elif kind == "day":
            out["days"]["cur" if r.get("k1") == "cur" else "pri"][r.get("k2")] = m
        elif kind in buckets:
            per = "cur" if r.get("k1") == "cur" else "pri"
            out[buckets[kind]].setdefault(r.get("k2") or "(not set)", {})[per] = m
        elif kind == "opt":
            out["options"].setdefault(r.get("k1"), []).append(
                (r.get("k2") or "(not set)", m["sessions"]))
    for k in out["options"]:
        out["options"][k].sort(key=lambda kv: -kv[1])
    return out


def shape_pages(rows: list) -> list:
    pages: dict = {}
    for r in rows or []:
        per = "cur" if r.get("per") == "cur" else "pri"
        pages.setdefault(r.get("page") or "(not set)", {})[per] = {
            "sessions": _f(r.get("a")), "engaged": _f(r.get("d")),
            "key_events": _f(r.get("g")), "revenue": _f(r.get("i")),
            "key_event_sessions": _ke_sessions(r)}
    ranked = sorted(pages.items(),
                    key=lambda kv: -((kv[1].get("cur") or {}).get("sessions", 0)))
    return [{"page": k, "cur": v.get("cur") or {}, "pri": v.get("pri")}
            for k, v in ranked if (v.get("cur") or {}).get("sessions")][:PAGE_ROWS]


def shape_events(rows: list) -> dict:
    """{'cur': {event: {count, key_events}}, 'pri': {...},
        'daily': {event: {day: key events}}, 'daily_pri': {...}}

    Round 112 (Codex R06): each daily series is ONE metric, the event's key
    event count, for both periods. It used to fall back to the occurrence
    count on a day with no key events, which mixed two metrics in one line."""
    out = {"cur": {}, "pri": {}, "daily": {}, "daily_pri": {}}
    for r in rows or []:
        per = "cur" if r.get("per") == "cur" else "pri"
        ev = r.get("ev") or ""
        slot = out[per].setdefault(ev, {"count": 0.0, "key_events": 0.0})
        slot["count"] += _f(r.get("a"))
        slot["key_events"] += _f(r.get("g"))
        key = "daily" if per == "cur" else "daily_pri"
        out[key].setdefault(ev, {})[r.get("day")] = _f(r.get("g"))
    return out


def key_event_definitions_changed(ov: dict) -> list:
    """Events counted as key events in one period and not the other
    (round 112, the live HIT read: landing page key events down 71 to 93%
    while sessions held). GA4 marks key events from the moment they are
    marked, never backwards, so a changed list makes the two periods count
    different things. Returns the events whose status differs."""
    ev = ov.get("events") or {}
    cur, pri = ev.get("cur") or {}, ev.get("pri")
    if not pri:
        return []
    names = set(cur) | set(pri)
    changed = []
    for n in sorted(names):
        c = ((cur.get(n) or {}).get("key_events") or 0) > 0
        pc = ((pri.get(n) or {}).get("count") or 0) > 0
        p = ((pri.get(n) or {}).get("key_events") or 0) > 0
        cc = ((cur.get(n) or {}).get("count") or 0) > 0
        # Happened in both periods, counted as a key event in only one.
        if pc and cc and c != p:
            changed.append({"event": n, "now": c, "before": p})
    return changed


def from_dashboard(data: dict) -> dict:
    """The fallback shape, from what dashboard.fetch already read. No
    filters, no prior trend line, no prior page values: every section says
    so instead of inventing them."""
    cur = data.get("current") or {}
    pri = data.get("prior") or {}

    trend = data.get("trend") or []

    def new_users_total(d, per):
        # Round 112 (Codex R07a): read, or summed from complete daily rows
        # (a user is new on one day only, so daily new users add up), or
        # unknown. Never a zero for a number nobody read.
        if d.get("new_users") is not None:
            return _maybe(d.get("new_users"))
        if per != "cur" or not trend:
            return None
        daily = [(v or {}).get("new_users") if isinstance(v, dict) else None for _d, v in trend]
        if any(x is None for x in daily):
            return None
        want = data.get("window")
        if want and len(daily) < int(want):
            return None
        return sum(_f(x) for x in daily)

    def m(d, per):
        return {"sessions": _f(d.get("sessions")), "users": _f(d.get("users")),
                "new_users": new_users_total(d, per),
                "engaged": _f(d.get("engaged")), "engagement_s": None,
                "key_events": _f(d.get("key_events")), "purchases": None,
                "revenue": None, "key_event_sessions": None}
    days = {"cur": {}, "pri": {}}
    for d, v in data.get("trend") or []:
        v = v if isinstance(v, dict) else {"sessions": v}
        days["cur"][str(d)[:10]] = {"sessions": _f(v.get("sessions")),
                                    "users": None,
                                    "new_users": _f(v.get("new_users")),
                                    "engaged": _f(v.get("engaged")),
                                    "key_events": _f(v.get("key_events")),
                                    "revenue": None}
    channels: dict = {}
    for c in data.get("channels") or []:
        g = c.get("group") or "(not set)"
        slot = channels.setdefault(g, {"cur": {"sessions": 0.0, "engaged": 0.0,
                                               "key_events": 0.0}})
        for k in ("sessions", "engaged", "key_events"):
            slot["cur"][k] += _f(c.get(k))
    devices = {d.get("label") or "(not set)":
               {"cur": {"sessions": _f(d.get("sessions")),
                        "engaged": _f(d.get("engaged")),
                        "key_events": _f(d.get("key_events"))}}
               for d in data.get("devices") or []}
    countries = {}
    if (data.get("geo_level") or "country") == "country":
        countries = {g.get("label") or "(not set)":
                     {"cur": {"sessions": _f(g.get("sessions")),
                              "key_events": _f(g.get("key_events"))}}
                     for g in data.get("geo") or []}
    events = {"cur": {n: {"count": _f(v.get("count")),
                          "key_events": _f(v.get("key_events"))}
                      for n, v in (data.get("events") or {}).items()},
              "pri": None, "daily": {}, "daily_pri": {}}
    pages = [{"page": p.get("label") or "(not set)",
              "cur": {"sessions": _f(p.get("sessions")),
                      "engaged": _f(p.get("engaged")),
                      "key_events": _f(p.get("key_events"))},
              "pri": None} for p in (data.get("pages") or [])][:PAGE_ROWS]
    return {"start": data.get("start"), "end": data.get("end"),
            "current": m(cur, "cur"), "prior": m(pri, "pri") if pri else {},
            "days": days, "channels": channels, "devices": devices,
            "countries": countries, "options": {"ch": [], "co": [], "dv": []},
            "users_exact": bool(data.get("exact_totals")),
            "pages": pages, "events": events, "source": "fallback"}


# ------------------------------------------------------------------ format

def _num(v) -> str:
    if v is None:
        return "&mdash;"
    if abs(v) >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if abs(v) >= 100_000:
        return f"{v / 1_000:.0f}K"
    return f"{v:,.0f}"


def _money(v) -> str:
    if v is None:
        return "&mdash;"
    if abs(v) >= 100_000:
        return f"{v / 1_000:,.1f}K"
    return f"{v:,.2f}"


def _pct(v) -> str:
    return "&mdash;" if v is None else f"{v:.1f}%"


def _dur(seconds) -> str:
    if seconds is None:
        return "&mdash;"
    s = int(round(seconds))
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def ratio(n, d):
    if n is None or not d:
        return None
    return n / d


def change(now, before, *, points: bool = False, good: str = "up", vs=None) -> str:
    """The small change line under a number. Relative for counts, points
    for rates. No prior value, no percentage: a change from nothing is not
    a number anyone can use. `vs` is prior_label(), computed once in
    render(): every change then names the dates it is measured against."""
    if now is None or before is None:
        return "<span class='ov-d none'>no prior</span>"
    attr, sfx = _vs_parts(vs)
    if points:
        diff = now - before
        if abs(diff) < 0.05:
            return f"<span class='ov-d flat'{attr}>&#9644; 0 pts{sfx}</span>"
        cls = "up" if (diff > 0) == (good == "up") else "down"
        arrow = "&#9650;" if diff > 0 else "&#9660;"
        return f"<span class='ov-d {cls}'{attr}>{arrow} {abs(diff):.1f} pts{sfx}</span>"
    if not before:
        return "<span class='ov-d none'>no prior</span>"
    pct = (now - before) / before * 100
    if abs(pct) < 0.5:
        return f"<span class='ov-d flat'{attr}>&#9644; 0%{sfx}</span>"
    cls = "up" if (pct > 0) == (good == "up") else "down"
    arrow = "&#9650;" if pct > 0 else "&#9660;"
    return f"<span class='ov-d {cls}'{attr}>{arrow} {abs(pct):.0f}%{sfx}</span>"


# ------------------------------------------------------------------ render

_ICON_TRAFFIC = ("<svg viewBox='0 0 24 24' aria-hidden='true'><circle cx='12' "
                 "cy='8' r='4'/><path d='M4 21c0-4.4 3.6-7 8-7s8 2.6 8 7'/></svg>")
_ICON_OUTCOME = ("<svg viewBox='0 0 24 24' aria-hidden='true'><path d='M4 14a8 8 0 "
                 "1 1 16 0'/><path d='M12 14l4-4'/></svg>")


def _is_commerce(ov: dict, cfg: dict) -> bool:
    # Round 424 (section 8 round 8, decisions Oct 18 2026 section 6): a
    # client whose measurement mode is Leads reads the GA4 tab by its key
    # events. Transactions, revenue, AOV, the revenue trend and revenue by
    # channel are left out, whatever GA4 recorded; the client's choice wins
    # over business_model. The mode arrives on the config (round 423).
    try:
        import measurement_mode as _mm
    except ImportError:  # repo layout
        from portal import measurement_mode as _mm
    if _mm.effective((cfg or {}).get("measurement_mode")) == _mm.LEADS:   # review T424-2: one rule
        return False
    cur = ov.get("current") or {}
    return ((cfg or {}).get("business_model") == "ecommerce"
            or bool(cur.get("revenue")) or bool(cur.get("purchases")))


def _as_date(v):
    if isinstance(v, dt.date):
        return v
    try:
        return dt.date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


DEFS_CHANGED = ("<span class='ov-d none' title='An event was counted as a key event in one "
                "period and not the other, so the two periods count different things'>"
                "definitions changed</span>")


def kpi_groups(ov: dict, cfg: dict, ev: str = "", vs=None) -> list:
    """Two groups of four: traffic, outcomes. Each item is
    (label, value_html, change_html, note).

    Round 112. A prior period that is not wholly recorded gives no change
    (Codex R08); the key event rate is sessions that held a key event, never
    occurrences over sessions (Codex R07); a total nobody read is a dash, not
    a zero; and when the key event list changed between the two periods, key
    event changes say so instead of printing a fall that is only a
    definition."""
    cur, pri = ov.get("current") or {}, ov.get("prior") or {}
    start, end = _as_date(ov.get("start")), _as_date(ov.get("end"))
    ends_short = not end_recorded(ov, end)
    # A current window that runs past the last recorded day is short, so a
    # change against a whole prior window would be a fall that is only a
    # late sync: no change is printed until the day lands.
    has_pri = bool(pri) and prior_complete(ov, start, end) and not ends_short
    partial = not current_complete(ov, start, end=end)
    approx = not ov.get("users_exact")
    defs = key_event_definitions_changed(ov)
    none = change(None, None)

    def chg(now, before, **kw):
        return change(now, before, vs=vs, **kw) if has_pri else none

    traffic = [
        ("Users", _num(cur.get("users")), chg(cur.get("users"), pri.get("users")),
         "approx" if approx else ("partial" if partial else "")),
        ("Sessions", _num(cur.get("sessions")), chg(cur.get("sessions"), pri.get("sessions")),
         "partial" if partial else ""),
    ]
    er_now = ratio(cur.get("engaged"), cur.get("sessions"))
    er_pri = ratio(pri.get("engaged"), pri.get("sessions")) if has_pri else None
    traffic.append(("Engagement rate", _pct(er_now * 100 if er_now is not None else None),
                    chg(er_now * 100 if er_now is not None else None,
                        er_pri * 100 if er_pri is not None else None, points=True), ""))
    et_now = ratio(cur.get("engagement_s"), cur.get("sessions"))
    et_pri = ratio(pri.get("engagement_s"), pri.get("sessions")) if has_pri else None
    traffic.append(("Avg engagement time", _dur(et_now), chg(et_now, et_pri), "per session"))

    ev_cur = ev_pri = None
    events = ov.get("events") or {}
    if ev:
        ev_cur = ((events.get("cur") or {}).get(ev) or {}).get("key_events")
        ev_pri = ((events.get("pri") or {}).get(ev) or {}).get("key_events") \
            if events.get("pri") is not None else None
    if _is_commerce(ov, cfg):
        aov = ratio(cur.get("revenue"), cur.get("purchases"))
        aov_p = ratio(pri.get("revenue"), pri.get("purchases")) if has_pri else None
        cr = ratio(cur.get("purchases"), cur.get("sessions"))
        cr_p = ratio(pri.get("purchases"), pri.get("sessions")) if has_pri else None
        outcomes = [
            ("Transactions", _num(cur.get("purchases")), chg(cur.get("purchases"), pri.get("purchases")), ""),
            ("Revenue", _money(cur.get("revenue")), chg(cur.get("revenue"), pri.get("revenue")),
             "property currency"),
            ("Average order value", _money(aov), chg(aov, aov_p), ""),
            ("Purchases per session", _pct(cr * 100 if cr is not None else None),
             chg(cr * 100 if cr is not None else None,
                 cr_p * 100 if cr_p is not None else None, points=True), "transactions / sessions"),
        ]
    else:
        kc = ev_cur if ev else cur.get("key_events")
        kp = ev_pri if ev else (pri.get("key_events") if has_pri else None)
        label = ev if ev else "Key events"
        ke_change = (DEFS_CHANGED if (defs and not ev and has_pri)
                     else chg(kc, kp) if kc is not None else none)
        kes = cur.get("key_event_sessions")
        if kes is not None and not ev:
            kr = ratio(kes, cur.get("sessions"))
            kes_p = pri.get("key_event_sessions") if has_pri else None
            kr_p = ratio(kes_p, pri.get("sessions")) if kes_p is not None else None
            rate = ("Key event rate", _pct(kr * 100 if kr is not None else None),
                    DEFS_CHANGED if (defs and has_pri) else
                    chg(kr * 100 if kr is not None else None,
                        kr_p * 100 if kr_p is not None else None, points=True),
                    "sessions with a key event")
        else:
            per = ratio(kc, cur.get("sessions"))
            per_p = ratio(kp, pri.get("sessions")) if (has_pri and kp is not None) else None
            rate = ("Key events per session", "&mdash;" if per is None else f"{per:.2f}",
                    DEFS_CHANGED if (defs and has_pri and not ev) else chg(per, per_p),
                    "occurrences / sessions")
        nu = cur.get("new_users")
        outcomes = [
            (label, _num(kc), ke_change, "occurrences"),
            rate,
            ("Engaged sessions", _num(cur.get("engaged")), chg(cur.get("engaged"), pri.get("engaged")), ""),
            ("New users", _num(nu), chg(nu, pri.get("new_users")) if nu is not None else none,
             "not read" if nu is None else ("approx" if approx else "")),
        ]
    return [("Traffic", _ICON_TRAFFIC, traffic), ("Outcomes", _ICON_OUTCOME, outcomes)]


def _render_kpis(ov, cfg, ev, vs=None) -> str:
    out = ""
    for title, icon, items in kpi_groups(ov, cfg, ev, vs):
        cells = "".join(
            f"<div class='ov-k' data-layout-field='ga4-{re.sub(r'[^a-z0-9]+', '-', label.lower()).strip('-')}' data-layout-label='{html.escape(label, quote=True)}'"
            + (" data-layout-category='Conversions' data-layout-description='Occurrences of the selected GA4 key event. A person can trigger this event more than once; this is not a unique customer count.'" if ev and label == ev else "")
            + f"><span class='ov-kl'>{html.escape(label)}"
            + (f" <i class='ov-chip'>{html.escape(note)}</i>" if note in ("approx", "partial", "not read") else "")
            + f"</span><b class='ov-kv'>{val}</b>{chg}"
            + (f"<span class='ov-kn'>{html.escape(note)}</span>"
               if note and note not in ("approx", "partial", "not read") else "")
            + "</div>" for label, val, chg, note in items)
        out += (f"<section class='ov-card ov-kgroup' aria-label='{title}'>"
                f"<span class='ov-ico'>{icon}</span>"
                f"<div class='ov-kgrid'>{cells}</div></section>")
    return f"<div class='ov-kpis'>{out}</div>"


def covered(ov: dict, day: str, table: str = "ov", event: str | None = None):
    """True when a successful pull covered `day` for this table (and, for
    the events cube, for this event); False when the ledger shows it was not
    read; None when there is nothing to say (unknown): no ledger yet, or the
    fallback path, which has no coverage read at all. Unknown never becomes
    a zero; a row that exists is still shown."""
    if "coverage" not in ov:
        return None
    cov = ov.get("coverage") or {}
    recs = (cov.get("records") or {}).get(table) if isinstance(cov.get("records"), dict) else None
    if recs is not None:
        # Round 114 (Codex C02). The publication in force for a day is the
        # latest one whose replacement reached it (start <= day): it deleted
        # every row from its start on, events it did not ask for included.
        # The day is covered only if that publication read it (day <= end)
        # and, for the events cube, asked for this event. An older ledger
        # row never certifies a day a later publication replaced.
        rec = governing(recs, day)
        if rec is None or day > rec["end"]:
            return False
        if "property" in ov:
            # Round 126 (R125-08). The rows standing for this day came from
            # the property that publication read. Another property's rows
            # are not this property's numbers: not read for this view. A
            # publication that names no property (before round 125) might
            # be this one or not: unknown, so its rows show and no zero is
            # filled in.
            acct = rec.get("account")
            if acct is None or not ov.get("property"):
                return None
            if acct != ov["property"]:
                return False
        if not (table != "ev" or event is None or not rec["filter"] or event in rec["filter"].split(",")):
            return False
        # Round 115: a partial read (sampled, thresholded, rolled up,
        # restricted) covered the day, but a row it did not return is
        # unknown, not zero. "partial" is truthy and never `is True`, so the
        # window is not called complete and no zero is filled in.
        return "partial" if rec.get("quality") == "partial" else True
    ints = (cov.get("intervals") or {}).get(table)
    if ints is None:
        return None
    for s_, e_, f_ in ints:
        if s_ <= day <= e_ and (table != "ev" or event is None or not f_ or event in f_.split(",")):
            return True
    return False


def governing(recs: list, day: str):
    """The latest publication (in ledger order) whose replacement window
    started on or before `day`, or None."""
    out = None
    for r in recs or []:
        if r["start"] <= day:
            out = r
    return out


def partial_reasons(ov: dict, table: str = "ov") -> list:
    """Why the publication in force is partial, for the page to say."""
    recs = (((ov.get("coverage") or {}).get("records")) or {}).get(table) or []
    if recs and recs[-1].get("quality") == "partial":
        return [x for x in str(recs[-1].get("reasons") or "").split("; ") if x] or ["partial read"]
    return []


def read_at(ov: dict, table: str = "ov") -> dict | None:
    """When the publication in force for the window's last day was read:
    {at, end}. Lets the page say that rows kept from an older read are
    older (Codex C01), instead of presenting them as today's read."""
    recs = (((ov.get("coverage") or {}).get("records")) or {}).get(table)
    if not recs:
        return None
    last = recs[-1]
    return {"at": last["at"], "end": last["end"], "rows": last.get("rows")}


def range_covered(ov: dict, start, end, table: str = "ov", event: str | None = None) -> bool:
    if "coverage" not in ov:
        return True
    if not start or not end:
        return False
    d = start
    while d <= end:
        if covered(ov, d.isoformat(), table, event) is not True:
            return False
        d += dt.timedelta(days=1)
    return True


def _cov_from(ov: dict, key: str = "from") -> str | None:
    """The first covered day for a table (display only)."""
    ints = ((ov.get("coverage") or {}).get("intervals") or {}).get(TABLE_KEYS.get(key, "ov")) or []
    return min((i[0] for i in ints), default=None)


def _cov_to(ov: dict, key: str = "to") -> str | None:
    ints = ((ov.get("coverage") or {}).get("intervals") or {}).get(TABLE_KEYS.get(key, "ov")) or []
    return max((i[1] for i in ints), default=None)


def prior_complete(ov: dict, start, end, key: str = "from") -> bool:
    """True when every day of the equal length prior window was read (the
    ledger), so a change against it compares like with like."""
    if "coverage" not in ov:
        return True
    if not start or not end:
        return False
    _w, prior_start, prior_end = prior_window(start, end)
    return range_covered(ov, prior_start, prior_end, TABLE_KEYS.get(key, "ov"))


def current_complete(ov: dict, start, key: str = "from", end=None) -> bool:
    """True when every day of the current window was read."""
    if "coverage" not in ov:
        return True
    end = end or _as_date(ov.get("end"))
    return range_covered(ov, start, end, TABLE_KEYS.get(key, "ov"))


def end_recorded(ov: dict, end, key: str = "to") -> bool:
    """False when the window's last day was not read (the latest run has
    not landed, or failed)."""
    if "coverage" not in ov or end is None:
        return True
    return covered(ov, end.isoformat(), TABLE_KEYS.get(key, "ov")) is True


def _series(ov: dict, metric: str, ev: str, start: dt.date, window: int):
    """Current and prior daily values aligned by day index.

    Round 112 (Codex R06, R08). A selected event is its own series and only
    its own: when that event's daily read is missing, the series is missing,
    never the total of every key event under the event's name. A day before
    the first recorded day is None (not recorded); a recorded day with no row
    is a real zero."""
    days = ov.get("days") or {}
    cur_map, pri_map = days.get("cur") or {}, days.get("pri") or {}
    _w, prior_start, _pe = prior_window(start, start + dt.timedelta(days=window - 1))
    if ev and metric == "key_events":
        raw = ov.get("events")
        events = raw or {}
        cur_src = (events.get("daily") or {}).get(ev)
        pri_src = ((events.get("daily_pri") or {}).get(ev)
                   if events.get("pri") is not None else None)
        if cur_src is not None and pri_src is None and events.get("pri") is not None:
            pri_src = {}
        table, event = "ev", ev
        if cur_src is None and isinstance(raw, dict) and ((ov.get("coverage") or {}).get("records") or {}).get("ev"):
            # Round 114 (Codex C01): an event the ledger shows was asked for
            # and read, with no rows at all, held nothing: its covered days
            # are true zeros; the rest stay unknown (value() below).
            cur_src = {}
            if events.get("pri") is not None and pri_src is None:
                pri_src = {}
        if cur_src is None:
            return [((start + dt.timedelta(days=i)).isoformat(), None) for i in range(window)], None
    else:
        if not cur_map:
            return [], None
        cur_src = {d: (v or {}).get(metric) for d, v in cur_map.items()}
        pri_src = {d: (v or {}).get(metric) for d, v in pri_map.items()} if pri_map else None
        table, event = "ov", None

    def value(src, d):
        if src is None:
            return None
        read = covered(ov, d, table, event)
        if read is False:
            return None  # the ledger says this day was never read
        if d in src:
            v = src[d]
            return None if v is None else float(v)
        return 0.0 if read is True else None  # no row: a zero only where a read covered the day

    cur, pri = [], []
    for i in range(window):
        d = (start + dt.timedelta(days=i)).isoformat()
        pd_ = (prior_start + dt.timedelta(days=i)).isoformat()
        cur.append((d, value(cur_src, d)))
        if pri_src is not None:
            pri.append((pd_, value(pri_src, pd_)))
    if pri_src is None or not any(v is not None for _d, v in pri):
        return cur, None
    return cur, pri


def trend_svg(cur: list, pri: list | None, label: str, marks: list | None = None,
              money: bool = False, no_prior: str = "") -> str:
    """One chart, this period against the prior one on the same axes. The
    prior line is dashed and quieter; change log entries are vertical ticks
    with their text in a tooltip."""
    vals = [v for _d, v in cur if v is not None]
    if len(cur) >= 2 and not vals:
        return (f"<p class='ov-empty'>{html.escape(label)} was not recorded day by day in "
                f"this window, so there is no line to draw. Nothing is substituted for it.</p>")
    if len(cur) < 2 or not vals:
        return ("<p class='ov-empty'>Not enough days in this window to draw a "
                "trend.</p>")
    pvals = [v for _d, v in (pri or []) if v is not None]
    top = max(vals + pvals + [1.0])
    # a round axis ceiling
    mag = 10 ** max(0, int(math.log10(top)))
    ceil = math.ceil(top / mag) * mag
    W, H, L, R, T, B = 980, 220, 56, 12, 16, 34
    n = len(cur)

    def x(i):
        return L + i * (W - L - R) / (n - 1)

    def y(v):
        return T + (1 - v / ceil) * (H - T - B)
    grid = ""
    for k in range(4):
        gv = ceil * k / 3
        gy = y(gv)
        lab = _money(gv) if money else _num(gv)
        grid += (f"<path d='M{L} {gy:.1f}H{W - R}' class='ov-grid'/>"
                 f"<text x='{L - 8}' y='{gy + 4:.1f}' class='ov-ax' "
                 f"text-anchor='end'>{lab}</text>")

    def path(series):
        # A day that was not recorded breaks the line; it is never drawn
        # across as if the value had been read.
        out, pen = [], "M"
        for i, (_d, v) in enumerate(series):
            if v is None:
                pen = "M"
                continue
            out.append(f"{pen}{x(i):.1f} {y(v):.1f}")
            pen = "L"
        return " ".join(out)
    prior_path = (f"<path d='{path(pri)}' class='ov-line-pri'/>" if pri else "")
    area_pts = [(x(i), y(v)) for i, (_d, v) in enumerate(cur) if v is not None]
    area = ""
    gaps = any(v is None for _d, v in cur)
    if area_pts and not gaps:
        area = ("<path class='ov-area' d='M" + " L".join(
            f"{a:.1f} {b:.1f}" for a, b in area_pts)
            + f" L{area_pts[-1][0]:.1f} {H - B} L{area_pts[0][0]:.1f} {H - B} Z'/>")
    dots = ""
    for i, (d, v) in enumerate(cur):
        if v is None:
            continue
        pv = ""
        if pri and i < len(pri) and pri[i][1] is not None:
            pv = f" &middot; prior {pri[i][0]}: {(_money if money else _num)(pri[i][1])}"
        dots += (f"<circle cx='{x(i):.1f}' cy='{y(v):.1f}' r='3' class='ov-dot'>"
                 f"<title>{d}: {(_money if money else _num)(v)}{pv}</title></circle>")
    ticks = ""
    for i in sorted({0, n // 4, n // 2, (3 * n) // 4, n - 1}):
        d = cur[i][0]
        anchor = "start" if i == 0 else "end" if i == n - 1 else "middle"
        ticks += (f"<text x='{x(i):.1f}' y='{H - 12}' class='ov-ax' "
                  f"text-anchor='{anchor}'>{_short(d)}</text>")
    mk = pmk = ""
    index = {d: i for i, (d, _v) in enumerate(cur)}
    # Round 486 (queue H2): a change logged in the prior period is marked
    # where the dashed prior line holds that day, quieter, and named as the
    # prior period's. Without a prior line there is nowhere true to put it.
    pindex = {str(d)[:10]: i for i, (d, _v) in enumerate(pri or [])}
    notes = {}
    for m in marks or []:
        if not isinstance(m, dict):
            continue
        day = str(m.get("date") or m.get("at") or "")[:10]
        title = str(m.get("title") or "Change logged")
        i = index.get(day)
        if i is not None:
            mk += (f"<g class='ov-mark'><path d='M{x(i):.1f} {T}V{H - B}'/>"
                   f"<circle cx='{x(i):.1f}' cy='{T + 4}' r='4'/>"
                   f"<title>{html.escape(day)}: {html.escape(title)}</title></g>")
            notes.setdefault(str(cur[i][0])[:10], []).append(title)
            continue
        i = pindex.get(day)
        if i is None:
            continue
        pmk += (f"<g class='ov-mark pri' data-prior-mark><path d='M{x(i):.1f} {T}V{H - B}'/>"
                f"<circle cx='{x(i):.1f}' cy='{T + 4}' r='3.5'/>"
                f"<title>Prior period, {html.escape(day)}: {html.escape(title)}</title></g>")
        notes.setdefault(str(cur[i][0])[:10], []).append(f"Prior period, {_short(day)}: {title}")
    import workspace as _ws
    fmt = _money if money else _num
    hover = _ws.chart_hover([
        {"x": x(i), "y": y(v) if v is not None else None, "day": _ws.day_label(d),
         "value": fmt(v) if v is not None else "",
         "py": (y(pri[i][1]) if pri and i < len(pri) and pri[i][1] is not None else None),
         "prior": (fmt(pri[i][1]) if pri and i < len(pri) and pri[i][1] is not None else ""),
         "prior_day": (_ws.day_label(pri[i][0]) if pri and i < len(pri) else ""),
         "notes": notes.get(str(d)[:10], [])}
        for i, (d, v) in enumerate(cur)], top=T, bottom=H - B, color="var(--ov-a)", label=label,
        prior_label="Prior period")
    legend = ("<div class='ov-legend'><span class='ov-lg cur'>This period</span>"
              + ("<span class='ov-lg pri'>Prior period</span>" if pri else
                 f"<span class='ov-lg none'>{html.escape(no_prior or 'No prior period line: that range is not fully recorded yet')}</span>")
              + ("<span class='ov-lg none'>Breaks are days not recorded</span>"
                 if gaps or any(v is None for _d, v in (pri or [])) else "")
              + ("<span class='ov-lg mk'>Change log entry</span>" if mk else "")
              + ("<span class='ov-lg pmk'>Change in the prior period</span>" if pmk else "")
              + "</div>")
    return (legend + f"<svg class='ov-trend' viewBox='0 0 {W} {H}' role='img'{hover} "
            f"aria-label='{html.escape(label)} per day, this period against the "
            f"prior period'>{grid}{area}{prior_path}"
            f"<path d='{path(cur)}' class='ov-line'/>{pmk}{mk}{dots}{ticks}</svg>")


def _short(d: str) -> str:
    try:
        dd = dt.date.fromisoformat(str(d)[:10])
        return f"{dd.strftime('%b')} {dd.day}"
    except ValueError:
        return str(d)


def _bars(items: list, value_key: str, money: bool = False,
          show_change: bool = True, vs=None) -> str:
    """Horizontal bars for a breakdown, largest first, each with its change.

    Round 482 (H1, Jefe Oct 22): a row that had a value in the prior period
    and none now stays, at 0 and down 100%, after the rows that still have
    one. Dropping it hid a channel that stopped (Paid Social during a Meta
    pause) and made the remaining rows look like the whole story."""
    def _pv(v):
        return (v.get("pri") or {}).get(value_key) if v.get("pri") else None
    live = [(k, v) for k, v in items if (v.get("cur") or {}).get(value_key)]
    gone = ([(k, v) for k, v in items
             if not (v.get("cur") or {}).get(value_key) and (_pv(v) or 0) > 0]
            if show_change else [])
    gone.sort(key=lambda kv: -(_pv(kv[1]) or 0))
    rows = live + gone
    if not rows:
        return "<p class='ov-empty'>No rows recorded in this window.</p>"
    top = max((v["cur"][value_key] for _k, v in live), default=1) or 1
    out = ""
    for k, v in rows:
        cv = (v.get("cur") or {}).get(value_key) or 0
        pv = _pv(v)
        if cv:
            width = f"{max(2, cv / top * 100):.1f}"
            cls = "ov-hb"
        else:
            width, cls = "0", "ov-hb ov-gone"
        out += (f"<div class='{cls}'><span class='ov-bl'>{html.escape(k)}</span>"
                f"<span class='ov-bt'><i style='width:{width}%'></i></span>"
                f"<b>{(_money if money else _num)(cv)}</b>"
                + (change(cv, pv, vs=vs) if show_change and pv is not None else "")
                + "</div>")
    return out


def _donut(items: list, vs=None) -> str:
    total = sum((v.get("cur") or {}).get("sessions", 0) for _k, v in items) or 0
    if not total:
        return "<p class='ov-empty'>No device rows in this window.</p>"
    r, cx, cy, sw = 52, 70, 70, 22
    circ = 2 * math.pi * r
    off = 0.0
    arcs, keys = "", ""
    palette = ("ov-s1", "ov-s2", "ov-s3", "ov-s4")
    for i, (k, v) in enumerate(items):
        share = (v.get("cur") or {}).get("sessions", 0) / total
        if share <= 0:
            continue
        cls = palette[i % len(palette)]
        arcs += (f"<circle r='{r}' cx='{cx}' cy='{cy}' class='{cls}' fill='none' "
                 f"stroke-width='{sw}' stroke-dasharray='{share * circ:.2f} {circ:.2f}' "
                 f"stroke-dashoffset='{-off * circ:.2f}' "
                 f"transform='rotate(-90 {cx} {cy})'><title>{html.escape(k)}: "
                 f"{share * 100:.1f}% of sessions</title></circle>")
        pv = (v.get("pri") or {}).get("sessions") if v.get("pri") else None
        keys += (f"<div class='ov-dk'><i class='{cls}'></i><span>{html.escape(k)}</span>"
                 f"<b>{share * 100:.1f}%</b>"
                 + (change(v["cur"].get("sessions"), pv, vs=vs) if pv is not None else "")
                 + "</div>")
        off += share
    return (f"<div class='ov-donut'><svg viewBox='0 0 140 140' role='img' "
            f"aria-label='Sessions by device'>{arcs}</svg><div>{keys}</div></div>")


def funnel_steps(ov: dict, cfg: dict) -> list:
    """(label, value or None) for the configured funnel, from the same read.
    A step whose count was not recorded stays None, never zero."""
    cur = ov.get("current") or {}
    evs = ((ov.get("events") or {}).get("cur")) or {}
    steps = []
    for s in (cfg or {}).get("funnel_steps") or []:
        src, ref = s.get("source"), (s.get("ref") or "").strip()
        label = s.get("label") or ref
        v = None
        if src == "metric":
            v = {"sessions": cur.get("sessions"),
                 "engagedSessions": cur.get("engaged"),
                 "ecommercePurchases": cur.get("purchases"),
                 "addToCarts": (evs.get("add_to_cart") or {}).get("count")}.get(ref)
        elif src == "event" and ref:
            v = (evs.get(ref) or {}).get("count")
        steps.append((label, v))
    if not steps:
        steps = [("Sessions", cur.get("sessions")),
                 ("Engaged sessions", cur.get("engaged")),
                 ("Key events", cur.get("key_events"))]
    return steps


def _funnel(ov: dict, cfg: dict) -> str:
    steps = funnel_steps(ov, cfg)
    top = next((v for _l, v in steps if v), None)
    if not top:
        return "<p class='ov-empty'>No funnel steps recorded in this window.</p>"
    out = ""
    prev = None
    prev_label = ""
    unnested = []
    for i, (label, v) in enumerate(steps):
        width = 100 - i * (60 / max(1, len(steps) - 1)) if len(steps) > 1 else 100
        if v is None:
            val, rate = "not recorded", ""
        else:
            val = _num(v)
            if not prev:
                rate = "<em>start</em>"
            elif v > prev:
                # Round 112, the live HIT read: Purchase at 120% of Qualified
                # signup. A later step larger than the one before is not a
                # narrower slice of it (people reach it another way), so no
                # step rate is printed for it.
                rate = (f"<em class='ov-unnested'>more than {html.escape(prev_label)}: "
                        f"reached another way too</em>")
                unnested.append(label)
            else:
                rate = f"<em>{v / prev * 100:.1f}% of the step before</em>"
        out += (f"<div class='ov-fs'><div class='ov-fb' style='width:{width:.0f}%'>"
                f"<span>{html.escape(label)}</span><b>{val}</b></div>{rate}</div>")
        if v:
            prev, prev_label = v, label
    extra = (f" {html.escape(', '.join(unnested))} "
             f"{'is' if len(unnested) == 1 else 'are'} larger than the step before, so "
             f"{'it is' if len(unnested) == 1 else 'they are'} not the next step of the same "
             f"people; the funnel for this business needs "
             f"{'its own path' if len(unnested) == 1 else 'their own paths'}." if unnested else "")
    return (f"<div class='ov-funnel'>{out}</div><p class='ov-foot'>Counts in the "
            f"same window, never proof the same people moved through every step "
            f"in order.{extra}</p>")


def _pages(ov: dict, vs=None) -> str:
    pages = ov.get("pages")
    if pages is None:
        return ("<p class='ov-empty'>Landing pages could not be read with these "
                "filters just now. The Landing pages tab still has them.</p>")
    if not pages:
        return "<p class='ov-empty'>No landing page rows in this window.</p>"
    start, end = _as_date(ov.get("start")), _as_date(ov.get("end"))
    has_pri = (any(p.get("pri") is not None for p in pages)
               and prior_complete(ov, start, end, "pages_from")
               and end_recorded(ov, end, "pages_to"))
    defs = key_event_definitions_changed(ov)
    head = ("<tr><th>Landing page</th><th class='n'>Sessions</th>"
            + ("<th class='n'>&Delta;</th>" if has_pri else "")
            + "<th class='n'>Engagement rate</th>"
            + ("<th class='n'>&Delta;</th>" if has_pri else "")
            + "<th class='n'>Key events</th>"
            + ("<th class='n'>&Delta;</th>" if has_pri else "")
            + "<th class='n'>Key event rate</th></tr>")
    body = ""
    for p in pages:
        c, pr = p.get("cur") or {}, p.get("pri")
        er = ratio(c.get("engaged"), c.get("sessions"))
        er_p = ratio((pr or {}).get("engaged"), (pr or {}).get("sessions")) if pr else None
        kes = c.get("key_event_sessions")
        kr = ratio(kes, c.get("sessions")) if kes is not None else None
        if not has_pri:
            pr = None
        ke_delta = (DEFS_CHANGED if (defs and pr) else
                    change(c.get('key_events'), (pr or {}).get('key_events'), vs=vs) if pr else change(None, None))
        body += (f"<tr><td class='ov-pg' title='{html.escape(p['page'], quote=True)}'>"
                 f"{html.escape(p['page'])}</td>"
                 f"<td class='n'>{_num(c.get('sessions'))}</td>"
                 + (f"<td class='n'>{change(c.get('sessions'), (pr or {}).get('sessions'), vs=vs) if pr else change(None, None)}</td>" if has_pri else "")
                 + f"<td class='n'>{_pct(er * 100 if er is not None else None)}</td>"
                 + (f"<td class='n'>{change(er * 100 if er is not None else None, er_p * 100 if er_p is not None else None, points=True, vs=vs)}</td>" if has_pri else "")
                 + f"<td class='n'>{_num(c.get('key_events'))}</td>"
                 + (f"<td class='n'>{ke_delta}</td>" if has_pri else "")
                 + f"<td class='n'>{_pct(kr * 100 if kr is not None else None)}</td></tr>")
    notes = []
    if not has_pri and ov.get("source") != "cube":
        notes.append("Change columns arrive with the next sync, when the landing page "
                     "read carries the prior period.")
    elif not has_pri:
        notes.append("Change columns appear once the equal length prior period is fully "
                     "recorded for landing pages.")
    if defs:
        names = ", ".join(d["event"] for d in defs[:4])
        notes.append(f"Key event changes are withheld: {html.escape(names)} counted as a key "
                     f"event in one period and not the other, so the two periods count "
                     f"different things.")
    notes.append("Key event rate is the share of sessions that held a key event.")
    note = "<p class='ov-foot'>" + " ".join(notes) + "</p>"
    return (f"<div class='ov-tablewrap' tabindex='0' role='region' aria-label='Landing pages'><table class='ov-table'><thead>{head}"
            f"</thead><tbody>{body}</tbody></table></div>{note}")


def _filterbar(ov: dict, filters: dict, ev: str, key_events: list,
               form: dict) -> str:
    enabled = ov.get("source") == "cube"
    selects = ""
    opts = ov.get("options") or {}
    for param, name, label in FILTERS:
        cur = filters.get(name, "")
        choices = [k for k, _v in (opts.get({"channel": "ch", "country": "co",
                                             "device": "dv"}[name]) or [])][:60]
        if cur and cur not in choices:
            choices = [cur] + choices
        options = f"<option value=''>All</option>" + "".join(
            f"<option value='{html.escape(c, quote=True)}'"
            f"{' selected' if c == cur else ''}>{html.escape(c)}</option>"
            for c in choices)
        selects += (f"<label class='ov-f'><span>{label}</span>"
                    f"<select name='{param}' {'' if enabled else 'disabled'} "
                    f"onchange='this.form.requestSubmit()'>{options}</select></label>")
    if key_events:
        options = "<option value=''>All key events</option>" + "".join(
            f"<option value='{html.escape(n, quote=True)}'"
            f"{' selected' if n == ev else ''}>{html.escape(n)}</option>"
            for n in key_events)
        selects += (f"<label class='ov-f'><span>Key event</span>"
                    f"<select name='ev' onchange='this.form.requestSubmit()'>"
                    f"{options}</select></label>")
    clear = ""
    if enabled and active(filters):
        clear = f"<a class='ov-clear' href='{form.get('clear', '#')}'>Clear filters</a>"
    note = ("" if enabled else
            "<span class='ov-fnote'>Channel, country and device filters switch "
            "on after the next data sync fills the overview read.</span>")
    return (f"<form method='get' action='{form.get('action', '')}' class='ov-bar' "
            f"aria-label='Filters for every tile below'>{form.get('hidden', '')}"
            f"{selects}{clear}{note}</form>")


def render(ov: dict, cfg: dict | None, *, filters: dict, ev: str = "",
           key_events: list | None = None, metric: str = "sessions",
           form: dict | None = None, metric_links: dict | None = None,
           marks: list | None = None, window: int | None = None) -> str:
    """The whole Overview. `form` carries action, hidden inputs and the
    clear link; `metric_links` the trend metric pills."""
    cfg = cfg or {}
    form = form or {}
    start = ov.get("start")
    if isinstance(start, str):
        start = dt.date.fromisoformat(start[:10])
    end = ov.get("end")
    if isinstance(end, str):
        end = dt.date.fromisoformat(end[:10])
    window = window or ((end - start).days + 1 if start and end else 28)
    vs = prior_label(start, end)   # queue H4: once per render, passed down
    metric = metric if metric in dict(TREND_METRICS) else "sessions"
    if metric in ("users", "revenue") and ov.get("source") != "cube":
        metric = "sessions"
    if metric == "revenue" and not _is_commerce(ov, cfg):
        metric = "sessions"
    cur, pri = _series(ov, metric, ev, start, window)
    mlabel = dict(TREND_METRICS)[metric] if not (ev and metric == "key_events") else ev
    pills = ""
    for mid, lab in TREND_METRICS:
        if mid == "revenue" and not _is_commerce(ov, cfg):
            continue
        if mid in ("users", "revenue") and ov.get("source") != "cube":
            continue
        pills += (f"<a class='ov-pill{' on' if mid == metric else ''}' "
                  f"href='{(metric_links or {}).get(mid, '#')}'>{lab}</a>")
    chart = trend_svg(cur, pri, mlabel, marks, money=(metric == "revenue"),
                      no_prior=("Prior period line arrives with the next sync"
                                if ov.get("source") != "cube" else ""))

    chan_items = sorted((ov.get("channels") or {}).items(),
                        key=lambda kv: -((kv[1].get("cur") or {}).get("sessions", 0)))
    dev_items = sorted((ov.get("devices") or {}).items(),
                       key=lambda kv: -((kv[1].get("cur") or {}).get("sessions", 0)))
    geo_items = sorted((ov.get("countries") or {}).items(),
                       key=lambda kv: -((kv[1].get("cur") or {}).get("sessions", 0)))[:GEO_ROWS]
    commerce = _is_commerce(ov, cfg)
    chan_key = "revenue" if (commerce and ov.get("source") == "cube") else "sessions"
    chan_title = "Revenue by channel" if chan_key == "revenue" else "Sessions by channel"
    geo_block = (_bars(geo_items, "sessions", vs=vs) if geo_items else
                 "<p class='ov-empty'>Country rows appear here at the country "
                 "level; the Audience &amp; location tab has region and city.</p>")
    source_note = (
        "Google Analytics, daily by channel, country and device, read for this "
        "range and the equal length range before it." if ov.get("source") == "cube"
        else "Google Analytics, from the reads the other GA4 tabs use. The prior "
        "period line, filters and landing page changes arrive with the next sync.")
    last = read_at(ov)
    if last and last.get("at"):
        source_note += (f" The latest publication was read {html.escape(last['at'][:16].replace('T', ' '))} UTC "
                        f"and holds days through {html.escape(last['end'])}; a later pull that did not land "
                        f"leaves these rows and this date as they were.")
    moved = (ov.get("other_property_days") or {}).get("ov") or []
    if moved:
        source_note += (f" {len(moved)} day{'s' if len(moved) != 1 else ''} in this range and the one before it "
                        f"were read from another GA4 property before this one was connected "
                        f"({html.escape(moved[0])} to {html.escape(moved[-1])}). They are left out, so the "
                        f"totals are partial until reads of this property cover them.")
    partial = partial_reasons(ov)
    if partial:
        source_note += (" The latest read was partial (" + html.escape("; ".join(partial)) + "): the rows GA4 "
                        "returned are shown, and a day or event it did not return is unknown, not zero.")
    users_note = ("Users is GA4's own unique count for this window." if ov.get("users_exact")
                  else "Users are summed across days and segments, so a person active "
                  "on two days counts twice; that is why the tile says approx.")
    return (
        f"<div class='{CSS_CLASS}'>"
        + _filterbar(ov, filters, ev, key_events or [], form)
        + _render_kpis(ov, cfg, ev, vs)
        + (comparison_note(marks, start, end) if ov.get("prior") else "")
        + f"<section class='ov-card ov-trendcard' data-layout-item='ga4-trend' data-layout-label='Trend chart'><div class='ov-head'>"
          f"<h3>{html.escape(mlabel)} over time</h3><nav class='ov-pills' "
          f"aria-label='Trend metric'>{pills}</nav></div>{chart}</section>"
        + "<div class='ov-row3'>"
        + f"<section class='ov-card' data-layout-item='ga4-channels'><h3>{chan_title}</h3>{_bars(chan_items, chan_key, money=(chan_key == 'revenue'), vs=vs)}"
          f"<p class='ov-foot' data-ga4-groups>{GA4_GROUPS_NOTE}</p></section>"
        + f"<section class='ov-card' data-layout-item='ga4-devices'><h3>Sessions by device</h3>{_donut(dev_items, vs)}</section>"
        + f"<section class='ov-card' data-layout-item='ga4-countries'><h3>Sessions by country</h3>{geo_block}</section>"
        + "</div><div class='ov-row2'>"
        + f"<section class='ov-card' data-layout-item='ga4-funnel'><h3>Funnel</h3>{_funnel(ov, cfg)}</section>"
        + f"<section class='ov-card ov-wide' data-layout-item='ga4-pages'><h3>Landing pages</h3>{_pages(ov, vs)}</section>"
        + "</div>"
        + f"<details class='ov-how'><summary>How these numbers are read</summary>"
          f"<p>{source_note} {users_note} Rates are recomputed from their parts, "
          f"never averaged. A section that could not be read says so instead of "
          f"showing zero.</p></details>"
        + "</div>")


def links(base: str, keep: str, state: dict, **override) -> str:
    """One Overview link that keeps every filter. `state` holds the current
    query values (area, ev, funnel, ovc, ovg, ovd, ovm)."""
    q = dict(state)
    q.update({k: v for k, v in override.items()})
    extra = urllib.parse.urlencode({k: v for k, v in q.items() if v})
    return f"{base}{keep}" + (f"&{extra}" if extra else "")


# ------------------------------------------------------------------ round 132: a watched segment (L09)

# What a watched segment can be measured by: (label, better). Rates are
# recomputed from their parts; a part nobody read makes the value unknown.
SEGMENT_METRICS = {"key_event_rate": ("key event rate", "higher"), "engagement_rate": ("engagement rate", "higher"),
                   "sessions": ("sessions", "higher"), "key_events": ("key events", "higher")}


def segment_value(ov: dict | None, metric: str, ev: str = "", per: str = "cur") -> tuple:
    """(value, sessions) for one period of an overview read under its
    filters: the metric the segment monitor names, None when it was not
    read. A key event names that event's own key events (events cube);
    without one, every key event."""
    ov = ov or {}
    m = (ov.get("current") if per == "cur" else ov.get("prior")) or {}
    sessions = _maybe(m.get("sessions"))
    if metric == "sessions":
        return sessions, sessions
    if metric == "engagement_rate":
        engaged = _maybe(m.get("engaged"))
        return (engaged / sessions if engaged is not None and sessions else None), sessions
    if ev:
        evs = (ov.get("events") or {}).get(per) or None
        if evs is None:
            return None, sessions
        # An event with no row is unknown here (the cube may not have asked
        # for it), never a zero.
        kev = _maybe((evs.get(ev) or {}).get("key_events")) if ev in evs else None
    else:
        kev = _maybe(m.get("key_events"))
    if metric == "key_events":
        return kev, sessions
    if metric == "key_event_rate":
        if ev:
            return (kev / sessions if kev is not None and sessions else None), sessions
        held = m.get("key_event_sessions")
        return (held / sessions if held is not None and sessions else None), sessions
    return None, sessions
