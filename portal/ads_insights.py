"""What the audit and budget pages say about an account's reach, budget,
quality and ads (round 139). Pure functions over the neutral snapshot
(ads_reads.py); no reads, no writes.

Where Adalysis and most tools go wrong, on purpose not copied:

  * Advice ignores the bid strategy. "Raise your bids" under Maximize
    conversions is advice nobody can take: that strategy sets every bid.
    lever() names the lever the campaign's own strategy leaves a person.
  * Missed traffic is extrapolated in a straight line: lost share times the
    clicks and conversions of the auctions you won. The auctions you lost are
    not those auctions. missed() reports the impressions Google says you were
    eligible for and did not get (its own estimate), and never multiplies them
    into clicks or conversions.
  * A budget raise is judged by its average cost. Google's budget simulation
    gives the extra conversions each step buys; boost() judges each step by
    what the extra conversions cost (the marginal cost), against the goal,
    and against what a won customer costs when the CRM knows.
  * Quality score is averaged per keyword. quality() weighs it by
    impressions, which is how it touches money.
"""
from __future__ import annotations

import datetime as dt
import math

BANDS = ("BELOW_AVERAGE", "AVERAGE", "ABOVE_AVERAGE")
PARTS = (("ctr_q", "Expected click rate"), ("rel_q", "Ad relevance"), ("lp_q", "Landing page experience"))
CENSORED = (0.0999, 0.9001)
BUDGET_BOUND = 0.10
RANK_BOUND = 0.20
SMART = {"MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE", "TARGET_CPA", "TARGET_ROAS"}
BIDDING_LABEL = {
    "MAXIMIZE_CONVERSIONS": "Maximize conversions", "MAXIMIZE_CONVERSION_VALUE": "Maximize conversion value",
    "TARGET_CPA": "Target CPA", "TARGET_ROAS": "Target ROAS", "TARGET_SPEND": "Maximize clicks",
    "MAXIMIZE_CLICKS": "Maximize clicks", "MANUAL_CPC": "Manual CPC", "ENHANCED_CPC": "Enhanced CPC",
    "TARGET_IMPRESSION_SHARE": "Target impression share", "MANUAL_CPM": "Manual CPM", "TARGET_CPM": "Target CPM",
    "MANUAL_CPV": "Manual CPV",
}


def _f(v):
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def pct(v, digits: int = 0) -> str:
    v = _f(v)
    return "unknown" if v is None else f"{v * 100:.{digits}f}%"


def money(v, currency: str = "") -> str:
    v = _f(v)
    if v is None:
        return "unknown"
    return (f"{currency} " if currency else "") + f"{v:,.2f}"


def bidding_label(c: dict) -> str:
    b = str((c or {}).get("bidding") or "").upper()
    name = BIDDING_LABEL.get(b, b.replace("_", " ").lower().capitalize() if b else "Unknown bidding")
    if b == "MAXIMIZE_CONVERSIONS" and (c or {}).get("target_cpa"):
        return "Maximize conversions with a target CPA"
    if b == "MAXIMIZE_CONVERSION_VALUE" and (c or {}).get("target_roas"):
        return "Maximize conversion value with a target ROAS"
    return name


def cpa(c: dict):
    cost, conv = _f((c or {}).get("cost")), _f((c or {}).get("conversions"))
    return round(cost / conv, 2) if cost is not None and conv else None


# ------------------------------------------------------------------ the lever

