"""Search terms and keywords as follow ups (round 132, WS-A's module: L35, L36).

  PRODUCERS  search_terms (L36): the stored search term analyses (the
             optimization_analysis documents a person ran) with a negative
             proposal, or with spend and no conversions, and (round 141) the
             terms the account audit's K02 found (audit_candidates), read again with
             keyword_analysis.read_bundle over the last 14 complete days for
             their ad groups (at most MAX_GROUPS ad groups a pass). A capped
             or partial read is read "partial" and clears nothing. Key
             "{adGroupId}:{term}". The query's own cost and its parent
             keywords' totals are separate facts, never added together. The
             recommendation is the negative editor on the Optimization tab,
             opened with this follow up as its origin (an approved path: the
             Manage approval applies it, nothing here does). Cleared when the
             query accrued no spend in its ad group over those 14 days on a
             complete read.
             keywords (L35): the stored keyword analyses read again the same
             way. Key the keyword's resource name. The facts are
             keyword_analysis.diagnose's own numbers: parent cost per
             conversion from the keyword totals, the zero conversion query
             spend inside it, and the historical remainder labelled as
             arithmetic. The recommendation is a watch; its supported action
             is a query negative, reviewed as a search term (the matching
             search_term follow up is linked, or opened when none exists).
             A keyword is never paused from here.
  READBACKS  {"negative": read_negative}: the receipt's resource read through
             shared_criterion, campaign_criterion or ad_group_criterion, and
             not removed.
  MEASURES   {"negative": measure_negative}: scope cost per conversion over
             the scope fixed at apply (campaign or ad group totals), 14 days
             before and after, mature 7 days later, with the blocked query
             spend as the mechanism check and the parent keyword totals beside
             it. A list attached to another campaign after the change is
             scope drift: said, never measured.
             {"attested": measure_attested}: a keyword watch (parent cost per
             conversion from the keyword totals); an attestation on any other
             kind is handed to the module that owns that kind.

Nothing here writes to an account. A client that reads only some campaigns
of a shared account (src/accounts.write_refusal) gets no live read here at
all, and every query is scoped to the campaigns or ad groups of the change.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import urllib.parse

try:
    import loops as LO
    import keyword_analysis as KA
    import optimization_negatives as NEG
    import search_policy as SP
except ImportError:  # pragma: no cover - package layout
    from portal import loops as LO, keyword_analysis as KA, optimization_negatives as NEG, search_policy as SP

WINDOW_DAYS = 14
MAX_GROUPS = 20
AUDIT_FRESH_HOURS = 48      # round 141: an audit older than this proposes nothing
QUERY_LOOPS_PER_KEYWORD = 3
ROW_CAP = 5000
PARENTS_KEPT = 5

NEGATIVE_SPEC = {"metric": "cpa", "label": "scope cost per conversion", "better": "lower", "window_days": 14,
                 "lag_days": 7, "min_volume": 10, "band": 0.10, "volume": "conversions",
                 "secondary": ["blocked_query_cost", "parent_cpa"]}
KEYWORD_SPEC = {"metric": "parent_cpa", "label": "keyword cost per conversion from the keyword totals",
                "better": "lower", "window_days": 14, "lag_days": 7, "min_volume": 10, "band": 0.10,
                "volume": "conversions", "secondary": ["zero_conversion_query_spend"]}
REMAINDER_LABEL = "historical arithmetic"

_ID = re.compile(r"[0-9]{1,20}")
_TERM_KEY = re.compile(r"([0-9]{1,20}):(.+)", re.S)
_KEYWORD_REF = re.compile(r"customers/([0-9]{1,20})/adGroupCriteria/([0-9]{1,20})~([0-9]{1,20})")
_NEGATIVE_RES = re.compile(r"customers/([0-9]{1,20})/(sharedCriteria|campaignCriteria|adGroupCriteria)/"
                           r"([0-9]{1,20})~([0-9]{1,20})")


# ------------------------------------------------------------------ shared reads (loop_setup uses these too)

def digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def fence(client) -> str:
    """Why this client gets no live read of its Google Ads account here, or
    "". A client that reads only some campaigns of a shared account, or an
    account that is not its own, is refused: never a read of the whole
    account (src/accounts.write_refusal, the rule every door asks)."""
    try:
        from src import accounts
    except ImportError:  # pragma: no cover - the repository layout always has it
        return "The account scope could not be checked, so nothing was read."
    try:
        return accounts.write_refusal(client or {}, "gads") or ""
    except Exception as exc:  # noqa: BLE001 - an unreadable scope refuses
        return f"The account scope could not be checked ({type(exc).__name__}), so nothing was read."


def reader(ctx, client):
    search = (ctx or {}).get("search")
    if not search:
        raise RuntimeError("No Google Ads search was given to this read.")
    return lambda q: search(client, q, timeout=(4, 20))


def account_window(read, client, now: dt.datetime, days: int = WINDOW_DAYS) -> tuple:
    """(start, end, timezone name): the last `days` complete days in the
    account's own timezone (Google's, else the client's reporting zone)."""
    zone = ""
    try:
        rows = read("SELECT customer.time_zone FROM customer LIMIT 1")
        zone = str(((rows or [{}])[0].get("customer") or {}).get("timeZone") or "")
    except Exception:  # noqa: BLE001 - the reporting zone stands in, and is carried on the scope
        zone = ""
    zone = zone or str((client or {}).get("tz") or "")
    end = now.astimezone(LO._tz(zone)).date() - dt.timedelta(days=1)
    return (end - dt.timedelta(days=days - 1)).isoformat(), end.isoformat(), zone


def clamp(window: dict, now: dt.datetime, tz) -> tuple:
    """(end, complete): a window's end, or yesterday in the account's days
    when the window has not finished yet."""
    end = LO._day((window or {}).get("end"))
    yesterday = now.astimezone(tz).date() - dt.timedelta(days=1)
    if end is not None and end <= yesterday:
        return end.isoformat(), True
    return yesterday.isoformat(), False


def _ids(values) -> list:
    return sorted({str(v) for v in values or [] if _ID.fullmatch(str(v))})


def scope_totals(read, level: str, ids, start: str, end: str) -> dict:
    """Campaign or ad group totals over one window: cost, conversions and
    cost per conversion of the whole scope, from Google's own totals (never
    a sum of query rows). A read that fails raises: unavailable is never
    zero. Cost per conversion is None when there were no conversions."""
    ids = _ids(ids)
    if not ids or level not in ("campaign", "ad_group"):
        raise ValueError("No campaign or ad group to read.")
    s, e = str(LO._day(start)), str(LO._day(end))
    if level == "campaign":
        q = (f"SELECT campaign.id, metrics.cost_micros, metrics.conversions, metrics.clicks FROM campaign "
             f"WHERE campaign.id IN ({','.join(ids)}) AND segments.date BETWEEN '{s}' AND '{e}'")
    else:
        q = (f"SELECT ad_group.id, campaign.id, metrics.cost_micros, metrics.conversions, metrics.clicks FROM ad_group "
             f"WHERE ad_group.id IN ({','.join(ids)}) AND segments.date BETWEEN '{s}' AND '{e}'")
    rows = read(q)
    micros, conv, clicks = 0, 0.0, 0
    for r in rows or []:
        m = KA.metrics(r)
        micros += int(m["costMicros"])
        conv += m["conversions"]
        clicks += m["clicks"]
    cost = micros / 1e6
    return {"start": s, "end": e, "level": level, "ids": ids, "cost": round(cost, 2), "conversions": round(conv, 4),
            "clicks": clicks, "cpa": round(cost / conv, 4) if conv > 0 else None, "volume": round(conv, 4),
            "rows": len(rows or [])}


