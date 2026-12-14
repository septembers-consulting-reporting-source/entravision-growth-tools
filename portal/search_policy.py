"""One decision rule for search terms (round 142, from Codex's reviews of
rounds 141 and 142).

The account audit's K02, the search term analyser (loop_search), grouped
review and the negative editor all read the same decision record from here,
over the same dates, with the same goal and the same delay, so they can never
disagree about a term.

  window     30 days that end at the account's yesterday minus the
             conversion delay, so conversions that have not had time to
             arrive are never read as none. Spend after the end is "too
             recent to judge".
  goal       the client's chosen goal for the counted outcome: a campaign's
             own target when it bids on conversions, else the target in the
             business context. The account's own cost per conversion is a
             comparison, never the goal. No goal: Data needed.
  verdicts   review  zero conversions and spend at least `review` times the
                     goal: "Review inefficient spend" (never "waste")
             watch   zero conversions and at least `watch` times: quiet,
                     never in a queue
             data    something the verdict needs is missing, said by name
             none    converting, or under the watch line
  fit        a separate fact: a term with one of the client's protected
             words (for Example Nonprofit: government, lifeline, free) is flagged;
             a protected word never becomes a negative suggestion by itself
  delay      set by a person, or learned and promoted after its backtest
             (ads_store's delay record); nothing else certifies a verdict

Conversions stay fractional: 0.2 is not zero. The chance that a term
converting exactly at goal still shows no conversion at this spend (e to the
minus k) is a methodology note, never a probability of waste. Nothing here
reads or writes an account.
"""
from __future__ import annotations

import datetime as dt
import math
import re

VERSION = "search-policy-2026-09-29.1"
WINDOW_DAYS = 30
REVIEW = 3.0
WATCH = 2.0
MAX_DELAY = 90
VERDICT_LABEL = {"review": "Review inefficient spend", "watch": "Watch", "data": "Data needed", "none": ""}
_WORD = re.compile(r"[a-z0-9']+")


def _f(v):
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def window(today: dt.date, delay_days) -> dict | None:
    """The mature window: end = yesterday minus the delay, 30 days long.
    None when no delay is established."""
    d = _f(delay_days)
    if d is None or d < 0 or d > MAX_DELAY:
        return None
    end = today - dt.timedelta(days=1 + int(math.ceil(d)))
    start = end - dt.timedelta(days=WINDOW_DAYS - 1)
    return {"start": start.isoformat(), "end": end.isoformat(), "days": WINDOW_DAYS, "delay_days": int(math.ceil(d))}


def delay(settings: dict | None, learned: dict | None) -> dict:
    """The delay a verdict may use, and where it came from: a person's, or
    the learned one once promoted. {days, source, by, at} or {days: None,
    source, why}."""
    held = (settings or {}).get("delay") or {}
    days = _f(held.get("days"))
    if days is not None and 0 <= days <= MAX_DELAY:
        return {"days": int(math.ceil(days)), "source": "set by a person", "by": held.get("by"), "at": held.get("at")}
    lr = learned or {}
    # The figure a person read and promoted, frozen: a later estimate is
    # shown beside it but changes nothing until promoted again.
    est = _f((lr.get("promoted") or {}).get("days"))
    if lr.get("promoted") and est is not None and 0 <= est <= MAX_DELAY:
        return {"days": int(math.ceil(est)), "source": "learned from this account's own reads",
                "by": (lr.get("promoted") or {}).get("by"), "at": (lr.get("promoted") or {}).get("at")}
    why = ("The conversion delay is not established yet. Set it on the audit, or use the learned delay once its "
           "check has run.")
    return {"days": None, "source": "", "why": why}


# Round 217 (Microsoft M1, terms page slice 1): Microsoft reports no
# conversion lag, so nothing can be learned; a person's delay wins, else this.
MS_DEFAULT_DELAY = 7


def delay_ms(settings: dict | None) -> dict:
    """The delay Microsoft's mature search terms use: a person's, saved on
    the Microsoft audit, or MS_DEFAULT_DELAY. Never Google's learned delay
    (it belongs to another account and its counted actions)."""
    held = (settings or {}).get("delay") or {}
    days = _f(held.get("days"))
    if days is not None and 0 <= days <= MAX_DELAY:
        return {"days": int(math.ceil(days)), "source": "set by a person", "by": held.get("by"), "at": held.get("at")}
    return {"days": MS_DEFAULT_DELAY, "source": "the Microsoft default, since Microsoft reports no conversion lag",
            "default": True}


