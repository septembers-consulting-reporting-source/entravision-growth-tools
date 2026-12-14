"""Manage campaign for Microsoft Ads, read only (round 226, M2a).

The Microsoft account's campaigns, ad groups, keywords and search terms over
a window, read from the warehouse's msads_* tables the daily sync fills
(src/extract.py MSADS_REPORTS, src/load_bq.py SCHEMAS). One grouped read per
page: one row per entity, its names and status from the latest day in the
window, its sums over the window, and the ratios computed from those sums.

Nothing here writes, posts or calls Microsoft. Round 241: when
msads_change.controls_on(client) and the person may change ad accounts, each
row carries change buttons (WRITE_KINDS) and the page one review dialog; the
change itself goes through manage_actions.change with platform "msads". Off
(today: SEND_READY is False) the page is the read only page it was.

Keys and labels are manage_campaign's where the meaning is the same, so
manage_campaign.cell_format formats them. Money is the warehouse's currency
units (the collector already divided Microsoft's figures); nothing is divided
by a million here. A ratio whose denominator is zero is None, never zero.

Pure: no Flask, no store, no warehouse. The route (ads_routes.py) reads.
"""
from __future__ import annotations

import datetime as dt
import html
import re
import urllib.parse

try:
    import date_control as DC
    import manage_campaign as MC
    import msads_detail as MD
except ImportError:  # pragma: no cover - package layout
    from portal import date_control as DC, manage_campaign as MC, msads_detail as MD

e = html.escape

_ID = re.compile(r"[0-9]+\Z")   # review R275-3: ASCII digits only, no trailing newline
RANGES = ("7", "14", "30", "90")
DEFAULT_RANGE = "30"


def _last(col: str, alias: str) -> str:
    """The column's latest value over the window (names and statuses change)."""
    return f"ARRAY_AGG({col} IGNORE NULLS ORDER BY date DESC LIMIT 1)[SAFE_OFFSET(0)] AS {alias}"


def _share(col: str, alias: str) -> str:
    """A share weighted by the impressions of the days that report it, exactly
    as ads_reads.ms_queries reads it."""
    return (f"SAFE_DIVIDE(SUM({col} * impressions), SUM(IF({col} IS NULL, 0, impressions))) AS {alias}")


# The sums every read carries: the page orders by cost and computes each ratio
# from them, so they are read whether or not they are shown.
_BASE = (("impressions", "SUM(impressions) AS impressions"), ("clicks", "SUM(clicks) AS clicks"),
         ("cost", "SUM(cost) AS cost"), ("conversions", "SUM(conversions) AS conversions"),
         ("conv_value", "SUM(conversions_value) AS conv_value"))
# Ratio key: (numerator, denominator) of the sums above.
RATIOS = {"ctr": ("clicks", "impressions"), "avg_cpc": ("cost", "clicks"), "cost_per_conv": ("cost", "conversions"),
          "conv_rate": ("conversions", "clicks"), "value_per_conv": ("conv_value", "conversions"),
          "roas": ("conv_value", "cost")}


def _ratio(key: str) -> str:
    num, den = RATIOS[key]
    col = {"conv_value": "conversions_value"}
    return f"SAFE_DIVIDE(SUM({col.get(num, num)}), SUM({col.get(den, den)})) AS {key}"


# (key, label, group, sql or None for a base sum). Labels are manage_campaign's.
_PERFORMANCE = [
    ("impressions", "Impr.", "Performance", None),
    ("clicks", "Clicks", "Performance", None),
    ("ctr", "CTR", "Performance", _ratio("ctr")),
    ("avg_cpc", "Avg. CPC", "Performance", _ratio("avg_cpc")),
    ("cost", "Cost", "Performance", None),
]
_CONVERSIONS = [
    ("conversions", "Conv.", "Conversions", None),
    ("cost_per_conv", "Cost / conv.", "Conversions", _ratio("cost_per_conv")),
    ("conv_rate", "Conv. rate", "Conversions", _ratio("conv_rate")),
    ("conv_value", "Conv. value", "Conversions", None),
    ("value_per_conv", "Value / conv.", "Conversions", _ratio("value_per_conv")),
    ("roas", "Conv. value / cost", "Conversions", _ratio("roas")),
]
# Round 228 (M2b): Google's Why it moved, from the window's own sums against
# the same number of days before (portal/diagnose.py). It reads nothing more:
# cost, impressions, clicks and conversions are in every read, and normalize
# keeps them on each row under "_base" whatever columns are shown.
_WHY = [("why", "Why it moved", "Diagnosis", None)]
_SHARE = [
    ("search_is", "Search IS", "Competitive metrics", _share("search_impression_share", "search_is")),
    ("lost_is_budget", "Lost IS (budget)", "Competitive metrics",
     _share("search_budget_lost_impression_share", "lost_is_budget")),
    ("lost_is_rank", "Lost IS (rank)", "Competitive metrics",
     _share("search_rank_lost_impression_share", "lost_is_rank")),
]
_QUALITY = [
    ("quality_score", "Quality score", "Quality",
     _last("ad_group_criterion_quality_info_quality_score", "quality_score")),
    ("qs_expected_ctr", "Expected CTR", "Quality",
     _last("ad_group_criterion_quality_info_search_predicted_ctr", "qs_expected_ctr")),
    ("qs_ad_relevance", "Ad relevance", "Quality",
     _last("ad_group_criterion_quality_info_creative_quality_score", "qs_ad_relevance")),
    ("qs_landing", "Landing page experience", "Quality",
     _last("ad_group_criterion_quality_info_post_click_quality_score", "qs_landing")),
]
_TERM_ATTRS = [
    ("keyword", "Keyword", "Attributes", _last("ad_group_criterion_keyword_text", "keyword")),
    ("match_type", "Match type", "Attributes", _last("search_term_match_type", "match_type")),
]
# Columns whose value is words, not a number.
TEXT_KEYS = frozenset({"qs_expected_ctr", "qs_ad_relevance", "qs_landing", "keyword", "match_type", "why"})