def blocked_spend(read, level: str, ids, start: str, end: str, text: str, match: str) -> dict:
    """The mechanism check: spend in the scope on queries the negative blocks
    (optimization_negatives.blocks, Google's own negative matching). After a
    working negative it is zero. A capped read is said, and its figure is a
    floor."""
    ids = _ids(ids)
    field = "campaign.id" if level == "campaign" else "ad_group.id"
    s, e = str(LO._day(start)), str(LO._day(end))
    rows = read(f"SELECT search_term_view.search_term, metrics.cost_micros, metrics.conversions, metrics.clicks "
                f"FROM search_term_view WHERE segments.date BETWEEN '{s}' AND '{e}' AND {field} IN ({','.join(ids)}) "
                f"LIMIT {ROW_CAP + 1}")
    micros, n, seen = 0, 0, []
    for r in (rows or [])[:ROW_CAP]:
        term = str((r.get("searchTermView") or {}).get("searchTerm") or "")
        if not NEG.blocks(text, match, term):
            continue
        micros += int(KA.metrics(r)["costMicros"])
        n += 1
        if term not in seen:
            seen.append(term)
    return {"cost": round(micros / 1e6, 2), "queries": n, "examples": seen[:5], "capped": len(rows or []) > ROW_CAP}


def keyword_totals(read, refs, start: str, end: str) -> dict:
    """The parent keywords' own totals (keyword_view), summed across the
    parents named, over one window. Never added to any query's spend."""
    refs = [r for r in refs or [] if _KEYWORD_REF.fullmatch(str(r))][:PARENTS_KEPT]
    if not refs:
        return {}
    s, e = str(LO._day(start)), str(LO._day(end))
    quoted = ",".join(f"'{r}'" for r in refs)
    rows = read(f"SELECT ad_group_criterion.resource_name, metrics.cost_micros, metrics.conversions, metrics.clicks "
                f"FROM keyword_view WHERE ad_group_criterion.resource_name IN ({quoted}) "
                f"AND segments.date BETWEEN '{s}' AND '{e}'")
    micros, conv = 0, 0.0
    for r in rows or []:
        m = KA.metrics(r)
        micros += int(m["costMicros"])
        conv += m["conversions"]
    cost = micros / 1e6
    return {"parent_cost": round(cost, 2), "parent_conversions": round(conv, 4),
            "parent_cpa": round(cost / conv, 4) if conv > 0 else None, "parents": refs}


def _money(value, currency: str = "") -> str:
    n = LO._num(value)
    return "unknown" if n is None else f"{currency} {n:,.2f}".strip()


def _count(value) -> str:
    n = LO._num(value)
    return "unknown" if n is None else f"{n:,.2f}".rstrip("0").rstrip(".")


def _store_rows(db, slug: str) -> dict:
    """Every stored analysis for this client, by its row id, newest kept."""
    out = {}
    for snap in db.collection("clients").document(slug).collection("optimization_analysis").stream():
        d = snap.to_dict() or {}
        key = str(d.get("rowId") or "")
        if key and (key not in out or str(d.get("generatedAt") or "") > str(out[key].get("generatedAt") or "")):
            out[key] = d
    return out


def _live(db, slug: str, kind: str) -> dict:
    return {str(r.get("key")): r for r in LO.list_loops(db, slug)
            if r.get("kind") == kind and r.get("state") in LO.LIVE}


def _scope(client, tz: str, campaign, group, **extra) -> dict:
    out = {"platform": "google", "account": digits((client or {}).get("gads_customer_id")), "timezone": tz}
    if campaign and _ID.fullmatch(str(campaign)):
        out["campaign_ids"] = [str(campaign)]
    if group and _ID.fullmatch(str(group)):
        out["ad_group_ids"] = [str(group)]
    out.update(extra)
    return out


def editor_href(slug: str, key: str) -> str:
    """The negative editor on the Optimization tab, opened on this query
    with this follow up as its origin (optimization-v7.js reads it)."""
    return f"/c/{urllib.parse.quote(slug)}/optimize?negative={urllib.parse.quote(key, safe='')}#terms"


# ------------------------------------------------------------------ search terms (L36)

def term_sighting(slug: str, client: dict, key: str, t: dict, doc: dict | None, window: tuple,
                  audit: dict | None = None) -> dict:
    """One query in one ad group, as a sighting: its own cost beside its
    parent keywords' totals (separate facts, never summed), the analysis a
    person ran, and the negative editor as the approved path."""
    start, end, tz = window
    try:
        span = (LO._day(end) - LO._day(start)).days + 1
    except TypeError:
        span = WINDOW_DAYS
    cur = str((client or {}).get("gads_currency") or "")
    group, term = str(t.get("adGroupId") or ""), str(t.get("term") or "")
    res = ((doc or {}).get("result") or {}) if isinstance(doc, dict) else {}
    prop = res.get("negativeProposal") if isinstance(res.get("negativeProposal"), dict) else None
    fit = str(res.get("fit") or "") or "not analysed"
    cost, clicks, conv = LO._num(t.get("cost")), LO._num(t.get("clicks")), LO._num(t.get("conversions"))
    parents = []
    for link in (t.get("keywordLinks") or [])[:PARENTS_KEPT]:
        tot = link.get("keywordTotals") or {}
        parents.append({"keyword_ref": str(link.get("keywordRef") or ""), "keyword": str(link.get("keyword") or ""),
                        "match": str(link.get("matchType") or ""), "parent_cost": LO._num(tot.get("cost")),
                        "parent_conversions": LO._num(tot.get("conversions")),
                        "parent_cpa": LO._num((tot.get("decision") or {}).get("cpa")),
                        "query_cost_under_it": LO._num(link.get("cost"))})
    negative = (prop or {}).get("negative") or {}
    text = str(negative.get("text") or term)
    match = str(negative.get("matchType") or "EXACT")
    impact = (prop or {}).get("blastRadius") or None
    facts = {"query": term, "ad_group_id": group, "campaign_id": str(t.get("campaignId") or ""),
             "query_cost": cost, "query_clicks": clicks, "query_conversions": conv,
             "parents": parents, "fit": fit, "window": {"start": start, "end": end},
             "linkage": t.get("linkageState") or "", "currency": cur,
             "proposal": ({"text": text, "match": match, "level": prop.get("level") or "ad group",
                           "basis": prop.get("basis") or {}, "trigger": prop.get("trigger") or ""} if prop else None),
             "impact": ({k: impact.get(k) for k in ("termsBlocked", "cost", "clicks", "conversions", "scope")}
                        if isinstance(impact, dict) else None),
             "analysis": ({"run": (doc or {}).get("runId"), "at": (doc or {}).get("generatedAt"),
                           "context_version": (doc or {}).get("contextVersion"),
                           "knowledge_cited": list((doc or {}).get("knowledgeCited") or [])} if doc else None)}
    if audit is not None and not doc:
        facts.update(source="ads_audit", audit_spend_30=audit.get("spend"), audit_checked_at=audit.get("checked_at"),
                     audit_mult=audit.get("mult"))
    lines = [f"{term}: {_money(cost, cur)} from {start} to {end}, {_count(clicks)} clicks, {_count(conv)} conversions "
             f"(this query in this ad group)."]
    for p in parents[:2]:
        lines.append(f"Parent keyword {p['keyword']} ({p['match'].lower()}): {_money(p['parent_cost'], cur)} and "
                     f"{_count(p['parent_conversions'])} conversions in the same days, cost per conversion "
                     f"{_money(p['parent_cpa'], cur)} (the keyword's own totals, never added to the query's spend).")
    if prop:
        basis = prop.get("basis") or {}
        lines.append(f"Proposed negative: {text} ({match.lower()}), because {basis.get('field') or 'the context'} says "
                     f"\"{str(basis.get('quote') or '')[:120]}\".")
        if isinstance(impact, dict):
            lines.append(f"In the analysed window it would have blocked {impact.get('termsBlocked')} queries costing "
                         f"{_money(impact.get('cost'), cur)} in this ad group; a negative applies to every future "
                         f"query, so this is not a forecast.")
    elif audit is not None:
        lines.append(f"Found by the account audit ({str(audit.get('checked_at') or '')[:10]}): "
                     f"{_money(audit.get('spend'), cur)} over its {span if audit.get('policy') else 30} days with no "
                     f"conversion, at least "
                     f"{_times(audit.get('mult'))} the goal cost per conversion. Not analysed on Optimization yet; the "
                     f"negative editor opens on it. No "
                     f"conversions in a window is not proof the query is wrong for the business; conversion lag can "
                     f"still move it.")
    else:
        lines.append(f"No negative was proposed (the analysis read it as {fit}). No conversions in a window is not "
                     f"proof the query is wrong for the business; conversion lag can still move it.")
    cited = list((doc or {}).get("knowledgeCited") or [])
    if cited:
        lines.append(f"The analysis cited {len(cited)} reviewed finding{'s' if len(cited) != 1 else ''} about this "
                     f"account.")
    plan = {"action": "exclude-term", "adGroupId": group, "text": text, "matchType": match}
    return {"kind": "search_term", "key": key, "read": "complete",
            "title": f"Search term: {term}"[:200],
            "sentence": (f"Proposed as a negative keyword: {_money(cost, cur)} with {_count(conv)} conversions over "
                         f"{span} days." if prop else
                         f"{_money(cost, cur)} with no conversions over {span} days in its ad group."),
            "severity": "medium" if prop else "low", "lines": lines, "facts": facts,
            "premise": {"fit": fit, "proposal": f"{text}|{match}" if prop else "", "converting": bool(conv and conv > 0)},
            "scope": _scope(client, tz, t.get("campaignId"), group),
            "measure": dict(NEGATIVE_SPEC), "cites": cited[:20],
            "links": {"optimization": f"/c/{urllib.parse.quote(slug)}/optimize#terms"},
            "recommend": {"kind": "approved_path", "automatic": False, "path": "manage_approval",
                          "label": "Review the negative in the negative editor", "href": editor_href(slug, key),
                          "plan": plan}}


