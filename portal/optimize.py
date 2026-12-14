"""The Optimization workspace for Google Ads. Round 7, 2026-09-10, Jefe's
direction: the automated checks, search term analysis and congruence belong
on their own tab under Google Ads, whatever they cost to build.

Three sections, three sources, each honest about what it is:

  Search terms      the WAREHOUSE (gads_search_terms, the recorded pulls).
                    Wasted spend, the n-grams money concentrates in, the
                    winners, and a negative keyword list proposed from the
                    zero conversion terms. Proposals only: this page never
                    touches the account, and every list says so.
  Congruence        LIVE bounded reads of the enabled keywords and
                    responsive search ads, read at open like the account
                    audit. Do the keywords appear in the copy, do the
                    expensive search terms appear anywhere, does an ad group
                    send traffic to one landing page or several, where is
                    quality score low. A failed read says unavailable; it
                    never scores a guess.
  Account audit     round 141: the Audit page's 56 checks (ads_audit).
                    This page links; it does not duplicate the audit engine.

The standing rules hold everywhere here: a suggestion is a proposal and
never an action; counts are counts; absence of evidence is "no data", not
zero; nothing on this page can spend, pause or change anything.
"""

from __future__ import annotations

import html as html_mod
import math
import re

try:  # container layout / repo layout, like every portal module
    import studio_host as _studio_host
except ImportError:  # pragma: no cover
    from portal import studio_host as _studio_host

esc = html_mod.escape

# Words that carry no meaning for coverage judgments. Small on purpose: an
# aggressive stopword list starts deciding what the client's language means.
STOP = {"a", "an", "and", "for", "in", "of", "on", "the", "to", "with", "is",
        "my", "me", "near", "best", "free"}

WASTED_TOP = 25
# Round 998 (connectors review O8): a zero conversion term counts as wasted
# spend only once it is judgeable: enough clicks to expect about two
# conversions at the account's own conversion rate (never fewer than
# WASTED_MIN_CLICKS), or a spend of at least the account's own cost per
# conversion over the same window. Fewer is too early.
WASTED_MIN_CLICKS = 10
WASTED_EXPECTED_CONVERSIONS = 2
NGRAM_TOP = 12
WINNER_TOP = 10
TERM_COVERAGE_TOP = 15
LOW_QS = 4
LOW_COVERAGE = 0.4


def tokens(text: str) -> list:
    return [t for t in re.findall(r"[a-z0-9']+", str(text or "").lower()) if t]


def content_tokens(text: str) -> set:
    return {t for t in tokens(text) if t not in STOP}


# ------------------------------------------------------------ search terms
def fetch_term_rows(slug: str, token: str, start: str, end: str,
                    project: str, dataset: str, read) -> list:
    """One grouped read of the recorded search terms for the window."""
    sql = (f"SELECT search_term_view_search_term AS term, "
           f"SUM(cost) AS cost, SUM(conversions) AS conversions, "
           f"SUM(clicks) AS clicks, SUM(impressions) AS impressions, "
           f"COUNT(DISTINCT campaign_name) AS campaigns "
           f"FROM `{project}.{dataset}.gads_search_terms` "
           f"WHERE client_slug=@slug AND date BETWEEN @start AND @end "
           # `cost` is the alias of SUM(cost) two lines up, and BigQuery resolves
           # SELECT aliases inside HAVING. `HAVING SUM(cost)` therefore asked
           # for SUM(SUM(cost)) and every search term read failed with
           # "Aggregations of aggregations are not allowed". The alias is the
           # aggregate already, so compare against it directly.
           f"GROUP BY term HAVING cost > 0 ORDER BY cost DESC LIMIT 2000")
    params = [
        {"name": "slug", "parameterType": {"type": "STRING"}, "parameterValue": {"value": slug}},
        {"name": "start", "parameterType": {"type": "DATE"}, "parameterValue": {"value": start}},
        {"name": "end", "parameterType": {"type": "DATE"}, "parameterValue": {"value": end}},
    ]
    return read(sql, params, token)


