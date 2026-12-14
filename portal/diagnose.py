"""Why a cost moved: the creative, the audience, the landing page or the offer
(round 111).

Jefe's issues list: "You should be able to look at an ad and say: the
creative is the problem, or the offer is the problem, or the audience is the
problem, or the landing page/lead flow is the problem." And: "CPL increased
because Creative A's CTR dropped 24%."

Cost per result factors exactly into three platform ratios:

    cost per result = (spend / impressions) / (clicks / impressions) / (results / clicks)
                    = CPM / 1000 / CTR / conversion rate

so the change in cost per result between two periods splits exactly, in log
terms, into the change in CPM (the auction and the audience), the change in
click rate (the creative) and the change in results per click (the landing
page and the lead flow). When the CRM says how many results qualified, a
fourth factor, qualified per result, carries the offer and lead quality.
Shares are of the log change, so they add to 100% and say which part moved
cost the most. It is arithmetic on the platform's own numbers, not causal
proof, and every sentence says so where it matters.

Also here: the fatigue rule from the status gate doctrine (trailing 7 day
frequency over 2.5 and CTR down 15%, routed to a fresh variant rather than a
cut), plus a plain alarm for frequencies no audience should see.
"""
from __future__ import annotations

import math

FACTORS = (
    ("cpm", "CPM", "the audience and the auction"),
    ("ctr", "click rate", "the creative"),
    ("cvr", "results per click", "the landing page and lead flow"),
    ("qual", "qualified per result", "the offer and lead quality"),
)
MIN_RESULTS = 5