def audit_candidates(parts, now: dt.datetime) -> dict:
    """Round 141: the account audit's K02 terms (each spent at least its
    multiple of the goal cost per conversion over the audit's 30 days with no
    conversion) as candidates. This producer's own 14 day read decides
    whether each opens a follow up, the same read that clears them, so one
    window and one owner decide every search term follow up and nothing is
    followed twice. A stale, unread or muted K02 proposes nothing.
    {key: {"spend": 30 day spend, "checked_at": the audit's time,
           "mult": the check's threshold multiple as it ran}}"""
    run = (parts or {}).get("ads_audit") or {}
    at = LO._when(run.get("checked_at"))
    if at is None or now - at > dt.timedelta(hours=AUDIT_FRESH_HOURS) or at > now + dt.timedelta(minutes=5):
        return {}
    r = next((x for x in run.get("results") or [] if isinstance(x, dict) and x.get("id") == "K02"), None)
    if not r or r.get("status") != "alert" or r.get("muted"):
        return {}
    out = {}
    mult = LO._num((r.get("params") or {}).get("mult"))
    for e in r.get("entities") or []:
        key = str((e or {}).get("follow_key") or "")
        if _TERM_KEY.fullmatch(key):
            out[key] = {"spend": LO._num(e.get("spend")), "checked_at": str(run.get("checked_at") or ""),
                        "mult": mult}
    return out


def _times(mult) -> str:
    """The audit's threshold said in words: its multiple as the check ran."""
    if mult is None:
        return "the audit's threshold times"
    if mult == 2:
        return "twice"
    return f"{mult:g} times"


def _groups_in_order(wanted: dict, live) -> list:
    """Ad groups to read this pass: those with a live follow up first (they
    are due a fresh read), then the most recently analysed."""
    latest = {}
    for key, doc in wanted.items():
        group = _TERM_KEY.fullmatch(key).group(1)
        latest[group] = max(latest.get(group, ""), str((doc or {}).get("generatedAt") or ""))
    held = {str(k).split(":", 1)[0] for k in live}
    order = sorted(latest, key=lambda g: latest[g], reverse=True)
    return sorted(order, key=lambda g: g not in held)


def follow_policy(db, slug: str) -> tuple:
    """Round 998 (connectors review O7): the client's K02 multiples and minimum
    spend (search_policy.params over its saved audit settings) and the target
    CPA in its business context, for follow ups opened with no fresh audit.
    A read that fails gives the defaults and no goal, so nothing new opens on
    spend alone."""
    settings, goal = {}, None
    try:
        try:
            import ads_store as ST
        except ImportError:  # pragma: no cover
            from portal import ads_store as ST
        settings = ST.load_settings(db, slug, "gads") or {}
    except Exception:  # noqa: BLE001 - unknown settings could be stricter than the defaults
        return SP.params({}), None
    try:
        try:
            import business_dna as DNA
            import optimization_context as OC
        except ImportError:  # pragma: no cover
            from portal import business_dna as DNA, optimization_context as OC
        doc = OC.read(db, slug) or {}
        prof = DNA.effective(DNA.load(db, slug), OC.confirmed_fields(doc), OC.cleared_fields(doc)) or {}
        g = SP.goal(None, prof.get("target_cpa"))
        goal = g["cpa"] if g else None
    except Exception:  # noqa: BLE001 - no goal, so no new follow up on spend alone
        goal = None
    return SP.params(settings), goal


def policy_candidates(db, slug: str, parts, now: dt.datetime):
    """Round 142: the audit's decision records (ads_store's terms record,
    every paid search term over the mature window, not the 25 the audit
    displays) as (header, {key: record}). Only Review terms not already a
    keyword or excluded, and never one with a protected word (it is flagged
    on the page and reviewed by a person, never proposed from here). A
    stale, unread or muted K02, or no established delay, gives (None, {})."""
    run = (parts or {}).get("ads_audit") or {}
    k02 = next((x for x in run.get("results") or [] if isinstance(x, dict) and x.get("id") == "K02"), None)
    if k02 and k02.get("muted"):
        return None, {}
    try:
        try:
            import ads_store as ST
        except ImportError:  # pragma: no cover
            from portal import ads_store as ST
        head = ST.load_terms(db, slug, "gads")
    except Exception:  # noqa: BLE001 - the round 141 candidates stand in
        return None, {}
    at = LO._when((head or {}).get("at"))
    if not head or head.get("state") != "complete" or at is None or \
            now - at > dt.timedelta(hours=AUDIT_FRESH_HOURS) or at > now + dt.timedelta(minutes=5):
        return None, {}
    w = head.get("window") or {}
    if not (LO._day(w.get("start")) and LO._day(w.get("end"))):
        return None, {}
    out = {}
    for r in head.get("records") or []:
        # Round 142b (Codex's answer 3): a term with a protected word stays in
        # the analysis as an efficiency review; it is never proposed as a
        # negative (the sighting below links no negative editor).
        if r.get("verdict") == "review" and r.get("status") in ("NONE", ""):
            out[r["follow_key"]] = r
    return head, out