def lever(c: dict) -> dict:
    """What a person can move for this campaign's lost reach, given its bid
    strategy: {"lever": budget | target | bids | quality | none | unknown,
    "sentence"}. Never a bid instruction a strategy would ignore."""
    b = str(c.get("bidding") or "").upper()
    lb, lr = _f(c.get("lost_budget")), _f(c.get("lost_rank"))
    if lb is None and lr is None:
        if "BUDGET_CONSTRAINED" in (c.get("reasons") or []):
            return {"lever": "budget", "sentence": (
                f"Google marks it limited by budget. {bidding_label(c)} sets its own bids, so budget is the lever; "
                "it reports no search impression share to say how much it misses.")}
        return {"lever": "unknown", "sentence": "No search impression share was read for this campaign, so what "
                                                "limits its reach is unknown."}
    budget_bound = lb is not None and lb >= BUDGET_BOUND
    rank_bound = lr is not None and lr >= RANK_BOUND
    name = bidding_label(c)
    has_target = bool(c.get("target_cpa") or c.get("target_roas"))
    if b in ("MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE") and not has_target:
        if budget_bound and rank_bound:
            return {"lever": "budget", "sentence": (
                f"Budget first: {name} spends what it is given and sets every bid itself, so there is no bid to "
                f"raise. It lost {pct(lb)} to budget. The {pct(lr)} lost to rank is ad rank, which a higher "
                "quality score makes cheaper to win.")}
        if budget_bound:
            return {"lever": "budget", "sentence": (
                f"Budget is the lever. {name} spends what it is given and sets every bid itself, so there is no "
                f"bid to raise; it lost {pct(lb)} of its impressions to budget.")}
        if rank_bound:
            return {"lever": "quality", "sentence": (
                f"Ad rank is the lever, not a bid. {name} sets every bid, so it is choosing not to win the "
                f"{pct(lr)} it loses to rank at this budget; a higher quality score (ad relevance, expected click "
                "rate, landing page) makes those auctions cheaper to win.")}
    elif b in ("TARGET_CPA", "TARGET_ROAS") or (b in SMART and has_target):
        if budget_bound and rank_bound:
            return {"lever": "budget", "sentence": (
                f"Two levers. Budget for the {pct(lb)} lost to budget: the target would buy more than the budget "
                f"allows. The target for the {pct(lr)} lost to rank: at this target it passes on those auctions.")}
        if budget_bound:
            return {"lever": "budget", "sentence": (
                f"Budget is the lever. The {name.lower()} would buy more than the budget allows; it lost "
                f"{pct(lb)} of its impressions to budget.")}
        if rank_bound:
            return {"lever": "target", "sentence": (
                f"The target is the lever. At this target it passes on the {pct(lr)} it loses to rank; a looser "
                "target (a higher target CPA, or a lower target ROAS) buys more of them at a higher cost each, and "
                "a better quality score makes them cheaper.")}
    elif b in ("MANUAL_CPC", "ENHANCED_CPC"):
        if rank_bound:
            return {"lever": "bids", "sentence": (
                f"Bids are the lever. It lost {pct(lr)} to rank: raise bids on the keywords that convert under the "
                "goal, and lift quality score where it is low.")}
        if budget_bound:
            return {"lever": "budget", "sentence": (
                f"Budget is the lever, or lower bids that stretch the same budget over more clicks; it lost "
                f"{pct(lb)} to budget.")}
    elif b == "TARGET_IMPRESSION_SHARE":
        if budget_bound:
            return {"lever": "budget", "sentence": f"Budget is the lever; it lost {pct(lb)} to budget."}
        if rank_bound:
            return {"lever": "bids", "sentence": (
                f"The maximum CPC bid limit is the lever: it caps the bids the strategy may place, and it lost "
                f"{pct(lr)} to rank.")}
    elif b in ("TARGET_SPEND", "MAXIMIZE_CLICKS"):
        if budget_bound:
            return {"lever": "budget", "sentence": (
                f"Budget is the lever. Maximize clicks spends what it is given; it lost {pct(lb)} to budget.")}
        if rank_bound:
            return {"lever": "bids", "sentence": (
                f"The maximum CPC bid limit, when one is set, and quality score are the levers; it lost {pct(lr)} "
                "to rank.")}
    if budget_bound or rank_bound:
        return {"lever": "budget" if budget_bound else "quality", "sentence": (
            f"It lost {pct(lb)} to budget and {pct(lr)} to rank under {name.lower()}.")}
    return {"lever": "none", "sentence": (
        f"Neither budget nor rank holds it back much: {pct(lb)} lost to budget, {pct(lr)} to rank.")}


# ------------------------------------------------------------------ reach