def goal(campaign: dict | None, profile_cpa=None) -> dict | None:
    """A compatible goal, or None. The account's own cost per conversion is
    never promoted to the goal."""
    c = campaign or {}
    t = _f(c.get("target_cpa"))
    if t and t > 0:
        return {"cpa": round(t, 2), "basis": "the campaign's target CPA"}
    p = _f(profile_cpa)
    if p and p > 0:
        return {"cpa": round(p, 2), "basis": "the target CPA in the business context"}
    return None


def words(value) -> list[str]:
    """A client's protected words, cleaned: lower case, one per entry."""
    if isinstance(value, str):
        value = re.split(r"[,\n]", value)
    out = []
    for w in value or []:
        w = " ".join(str(w or "").lower().split())[:40]
        if w and w not in out:
            out.append(w)
    return out[:50]


def protected(term: str, protected_words) -> list[str]:
    """The protected words (or phrases) a term contains, as whole words."""
    toks = " " + " ".join(_WORD.findall(str(term or "").lower())) + " "
    return [w for w in words(protected_words) if f" {' '.join(_WORD.findall(w))} " in toks]


def params(settings: dict | None) -> dict:
    """Per client multiples and minimum spend (the K02 check's settings)."""
    p = ((settings or {}).get("params") or {}).get("K02") or {}
    review = _f(p.get("mult")) or REVIEW
    watch = _f(p.get("watch")) or WATCH
    return {"review": review, "watch": min(watch, review), "min_spend": _f(p.get("min_spend")) or 0.0}


def worth_following(cost, conversions, goal_cpa, policy: dict | None) -> bool:
    """Round 998 (connectors review O7): with no fresh audit decision, a term
    or keyword that spent with no conversion opens a new follow up only past
    the client's review line: at least its minimum spend and at least the
    review multiple of a goal cost per conversion. No goal, no new follow up:
    spend alone is not a reason. Follow ups already open are read as before."""
    c, v, g = _f(cost), _f(conversions), _f(goal_cpa)
    pol = policy or {}
    if c is None or v is None or v != 0 or c <= 0:
        return False
    if c < (_f(pol.get("min_spend")) or 0.0):
        return False
    if not g or g <= 0:
        return False
    return c / g >= (_f(pol.get("review")) or REVIEW)


PURCHASE_CATEGORIES = {"PURCHASE", "STORE_SALE", "SUBSCRIBE_PAID"}
LEAD_CATEGORIES = {"SUBMIT_LEAD_FORM", "QUALIFIED_LEAD", "CONVERTED_LEAD", "IMPORTED_LEAD", "SIGNUP", "CONTACT",
                   "BOOK_APPOINTMENT", "REQUEST_QUOTE", "PHONE_CALL_LEAD"}
VALUE_BIDDING = {"MAXIMIZE_CONVERSION_VALUE", "TARGET_ROAS"}


def counted(actions) -> list:
    """The actions the Conversions column counts (primary, included)."""
    return [a for a in actions or [] if a.get("primary") and a.get("include")]


def outcome(actions) -> dict:
    """What a conversion means on this account, fixed on every decision:
    the counted actions by id, their categories and counting, and a version
    that changes when any of those do (Codex, round 142 remaining 1)."""
    acts = sorted(({"id": str(a.get("id") or ""), "category": str(a.get("category") or ""),
                    "counting": str(a.get("counting_type") or "")} for a in counted(actions)), key=lambda a: a["id"])
    import hashlib
    return {"actions": acts, "version": hashlib.sha256(repr(acts).encode()).hexdigest()[:12]}


def compatibility(campaign: dict | None, actions, goal_level, customer_goals=None) -> str:
    """Why a cost per conversion goal cannot judge this campaign's terms, or
    "". `goal_level` is the campaign's conversion goal setting as read
    (CUSTOMER uses the account's goals, CAMPAIGN its own), or None unread."""
    c = campaign or {}
    if goal_level not in ("CUSTOMER", "CAMPAIGN"):
        return "This campaign's conversion goal settings could not be read, so no goal is judged against it."
    if goal_level == "CAMPAIGN":
        return ("This campaign bids on its own conversion goals, which may not be the conversions counted here, so "
                "its terms are not judged against a cost per conversion.")
    if actions is None or not counted(actions):
        return "The counted conversion actions could not be established, so no goal is judged against them."
    if customer_goals is None or any(customer_goals.get(str(a.get("category") or "") + "|" + str(a.get("origin") or "")) is not True for a in counted(actions)):
        return "The account-default goals do not confirm this counted outcome. Read the eligible conversion goals before judging terms."
    if str(c.get("bidding") or "") in VALUE_BIDDING:
        return "This campaign bids on conversion value, so a cost per conversion goal does not fit it."
    cats = {str(a.get("category") or "") for a in counted(actions)}
    if cats & PURCHASE_CATEGORIES and cats & LEAD_CATEGORIES:
        return ("This account counts leads and purchases in the same Conversions column, so one cost per conversion "
                "goal does not fit either.")
    return ""