def _rotate(groups: list, held: set, offset: int) -> list:
    """Groups with a live follow up first (due a fresh read), then the rest
    from the cursor on, so the 21st ad group is reached on a later pass."""
    first = [g for g in groups if g in held]
    rest = sorted(g for g in groups if g not in held)
    if rest:
        k = offset % len(rest)
        rest = rest[k:] + rest[:k]
    return first + rest


def _cursor(db, slug: str):
    try:
        ref = db.collection("clients").document(slug).collection("ads_audit").document("gads~cursor")
        snap = ref.get()
        return ref, int(((snap.to_dict() or {}) if getattr(snap, "exists", False) else {}).get("offset") or 0)
    except Exception:  # noqa: BLE001 - start from the top
        return None, 0


def policy_lines(rec: dict, head: dict, cur: str) -> list:
    """The decision record, said: the same verdict the audit shows."""
    g = rec.get("goal") or {}
    d = head.get("delay") or {}
    w = head.get("window") or {}
    return [f"Decision record: {SP.VERDICT_LABEL.get(rec.get('verdict'), 'no verdict')} at "
            f"{_count(rec.get('multiple'))} times the goal ({g.get('basis') or 'no goal'}, {_money(g.get('cpa'), cur)}), "
            f"from {w.get('start')} to {w.get('end')}, with a conversion delay of {d.get('days')} days "
            f"({d.get('source') or 'not established'}). Policy {(head.get('policy') or {}).get('version') or SP.VERSION}."]


def efficiency_review(slug: str, s: dict, fit: list) -> dict:
    """Round 142b. A term with one of the client's protected words that is
    over the review line: business fit and efficiency are separate facts, so
    the follow up asks why it costs this much (bids, match type, landing
    page, the parent keyword's own economics) and never offers a negative."""
    s = dict(s)
    words = ", ".join(fit)
    s["facts"] = dict(s.get("facts") or {}, fit_words=fit, business_fit="protected word")
    s["premise"] = dict(s.get("premise") or {}, fit="protected word")
    s["title"] = f"Search term efficiency: {s['facts'].get('query') or ''}"[:200]
    s["sentence"] = (f"Over the review line, but it contains {words}, a protected word: an efficiency review, "
                     f"not a negative.")
    s["lines"] = list(s.get("lines") or []) + [
        f"It contains {words}, one of this client's protected words, so it describes what the business sells. No "
        f"negative is proposed. Check what makes it cost this much: the bid or target on its campaign, the match type "
        f"that brings it in, the landing page it lands on, and its parent keyword's own cost per conversion."]
    s["recommend"] = {"kind": "link", "automatic": False, "label": "Review its efficiency on the Search terms page",
                      "href": f"/c/{urllib.parse.quote(slug)}/ads/gads/terms?v=review"}
    return s


def unseen_why(rec, t, partial: bool, window: tuple, now: dt.datetime, days: int = WINDOW_DAYS) -> str:
    """Round 141b. Why an open search term follow up closes as not observed,
    or "". Only a row Google left out (never a row with an unknown metric),
    only on a complete read, only a follow up nothing was done on (a
    negative applied through its approval is followed by its own readback
    and measurement), and only when it was last seen a whole window ago."""
    if t is not None or partial or not isinstance(rec, dict):
        return ""
    if rec.get("action") or rec.get("changes"):
        return ""
    seen = LO._when((rec.get("evidence") or {}).get("at")) or LO._when(rec.get("opened_at"))
    if seen is None or now - seen < dt.timedelta(days=days):
        return ""
    return (f"Not seen in Google's search terms report for a full window, last seen {seen.date().isoformat()} and "
            f"absent from {window[0]} to {window[1]}. Google leaves low volume searches out of that report, so this "
            f"closes the follow up as not observed; it is not proof the search stopped spending.")