def _f(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def ratios(m: dict) -> dict | None:
    spend, imp = _f(m.get("spend")), _f(m.get("impressions"))
    clicks, res = _f(m.get("clicks")), _f(m.get("results"))
    if not spend or not imp or not clicks or not res:
        return None
    out = {"cpr": spend / res, "cpm": spend / imp * 1000, "ctr": clicks / imp,
           "cvr": res / clicks}
    q = _f(m.get("qualified"))
    if q:
        out["qual"] = q / res
    return out


def decompose(cur: dict, pri: dict) -> dict:
    """cur/pri: {spend, impressions, clicks, results, qualified?}."""
    rc, rp = ratios(cur or {}), ratios(pri or {})
    if not rc or not rp:
        return {"state": "unavailable",
                "reason": "Spend, impressions, clicks and results are all needed in both periods."}
    if (_f(cur.get("results")) or 0) < MIN_RESULTS or (_f(pri.get("results")) or 0) < MIN_RESULTS:
        return {"state": "too_few", "reason": f"Fewer than {MIN_RESULTS} results in a period; "
                "a split that small is noise."}
    total = math.log(rc["cpr"] / rp["cpr"])
    parts = []
    contrib = {
        "cpm": math.log(rc["cpm"] / rp["cpm"]),
        "ctr": -math.log(rc["ctr"] / rp["ctr"]),
        "cvr": -math.log(rc["cvr"] / rp["cvr"]),
    }
    if "qual" in rc and "qual" in rp:
        contrib["qual"] = -math.log(rc["qual"] / rp["qual"])
        total_q = total + contrib["qual"]
    else:
        total_q = total
    for key, label, owner in FACTORS:
        if key not in contrib:
            continue
        before = rp[key]
        now = rc[key]
        parts.append({"factor": key, "label": label, "owner": owner,
                      "change_pct": (now / before - 1) * 100,
                      "contribution": contrib[key]})
    moved = abs(total_q) > 1e-9
    for p in parts:
        p["share_pct"] = (p["contribution"] / total_q * 100) if moved else 0.0
    cost_key = "cost per qualified result" if "qual" in contrib else "cost per result"
    change = (math.exp(total_q) - 1) * 100
    lead = max(parts, key=lambda p: p["contribution"] if change > 0 else -p["contribution"])
    return {"state": "complete", "cost_label": cost_key, "change_pct": change,
            "parts": parts, "lead": lead["factor"], "owner": lead["owner"],
            "sentence": sentence(cost_key, change, parts, lead)}


CAVEAT = "Where the cost moved, not proof of cause."


def _move(p: dict) -> str:
    """One component's own movement, in plain words."""
    c = p["change_pct"]
    if abs(c) < 5:
        return f"{p['label']} held"
    if p["factor"] in ("ctr", "cvr", "qual"):
        verb = "improved" if c > 0 else "fell"
    else:
        verb = "rose" if c > 0 else "fell"
    return f"{p['label']} {verb} {abs(c):.0f}%"


def sentence(cost_key: str, change: float, parts: list, lead: dict) -> str:
    """Round 112 (Codex R13). The net change first, then each component that
    moved with its own direction, and any that pulled the other way named
    as an offset. No share is capped or hidden: the signed log shares stay
    in `parts` for the detailed view, and they can pass 100% when components
    offset each other. The caveat is part of the sentence, so no table can
    drop it."""
    moved = [p for p in sorted(parts, key=lambda p: -abs(p["contribution"]))
             if abs(p["change_pct"]) >= 5]
    if abs(change) < 2:
        if len(moved) >= 2:
            return (f"{cost_key.capitalize()} held within 2%, but "
                    + " and ".join(_move(p) for p in moved[:2])
                    + ", offsetting each other. " + CAVEAT)
        return f"{cost_key.capitalize()} held within 2%; nothing moved it enough to name."
    direction = "rose" if change > 0 else "fell"
    out = f"{cost_key.capitalize()} {direction} {abs(change):.0f}%."
    pushing = [p for p in moved if (p["contribution"] > 0) == (change > 0)]
    against = [p for p in moved if (p["contribution"] > 0) != (change > 0)]
    if pushing:
        out += " " + "; ".join(f"{_move(p)} ({p['owner']})" for p in pushing[:2]) + "."
    if against:
        out += (" " + "; ".join(f"{_move(p)} ({p['owner']})" for p in against[:2])
                + (", offsetting part of it." if change > 0 else ", working against it."))
    still = [p for p in parts if abs(p["change_pct"]) < 5]
    if still and len(parts) <= 4:
        out += " " + ", ".join(p["label"] for p in still).capitalize() + " held."
    return out + " " + CAVEAT


def fatigue(frequency, window_days: int, ctr_now=None, ctr_prior=None,
            name: str = "") -> dict:
    """The doctrine's FATIGUE test on a TRUE trailing 7 day frequency.

    Round 112 (Codex R10). Frequency over a longer window cannot be divided
    into a weekly figure: reach does not add across weeks (four different
    groups of 100 each shown an ad 3 times in its own week have a 28 day
    frequency of 3, not 0.75 a week). So this reads only a 7 day frequency;
    any other window is 'unknown' and the caller fetches the real one.

    Warm audiences (retargeting, remarketing, non buyers) are small and run
    hotter by design, so they get their own thresholds instead of the
    prospecting line. Frequency is an average: it never says each person saw
    it that many times."""
    f = _f(frequency)
    if f is None or not window_days:
        return {"state": "unknown", "label": ""}
    if int(window_days) != 7:
        return {"state": "unknown", "label": "",
                "why": f"Fatigue reads the trailing 7 day frequency. This window is {int(window_days)} "
                       f"days, and reach does not add across weeks, so no weekly figure is derived from it."}
    warm = any(w in (name or "").lower() for w in ("retarget", "remarket", "warm", "non buyer",
                                                    "nonbuyer", "non-buyer"))
    line, alarm = (6.0, 20.0) if warm else (2.5, 10.0)
    audience = "a warm audience" if warm else "a prospecting audience"
    ctr_drop = None
    c1, c0 = _f(ctr_now), _f(ctr_prior)
    if c1 is not None and c0:
        ctr_drop = (c0 - c1) / c0
    if f >= alarm:
        return {"state": "alarm", "label": f"Average frequency {f:.1f} in 7 days",
                "why": f"Far past the {line:g} a week line for {audience}; cap frequency or rotate the "
                       f"creative. An average hides the people who saw it far more often."}
    if f > line and ctr_drop is not None and ctr_drop >= 0.15:
        return {"state": "fatigue", "label": "Fatigue",
                "why": f"Average {f:.1f} views a week for {audience} and click rate down "
                       f"{ctr_drop * 100:.0f}%; route to a fresh variant rather than a cut."}
    if f > line:
        return {"state": "watch", "label": "Watch frequency",
                "why": f"Average {f:.1f} views a week for {audience} (line {line:g}); fatigue also "
                       f"needs click rate down 15%."}
    return {"state": "ok", "label": ""}