# Each view: its warehouse table, what one row is (group), its identity (key,
# SQL), its columns, which scopes it takes, and how many rows it shows.
VIEWS = {
    "campaigns": {
        "label": "Campaigns", "noun": "campaigns", "table": "msads_campaigns",
        "group": ("campaign_id",),
        "identity": (("id", "campaign_id"), ("name", _last("campaign_name", "name")),
                     ("status", _last("campaign_status", "status")),
                     ("currency", _last("customer_currency_code", "currency")),
                     ("currencies", "COUNT(DISTINCT customer_currency_code) AS currencies")),
        "columns": _PERFORMANCE + _CONVERSIONS + _SHARE + _WHY,
        "default": ("impressions", "clicks", "ctr", "avg_cpc", "cost", "conversions", "cost_per_conv",
                    "conv_value", "roas", "search_is", "why"),
        "scopes": (),
        "limit": 500,
    },
    "adgroups": {
        "label": "Ad groups", "noun": "ad groups", "table": "msads_ad_groups",
        "group": ("ad_group_id",),
        "identity": (("id", "ad_group_id"), ("name", _last("ad_group_name", "name")),
                     ("status", _last("ad_group_status", "status")),
                     ("campaignId", _last("campaign_id", "campaignId")),
                     ("campaign", _last("campaign_name", "campaign"))),
        "columns": _PERFORMANCE + _CONVERSIONS + _WHY,
        "default": ("impressions", "clicks", "ctr", "avg_cpc", "cost", "conversions", "cost_per_conv", "conv_value",
                    "roas", "why"),
        "scopes": ("campaignId",),
        "limit": 1000,
    },
    "keywords": {
        "label": "Keywords", "noun": "keywords", "table": "msads_keywords",
        "group": ("ad_group_id", "ad_group_criterion_criterion_id"),
        "identity": (("adGroupId", "ad_group_id"), ("id", "ad_group_criterion_criterion_id"),
                     ("keyword", _last("ad_group_criterion_keyword_text", "keyword")),
                     ("keyword_match", _last("ad_group_criterion_keyword_match_type", "keyword_match")),
                     ("status", _last("ad_group_criterion_status", "status")),
                     ("ad_group", _last("ad_group_name", "ad_group")),
                     ("campaignId", _last("campaign_id", "campaignId")),
                     ("campaign", _last("campaign_name", "campaign"))),
        "columns": _PERFORMANCE + _CONVERSIONS + _QUALITY + _WHY,
        "default": ("impressions", "clicks", "ctr", "avg_cpc", "cost", "conversions", "cost_per_conv",
                    "quality_score"),
        "scopes": ("campaignId", "adGroupId"),
        "limit": 1000,
    },
    "searchterms": {
        "label": "Search terms", "noun": "search terms", "table": "msads_search_terms",
        "group": ("campaign_id", "ad_group_id", "search_term_view_search_term"),
        "identity": (("campaignId", "campaign_id"), ("adGroupId", "ad_group_id"),
                     ("term", "search_term_view_search_term"),
                     ("ad_group", _last("ad_group_name", "ad_group")),
                     ("campaign", _last("campaign_name", "campaign"))),
        "columns": _TERM_ATTRS + _PERFORMANCE + _CONVERSIONS + _WHY,
        "default": ("keyword", "match_type", "impressions", "clicks", "ctr", "cost", "conversions",
                    "cost_per_conv"),
        "scopes": ("campaignId", "adGroupId"),
        "limit": 1000,
    },
}
ORDER = ("campaigns", "adgroups", "keywords", "searchterms")
# The SQL column each scope filters, and its parameter's name.
SCOPE_COLUMN = {"campaignId": ("campaign_id", "cid"), "adGroupId": ("ad_group_id", "gid")}


def _spec(view: str) -> dict:
    if view not in VIEWS:
        raise ValueError(f"unknown view: {view!r}")
    return VIEWS[view]


def available_columns(view: str) -> list[dict]:
    """[{key, label, group}] a person may choose for this view."""
    return [{"key": k, "label": label, "group": g} for k, label, g, _s in _spec(view)["columns"]]


def default_columns(view: str) -> list[str]:
    return list(_spec(view)["default"])


def identity_keys(view: str) -> list[str]:
    return [k for k, _s in _spec(view)["identity"]]