def search_terms(ctx, slug, client, parts, now):
    """L36's producer (see the module docstring)."""
    out = {"read": "unavailable", "kinds": ["search_term"], "sightings": [], "cleared": {}, "retired": {}}
    why = fence(client)
    if why or not (client or {}).get("gads_customer_id") or not (ctx or {}).get("search"):
        out["why"] = why or "No Google Ads account or search here, so nothing was read."
        return out
    db = ctx["db"]
    wanted = {}
    for rid, doc in _store_rows(db, slug).items():
        if not _TERM_KEY.fullmatch(rid) or rid.startswith(("keyword:", "copy:")):
            continue
        if ((doc.get("result") or {}).get("state")) != "complete":
            continue
        wanted[rid] = doc
    live_recs = {k: r for k, r in _live(db, slug, "search_term").items() if _TERM_KEY.fullmatch(k)}
    live = list(live_recs)
    for key in live:
        wanted.setdefault(key, None)
    head, policy = policy_candidates(db, slug, parts, now)
    audit = {} if head else audit_candidates(parts, now)
    for key in audit:
        wanted.setdefault(key, None)
    for key in policy:
        wanted.setdefault(key, None)
    held = set(live)
    if not wanted:
        return dict(out, read="complete")
    read = reader(ctx, client)
    if head:
        # Round 142: the analyser reads the audit's own mature window and
        # judges on the audit's goal and policy, so the two never disagree.
        # Every candidate group is reached: a cursor carries on past
        # MAX_GROUPS from one pass to the next.
        tz = account_window(read, client, now)[2]
        window = (head["window"]["start"], head["window"]["end"], tz)
        ref, offset = _cursor(db, slug)
        groups = _rotate(sorted({_TERM_KEY.fullmatch(k).group(1) for k in wanted}), {str(k).split(":", 1)[0]
                                                                                     for k in live}, offset)
        chosen, deferred = groups[:MAX_GROUPS], groups[MAX_GROUPS:]
        if ref is not None and deferred:
            try:
                ref.set({"offset": offset + len([g for g in chosen if g not in {str(k).split(':', 1)[0]
                                                                             for k in live}]),
                         "at": now.isoformat()})
            except Exception:  # noqa: BLE001 - the next pass starts from the top again
                pass
        policy_ = dict(head.get("policy") or {})
        policy_.setdefault("review", SP.REVIEW)
        policy_.setdefault("watch", SP.WATCH)
    else:
        groups = _groups_in_order(wanted, live)
        chosen, deferred = groups[:MAX_GROUPS], groups[MAX_GROUPS:]
        window = account_window(read, client, now)
    days = (LO._day(window[1]) - LO._day(window[0])).days + 1
    try:
        bundle = KA.read_bundle(read, window[0], window[1], chosen)
    except Exception as exc:  # noqa: BLE001 - an unread account decides nothing
        return dict(out, why=f"The search term read failed ({type(exc).__name__}).")
    partial = bundle.get("state") != "complete"
    by = {(str(t.get("adGroupId") or ""), str(t.get("term") or "")): t for t in bundle.get("terms") or []}
    gate = None     # round 998: follow_policy, read once and only when needed
    for key, doc in wanted.items():
        group, term = _TERM_KEY.fullmatch(key).groups()
        if group not in chosen:
            continue
        t = by.get((group, term))
        cost = LO._num((t or {}).get("cost"))
        # Round 141: a term only the audit proposed has nothing to clear.
        known = doc is not None or key in held
        # Search-term reports can omit queries. A successful read is not
        # proof that an absent row spent zero, nor that a missing metric is 0.
        if t is None or cost is None:
            # Round 141b: absent is not zero (Codex R141-P1), but a follow up
            # never seen for a whole window closes as not observed, never as
            # resolved (retire, not clear), so it cannot stay open forever.
            why = unseen_why(live_recs.get(key), t, partial, window, now, days=max(days, WINDOW_DAYS))
            if why:
                out["retired"][key] = why
            continue
        if cost == 0:
            if not partial and known:
                out["cleared"][key] = (f"No spend on this query in its ad group from {window[0]} to {window[1]} "
                                       f"(a complete read).")
            continue
        conv = LO._num(t.get("conversions"))
        proposal = ((doc or {}).get("result") or {}).get("negativeProposal") if doc else None
        if head:
            rec = SP.decide({"term": term, "ad_group_id": group, "campaign_id": t.get("campaignId"), "cost": cost,
                             "clicks": t.get("clicks"), "conversions": conv},
                            goal_=(head.get("goals") or {}).get(str(t.get("campaignId") or "")) or
                            (policy.get(key) or {}).get("goal"), policy=policy_,
                            window_=head.get("window"), coverage="partial" if partial else "complete",
                            incompatible=(head.get("compat") or {}).get(str(t.get("campaignId") or ""), ""))
            fit = list((policy.get(key) or {}).get("fit") or [])
            if proposal or rec["verdict"] == "review":
                s_ = term_sighting(slug, client, key, t, doc, window,
                                   audit=({"spend": cost, "checked_at": head.get("at"), "mult": policy_["review"],
                                           "policy": True}
                                          if doc is None else None))
                s_["facts"]["decision"] = {k: rec.get(k) for k in ("verdict", "multiple", "goal", "policy")}
                s_["facts"]["delay"] = head.get("delay")
                s_["lines"] = s_["lines"][:1] + policy_lines(rec, head, str((client or {}).get("gads_currency") or "")) \
                    + s_["lines"][1:]
                if fit and not proposal:
                    s_ = efficiency_review(slug, s_, fit)
                out["sightings"].append(s_)
            elif conv is not None and conv > 0 and not partial and known:
                out["cleared"][key] = (f"Converting: {_count(conv)} conversions from {window[0]} to {window[1]}, and "
                                       f"no negative was proposed.")
            continue
        if proposal or conv == 0:
            # Round 998 (O7): with no fresh audit, a stored analysis row with no
            # proposal opens a new follow up only past the review line; one
            # already open, or an audit candidate (K02 already judged it), is
            # read as before.
            if not proposal and key not in held and key not in audit:
                if gate is None:
                    gate = follow_policy(db, slug)
                if not SP.worth_following(cost, conv, gate[1], gate[0]):
                    continue
            out["sightings"].append(term_sighting(slug, client, key, t, doc, window,
                                                  audit=audit.get(key) if doc is None else None))
        elif conv is not None and conv > 0 and not partial and known:
            out["cleared"][key] = (f"Converting: {_count(conv)} conversions from {window[0]} to {window[1]}, and no "
                                   f"negative was proposed.")
    out["read"] = "partial" if partial else "complete"
    out["window"] = {"start": window[0], "end": window[1], "timezone": window[2]}
    if deferred:
        out["deferred_groups"] = len(deferred)
    return out


# ------------------------------------------------------------------ keywords (L35)

def keyword_sighting(slug: str, client: dict, k: dict, window: tuple, query_keys: list, doc: dict | None) -> dict:
    """One keyword as a sighting: keyword_analysis.diagnose's own numbers.
    Parent cost is the keyword's total, never plus its queries; the
    remainder is historical arithmetic; the response is a watch, and a query
    negative is reviewed as a search term. Never a pause."""
    start, end, tz = window
    cur = str((client or {}).get("gads_currency") or "")
    d = k.get("decision") or {}
    ref = str(k.get("keywordRef") or "")
    queries = [{"term": str(q.get("term") or ""), "cost": LO._num(q.get("cost")),
                "conversions": LO._num(q.get("conversions")), "key": f"{k.get('adGroupId')}:{q.get('term')}"}
               for q in sorted(k.get("terms") or [], key=lambda q: -(LO._num(q.get("cost")) or 0))][:10]
    facts = {"keyword": str(k.get("keyword") or ""), "match": str(k.get("matchType") or ""), "keyword_ref": ref,
             "campaign_id": str(k.get("campaignId") or ""), "ad_group_id": str(k.get("adGroupId") or ""),
             "parent_cost": LO._num(k.get("cost")), "parent_conversions": LO._num(k.get("conversions")),
             "parent_cpa": LO._num(d.get("cpa")),
             "zero_conversion_query_spend": LO._num(d.get("zeroConversionQuerySpend")),
             "zero_conversion_queries": d.get("queryCount"),
             "historical_remainder_cpa": LO._num(d.get("historicalRemainderCPA")),
             "remainder_label": REMAINDER_LABEL, "unreported_query_spend": LO._num(d.get("unreportedQuerySpend")),
             "calculation_state": d.get("calculationState"), "coverage": d.get("coverage"),
             "recommendation": d.get("recommendation"), "quality_score": k.get("qualityScore"),
             "queries": queries, "query_loops": query_keys, "window": {"start": start, "end": end}, "currency": cur,
             "automation": "No keyword status change is proposed or made from here."}
    rem = facts["historical_remainder_cpa"]
    lines = [f"Keyword {facts['keyword']} ({facts['match'].lower()}): {_money(facts['parent_cost'], cur)} and "
             f"{_count(facts['parent_conversions'])} conversions from {start} to {end}, cost per conversion "
             f"{_money(facts['parent_cpa'], cur)} (the keyword totals).",
             f"Reported queries under it with no conversions: {facts['zero_conversion_queries'] or 0}, "
             f"{_money(facts['zero_conversion_query_spend'], cur)}. That spend is part of the keyword's, never added "
             f"to it."]
    if rem is not None:
        lines.append(f"Historical arithmetic, not a forecast: without those queries and holding the conversions "
                     f"fixed, cost per conversion would have been {_money(rem, cur)}.")
    else:
        lines.append(f"The historical remainder is withheld ({facts['coverage'] or 'incomplete evidence'}).")
    lines.append("No keyword is paused from here. A query that should not run is reviewed as a search term, "
                 "through the negative editor.")
    links = {"keywords": f"/c/{urllib.parse.quote(slug)}/optimize#keywords"}
    for i, qk in enumerate(query_keys[:QUERY_LOOPS_PER_KEYWORD]):
        links[f"query {i + 1}"] = editor_href(slug, qk)
    return {"kind": "keyword", "key": ref, "read": "complete", "title": f"Keyword: {facts['keyword']}"[:200],
            "sentence": (f"{_money(facts['zero_conversion_query_spend'], cur)} of this keyword's spend went to "
                         f"reported queries with no conversions." if facts["zero_conversion_query_spend"] else
                         f"{_money(facts['parent_cost'], cur)} with no conversions over 14 days."),
            "severity": "low", "lines": lines, "facts": facts,
            "premise": {"recommendation": d.get("recommendation"), "calculationState": d.get("calculationState")},
            "scope": _scope(client, tz, k.get("campaignId"), k.get("adGroupId"), keyword_ref=ref),
            "measure": dict(KEYWORD_SPEC), "cites": list((doc or {}).get("knowledgeCited") or [])[:20],
            "links": links,
            "recommend": {"kind": "watch", "automatic": False,
                          "label": "Review its queries as search terms (never a pause)",
                          "href": f"/c/{urllib.parse.quote(slug)}/optimize#terms"}}