def missed(c: dict) -> dict | None:
    """The impressions Google estimates this campaign was eligible for and
    did not get, split by cause. Impressions only: clicks and conversions
    from auctions you lost are not the clicks and conversions of the ones
    you won, so they are not estimated here."""
    share, imps = _f(c.get("is_share")), _f(c.get("impressions"))
    if not share or not imps:
        return None
    eligible = imps / share
    lb, lr = _f(c.get("lost_budget")), _f(c.get("lost_rank"))
    # Round 178: a loss to rank that was not read (Microsoft's column is not
    # collected yet) is unknown, never zero.
    return {"eligible": round(eligible), "won": round(imps),
            "lost_budget": round(eligible * lb) if lb is not None else None,
            "lost_rank": round(eligible * lr) if lr is not None else None, "censored": share in CENSORED}


def reach(campaigns: list) -> dict:
    """The account's search reach: each rate weighed by the impressions each
    campaign was eligible for (the only way shares add up)."""
    elig = won = lb = lr = top = abs_top = 0.0
    top_w = abs_w = top_imp = abs_imp = 0.0
    n, censored, rank_known, budget_known = 0, False, True, True
    for c in campaigns or []:
        m = missed(c)
        if not m:
            continue
        n += 1
        censored = censored or m["censored"]
        e = imps = 0.0
        e, imps = m["eligible"], m["won"]
        elig += e
        won += imps
        if _f(c.get("lost_budget")) is None:
            budget_known = False
        lb += e * (_f(c.get("lost_budget")) or 0.0)
        if _f(c.get("lost_rank")) is None:
            rank_known = False
        lr += e * (_f(c.get("lost_rank")) or 0.0)
        if _f(c.get("top_is")) is not None:
            top += e * _f(c.get("top_is"))
            top_w += e
        if _f(c.get("abs_top_is")) is not None:
            abs_top += e * _f(c.get("abs_top_is"))
            abs_w += e
        if _f(c.get("top_pct")) is not None:
            top_imp += imps * _f(c.get("top_pct"))
        if _f(c.get("abs_top_pct")) is not None:
            abs_imp += imps * _f(c.get("abs_top_pct"))
    if not elig:
        return {"state": "unavailable", "campaigns": 0}
    return {"state": "complete", "campaigns": n, "censored": censored, "eligible": round(elig), "won": round(won),
            "share": won / elig, "lost_budget": lb / elig if budget_known else None,
            "lost_rank": lr / elig if rank_known else None,
            "missed_budget": round(lb) if budget_known else None, "missed_rank": round(lr) if rank_known else None,
            "top": (top / top_w) if top_w else None, "abs_top": (abs_top / abs_w) if abs_w else None,
            "top_pct": (top_imp / won) if won else None, "abs_top_pct": (abs_imp / won) if won else None}


# ------------------------------------------------------------------ budget boost

def goal_for(c: dict, profile_cpa=None, account_cpa=None) -> dict | None:
    """The cost per conversion a step is judged against, and where it came
    from: the campaign's own target, the business context's, or the
    account's own last 30 days."""
    for basis, v in (("the campaign's target CPA", c.get("target_cpa")),
                     ("the target CPA in the business context", profile_cpa),
                     ("the account's own cost per conversion", account_cpa)):
        v = _f(v)
        if v and v > 0:
            return {"cpa": round(v, 2), "basis": basis}
    return None


def _days(sim) -> int:
    try:
        a = dt.date.fromisoformat(str(sim.get("start"))[:10])
        b = dt.date.fromisoformat(str(sim.get("end"))[:10])
        return max(1, (b - a).days + 1)
    except (TypeError, ValueError):
        return 7