def clean_columns(view: str, keys) -> list[str]:
    """The chosen keys this view offers, in the order offered, once each.
    Unknown keys are dropped. The identity (names, status, ids) is not a
    choice: every read carries it. Nothing chosen is the default set."""
    offered = [k for k, _l, _g, _s in _spec(view)["columns"]]
    want = {str(k).strip() for k in (keys or []) if str(k or "").strip()}
    got = [k for k in offered if k in want]
    return got or default_columns(view)


def clean_scope(view: str, scope: dict | None) -> dict:
    """The scope this view takes, ids checked: {"campaignId": "123"}. An id
    that is not digits is a ValueError; a scope the view does not take is
    left out."""
    out = {}
    for name in _spec(view)["scopes"]:
        v = str((scope or {}).get(name) or "").strip()
        if not v:
            continue
        if not _ID.fullmatch(v):
            raise ValueError(f"{name} must be digits")
        out[name] = v
    return out


def build_sql(view: str, keys, scope, start, end, slug: str):
    """(sql with {t} for the table, [(name, value, type)]). Every value is a
    parameter; the only words put into the SQL are this module's own. The
    LIMIT is the view's limit plus one, so a capped read is known exactly."""
    spec = _spec(view)
    keys = clean_columns(view, keys)
    scope = clean_scope(view, scope)
    sql_of = {k: s for k, _l, _g, s in spec["columns"]}
    # Review R226-1: the warehouse names each row's keys after the selected
    # fields, so a bare column is selected under the page's own key.
    select = [s if " AS " in s else f"{s} AS {k}" for k, s in spec["identity"]]
    select += [s for _k, s in _BASE]
    select += [sql_of[k] for k in keys if sql_of.get(k)]
    params = [("slug", str(slug), "STRING"), ("start", str(start), "DATE"), ("end", str(end), "DATE")]
    where = "client_slug=@slug AND date BETWEEN @start AND @end"
    for name, value in scope.items():
        col, p = SCOPE_COLUMN[name]
        where += f" AND {col}=@{p}"
        params.append((p, value, "STRING"))
    group = ", ".join(spec["group"])
    sql = (f"SELECT {', '.join(select)} FROM {{t}} WHERE {where} GROUP BY {group} "
           f"ORDER BY cost DESC, {group} LIMIT {int(spec['limit']) + 1}")
    return sql, params


def _num(v):
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None   # NaN is no number


def normalize(view: str, rows, keys) -> list[dict]:
    """The warehouse rows as the page's rows: ids as strings, words as
    strings, numbers as floats or None. Each ratio is the window's sums
    divided, None when the denominator is zero or unread; cost is the
    warehouse's currency units, never divided."""
    spec = _spec(view)
    keys = clean_columns(view, keys)
    out = []
    for r in rows or []:
        row = {}
        for k in identity_keys(view):
            v = r.get(k)
            if k == "currencies":
                row[k] = int(_num(v) or 0)
            else:
                row[k] = "" if v is None else str(v)   # ids stay strings, never numbers
        base = {k: _num(r.get(k)) for k, _s in _BASE}
        for k in keys:
            if k in RATIOS:
                num, den = RATIOS[k]
                n, d = base.get(num), base.get(den)
                row[k] = None if n is None or not d else n / d
            elif k in TEXT_KEYS:
                v = r.get(k)
                row[k] = None if v in (None, "") else str(v)
            elif k in base:
                row[k] = base[k]
            else:
                row[k] = _num(r.get(k))
        row["_cost"] = base["cost"]
        # Review R228-1: the window's sums stay on the row whatever is shown,
        # so Why it moved never lacks one (Google's finish_why carries them too).
        row["_base"] = base
        out.append(row)
    return out


def cap(view: str, rows: list) -> tuple[list, bool]:
    """(the rows shown, whether more exist): the read asks for one more."""
    lim = int(_spec(view)["limit"])
    return (rows[:lim], True) if len(rows) > lim else (rows, False)


# ------------------------------------------------------------------ the prior period (round 227)

# The numeric columns a change is shown for: the window's sums and the ratios
# computed from them. Impression shares and words never get one.
DELTA_KEYS = frozenset([k for k, _s in _BASE] + list(RATIOS))
PRIOR_FAILED = "The prior period could not be read, so no change is shown."


def prior_window(start: dt.date, end: dt.date) -> tuple[dt.date, dt.date]:
    """The same number of days right before start..end."""
    n = (end - start).days + 1
    return start - dt.timedelta(days=n), start - dt.timedelta(days=1)


IDENTITY = {"campaigns": ("id",), "adgroups": ("id",), "keywords": ("adGroupId", "id"),
            "searchterms": ("campaignId", "adGroupId", "term")}


def identity(view: str, row: dict) -> tuple:
    """What one row is, to match it across the two windows."""
    _spec(view)
    keys = IDENTITY[view]
    return tuple(str(row.get(k) or "") for k in keys)


def delta_text(cur, prev, matched: bool = False) -> str:
    """'+12% vs prior'; 'new' only for a row the prior window does not have;
    '' when the value is unknown, both are zero, or a matched row's prior is
    zero or unknown (review R227-2: a keyword with no clicks before is not new)."""
    if cur is None:
        return ""
    if not prev:
        return "" if not cur or matched else "new"
    pct = (cur - prev) / abs(prev) * 100
    r = round(pct)
    return "0% vs prior" if r == 0 else f"{r:+d}% vs prior"