def _watch_change(rec: dict) -> dict | None:
    """A person's watch on a keyword, as the attested change that schedules
    its observation (no write, nothing to read back). None when the watch is
    not a person's or is already recorded."""
    d = rec.get("decision") or {}
    by = str(d.get("by") or "")
    if rec.get("state") != "watching" or d.get("kind") != "watch" or not by or by in ("system", "policy"):
        return None
    cid = "watch_" + hashlib.sha256(f"{rec.get('id')}|{d.get('at')}|{by}".encode()).hexdigest()[:16]
    if LO.find_change(rec, cid):
        return None
    facts = (rec.get("evidence") or {}).get("facts") or {}
    return {"id": cid, "kind": "attested", "path": "drawer_attestation", "run_id": "", "by": by,
            "applied_at": d.get("at"), "receipt": {"approval_id": "", "resource_names": [], "platform_answer": ""},
            "scope": dict(rec.get("scope") or {}),
            "before": {k: facts.get(k) for k in ("parent_cost", "parent_conversions", "parent_cpa",
                                                 "zero_conversion_query_spend")},
            "after": {"decision": "watch", "reason": str(d.get("reason") or "")[:300]}}


def keywords(ctx, slug, client, parts, now):
    """L35's producer (see the module docstring)."""
    out = {"read": "unavailable", "kinds": ["keyword"], "sightings": [], "cleared": {}, "adopt": []}
    why = fence(client)
    if why or not (client or {}).get("gads_customer_id") or not (ctx or {}).get("search"):
        out["why"] = why or "No Google Ads account or search here, so nothing was read."
        return out
    db = ctx["db"]
    wanted = {}
    for rid, doc in _store_rows(db, slug).items():
        ref = rid.removeprefix("keyword:")
        if rid.startswith("keyword:") and _KEYWORD_REF.fullmatch(ref) and \
                ((doc.get("result") or {}).get("state")) == "complete":
            wanted[ref] = doc
    live = _live(db, slug, "keyword")
    for ref, rec in live.items():
        if _KEYWORD_REF.fullmatch(ref):
            wanted.setdefault(ref, None)
        change = _watch_change(rec)
        if change:
            out["adopt"].append({"kind": "keyword", "key": ref, "change": change})
    if not wanted:
        return dict(out, read="complete")
    groups = []
    for ref in sorted(wanted, key=lambda r: str((wanted[r] or {}).get("generatedAt") or ""), reverse=True):
        g = _KEYWORD_REF.fullmatch(ref).group(2)
        if g not in groups:
            groups.append(g)
    chosen = groups[:MAX_GROUPS]
    read = reader(ctx, client)
    window = account_window(read, client, now)
    try:
        bundle = KA.read_bundle(read, window[0], window[1], chosen)
    except Exception as exc:  # noqa: BLE001
        return dict(out, why=f"The keyword read failed ({type(exc).__name__}).")
    partial = bundle.get("state") != "complete"
    by_ref = {str(k.get("keywordRef") or ""): k for k in bundle.get("keywords") or []}
    by_term = {(str(t.get("adGroupId") or ""), str(t.get("term") or "")): t for t in bundle.get("terms") or []}
    existing = {str(r.get("key")) for r in LO.list_loops(db, slug) if r.get("kind") == "search_term"}
    stored = _store_rows(db, slug)
    gate = None     # round 998: follow_policy, read once and only when needed
    for ref, doc in wanted.items():
        if _KEYWORD_REF.fullmatch(ref).group(2) not in chosen:
            continue
        k = by_ref.get(ref)
        cost = LO._num((k or {}).get("cost"))
        if k is None or not cost:
            if not partial:
                out["cleared"][ref] = f"No spend on this keyword from {window[0]} to {window[1]} (a complete read)."
            continue
        d = k.get("decision") or {}
        zero = LO._num(d.get("zeroConversionQuerySpend")) or 0
        conv = LO._num(k.get("conversions"))
        if not zero and conv:
            if not partial:
                out["cleared"][ref] = (f"No reported query under it spent without converting from {window[0]} to "
                                       f"{window[1]}; {_count(conv)} conversions.")
            continue
        # Round 998 (O7): a keyword not already followed opens only when its
        # zero conversion spend is past the review line, and only queries past
        # it get their own search term follow up.
        if gate is None:
            gate = follow_policy(db, slug)
        # A followed keyword keeps every zero conversion query it named (and
        # their links); only a query past the line, or one already followed,
        # gets a search term follow up.
        queries = [q for q in sorted(k.get("terms") or [], key=lambda q: -(LO._num(q.get("cost")) or 0))
                   if (LO._num(q.get("cost")) or 0) > 0 and LO._num(q.get("conversions")) == 0
                   and (ref in live or f"{k.get('adGroupId')}:{q.get('term')}" in existing
                        or SP.worth_following(LO._num(q.get("cost")), 0, gate[1], gate[0]))]
        if ref not in live and not SP.worth_following(zero or (cost if conv == 0 else 0), 0, gate[1], gate[0]):
            continue
        query_keys = [f"{k.get('adGroupId')}:{q.get('term')}" for q in queries[:QUERY_LOOPS_PER_KEYWORD]]
        out["sightings"].append(keyword_sighting(slug, client, k, window, query_keys, doc))
        for qk in query_keys:
            # The supported response is a query negative: its search term
            # follow up is opened here when none exists, and from then on it
            # is search_terms' to read again and clear.
            t = by_term.get(tuple(qk.split(":", 1)))
            if qk in existing or not t:
                continue
            existing.add(qk)
            out["sightings"].append(term_sighting(slug, client, qk, t, stored.get(qk), window))
    out["read"] = "partial" if partial else "complete"
    out["window"] = {"start": window[0], "end": window[1], "timezone": window[2]}
    return out


# ------------------------------------------------------------------ readback and measurement (negative)

def _camel(table: str) -> str:
    head, *rest = table.split("_")
    return head + "".join(p.title() for p in rest)