def boost(c: dict, sim: dict | None, goal: dict | None, *, won: dict | None = None, currency: str = "") -> dict:
    """Each budget step Google simulated for this campaign, judged by what
    its extra conversions cost. `won` is the CRM's read of this campaign's
    mature people ({"rate", "decided"}), when there is one."""
    current = _f(c.get("budget_daily"))
    if sim is None and c.get("ms_suggestion"):
        return ms_suggestion(c, currency)
    pts = [p for p in (sim or {}).get("points") or [] if _f(p.get("budget")) is not None]
    if not pts or len(pts) < 2 or current is None:
        return {"state": "no_simulation", "current": current,
                "why": ("Google returned no budget simulation for this campaign. It publishes one only for some "
                        "campaigns and bid strategies with enough recent history.")}
    days = _days(sim)
    base = min(pts, key=lambda p: (abs(p["budget"] - current), p["budget"]))
    rate = _f((won or {}).get("rate"))
    decided = int((won or {}).get("decided") or 0)
    steps, prev = [], base
    for p in pts:
        if p["budget"] <= base["budget"]:
            continue
        d_cost, d_conv = p["cost"] - base["cost"], p["conversions"] - base["conversions"]
        s_cost, s_conv = p["cost"] - prev["cost"], p["conversions"] - prev["conversions"]
        marginal = round(d_cost / d_conv, 2) if d_conv > 0 else None
        step_marginal = round(s_cost / s_conv, 2) if s_conv > 0 else None
        steps.append({
            "budget": p["budget"], "extra_daily": round(p["budget"] - current, 2),
            "extra_cost_30": round(d_cost / days * 30, 2), "extra_conv_30": round(d_conv / days * 30, 1),
            "extra_clicks_30": round((p["clicks"] - base["clicks"]) / days * 30),
            "extra_impr_30": round((p["impressions"] - base["impressions"]) / days * 30),
            "marginal": marginal, "step_marginal": step_marginal,
            "within": bool(goal and marginal is not None and marginal <= goal["cpa"]),
            "per_won": round(marginal / rate, 2) if marginal and rate and decided >= 15 else None})
        prev = p
    within = [s for s in steps if s["within"]]
    rec = within[-1] if within else None
    return {"state": "simulated", "start": sim.get("start"), "end": sim.get("end"), "days": days,
            "current": current, "base": base["budget"], "steps": steps, "recommended": rec, "goal": goal,
            "won": ({"rate": rate, "decided": decided} if rate is not None else None),
            "sentence": boost_sentence(c, steps, rec, goal, currency)}


def ms_suggestion(c: dict, currency: str = "") -> dict:
    """Round 179: Microsoft's suggested budget for a campaign (Ad Insight).
    It estimates clicks and impressions a week, not conversions, so it is
    said as Microsoft's estimate and never turned into a cost per extra
    conversion."""
    s = c.get("ms_suggestion") or {}
    if c.get("budget_shared") is None:
        return {"state": "no_simulation", "current": _f(c.get("budget_daily")),
                "why": "Whether this campaign shares its budget was not read, so Microsoft's suggestion is not shown."}
    if s.get("shared") or c.get("budget_shared"):
        return {"state": "no_simulation", "current": _f(c.get("budget_daily")),
                "why": "This campaign shares its budget with others, so Microsoft's suggestion for the campaign "
                       "alone is not shown; change the shared budget instead."}
    rec, now = _f(s.get("recommended")), _f(s.get("current"))
    if now is None:
        now = _f(c.get("budget_daily"))
    if rec is None or (now is not None and rec <= now):
        return {"state": "no_simulation", "current": now, "why": "Microsoft suggests no higher budget for this campaign."}
    m = lambda v: money(v, currency)  # noqa: E731
    extra = []
    if _f(s.get("more_clicks")):
        extra.append(f"about {_f(s['more_clicks']):,.0f} more clicks")
    if _f(s.get("more_impressions")):
        extra.append(f"{_f(s['more_impressions']):,.0f} more impressions")
    tail = (" for " + " and ".join(extra) + " a week, by Microsoft's estimate") if extra else ""
    now_txt = f" (now {m(now)})" if now is not None else ""
    return {"state": "suggested", "current": now, "recommended": None, "suggested": rec,
            "sentence": f"Microsoft suggests {m(rec)} a day{now_txt}{tail}. It estimates clicks, not conversions, so "
                        "check the cost per conversion above before raising it."}


def boost_sentence(c: dict, steps: list, rec: dict | None, goal: dict | None, currency: str = "") -> str:
    m = lambda v: money(v, currency)  # noqa: E731
    if not steps:
        return "Google's simulation has no budget above the current one for this campaign."
    if rec:
        return (f"Google's budget simulation: {m(rec['extra_daily'])} more a day buys about "
                f"{rec['extra_conv_30']:,.1f} more conversions in 30 days, each extra one costing about "
                f"{m(rec['marginal'])}, at or under {goal['basis']} ({m(goal['cpa'])}).")
    first = steps[0]
    if goal and first.get("marginal") is not None:
        return (f"Google's budget simulation shows no step at or under {goal['basis']} ({m(goal['cpa'])}): the "
                f"first {m(first['extra_daily'])} a day would cost about {m(first['marginal'])} per extra "
                "conversion.")
    return "Google's budget simulation shows no extra conversions from more budget here."