def attach_prior(view: str, rows: list, prior: list, keys, prior_capped: bool = False) -> list:
    """Each row with "_delta": {key: text} against the prior window's row of
    the same identity. A row the prior window does not have is "new", unless
    the prior read was capped (then it may only be outside the top rows, and
    nothing is said)."""
    by_id = {identity(view, p): p for p in prior or []}
    chosen = clean_columns(view, keys)
    want = [k for k in chosen if k in DELTA_KEYS]
    why = "why" in chosen
    for r in rows:
        p = by_id.get(identity(view, r))
        if p is None and prior_capped:
            r["_delta"] = {}
            if why:
                r["why"] = WHY_CAPPED
            continue
        matched, p = p is not None, p or {}
        r["_delta"] = {k: t for k in want if (t := delta_text(r.get(k), p.get(k), matched))}
        if why:
            r["why"] = why_text(r, p if matched else None)
    return rows


# ------------------------------------------------------------------ why it moved (round 228)

WHY_NEW = "New in this period; nothing to compare."
WHY_CAPPED = "Not in the top rows of the period before; nothing to compare."
WHY_NO_PRIOR = "Needs the comparison window."


def _parts(row: dict) -> dict:
    """diagnose.decompose's inputs from one row's sums: Microsoft's
    conversions are the results."""
    b = row.get("_base") if isinstance(row.get("_base"), dict) else row
    return {"spend": b.get("cost"), "impressions": b.get("impressions"), "clicks": b.get("clicks"),
            "results": b.get("conversions")}


def why_text(row: dict, prior: dict | None) -> str:
    """The sentence Google's Manage shows: the change in cost per conversion
    split into CPM, click rate and conversion rate, with its caveat; or the
    reason there is none (too few conversions, a missing sum)."""
    if prior is None:
        return WHY_NEW
    try:
        import diagnose as _dg
    except ImportError:  # pragma: no cover - package layout
        from portal import diagnose as _dg
    d = _dg.decompose(_parts(row), _parts(prior))
    return d["sentence"] if d.get("state") == "complete" else str(d.get("reason") or "")


def no_prior(view: str, rows: list, keys) -> list:
    """A failed prior read: the Why it moved cell says it needs the window
    before, the way Google's says it, rather than standing empty."""
    if "why" in clean_columns(view, keys):
        for r in rows:
            r["why"] = WHY_NO_PRIOR
    return rows


# ------------------------------------------------------------------ term status (round 230)

# A search term's added or excluded status, as the last Microsoft audit
# rebuilt it (ads_reads.ms_term_status, kept in ads_store msads~terms). The
# negatives are only read live, so this page shows the audit's answer and
# its date instead of calling Microsoft on first paint.
# Review R230-1: the store keeps Google's words (ads_reads.MS_TERM_STATUS),
# and an unknown status is kept as "".
TERM_WORDS = {"ADDED": "Added", "EXCLUDED": "Excluded", "ADDED_EXCLUDED": "Added and excluded", "NONE": "None"}
TERM_UNKNOWN = "Not known"
TERM_UNKNOWN_TITLE = "Not in the last audit's terms, or its keywords or negatives could not be read."


def term_statuses(snap: dict | None) -> dict:
    """{(campaign id, ad group id, term): status} from load_terms' answer."""
    out = {}
    for r in (snap or {}).get("records") or []:
        st = str(r.get("status") or "")
        if st in TERM_WORDS:
            out[(str(r.get("campaign_id") or ""), str(r.get("ad_group_id") or ""), str(r.get("term") or ""))] = st
    return out


def attach_term_status(rows: list, snap: dict | None) -> list:
    """Each search term row's term_status: the audit's word, or "" (not known)."""
    by = term_statuses(snap)
    for r in rows:
        r["term_status"] = by.get((str(r.get("campaignId") or ""), str(r.get("adGroupId") or ""),
                                   str(r.get("term") or "")), "")
    return rows


def term_source(snap: dict | None, error: str = "") -> dict:
    """What the note under the table says: the audit's date and its window."""
    if error:
        return {"state": "failed"}
    if not snap:
        return {"state": "none"}
    w = snap.get("window") if isinstance(snap.get("window"), dict) else {}
    return {"state": "ok", "at": str(snap.get("at") or "")[:10], "start": str(w.get("start") or ""),
            "end": str(w.get("end") or "")}


def term_status_cell(r: dict) -> str:
    st = r.get("term_status") or ""
    if st in TERM_WORDS:
        return f"<td>{e(TERM_WORDS[st])}</td>"
    return f"<td class='muted' title='{e(TERM_UNKNOWN_TITLE, quote=True)}'>{TERM_UNKNOWN}</td>"


def _iso_day(v: str) -> str:
    try:
        return _date(dt.date.fromisoformat(v))
    except ValueError:
        return ""