def _conv(value):
    """A recorded conversion count, or None when the row carries none.
    Round 998 (O8): a missing figure is unknown, never 0."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) and v >= 0 else None


def analyze_terms(rows: list) -> dict:
    """Pure analysis of grouped term rows. Everything downstream of this is
    presentation; everything upstream is one SQL statement.

    Round 998 (O8): a term with no conversion figure is unknown, not zero,
    and is never wasted or proposed; a zero conversion term is wasted only
    once judgeable (WASTED_MIN_CLICKS clicks, or a spend of at least the
    account's cost per conversion); the rest is counted as too early."""
    terms = []
    for r in rows:
        terms.append({"term": str(r.get("term") or ""),
                      "cost": float(r.get("cost") or 0),
                      "conversions": _conv(r.get("conversions")),
                      "clicks": float(r.get("clicks") or 0),
                      "impressions": float(r.get("impressions") or 0),
                      "campaigns": int(r.get("campaigns") or 0)})
    known = [t for t in terms if t["conversions"] is not None]
    known_conv = sum(t["conversions"] for t in known)
    account_cpa = (sum(t["cost"] for t in known) / known_conv) if known_conv > 0 else None
    known_clicks = sum(t["clicks"] for t in known)
    min_clicks = WASTED_MIN_CLICKS
    if known_conv > 0 and known_clicks > 0:
        min_clicks = max(WASTED_MIN_CLICKS, math.ceil(WASTED_EXPECTED_CONVERSIONS * known_clicks / known_conv))

    def judgeable(t):
        return t["clicks"] >= min_clicks or (account_cpa is not None and t["cost"] >= account_cpa)
    zero_all = [t for t in known if t["conversions"] == 0]
    zero = [t for t in zero_all if judgeable(t)]
    early = [t for t in zero_all if not judgeable(t)]
    unknown = [t for t in terms if t["conversions"] is None]
    wasted = sorted(zero, key=lambda t: -t["cost"])[:WASTED_TOP]
    wasted_total = sum(t["cost"] for t in zero)
    total_cost = sum(t["cost"] for t in terms)

    grams: dict[str, dict] = {}
    for t in terms:
        toks = tokens(t["term"])
        seen = set()
        for n in (1, 2):
            for i in range(len(toks) - n + 1):
                g = " ".join(toks[i:i + n])
                if g in STOP or g in seen:
                    continue
                seen.add(g)
                held = grams.setdefault(g, {"gram": g, "cost": 0.0,
                                            "conversions": 0.0, "terms": 0, "unknown": 0})
                held["cost"] += t["cost"]
                if t["conversions"] is None:
                    held["unknown"] += 1      # round 998: shown as not known, never as 0
                else:
                    held["conversions"] += t["conversions"]
                held["terms"] += 1
    ranked = sorted((g for g in grams.values() if g["terms"] >= 2),
                    key=lambda g: -g["cost"])[:NGRAM_TOP]

    converters = [t for t in terms if (t["conversions"] or 0) > 0]
    winners = sorted(converters,
                     key=lambda t: t["cost"] / t["conversions"])[:WINNER_TOP]

    return {"terms": terms, "wasted": wasted, "wasted_total": wasted_total,
            "total_cost": total_cost, "ngrams": ranked, "winners": winners,
            "zero_count": len(zero), "early_count": len(early),
            "early_cost": sum(t["cost"] for t in early), "unknown_count": len(unknown),
            "unknown_cost": sum(t["cost"] for t in unknown), "account_cpa": account_cpa,
            "min_clicks": min_clicks}


def _conv_cell(value, unknown=0) -> str:
    """A conversion count for a table cell: "--" when it is not known."""
    if value is None:
        return "--"
    return f"{value:,.0f}" + (f" (+{unknown} not known)" if unknown else "")


def _early_line(a: dict, currency) -> str:
    """Round 998 (O8): what the wasted figure leaves out, said."""
    out = ""
    if a.get("early_count"):
        out += (f" {a['early_count']:,} more spent {_money(a.get('early_cost') or 0, currency)} with no conversion "
                f"but too few clicks to judge yet.")
    if a.get("unknown_count"):
        out += (f" {a['unknown_count']:,} spent {_money(a.get('unknown_cost') or 0, currency)} with no conversion "
                f"figure recorded, so they are not counted either way.")
    return out


def negative_proposals(analysis: dict) -> list:
    """The zero conversion terms worth a human decision, as exact match
    negative candidates. A proposal list, never an action: the page renders
    it as text to review and paste, and says exactly that."""
    return [t["term"] for t in analysis["wasted"] if t["term"].strip()]


# -------------------------------------------------------------- congruence
def fetch_ads(client: dict) -> list:
    rows = _studio_host._gads_search(client, (
        "SELECT campaign.name, ad_group.id, ad_group.name, "
        "ad_group_ad.ad.id, ad_group_ad.ad.final_urls, "
        "ad_group_ad.ad.responsive_search_ad.headlines, "
        "ad_group_ad.ad.responsive_search_ad.descriptions "
        "FROM ad_group_ad "
        "WHERE ad_group_ad.status = 'ENABLED' AND campaign.status = 'ENABLED' "
        "AND ad_group_ad.ad.type = 'RESPONSIVE_SEARCH_AD' LIMIT 300"))
    out = []
    for row in rows:
        ad = (row.get("adGroupAd") or {}).get("ad") or {}
        rsa = ad.get("responsiveSearchAd") or {}
        out.append({
            "campaign": (row.get("campaign") or {}).get("name") or "",
            "ad_group_id": str((row.get("adGroup") or {}).get("id") or ""),
            "ad_group": (row.get("adGroup") or {}).get("name") or "",
            "headlines": [h.get("text") or "" for h in rsa.get("headlines") or []],
            "descriptions": [d.get("text") or "" for d in rsa.get("descriptions") or []],
            "final_urls": list(ad.get("finalUrls") or []),
        })
    return out


def fetch_keywords(client: dict) -> list:
    rows = _studio_host._gads_search(client, (
        "SELECT campaign.name, ad_group.id, ad_group.name, "
        "ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type, "
        "ad_group_criterion.quality_info.quality_score, "
        # Round 78: the three components behind the score. Google returns
        # these as enums, never as numbers, so they are carried as the words
        # Google used rather than mapped onto a scale of our own.
        "ad_group_criterion.quality_info.creative_quality_score, "
        "ad_group_criterion.quality_info.post_click_quality_score, "
        "ad_group_criterion.quality_info.search_predicted_ctr "
        "FROM keyword_view "
        "WHERE campaign.status = 'ENABLED' AND ad_group_criterion.status = 'ENABLED' "
        "LIMIT 1000"))
    out = []
    for row in rows:
        crit = row.get("adGroupCriterion") or {}
        out.append({
            "campaign": (row.get("campaign") or {}).get("name") or "",
            "ad_group_id": str((row.get("adGroup") or {}).get("id") or ""),
            "ad_group": (row.get("adGroup") or {}).get("name") or "",
            "text": (crit.get("keyword") or {}).get("text") or "",
            "match_type": (crit.get("keyword") or {}).get("matchType") or "",
            "quality_score": (crit.get("qualityInfo") or {}).get("qualityScore"),
            "ad_relevance": (crit.get("qualityInfo") or {}).get("creativeQualityScore"),
            "landing_page": (crit.get("qualityInfo") or {}).get("postClickQualityScore"),
            "expected_ctr": (crit.get("qualityInfo") or {}).get("searchPredictedCtr"),
        })
    return out


# Round 22 (named leftover: congruence vs landing pages). The ads' own
# final URLs joined to the RECORDED GA4 landing-page rows -- how the
# pages the ads point at actually engage, against the site's own
# baseline. Counts and same-session ratios only: a low rate is a page
# to question, never proof the ads caused it.
def fetch_landing_rows(slug: str, token: str, start: str, end: str,
                       project: str, dataset: str, read) -> list:
    sql = (f"SELECT landingPagePlusQueryString AS page, "
           f"SUM(sessions) AS sessions, "
           f"SUM(engagedSessions) AS engaged "
           f"FROM `{project}.{dataset}.ga4_landing_pages` "
           f"WHERE client_slug=@slug AND date BETWEEN @start AND @end "
           f"GROUP BY page ORDER BY sessions DESC LIMIT 500")
    params = [
        {"name": "slug", "parameterType": {"type": "STRING"}, "parameterValue": {"value": slug}},
        {"name": "start", "parameterType": {"type": "DATE"}, "parameterValue": {"value": start}},
        {"name": "end", "parameterType": {"type": "DATE"}, "parameterValue": {"value": end}},
    ]
    return read(sql, params, token)


def _url_path(url: str) -> str:
    """The path alone, query stripped, so an ad's final URL and GA4's
    landingPagePlusQueryString can meet in the middle."""
    s = str(url or "").strip()
    s = re.sub(r"^[a-z]+://", "", s, flags=re.I)
    s = s.split("/", 1)[1] if "/" in s else ""
    s = s.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return "/" + s if s else "/"


LANDING_MIN_SESSIONS = 50
LANDING_LAG = 0.6  # flagged under 60% of the site's own baseline


def landing_congruence(ads: list, landing_rows: list) -> dict:
    """Join the enabled ads' final URLs to the recorded landing pages.

    Returns the joined pages (sessions, same-session engagement, the ad
    groups pointing there), the pages lagging the site baseline enough
    to question, and the ad URLs with NO recorded landing row -- which
    stays 'not recorded', never zero engagement."""
    pages: dict[str, dict] = {}
    total_s = total_g = 0.0
    for r in landing_rows or []:
        path = _url_path("host" + str(r.get("page") or ""))
        s = float(r.get("sessions") or 0)
        g = float(r.get("engaged") or 0)
        total_s += s
        total_g += g
        held = pages.setdefault(path, {"path": path, "sessions": 0.0,
                                       "engaged": 0.0, "groups": set()})
        held["sessions"] += s
        held["engaged"] += g
    baseline = (total_g / total_s) if total_s else None

    unmatched = set()
    for ad in ads or []:
        for url in ad.get("final_urls") or []:
            path = _url_path(url)
            if path in pages:
                pages[path]["groups"].add(
                    f"{ad.get('campaign') or ''} · {ad.get('ad_group') or ''}")
            else:
                unmatched.add(path)

    joined = sorted((p for p in pages.values() if p["groups"]),
                    key=lambda p: -p["sessions"])
    for p in joined:
        p["rate"] = (p["engaged"] / p["sessions"]) if p["sessions"] else None
        p["groups"] = sorted(p["groups"])
    lagging = [p for p in joined
               if baseline and p["sessions"] >= LANDING_MIN_SESSIONS
               and p["rate"] is not None
               and p["rate"] < baseline * LANDING_LAG]
    return {"pages": joined, "lagging": lagging, "baseline": baseline,
            "unmatched": sorted(unmatched), "recorded": bool(landing_rows)}


def congruence(ads: list, keywords: list, analysis: dict) -> dict:
    """Alignment judgments a person can check by looking: which ad groups'
    copy ignores their own keywords, which expensive search terms appear in
    no headline anywhere, where quality score sits low, which ad groups
    split traffic across several landing pages."""
    by_group: dict[str, dict] = {}
    for ad in ads:
        g = by_group.setdefault(ad["ad_group_id"], {
            "campaign": ad["campaign"], "ad_group": ad["ad_group"],
            "head_tokens": set(), "urls": set(), "ads": 0})
        g["ads"] += 1
        for h in ad["headlines"]:
            g["head_tokens"] |= content_tokens(h)
        g["urls"] |= set(ad["final_urls"])

    for kw in keywords:
        g = by_group.get(kw["ad_group_id"])
        if g is None:
            continue
        g.setdefault("kw_tokens", set())
        g["kw_tokens"] |= content_tokens(kw["text"])

    low_coverage = []
    mixed_urls = []
    for g in by_group.values():
        kw_toks = g.get("kw_tokens") or set()
        if kw_toks and g["head_tokens"]:
            coverage = len(kw_toks & g["head_tokens"]) / len(kw_toks)
            if coverage < LOW_COVERAGE:
                low_coverage.append({"campaign": g["campaign"],
                                     "ad_group": g["ad_group"],
                                     "coverage": coverage,
                                     "missing": sorted(kw_toks - g["head_tokens"])[:8]})
        if len(g["urls"]) > 1:
            mixed_urls.append({"campaign": g["campaign"],
                               "ad_group": g["ad_group"],
                               "count": len(g["urls"])})
    low_coverage.sort(key=lambda x: x["coverage"])

    all_head_tokens = set()
    for ad in ads:
        for h in ad["headlines"]:
            all_head_tokens |= content_tokens(h)
    uncovered_terms = []
    for t in sorted(analysis["terms"], key=lambda x: -x["cost"])[:TERM_COVERAGE_TOP]:
        toks = content_tokens(t["term"])
        if toks and not (toks & all_head_tokens):
            uncovered_terms.append(t)

    low_qs = sorted((k for k in keywords
                     if isinstance(k.get("quality_score"), int)
                     and k["quality_score"] <= LOW_QS),
                    key=lambda k: k["quality_score"])[:15]
    scored = sum(1 for k in keywords if isinstance(k.get("quality_score"), int))

    return {"low_coverage": low_coverage[:10], "mixed_urls": mixed_urls[:10],
            "uncovered_terms": uncovered_terms, "low_qs": low_qs,
            "groups": len(by_group), "keywords": len(keywords),
            "keywords_scored": scored, "ads": len(ads)}


# ------------------------------------------------------------------ render
def _money(value, currency: str) -> str:
    return f"{esc(currency)} {value:,.2f}".strip()  # round 132: no guessed code


def _cpc(t: dict, currency: str) -> str:
    if t["conversions"] > 0:
        return _money(t["cost"] / t["conversions"], currency)
    return "&mdash;"


def _landing_block(landing: dict | None) -> str:
    """The landing-page congruence card inside the alignment panel:
    the pages the enabled ads point at, with their RECORDED same-session
    engagement against the site's own baseline. Unrecorded destinations
    stay 'not recorded' -- absence is never zero engagement."""
    if not landing:
        return ""
    if not landing.get("recorded"):
        return ("<h3>Landing pages the ads point at</h3>"
                "<p class='muted'>No recorded GA4 landing-page rows in "
                "this window, so the destinations cannot be judged. "
                "Absence of a read is not poor engagement.</p>")
    base = landing.get("baseline")
    rows = ""
    for p in landing["pages"][:40]:
        rate_txt = (f"{p['rate'] * 100:,.1f}%" if p["rate"] is not None
                    else "&mdash;")
        vs_txt = (f"{p['rate'] / base * 100:,.0f}% of baseline"
                  if base and p["rate"] is not None else "&mdash;")
        flag = ("<br><small>engaging well under the site baseline "
                "&mdash; a page to question, not proof the ads caused "
                "it</small>"
                if any(p is q for q in landing["lagging"]) else "")
        rows += (f"<tr><td>{esc(p['path'])}</td>"
                 f"<td>{p['sessions']:,.0f}</td>"
                 f"<td>{rate_txt}</td><td>{vs_txt}{flag}</td>"
                 f"<td>{esc('; '.join(p['groups'])[:200])}</td></tr>")
    unmatched = ""
    if landing.get("unmatched"):
        unmatched = (
            f"<p class='muted'>Ad destinations with no recorded landing "
            f"row in this window (not zero engagement &mdash; not "
            f"recorded): "
            f"{esc(', '.join(landing['unmatched'][:10]))}"
            + (f" and {len(landing['unmatched']) - 10} more"
               if len(landing['unmatched']) > 10 else "") + "</p>")
    base_txt = (f"Site baseline: {base * 100:,.1f}% engaged &middot; "
                if base is not None else "")
    return (
        f"<h3>Landing pages the ads point at</h3>"
        f"<p class='small'>Recorded GA4 sessions and same-session "
        f"engagement for the pages the ENABLED ads use as destinations. "
        f"{base_txt}"
        f"Engagement counts every source reaching the page, not only "
        f"the ads.</p>"
        f"<div class='table-scroll'><table class='px'><tr><th>Page</th>"
        f"<th>Sessions</th><th>Engagement</th><th>Against baseline</th>"
        f"<th>Ad groups pointing there</th></tr>{rows}</table></div>"
        f"{unmatched}")


def render(slug: str, currency: str, start: str, end: str, analysis: dict,
           cong: dict | None, cong_error: str = "",
           terms_error: str = "") -> str:
    """The page body, for the workspace shell.

    Round 12 (the Loom): the prototype's review layout -- a category menu
    on the left (Search terms / Ad alignment / Account checks), findings
    with an Inspect that opens the review-in-context drawer, and the full
    evidence tables kept beneath each category. Every number, rule and
    caveat from the previous layout survives; only the arrangement is the
    prototype's. Proposals stay proposals: this page never changes the
    account.

    Round 22 (live 500 on /optimize): a failed search-terms read renders
    as UNAVAILABLE like every other failed read in this product -- the
    route passes analysis=None with the error's name, this page says
    what could not be read, and the panels that do not need the terms
    keep working. A read that raises must never take the page down."""
    if analysis is None:
        analysis = {"terms": [], "wasted": [], "wasted_total": 0.0,
                    "total_cost": 0.0, "ngrams": [], "winners": [],
                    "zero_count": 0, "unavailable": True}
    a = analysis
    slug_q = esc(slug, quote=True)

    findings, tpls = [], []

    def finding(tid: str, title: str, detail: str, chip: str,
                evidence: str) -> str:
        tpls.append(f"<template id='{tid}'>{evidence}</template>")
        return (f"<div class='finding'><div>"
                f"<span class='chipst'>{chip}</span>"
                f"<h3>{title}</h3><p>{detail}</p></div>"
                f"<button type='button' class='btn ghost' data-gx-inspect='{tid}' "
                f"data-gx-title='{esc(title, quote=True)}'>Inspect &#8599;</button>"
                f"</div>")

    # ---- Search terms -------------------------------------------------
    term_findings = ""
    for i, t in enumerate(a["wasted"][:5]):
        evidence = (
            f"<span class='chipst'>Search terms &middot; recorded window</span>"
            f"<h3>Performance in this window</h3>"
            f"<div class='gx-evidence-row'><span>Spend</span>"
            f"<b>{_money(t['cost'], currency)}</b></div>"
            f"<div class='gx-evidence-row'><span>Clicks</span>"
            f"<b>{t['clicks']:,.0f}</b></div>"
            f"<div class='gx-evidence-row'><span>Recorded conversions</span>"
            f"<b>0</b></div>"
            f"<div class='gx-evidence-row'><span>Campaigns</span>"
            f"<b>{t['campaigns']}</b></div>"
            f"<h3>What this means</h3>"
            f"<p>Spend with no recorded conversion in this window. Relevance "
            f"and conversion delay need a human decision.</p>"
            f"<p class='gx-inline-note'>A finding to review, not a guaranteed "
            f"saving or an applied change.</p>")
        term_findings += finding(
            f"gxo-term-{i}", "Review a term with no recorded conversion",
            f"&ldquo;{esc(t['term'])}&rdquo; spent {_money(t['cost'], currency)} "
            f"across {t['clicks']:,.0f} clicks.",
            "Search terms &middot; recorded window", evidence)
    if not term_findings:
        term_findings = ("<p class='empty'>No search term spent without a "
                         "recorded conversion in this window.</p>")

    wasted_rows = "".join(
        f"<tr><td>{esc(t['term'])}</td><td>{_money(t['cost'], currency)}</td>"
        f"<td>{t['clicks']:,.0f}</td><td>{t['campaigns']}</td></tr>"
        for t in a["wasted"])
    negatives = "\n".join(negative_proposals(a))
    gram_rows = "".join(
        f"<tr><td>{esc(g['gram'])}</td><td>{_money(g['cost'], currency)}</td>"
        f"<td>{_conv_cell(g['conversions'], g.get('unknown'))}</td><td>{g['terms']}</td></tr>"
        for g in a["ngrams"])
    winner_rows = "".join(
        f"<tr><td>{esc(t['term'])}</td><td>{_money(t['cost'], currency)}</td>"
        f"<td>{t['conversions']:,.0f}</td><td>{_cpc(t, currency)}</td></tr>"
        for t in a["winners"])

    if a.get("unavailable"):
        # A failed read is UNAVAILABLE, never zero: "0 terms" here would
        # be a lie about a window nobody could read.
        terms_panel = (
            f"<div data-gx-panel='terms'>"
            f"<div class='card'><div class='card-head'>"
            f"<h2>Search term review</h2>"
            f"<span class='small'>unavailable</span></div>"
            f"<p class='muted'>The recorded search terms could not be read "
            f"just now ({esc(terms_error or 'read failed')}). Nothing is "
            f"lost &mdash; the recorded rows are unchanged; reload this "
            f"page to retry. Absence of a read is not zero wasted spend."
            f"</p></div></div>")
    else:
        terms_panel = (
        f"<div data-gx-panel='terms'>"
        f"<div class='card'><div class='card-head'><h2>Search term review</h2>"
        f"<span class='small'>{a['zero_count']:,} terms judged as wasted "
        f"spend</span></div>"
        f"<p class='small'>{a['zero_count']:,} search terms spent "
        f"{_money(a['wasted_total'], currency)} in the window without a "
        f"recorded conversion ({(a['wasted_total'] / a['total_cost'] * 100) if a['total_cost'] else 0:,.0f}% "
        f"of search term spend), each with at least {a.get('min_clicks', WASTED_MIN_CLICKS)} clicks"
        f"{' or a spend of at least the account' + chr(39) + 's cost per conversion' if a.get('account_cpa') else ''}"
        f".{_early_line(a, currency)}</p>"
        f"{term_findings}"
        f"<details><summary>Proposed negative keywords ({len(a['wasted'])}, "
        f"exact match, for review)</summary>"
        f"<p class='muted'>A proposal, not an action: nothing is applied by "
        f"this page. Review each term against the account's goals, then add "
        f"the keepers in the Ads UI or a change review.</p>"
        f"<textarea readonly rows='8' style='width:100%'>{esc(negatives)}</textarea>"
        f"</details>"
        f"<p class='ruleline'>The full recorded rows:</p>"
        f"<div class='table-scroll'><table class='px'><tr><th>Search term</th>"
        f"<th>Spend</th><th>Clicks</th><th>Campaigns</th></tr>{wasted_rows}</table></div>"
        f"</div>"
        f"<div class='card'><div class='card-head'><h2>Where the money "
        f"concentrates</h2></div>"
        f"<p class='small'>Words and pairs across every search term, by "
        f"spend. A gram with spend and no conversions is a theme to "
        f"question, not automatically a negative.</p>"
        f"<div class='table-scroll'><table class='px'><tr><th>Word or pair</th>"
        f"<th>Spend</th><th>Conversions</th><th>Terms</th></tr>{gram_rows}"
        f"</table></div></div>"
        f"<div class='card'><div class='card-head'><h2>What converts "
        f"cheapest</h2></div>"
        f"<div class='table-scroll'><table class='px'><tr><th>Search term</th>"
        f"<th>Spend</th><th>Conversions</th><th>Cost per conversion</th></tr>"
        f"{winner_rows}</table></div></div>"
        f"</div>")

    # ---- Ad alignment (congruence) ------------------------------------
    if cong is None:
        align_count = 0
        align_panel = (
            f"<div data-gx-panel='congruence' hidden>"
            f"<div class='card'><div class='card-head'><h2>Ad alignment</h2>"
            f"<span class='chipst'>live read unavailable</span></div>"
            f"<p class='small'>The live read of keywords and ads did not "
            f"answer just now"
            f"{(' (' + esc(cong_error) + ')') if cong_error else ''}. "
            f"Reloading is the retry; nothing was scored on a guess.</p>"
            f"</div></div>")
    else:
        align_findings = ""
        for i, x in enumerate(cong["low_coverage"][:5]):
            evidence = (
                f"<span class='chipst'>Token coverage &middot; live read</span>"
                f"<h3>Keyword language</h3>"
                f"<p>{esc(', '.join(x['missing']))}</p>"
                f"<h3>Coverage</h3>"
                f"<div class='gx-evidence-row'><span>Ad group</span>"
                f"<b>{esc(x['ad_group'])}</b></div>"
                f"<div class='gx-evidence-row'><span>Campaign</span>"
                f"<b>{esc(x['campaign'])}</b></div>"
                f"<div class='gx-evidence-row'><span>Copy covers</span>"
                f"<b>{x['coverage'] * 100:,.0f}% of its keywords</b></div>"
                f"<h3>What this means</h3>"
                f"<p>Review whether the copy speaks to the searcher's "
                f"intent. Token overlap is a heuristic: it does not read "
                f"the landing page or prove a conversion impact.</p>"
                f"<p class='gx-inline-note'>The full keyword set and matching "
                f"rules belong beside this comparison in production.</p>")
            align_findings += finding(
                f"gxo-align-{i}", "Compare keywords with the ad copy",
                f"{esc(x['ad_group'])} covers {x['coverage'] * 100:,.0f}% of "
                f"its own keyword words.",
                "Token coverage &middot; live read", evidence)
        if not align_findings:
            align_findings = ("<p class='empty'>Every ad group's copy covers "
                              "most of its own keywords.</p>")
        cov_rows = "".join(
            f"<tr><td>{esc(x['campaign'])}</td><td>{esc(x['ad_group'])}</td>"
            f"<td>{x['coverage'] * 100:,.0f}%</td>"
            f"<td>{esc(', '.join(x['missing']))}</td></tr>"
            for x in cong["low_coverage"]) or \
            "<tr><td colspan='4' class='muted'>Every ad group's copy covers " \
            "most of its own keywords.</td></tr>"
        term_rows = "".join(
            f"<tr><td>{esc(t['term'])}</td><td>{_money(t['cost'], currency)}</td>"
            f"<td>{_conv_cell(t.get('conversions'))}</td></tr>"
            for t in cong["uncovered_terms"]) or \
            "<tr><td colspan='3' class='muted'>Each of the most expensive " \
            "terms appears in at least one enabled headline.</td></tr>"
        if terms_error:
            term_rows = "<tr><td colspan='3' class='muted'>Search term coverage is unavailable because the source read failed.</td></tr>"
        qs_rows = "".join(
            f"<tr><td>{esc(k['campaign'])}</td><td>{esc(k['text'])}</td>"
            f"<td>{k['quality_score']}</td></tr>" for k in cong["low_qs"]) or \
            (f"<tr><td colspan='3' class='muted'>No scored keyword sits at "
             f"{LOW_QS} or below.</td></tr>" if cong["keywords_scored"] else
             "<tr><td colspan='3' class='muted'>Google returned no quality "
             "scores for these keywords; that is a fact about the account's "
             "volume, not a clean bill.</td></tr>")
        mixed = "".join(
            f"<li>{esc(x['campaign'])} &middot; {esc(x['ad_group'])}: "
            f"{x['count']} landing pages</li>" for x in cong["mixed_urls"])
        align_count = len(cong["low_coverage"]) + len(cong["uncovered_terms"]) + len(cong["low_qs"])
        align_panel = (
            f"<div data-gx-panel='congruence' hidden>"
            f"<div class='card'><div class='card-head'><h2>Ad alignment</h2>"
            f"<span class='small'>Read at open: {cong['ads']} enabled "
            f"responsive search ads and {cong['keywords']} enabled keywords "
            f"across {cong['groups']} ad groups</span></div>"
            f"{align_findings}"
            f"<h3>Ad groups whose copy ignores their own keywords</h3>"
            f"<div class='table-scroll'><table class='px'><tr><th>Campaign</th>"
            f"<th>Ad group</th><th>Coverage</th><th>Keyword words missing "
            f"from the copy</th></tr>{cov_rows}</table></div>"
            f"<h3>Expensive search terms in no headline</h3>"
            f"<div class='table-scroll'><table class='px'><tr><th>Search term</th>"
            f"<th>Spend</th><th>Conversions</th></tr>{term_rows}</table></div>"
            f"<h3>Quality score {LOW_QS} or below</h3>"
            f"<div class='table-scroll'><table class='px'><tr><th>Campaign</th>"
            f"<th>Keyword</th><th>QS</th></tr>{qs_rows}</table></div>"
            + (f"<h3>Ad groups splitting traffic across landing pages</h3>"
               f"<ul class='ready'>{mixed}</ul>" if mixed else "")
            + _landing_block(cong.get("landing"))
            + "</div></div>")

    # ---- Account checks ------------------------------------------------
    audit_panel = (
        f"<div data-gx-panel='audit' hidden>"
        f"<div class='card'><div class='card-head'><h2>Account checks</h2>"
        f"<span class='chipst'>56 checks</span></div>"
        f"<p class='small'>The account audit runs 56 checks against the "
        f"connected account's own answers, with a check score and a money "
        f"score. Nothing is invented here.</p>"
        f"<a class='btn' href='/c/{slug_q}/ads/gads/audit'>Open the "
        f"account audit</a></div></div>")

    menu = (
        f"<nav class='queue-menu' aria-label='Optimization categories'>"
        f"<button type='button' class='on' data-gx-queue='terms'>Search terms "
        f"<span>{'&mdash;' if a.get('unavailable') else len(a['wasted'])}</span></button>"
        f"<button type='button' data-gx-queue='congruence'>Ad alignment "
        f"<span>{align_count if cong is not None else '&mdash;'}</span></button>"
        f"<button type='button' data-gx-queue='audit'>Account checks "
        f"<span>14</span></button></nav>")

    drawer = (
        "<dialog class='gx-drawer' id='gx-inspect' aria-labelledby='gx-inspect-title'>"
        "<div class='gx-modal-head'><div><span class='label'>Review in context</span>"
        "<h2 id='gx-inspect-title' data-gx-title>Finding</h2></div>"
        "<button type='button' class='gx-icon-btn' data-gx-close "
        "aria-label='Close inspector'>&times;</button></div>"
        "<div class='gx-drawer-body'></div></dialog>")

    return (
        f"<div class='card-head'><div><h2>Turn findings into a focused "
        f"review.</h2><p class='small'>{esc(start)} to {esc(end)}: the "
        f"recorded search terms and a live read of the enabled keywords and "
        f"ads. Inspect the evidence before deciding; this workspace does "
        f"not apply changes.</p></div></div>"
        f"<div class='queue-layout'>{menu}"
        f"<div>{terms_panel}{align_panel}{audit_panel}</div></div>"
        f"<p class='scope'>Everything here is a proposal for a human "
        f"decision; this page never changes the account. Recorded search "
        f"term windows and live keyword/ad reads are labeled as what they "
        f"are.</p>"
        + "".join(tpls) + drawer)