# ------------------------------------------------------------------ quality score

def _band_shares(rows, part: str, weight: str = "impressions") -> dict:
    tot = {b: 0.0 for b in BANDS}
    for r in rows:
        b = str(r.get(part) or "").upper()
        if b in tot:
            tot[b] += _f(r.get(weight)) or 0.0
    s = sum(tot.values())
    return {b: (v / s if s else None) for b, v in tot.items()} | {"weight": s}


def quality(keywords: list | None, history: list | None, ad_groups: dict | None) -> dict:
    """Quality score weighed by impressions: the account, its campaigns and
    ad groups, the three parts, the distribution, and its weekly history."""
    if keywords is None:
        return {"state": "unavailable"}
    live = [k for k in keywords if (_f(k.get("impressions")) or 0) > 0]
    scored = [k for k in live if _f(k.get("qs")) is not None]
    imp = sum(k["impressions"] for k in scored)
    out = {"state": "complete" if scored else "no_scores", "keywords": len(scored),
           "unscored": len(live) - len(scored),
           "unscored_share": (1 - imp / sum(k["impressions"] for k in live)) if live and imp else None,
           "weighted": (sum(k["qs"] * k["impressions"] for k in scored) / imp) if imp else None}
    hist = {n: {"impressions": 0.0, "keywords": 0} for n in range(1, 11)}
    for k in scored:
        n = int(max(1, min(10, round(k["qs"]))))
        hist[n]["impressions"] += k["impressions"]
        hist[n]["keywords"] += 1
    out["histogram"] = [{"qs": n, "impressions": round(v["impressions"]), "keywords": v["keywords"],
                         "share": (v["impressions"] / imp) if imp else None} for n, v in hist.items()]
    out["low_share"] = (sum(v["impressions"] for n, v in hist.items() if n <= 4) / imp) if imp else None
    out["parts"] = {p: _band_shares(scored, p) for p, _l in PARTS}
    groups = {}
    for k in scored:
        g = groups.setdefault(k.get("ad_group_id"), {"rows": [], "cost": 0.0, "conversions": 0.0})
        g["rows"].append(k)
        g["cost"] += _f(k.get("cost")) or 0.0
        g["conversions"] += _f(k.get("conversions")) or 0.0
    ranked = []
    for gid, g in groups.items():
        w = sum(r["impressions"] for r in g["rows"])
        wqs = sum(r["qs"] * r["impressions"] for r in g["rows"]) / w if w else None
        parts = {p: _band_shares(g["rows"], p) for p, _l in PARTS}
        worst = max(PARTS, key=lambda pl: parts[pl[0]].get("BELOW_AVERAGE") or 0)
        info = (ad_groups or {}).get(gid) or {}
        ranked.append({"ad_group_id": gid, "ad_group": info.get("name") or gid, "campaign_id": info.get("campaign_id") or "",
                       "campaign": info.get("campaign") or "", "weighted": wqs, "impressions": round(w),
                       "cost": round(g["cost"], 2), "conversions": round(g["conversions"], 2),
                       "worst": worst[1] if (parts[worst[0]].get("BELOW_AVERAGE") or 0) > 0 else "",
                       "worst_share": parts[worst[0]].get("BELOW_AVERAGE"),
                       "priority": round(g["cost"] * max(0.0, 7 - (wqs or 7)), 2)})
    ranked.sort(key=lambda r: (-r["priority"], -(r["cost"] or 0)))
    out["ad_groups"] = [r for r in ranked if r["priority"] > 0][:25]
    by_c = {}
    for k in scored:
        c = by_c.setdefault(k.get("campaign_id"), {"rows": []})
        c["rows"].append(k)
    out["campaigns"] = []
    for cid, c in by_c.items():
        w = sum(r["impressions"] for r in c["rows"])
        out["campaigns"].append({"campaign_id": cid, "weighted": (sum(r["qs"] * r["impressions"] for r in c["rows"]) / w)
                                 if w else None, "keywords": len(c["rows"]), "impressions": round(w),
                                 "below": {p: _band_shares(c["rows"], p).get("BELOW_AVERAGE") for p, _l in PARTS}})
    out["campaigns"].sort(key=lambda r: -r["impressions"])
    out["history"] = history_series(history)
    return out