def term_note(src: dict | None) -> str:
    src = src or {}
    state = src.get("state")
    if state == "failed":
        return "<p class='muted'>The last audit's added and excluded status could not be read, so it shows as not known.</p>"
    if state != "ok":
        return ("<p class='muted'>Added / excluded comes from the Microsoft audit. Run the audit to see which terms "
                "are added or excluded.</p>")
    at, start, end = _iso_day(src.get("at") or ""), _iso_day(src.get("start") or ""), _iso_day(src.get("end") or "")
    span = f" (its terms from {start} to {end})" if start and end else ""
    return (f"<p class='muted'>Added / excluded comes from the Microsoft audit of {e(at or 'an earlier day')}{e(span)}. "
            "Keywords or negatives changed since then are not reflected, and terms the audit did not keep say "
            "not known.</p>")


# ------------------------------------------------------------------ the page

STATUS = {"ENABLED": "Enabled", "PAUSED": "Paused", "REMOVED": "Removed"}
WORDS = {"BELOW_AVERAGE": "Below average", "AVERAGE": "Average", "ABOVE_AVERAGE": "Above average",
         "EXACT": "Exact", "PHRASE": "Phrase", "BROAD": "Broad"}
NONE = "&ndash;"


def _words(v) -> str:
    s = str(v or "").strip()
    if not s:
        return ""
    return STATUS.get(s) or WORDS.get(s) or (s.replace("_", " ").lower().capitalize() if s.isupper() else s)


def cell(key: str, v) -> str:
    """One value, escaped, as manage_campaign.cell_format says to show it."""
    if v is None:
        return NONE
    if key == "why":
        return e(str(v)) if v else NONE
    if key in TEXT_KEYS:
        return e(_words(v))
    kind = MC.cell_format(key)
    if kind == "rate":
        return f"{v * 100:,.2f}%"
    if kind == "money" or key == "roas":
        return f"{v:,.2f}"
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.2f}"


def url(base: str, **params) -> str:
    q = {k: v for k, v in params.items() if v not in (None, "")}
    return base + ("?" + urllib.parse.urlencode(q) if q else "")


def not_connected(slug: str, client_name: str) -> str:
    return (f"<section class='card ax-empty'><h2>Microsoft Ads is not connected for {e(client_name)}</h2>"
            "<p class='muted'>Manage campaign shows the account's campaigns once an account is connected and "
            "its daily sync has run, because an empty account and an unread one are not the same thing.</p>"
            f"<p><a class='btn' href='/c/{e(urllib.parse.quote(slug, safe=''), quote=True)}?tab=connections'>"
            "Open Connections</a></p></section>")


def failed(name: str) -> str:
    return (f"<section class='card ax-empty' role='alert'><p>The Microsoft Ads read failed ({e(name)}). "
            "Nothing was changed.</p></section>")


def _views_nav(c: dict) -> str:
    scope, base = c["scope"], c["base"]
    links = []
    for v in ORDER:
        sc = {k: scope.get(k) for k in VIEWS[v]["scopes"]}
        href = url(base, view=None if v == "campaigns" else v, range=c["range_param"], k=c.get("key"), **sc)
        on = v == c["view"]
        links.append(f"<a class='ax-sev{' on' if on else ''}' href='{e(href, quote=True)}'"
                     + (" aria-current='page'" if on else "") + f">{e(VIEWS[v]['label'])}</a>")
    # Round 284 (M2 slice 6): the account's change history, its own page.
    links.append(f"<a class='ax-sev' href='{e(url(base + '/history', k=c.get('key')), quote=True)}'>"
                 "Change history</a>")
    # Round 290 (M2 slice 7 part 2): conversion goals and their counting,
    # linked only while the page carries write controls (the route checks
    # the same rule again and answers 404 otherwise).
    if c.get("write"):
        links.append(f"<a class='ax-sev' href='{e(url(base + '/goals', k=c.get('key')), quote=True)}'>"
                     "Conversion goals</a>")
    return f"<nav class='ax-sevtabs' aria-label='Show'>{''.join(links)}</nav>"


def _crumbs(c: dict, rows: list) -> str:
    scope, base = c["scope"], c["base"]
    if not scope:
        return ""
    first = rows[0] if rows else {}
    cid, gid = scope.get("campaignId"), scope.get("adGroupId")
    parts = [f"<a href='{e(url(base, range=c['range_param'], k=c.get('key')), quote=True)}'>All campaigns</a>"]
    if cid:
        name = (first.get("campaign") if first.get("campaignId") == cid else "") or f"Campaign {cid}"
        parts.append(f"<a href='{e(url(base, view='adgroups', campaignId=cid, range=c['range_param'], k=c.get('key')), quote=True)}'>"
                     f"{e(name)}</a>")
    if gid:
        name = (first.get("ad_group") if first.get("adGroupId") == gid else "") or f"Ad group {gid}"
        parts.append(f"<a href='{e(url(base, view='keywords', campaignId=cid, adGroupId=gid, range=c['range_param'], k=c.get('key')), quote=True)}'>"
                     f"{e(name)}</a>")
    return ("<nav class='ax-crumbs' aria-label='Scope'><p class='muted'>"
            + " &rsaquo; ".join(parts) + "</p></nav>")


def _hidden(pairs) -> str:
    return "".join(f"<input type='hidden' name='{e(n, quote=True)}' value='{e(str(v), quote=True)}'>"
                   for n, v in pairs if v not in (None, ""))