def decide(term: dict, *, goal_: dict | None, policy: dict, window_: dict | None, protected_words=None,
           coverage: str = "complete", incompatible: str = "") -> dict:
    """One term's decision record. `term`: {term, ad_group_id, campaign_id,
    cost, clicks, conversions}. `incompatible` is compatibility()'s reason,
    which makes the verdict Data needed whatever the numbers. Never raises."""
    cost = _f(term.get("cost"))
    conv = _f(term.get("conversions"))
    rec = {"term": str(term.get("term") or ""), "ad_group_id": str(term.get("ad_group_id") or ""),
           "campaign_id": str(term.get("campaign_id") or ""), "cost": cost, "clicks": _f(term.get("clicks")),
           "conversions": conv, "goal": goal_, "window": window_, "policy": VERSION,
           "multiple": None, "verdict": "none", "why": "", "fit": protected(term.get("term"), protected_words),
           "follow_key": f"{term.get('ad_group_id')}:{term.get('term')}"}
    if coverage != "complete":
        rec.update(verdict="data", why="The search terms were not read in full, so nothing is decided.")
        return rec
    if incompatible:
        rec.update(verdict="data", why=str(incompatible), incompatible=True)
        return rec
    if window_ is None:
        rec.update(verdict="data", why=delay(None, None)["why"])
        return rec
    if cost is None or conv is None:
        rec.update(verdict="data", why="Its spend or conversions could not be read.")
        return rec
    if conv > 0:
        return rec
    if goal_ is None:
        rec.update(verdict="data", why="No goal is set for this outcome: add a target CPA to the business context, "
                                       "or bid on one.")
        return rec
    k = cost / goal_["cpa"] if goal_["cpa"] else None
    rec["multiple"] = round(k, 2) if k is not None else None
    if k is None or cost < policy.get("min_spend", 0.0):
        return rec
    if k >= policy["review"]:
        rec.update(verdict="review", why=f"No conversions in the mature window at {k:.1f} times the goal.")
    elif k >= policy["watch"]:
        rec.update(verdict="watch", why=f"No conversions yet at {k:.1f} times the goal; below the review line of "
                                        f"{policy['review']:g} times.")
    return rec


def zero_chance(multiple) -> float | None:
    """For the methodology note only: under a simple model where the term
    converts exactly at goal, the chance it still shows none at this spend."""
    k = _f(multiple)
    return None if k is None or k < 0 else math.exp(-k)


def themes(records: list, protected_words=None, min_terms: int = 2) -> list:
    """Shared words among an ad group's review and watch terms, as suggested
    themes. Each theme lists every term in `records` containing it,
    converting ones included, with spend counted once. A theme on a protected
    word is never offered as a negative."""
    flagged = [r for r in records if r.get("verdict") in ("review", "watch")]
    counts = {}
    for r in flagged:
        toks = _WORD.findall(r["term"].lower())
        grams = set(toks) | {" ".join(toks[i:i + 2]) for i in range(len(toks) - 1)}
        for g in grams:
            if len(g) >= 3:
                counts[g] = counts.get(g, 0) + 1
    prot = words(protected_words)
    out = []
    for g, n in counts.items():
        if n < min_terms:
            continue
        members = [r for r in records if f" {g} " in " " + " ".join(_WORD.findall(r["term"].lower())) + " "]
        spend = round(sum(_f(r.get("cost")) or 0.0 for r in members), 2)
        values = [_f(r.get("conversions")) for r in members]
        # Keep measurement precision; display rounding must not decide eligibility.
        conv = sum(values) if all(v is not None and v >= 0 for v in values) else None
        out.append({"words": g, "terms": len(members), "flagged": n, "spend": spend, "conversions": conv,
                    "protected": any(g == p or f" {p} " in f" {g} " for p in prot),
                    "negative_ok": conv == 0 and not any(g == p or f" {p} " in f" {g} " for p in prot),
                    "members": [r["term"] for r in members][:40]})
    out.sort(key=lambda t: (-t["flagged"], -t["spend"]))
    # A two word theme repeats its one word parts: keep the more specific.
    kept = []
    for t in out:
        if any(t["words"] in k["words"].split() and k["flagged"] == t["flagged"] for k in kept if " " in k["words"]):
            continue
        kept.append(t)
    return kept[:12]