def history_series(rows: list | None) -> dict:
    """Weekly quality score weighed by impressions, from Google's own
    historical metric (what the score was that week, not today's)."""
    if rows is None:
        return {"state": "unavailable", "weeks": []}
    weeks = {}
    for r in rows:
        w = str(r.get("week") or "")[:10]
        if not w:
            continue
        slot = weeks.setdefault(w, {"num": 0.0, "den": 0.0, "rows": []})
        slot["rows"].append(r)
        q, i = _f(r.get("qs")), _f(r.get("impressions")) or 0.0
        if q is not None and i:
            slot["num"] += q * i
            slot["den"] += i
    series = []
    for w in sorted(weeks):
        s = weeks[w]
        series.append({"week": w, "weighted": (s["num"] / s["den"]) if s["den"] else None,
                       "impressions": round(s["den"]),
                       "below": {p: _band_shares(s["rows"], p).get("BELOW_AVERAGE") for p, _l in PARTS}})
    return {"state": "complete" if series else "empty", "weeks": series}


# ------------------------------------------------------------------ ad tests

def _z(p1, n1, p2, n2):
    pool = (p1 * n1 + p2 * n2) / (n1 + n2)
    se = math.sqrt(pool * (1 - pool) * (1 / n1 + 1 / n2)) if 0 < pool < 1 else 0
    return ((p1 - p2) / se) if se else 0.0


def _cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def ad_tests(ads: list | None, *, min_impr: float = 1000, min_conv: float = 30, confidence: float = 0.95) -> dict:
    """Within each search ad group with two or more enabled responsive ads,
    each ad against the group's best one: conversions per impression when the
    group has enough conversions, else click through rate. A loser is worse
    at the confidence asked. Google rotates ads toward the ones it expects to
    do better, so this is an observed gap, not a randomized split."""
    if ads is None:
        return {"state": "unavailable", "groups": 0, "losers": []}
    groups = {}
    for a in ads:
        if str(a.get("type") or "") != "RESPONSIVE_SEARCH_AD":
            continue
        groups.setdefault(a.get("ad_group_id"), []).append(a)
    losers, tested = [], 0
    for gid, rows in groups.items():
        eligible = [a for a in rows if (_f(a.get("impressions")) or 0) >= min_impr]
        if len(eligible) < 2:
            continue
        tested += 1
        conv = sum(_f(a.get("conversions")) or 0 for a in eligible)
        metric = "conversions per impression" if conv >= min_conv else "click through rate"
        num = "conversions" if conv >= min_conv else "clicks"

        def rate(a):
            return (_f(a.get(num)) or 0) / a["impressions"]
        best = max(eligible, key=rate)
        for a in eligible:
            if a is best:
                continue
            p1, p2 = rate(best), rate(a)
            z = _z(p1, best["impressions"], p2, a["impressions"])
            p = 2 * (1 - _cdf(abs(z)))
            if p2 < p1 and p < 1 - confidence:
                losers.append({"ad_id": a.get("id"), "ad_group_id": gid, "campaign_id": a.get("campaign_id"),
                               "metric": metric, "rate": p2, "best_rate": p1, "best_ad": best.get("id"),
                               "confidence": 1 - p, "impressions": a["impressions"], "cost": _f(a.get("cost")) or 0.0})
    return {"state": "complete", "groups": tested, "losers": losers}


# ------------------------------------------------------------------ negatives

def blocks(neg_text: str, neg_match: str, query: str) -> bool:
    """Whether a negative keyword stops this query: exact is the same words
    in the same order, phrase the words together in order inside it, broad
    every word anywhere in it. Negatives take no close variants."""
    n, q = neg_text.lower().split(), query.lower().split()
    if not n or not q:
        return False
    m = str(neg_match or "").upper()
    if m == "EXACT":
        return n == q
    if m == "PHRASE":
        return any(q[i:i + len(n)] == n for i in range(len(q) - len(n) + 1))
    return set(n) <= set(q)