def _saves(c: dict) -> str:
    """Round 229: the person's saved sets as links, and the small forms that
    save, name, delete or reset them. Each post carries the page's token, the
    version it read, and where to come back to; only the person's own column
    choices are saved, never the account."""
    if c.get("prefs_error"):
        return f"<p class='muted' role='status'>{e(c['prefs_error'])}</p>"
    if not c.get("token"):
        return ""   # no signed person, no save forms
    view, scope, base = c["view"], c["scope"], c["base"]
    action = base + "/columns"
    back = [("t", c.get("token") or ""), ("ifVersion", str(int(c.get("prefs_version") or 0))), ("view", view),
            ("range", c["range_param"]), ("k", c.get("key") or "")] + list(scope.items())
    cols = ",".join(c["cols"])
    out = []
    sets = c.get("sets") or []
    if sets:
        items = []
        for s in sets:
            href = url(base, view=None if view == "campaigns" else view, range=c["range_param"],
                       cols=",".join(s["columns"]), k=c.get("key"), **scope)
            on = list(s["columns"]) == list(c["cols"])
            items.append(
                f"<li><a href='{e(href, quote=True)}'" + (" aria-current='true'" if on else "")
                + f">{e(s['name'])}</a> "
                f"<form method='post' action='{e(action, quote=True)}' style='display:inline'>"
                + _hidden(back + [("cols", cols), ("action", "delete"), ("name", s["name"])])
                + f"<button class='btn ghost' type='submit' aria-label='Delete the set {e(s['name'], quote=True)}'>"
                "Delete</button></form></li>")
        out.append("<div class='ax-colsets'><p><b>Your sets</b></p><ul>" + "".join(items) + "</ul></div>")
    reset = ("<button class='btn ghost' type='submit' name='action' value='reset'>Show the standard columns</button>"
             if c.get("saved_default") else "")
    out.append(f"<form method='post' action='{e(action, quote=True)}' class='ax-colsave'>"
               + _hidden(back + [("cols", cols)])
               + "<p class='muted'>Saves the columns shown now, for you only.</p>"
               "<button class='btn' type='submit' name='action' value='default'>Save as my default</button> "
               f"{reset}"
               "<label>Set name <input type='text' name='name' maxlength='80'></label> "
               "<button class='btn' type='submit' name='action' value='save'>Save as a set</button></form>")
    return "<div class='ax-section' style='padding:0 16px 12px'>" + "".join(out) + "</div>"


# Round 426: the columns a Leads client is not offered (the route passes them
# as c["hide"]; Google's twin is studio_host.LEADS_HIDDEN_COLUMNS).
LEADS_HIDDEN = ("roas",)


def _chooser(c: dict) -> str:
    keys = set(c["cols"])
    hide = set(c.get("hide") or ())
    boxes = "".join(
        f"<label><input type='checkbox' name='cols' value='{e(col['key'], quote=True)}'"
        + (" checked" if col["key"] in keys else "") + f"> {e(col['label'])}</label>"
        for col in available_columns(c["view"]) if col["key"] not in hide)
    hidden = [("view", c["view"]), ("range", c["range_param"]), ("k", c.get("key") or "")]
    hidden += [(k, v) for k, v in c["scope"].items()]
    hidden_html = _hidden(hidden)
    return (f"<details class='ax-more'><summary>Columns <b>{len(c['cols'])} shown</b></summary>"
            f"<form method='get' action='{e(c['base'], quote=True)}' class='ax-section' style='padding:0 16px 12px'>"
            f"{hidden_html}<div class='ax-colbox'>{boxes}</div>"
            "<button class='btn' type='submit'>Show these columns</button></form>"
            f"{_saves(c)}</details>")


def _lead(c: dict, r: dict) -> str:
    """The row's first cell, with its drill down link."""
    view, base, rp, k = c["view"], c["base"], c["range_param"], c.get("key")
    if view == "campaigns":
        href = url(base, view="adgroups", campaignId=r["id"], range=rp, k=k)
        # Round 231 (M2c): the live detail, only when asked (MD.opener).
        return (f"<a href='{e(href, quote=True)}'>{e(r['name'] or 'Campaign ' + r['id'])}</a>"
                + (f"<br><small>{MD.opener(base, r['id'], k)}</small>" if c.get("detail") else ""))
    if view == "adgroups":
        href = url(base, view="keywords", campaignId=r["campaignId"], adGroupId=r["id"], range=rp, k=k)
        return f"<a href='{e(href, quote=True)}'>{e(r['name'] or 'Ad group ' + r['id'])}</a>"
    if view == "keywords":
        href = url(base, view="searchterms", campaignId=r["campaignId"], adGroupId=r["adGroupId"], range=rp, k=k)
        return (f"{e(r['keyword'])} <a class='muted' href='{e(href, quote=True)}' "
                f"title='Search terms of this ad group'>Search terms</a>")
    return e(r["term"])


# The words beside the lead, per view: (heading, row key).
_ATTRS = {
    "campaigns": (("Campaign", None), ("Status", "status")),
    "adgroups": (("Ad group", None), ("Status", "status"), ("Campaign", "campaign")),
    "keywords": (("Keyword", None), ("Match", "keyword_match"), ("Status", "status"), ("Ad group", "ad_group"),
                 ("Campaign", "campaign")),
    "searchterms": (("Search term", None), ("Added / excluded", "term_status"), ("Ad group", "ad_group"),
                    ("Campaign", "campaign")),
}