def read_negative(ctx, slug, client, rec, change, now):
    """READBACKS["negative"]: each resource the approval returned, read from
    the account. Verified when it is there, not removed, still a negative,
    and (when the scope names it) the same words and match type."""
    why = fence(client)
    if why:
        return {"state": "unreadable", "why": why}
    names = [str(n) for n in ((change.get("receipt") or {}).get("resource_names") or []) if n]
    if not names:
        return {"state": "unreadable", "why": "The approval returned no resource name to read back."}
    read = reader(ctx, client)
    want = (change.get("scope") or {}).get("keyword") or {}
    account = digits((client or {}).get("gads_customer_id"))
    seen = []
    for name in names[:10]:
        m = _NEGATIVE_RES.fullmatch(name)
        if not m:
            return {"state": "unreadable", "why": f"{name[:120]} is not a negative keyword resource."}
        if account and m.group(1) != account:
            return {"state": "mismatch", "why": "The resource belongs to another account than this client's."}
        table = {"sharedCriteria": "shared_criterion", "campaignCriteria": "campaign_criterion",
                 "adGroupCriteria": "ad_group_criterion"}[m.group(2)]
        extra = "" if table == "shared_criterion" else f", {table}.status, {table}.negative"
        rows = read(f"SELECT {table}.resource_name, {table}.keyword.text, {table}.keyword.match_type{extra} "
                    f"FROM {table} WHERE {table}.resource_name = '{name}'")
        if not rows:
            return {"state": "mismatch", "observed": {"resource": name},
                    "why": "The account does not show this negative keyword: it was removed or never created."}
        obj = rows[0].get(_camel(table)) or {}
        kw = obj.get("keyword") or {}
        if obj.get("status") == "REMOVED":
            return {"state": "mismatch", "observed": {"resource": name, "status": "REMOVED"},
                    "why": "The account shows this negative keyword as removed."}
        if obj.get("negative") is False:
            return {"state": "mismatch", "observed": {"resource": name}, "why": "The criterion is not a negative."}
        if want.get("text") and kw.get("text") is not None and \
                (" ".join(str(kw.get("text")).lower().split()) != " ".join(str(want["text"]).lower().split())
                 or (want.get("match") and str(kw.get("matchType") or "") != str(want["match"]))):
            return {"state": "mismatch", "observed": {"resource": name, "text": kw.get("text"),
                                                      "match": kw.get("matchType")},
                    "why": "The account shows other words or another match type than the approved negative."}
        seen.append({"resource": name, "text": kw.get("text"), "match": kw.get("matchType"),
                     "status": obj.get("status") or "present"})
    return {"state": "verified", "observed": {"criteria": seen}, "why": "The account shows the negative keyword."}


def _parent_refs(rec: dict) -> list:
    facts = (rec.get("evidence") or {}).get("facts") or {}
    return [p.get("keyword_ref") for p in facts.get("parents") or [] if isinstance(p, dict) and p.get("keyword_ref")]


def negative_level(scope: dict) -> tuple:
    """(level, ids) a negative is measured over: an ad group negative over
    its ad groups, a campaign or list negative over its campaigns (a list's
    campaigns are the ones attached at apply)."""
    groups, camps = _ids(scope.get("ad_group_ids")), _ids(scope.get("campaign_ids"))
    if str(scope.get("action") or "") == "exclude-term" and groups:
        return "ad_group", groups
    if camps:
        return "campaign", camps
    if groups:
        return "ad_group", groups
    return "", []


def measure_negative(ctx, slug, client, rec, change, now):
    """MEASURES["negative"]: the whole fixed scope before and after. The
    primary metric is the scope's cost per conversion from its campaign or ad
    group totals. The blocked query spend (expected zero after) and the
    parent keyword totals are separate fields, never added to the scope's
    cost or to each other. A campaign attached to a list after the change is
    scope drift: said here, never measured."""
    why = fence(client)
    if why:
        return {"state": "unavailable", "why": why}
    scope = change.get("scope") or {}
    if scope.get("scope_note"):
        return {"state": "unavailable", "why": str(scope["scope_note"])[:300]}
    level, ids = negative_level(scope)
    if not ids:
        return {"state": "unavailable", "why": "The change carries no campaign or ad group to measure."}
    w = (change.get("measurement") or {}).get("windows") or {}
    b, f = w.get("baseline") or {}, w.get("followup") or {}
    tz = LO._tz(scope.get("timezone"))
    read = reader(ctx, client)
    f_end, complete = clamp(f, now, tz)
    base = scope_totals(read, level, ids, b.get("start"), b.get("end"))
    if f_end < str(f.get("start")):
        return {"state": "provisional", "baseline": base, "followup": {"start": f.get("start"), "end": f.get("end")},
                "why": "The follow up window has not started yet."}
    follow = scope_totals(read, level, ids, f.get("start"), f_end)
    kw = scope.get("keyword") or {}
    if kw.get("text") and kw.get("match"):
        before = blocked_spend(read, level, ids, b.get("start"), b.get("end"), kw["text"], kw["match"])
        after = blocked_spend(read, level, ids, f.get("start"), f_end, kw["text"], kw["match"])
        base["blocked_query_cost"], follow["blocked_query_cost"] = before["cost"], after["cost"]
        follow["mechanism"] = {"expected": 0, "observed": after["cost"], "queries": after["queries"],
                               "examples": after["examples"], "capped": after["capped"],
                               "held": (after["cost"] == 0 and not after["capped"]),
                               "note": ("The queries the negative names spent nothing after it."
                                        if after["cost"] == 0 and not after["capped"] else
                                        "The read reached its row limit, so the blocked spend after is a floor."
                                        if after["capped"] else
                                        "Queries the negative names still spent after it, so it did not block "
                                        "everything it was meant to.")}
    refs = _parent_refs(rec)
    if refs:
        base.update({k: v for k, v in keyword_totals(read, refs, b.get("start"), b.get("end")).items()
                     if k != "parents"})
        follow.update({k: v for k, v in keyword_totals(read, refs, f.get("start"), f_end).items() if k != "parents"})
    if scope.get("list_id") and scope.get("attached_at_apply") is not None and _ID.fullmatch(str(scope["list_id"])):
        rows = read("SELECT campaign.id FROM campaign_shared_set WHERE shared_set.id = "
                    f"{scope['list_id']} AND campaign_shared_set.status != 'REMOVED'")
        now_attached = {str((r.get("campaign") or {}).get("id") or "") for r in rows or []} - {""}
        drift = sorted(now_attached - {str(x) for x in scope.get("attached_at_apply") or []})
        if drift:
            follow["scope_drift"] = drift
            follow["scope_drift_note"] = (f"The list is now also attached to {len(drift)} campaign"
                                          f"{'s' if len(drift) != 1 else ''} it was not attached to at apply; "
                                          f"those are not measured.")
    return {"state": "mature" if complete else "provisional", "baseline": base, "followup": follow,
            "why": follow.get("scope_drift_note") or ("read" if complete else "the follow up window is still filling")}