def _table(c: dict, rows: list) -> str:
    labels = {col["key"]: col["label"] for col in available_columns(c["view"])}
    attrs = _ATTRS[c["view"]]
    head = "".join(f"<th scope='col'>{e(h)}</th>" for h, _k in attrs)
    head += "".join("<th scope='col'" + ("" if k in TEXT_KEYS else " class='num'") + f">{e(labels[k])}</th>"
                    for k in c["cols"])
    write = c.get("write") and WRITE_KINDS.get(c["view"])
    body = []
    for r in rows:
        # Round 241: the row's change buttons sit under its name, where a
        # phone sees them without scrolling the table sideways.
        ctl = write_controls(c["view"], r) if write else ""
        tds = [f"<th scope='row'>{_lead(c, r)}"
               + (f"<div class='ax-msw-row'>{ctl}</div>" if ctl else "") + "</th>"]
        tds += [term_status_cell(r) if k == "term_status" else
                f"<td>{e(_words(r.get(k)) if k in ('status', 'keyword_match') else str(r.get(k) or ''))}</td>"
                for _h, k in attrs[1:]]
        delta = r.get("_delta") or {}
        tds += ["<td" + (" class='ax-why'" if k == "why" else "" if k in TEXT_KEYS else " class='num'")
                + f">{cell(k, r.get(k))}"
                + (f"<br><small class='muted ax-delta'>{e(delta[k])}</small>" if delta.get(k) else "")
                + "</td>" for k in c["cols"]]
        body.append("<tr>" + "".join(tds) + "</tr>")
    return ("<div class='ax-tablewrap ax-msmanage' tabindex='0'><table class='ax-table'>"
            f"<thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table></div>")


def range_control(c: dict) -> str:
    """The one date control (date_control.render), these four presets."""
    presets = [(r, DC.LABELS[r]) for r in RANGES]
    sc = c["scope"]

    def href(rid):
        return url(c["base"], view=None if c["view"] == "campaigns" else c["view"], range=rid,
                   cols=",".join(c["cols"]) if c.get("cols_chosen") else None, k=c.get("key"), **sc)
    return DC.render(active=c["range_param"], start=c["start"], end=c["end"], presets=presets, href=href,
                     sub="through yesterday")


def _date(d) -> str:
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def body(c: dict) -> str:
    """The page under the head. c: view, cols, scope, base, range_param,
    start, end (dates), key, rows (normalized), capped, error (a name or
    "")."""
    spec = VIEWS[c["view"]]
    # Round 241: the controls ride only a view that has a change to offer.
    if c.get("write") and not WRITE_KINDS.get(c["view"]):
        c = dict(c, write=None)
    span = f"{_date(c['start'])} to {_date(c['end'])}"
    # Round 241 review: the change sentence only beside rows that carry controls.
    live = bool(c.get("write")) and not c.get("error") and bool(c.get("rows"))
    top = (f"<section class='ax-section'>{range_control(c)}"
           f"<p>These figures come from the daily Microsoft Ads sync for {e(span)}"
           + (", on the account's own dates" if c.get("account_dates") else "")
           + (". Changes made here are reviewed first; nothing is sent until you apply one.</p></section>"
              if live else ". This page only reads; nothing here changes the account.</p></section>"))
    if c.get("error"):
        return top + _views_nav(c) + failed(c["error"])
    rows = c.get("rows") or []
    out = top + _views_nav(c) + _crumbs(c, rows) + _chooser(c)
    if not rows:
        return out + (f"<section class='card ax-empty'><p>No {e(spec['noun'])} with results in this window"
                      + (" in this scope" if c["scope"] else "") + ".</p></section>")
    many = c["view"] == "campaigns" and (any(r.get("currencies", 0) > 1 for r in rows)
                                         or len({r.get("currency") for r in rows if r.get("currency")}) > 1)
    note = ""
    if many:
        note += ("<p class='muted'>This account reports more than one currency in the window; amounts are "
                 "shown in each campaign's own currency and are not added together.</p>")
    elif c["view"] == "campaigns" and rows[0].get("currency"):
        note += f"<p class='muted'>Amounts in {e(rows[0]['currency'])}.</p>"
    if c.get("capped"):
        note += (f"<p class='muted'>Showing the top {spec['limit']:,} by spend; more rows exist.</p>")
    if c.get("prior_error"):
        note += f"<p class='muted'>{e(PRIOR_FAILED)}</p>"
    if c["view"] == "searchterms":
        note += term_note(c.get("term_source"))
    return out + note + _table(c, rows) + (write_dialog(c["write"]) if c.get("write") else "")


# ------------------------------------------------------------------ round 241: write controls

# Round 241 (dormant): per row controls, shown only when msads_change.
# controls_on(client) and the person may change ad accounts (the "ads"
# capability, as Google's Manage). Each opens the one review dialog; the
# script (static/msads-manage-write.js) prepares through Google's own
# endpoint, /c/<slug>/studio/manage-change, with platform "msads", shows what
# the server answered, and applies only with the approval it returned.
# Which plan kinds each view offers (src/write/msads_manage.KINDS).
WRITE_KINDS = {"campaigns": ("campaign_status", "campaign_budget"), "adgroups": ("ad_group_status",),
               "keywords": ("keyword_bid",), "searchterms": ("campaign_negatives",)}
# Round 290: the conversion goals page (portal/msads_goals.py) offers
# goal_count_type through the same dialog.


def _wbtn(label: str, kind: str, title: str, **data) -> str:
    attrs = "".join(f" data-msw-{k}='{e(str(v), quote=True)}'" for k, v in data.items() if v not in (None, ""))
    return (f"<button type='button' class='btn ghost ax-msw-btn' data-msw-open data-msw-kind='{e(kind, quote=True)}'"
            f" data-msw-title='{e(title, quote=True)}'{attrs}>{e(label)}</button>")


def write_controls(view: str, r: dict) -> str:
    """The row's change buttons, by the kinds its view offers."""
    kinds, out = WRITE_KINDS.get(view, ()), []
    if "campaign_status" in kinds and _ID.match(str(r.get("id") or "")):
        name = r.get("name") or "Campaign " + str(r["id"])
        st = str(r.get("status") or "").upper()
        if st == "ENABLED":
            out.append(_wbtn("Pause", "campaign_status", f"Pause {name}", id=r["id"], status="Paused"))
        elif st == "PAUSED":
            out.append(_wbtn("Enable", "campaign_status", f"Enable {name}", id=r["id"], status="Active"))
    # Round 275 (M1): an ad group's status, under its own campaign.
    if "ad_group_status" in kinds and _ID.match(str(r.get("id") or "")) and _ID.match(str(r.get("campaignId") or "")):
        name = r.get("name") or "Ad group " + str(r["id"])
        st = str(r.get("status") or "").upper()
        if st == "ENABLED":
            out.append(_wbtn("Pause", "ad_group_status", f"Pause {name}", id=r["id"], parent=r["campaignId"],
                             status="Paused"))
        elif st == "PAUSED":
            out.append(_wbtn("Enable", "ad_group_status", f"Enable {name}", id=r["id"], parent=r["campaignId"],
                             status="Active"))
    if "campaign_budget" in kinds and _ID.match(str(r.get("id") or "")):
        name = r.get("name") or "Campaign " + str(r["id"])
        out.append(_wbtn("Daily budget", "campaign_budget", f"Daily budget for {name}", id=r["id"],
                         ask="New daily budget"))
    if "keyword_bid" in kinds and _ID.match(str(r.get("id") or "")) and _ID.match(str(r.get("adGroupId") or "")):
        out.append(_wbtn("Bid", "keyword_bid", f"Bid for {r.get('keyword') or 'keyword ' + str(r['id'])}",
                         id=r["id"], parent=r["adGroupId"], ask="New bid"))
    if "campaign_negatives" in kinds and _ID.match(str(r.get("campaignId") or "")) and r.get("term"):
        out.append(_wbtn("Add as negative", "campaign_negatives", f"Add a negative to {r.get('campaign') or 'the campaign'}",
                         parent=r["campaignId"], text=r["term"]))
    return " ".join(out)


def write_dialog(w: dict) -> str:
    """The one review dialog and its script. w: endpoint, csrf, version."""
    return (f"<dialog class='ax-dialog ax-msw' id='ax-msw' aria-labelledby='ax-msw-t' data-ax-dialog data-msw"
            f" data-msw-endpoint='{e(w['endpoint'], quote=True)}' data-msw-csrf='{e(w['csrf'], quote=True)}'"
            " data-msw-comma='Use a dot for decimals, for example 12.50.'"
            " data-msw-lost-prepare='The workspace could not be reached, so nothing was prepared. Try again in a minute.'"
            " data-msw-lost-apply='The workspace did not answer. The change may still have been sent, so reload the "
            "page before you try again.'>"
            "<form method='dialog' class='ax-x'><button type='submit' aria-label='Close'>&times;</button></form>"
            "<p class='ax-kick'>Review a change on Microsoft Ads</p><h2 id='ax-msw-t' data-msw-heading></h2>"
            "<p class='muted'>Microsoft checks the change first. Nothing is sent until you apply the reviewed change.</p>"
            "<form class='ax-settings' data-msw-form novalidate>"
            "<label data-msw-amount hidden><span data-msw-ask></span>"
            "<input name='amount' inputmode='decimal' autocomplete='off'></label>"
            "<label data-msw-neg hidden>Negative keyword<input name='text' maxlength='100' autocomplete='off'></label>"
            "<label data-msw-neg hidden>Match type<select name='match'><option value='Exact'>Exact</option>"
            "<option value='Phrase'>Phrase</option></select></label>"
            "<button class='btn' type='submit' data-msw-prepare>Review change</button></form>"
            "<div data-msw-review hidden><h3 class='ax-msw-h'>What changes</h3><ul class='ax-msw-lines' data-msw-lines>"
            "</ul></div><p class='ax-msw-msg' role='status' aria-live='polite' data-msw-msg></p>"
            "<p class='ax-msw-actions'><button class='btn' type='button' data-msw-apply hidden>Apply the reviewed change"
            "</button> <button class='btn ghost' type='button' data-msw-cancel>Cancel</button></p></dialog>"
            f"<script src='/static/msads-manage-write.js?v={e(str(w.get('version') or ''), quote=True)}' defer></script>")