def measure_keyword_watch(ctx, slug, client, rec, change, now):
    """A keyword watch: the keyword's own totals before and after (parent
    cost per conversion), and the zero conversion query spend inside it as a
    separate field, never added."""
    why = fence(client)
    if why:
        return {"state": "unavailable", "why": why}
    scope = change.get("scope") or rec.get("scope") or {}
    ref = str(scope.get("keyword_ref") or rec.get("key") or "")
    m = _KEYWORD_REF.fullmatch(ref)
    if not m:
        return {"state": "unavailable", "why": "The watch names no keyword to measure."}
    w = (change.get("measurement") or {}).get("windows") or {}
    b, f = w.get("baseline") or {}, w.get("followup") or {}
    tz = LO._tz(scope.get("timezone"))
    read = reader(ctx, client)
    f_end, complete = clamp(f, now, tz)

    def one(start, end):
        tot = keyword_totals(read, [ref], start, end)
        rows = read(f"SELECT search_term_view.search_term, segments.keyword.ad_group_criterion, metrics.cost_micros, "
                    f"metrics.conversions, metrics.clicks FROM search_term_view WHERE segments.date BETWEEN "
                    f"'{LO._day(start)}' AND '{LO._day(end)}' AND ad_group.id IN ({m.group(2)}) LIMIT {ROW_CAP + 1}")
        zero = 0
        for r in (rows or [])[:ROW_CAP]:
            if ((r.get("segments") or {}).get("keyword") or {}).get("adGroupCriterion") != ref:
                continue
            mm = KA.metrics(r)
            if mm["conversions"] == 0:
                zero += int(mm["costMicros"])
        return {"start": str(LO._day(start)), "end": str(LO._day(end)), "parent_cost": tot.get("parent_cost"),
                "parent_conversions": tot.get("parent_conversions"), "parent_cpa": tot.get("parent_cpa"),
                "volume": tot.get("parent_conversions"), "zero_conversion_query_spend": round(zero / 1e6, 2),
                "capped": len(rows or []) > ROW_CAP}
    base = one(b.get("start"), b.get("end"))
    if f_end < str(f.get("start")):
        return {"state": "provisional", "baseline": base, "followup": {"start": f.get("start"), "end": f.get("end")},
                "why": "The follow up window has not started yet."}
    return {"state": "mature" if complete else "provisional", "baseline": base, "followup": one(f.get("start"), f_end),
            "why": "read"}


# Who speaks for an attestation on a kind that is not a keyword: the
# workstream module that owns the kind (pass3-plan section 3). A module may
# export ATTESTED_MEASURES = {loop kind: fn} for its own kinds; its
# MEASURES["attested"] is used when it has one. One change kind, one
# registered function (loop_registry keeps the first), so this one dispatches.
ATTESTED_OWNERS = {"ga4_leak": "loop_reports", "ga4_segment": "loop_reports", "meta_result": "loop_meta",
                   "placement": "loop_meta", "dual_lens": "loop_meta", "meta_change": "loop_meta",
                   "fatigue": "loop_creative", "asset": "loop_creative", "creative_test": "loop_creative",
                   "message": "loop_knowledge", "landing_page": "loop_knowledge", "knowledge": "loop_knowledge",
                   "overview": "loop_budget", "pacing": "loop_budget", "product": "loop_launch",
                   "holdout": "loop_launch", "launch": "loop_launch"}


def measure_attested(ctx, slug, client, rec, change, now):
    """MEASURES["attested"]: a keyword watch here; any other kind is handed to
    the module that owns it. None owning it: unavailable, said."""
    kind = str((rec or {}).get("kind") or "")
    if kind == "keyword":
        return measure_keyword_watch(ctx, slug, client, rec, change, now)
    try:
        try:
            import loop_registry as LR
        except ImportError:  # pragma: no cover - package layout
            from portal import loop_registry as LR
        for name in LR.MODULES:
            if name == __name__.rsplit(".", 1)[-1]:
                continue
            fn = (getattr(LR._module(name), "ATTESTED_MEASURES", {}) or {}).get(kind)
            if fn:
                return fn(ctx, slug, client, rec, change, now)
        owner = ATTESTED_OWNERS.get(kind)
        if owner:
            fn = (getattr(LR._module(owner), "MEASURES", {}) or {}).get("attested")
            if fn and fn is not measure_attested:
                return fn(ctx, slug, client, rec, change, now)
    except Exception as exc:  # noqa: BLE001 - the engine counts it unavailable
        return {"state": "unavailable", "why": f"{type(exc).__name__}: {str(exc)[:200]}"}
    return {"state": "unavailable", "why": "No measurement is written for an attestation on this kind of follow up."}


# ------------------------------------------------------------------ what the screens show

def _measured(c: dict) -> dict | None:
    m = c.get("measurement") or {}
    if m.get("state") not in ("mature", "inconclusive"):
        return None
    follow = m.get("followup") or {}
    return {"change": c.get("id"), "run_id": c.get("run_id"), "applied_day": c.get("applied_day"),
            "result": m.get("result"), "sentence": m.get("why"), "confounded": bool(m.get("confounded")),
            "measured_at": m.get("measured_at"), "finding_id": c.get("finding_id"),
            "mechanism": follow.get("mechanism") if isinstance(follow, dict) else None,
            "scope_drift": follow.get("scope_drift_note") if isinstance(follow, dict) else None}


def _in_scope(scope: dict, plan: dict) -> bool:
    if plan.get("listId"):
        return str(scope.get("list_id") or "") == str(plan["listId"])
    if plan.get("campaignId"):
        return str(plan["campaignId"]) in {str(x) for x in scope.get("campaign_ids") or []}
    if plan.get("adGroupId"):
        return str(plan["adGroupId"]) in {str(x) for x in scope.get("ad_group_ids") or []}
    return False


def last_measured(db, slug: str, plan: dict) -> dict | None:
    """The last measured negative in this destination's scope (the list, the
    campaign or the ad group), for the negative review: its sentence, its
    confounders flag, its finding and where its follow up is. None when none
    was measured, or the store cannot be read."""
    try:
        recs = LO.list_loops(db, slug)
    except Exception:  # noqa: BLE001 - unread claims nothing
        return None
    best = None
    for r in recs:
        if r.get("kind") not in ("search_term", "manage_change"):
            continue
        for c in r.get("changes") or []:
            if c.get("kind") != "negative" or not _in_scope(c.get("scope") or {}, plan or {}):
                continue
            got = _measured(c)
            if got and (best is None or str(got.get("measured_at") or "") > str(best.get("measured_at") or "")):
                best = dict(got, loop=r.get("id"), title=r.get("title"))
    if not best:
        return None
    try:
        import findings as F
    except ImportError:  # pragma: no cover
        from portal import findings as F
    try:
        f = F.get(db, slug, best["finding_id"]) if best.get("finding_id") else None
    except Exception:  # noqa: BLE001
        f = None
    if f and str(f.get("slug") or "") == slug:
        best["finding"] = {"id": f.get("id"), "status": f.get("status"), "claim": f.get("claim"),
                           "cited": len(f.get("cited_by") or [])}
    best["href"] = f"/c/{urllib.parse.quote(slug)}/loops/{urllib.parse.quote(str(best['loop']))}"
    return best


def follow_ups(db, slug: str, kinds=("search_term", "keyword")) -> dict:
    """{key: summary} of this client's search term and keyword follow ups,
    for the Optimization tab's rows: state, where the drawer is, and the last
    measured result of its latest change."""
    out = {}
    for r in LO.list_loops(db, slug):
        if r.get("kind") not in kinds:
            continue
        key = str(r.get("key") or "")
        last = None
        for c in reversed(r.get("changes") or []):
            last = _measured(c)
            if last:
                break
        latest = LO.latest_change(r) or {}
        out[f"{r.get('kind')}|{key}"] = {
            "kind": r.get("kind"), "key": key, "loop": r.get("id"), "state": r.get("state"),
            "label": LO.STATE_LABEL.get(r.get("state"), r.get("state")),
            "href": f"/c/{urllib.parse.quote(slug)}/loops/{urllib.parse.quote(str(r.get('id')))}",
            "title": r.get("title"), "readback": (latest.get("readback") or {}).get("state"),
            "measurement": (latest.get("measurement") or {}).get("state"), "lastMeasured": last}
    return out


PRODUCERS = (("search_terms", search_terms), ("keywords", keywords))
READBACKS = {"negative": read_negative}
MEASURES = {"negative": measure_negative, "attested": measure_attested}
