"""The rules bank: Jefe's Google Ads methodology as deterministic checks
(round 111).

Source: his "Google Ads Optimization Rules & Methodologies" doc and the
Flores Mendez Law optimization playbook. The brain has three banks, read in
this order on every run: these RULES (fixed, versioned, never learned), the
client's FINDINGS (portal/findings.py, learned per account, never allowed to
change a gate) and the change log EVENTS (portal/change_drafts.py).

Each rule is code, not a prompt, so the same account always gets the same
verdict and every verdict carries the numbers it was reached from. A rule
that lacks the data it needs says data_needed; it never passes by default.

Input shapes (built by read_account() from live Google Ads reads):

  months:   [{campaign_id, campaign, channel, month 'YYYY-MM', cost, conversions,
              clicks, impressions, is_share, budget_lost, rank_lost, top_is,
              abs_top_is, budget_daily}]
  keywords: [{keyword, match_type, campaign, ad_group, cost, conversions, clicks}]
  exclusions: {campaign_id: True when a negative audience list is attached}
  profile:  the business profile (target_cpa, budget_can_grow, brand_terms)
"""
from __future__ import annotations

import datetime as dt

VERSION = "rules-2026-09-24.2"
# Round 140 (Codex's R139-C02, carried to these reads): Google returns at most
# PAGE rows per search page and the caller reads one page, so a read that
# fills it may be missing rows. Such a read is withheld (None) and named
# ROW_LIMIT: a rule never judges part of a list.
PAGE = 10000
ROW_LIMIT = "RowLimitReached"

RULES = {
    "M1": "Every audit starts with a 3 month macro review at monthly grain.",
    "M2": "Costs up while conversions fall usually means more competition; rule out structural edits in change history first, then confirm with competitive metrics.",
    "M3": "Search impression share is the primary indicator of reach.",
    "M4": "Top of page rates improving while impression share falls points to a budget constraint, when share is also being lost to budget.",
    "M5": "Do not trust the limited by budget label alone: low budget loss with low spend means something else is wrong.",
    "M6": "Rank loss doubling calls for an ad copy refresh (CTR, Quality Score).",
    "M7": "Share lost to rank while CPCs climb means competitors are outbidding; more budget helps only where budget also limits delivery, and the rank loss itself needs bids or ad quality.",
    "M8": "When the budget cannot grow: run only the peak conversion hours (with 100%+ bid adjustments where the bidding uses them; Smart Bidding ignores them), and check pacing constantly.",
    "K1": "Avoid keyword bloat: too many keywords thin the budget and raise cost per conversion.",
    "K2": "Judge a keyword on 3 months of conversions against the account's own cost per conversion; open its search terms and its CRM outcomes before cutting one that spent and never converted.",
    "X1": "Every campaign prioritizes new customers: existing customers are excluded from auctions.",
    "F1": "Winners and laggards are split into separate ad groups; the laggard group's target CPA is cut 50%.",
    "F2": "A keyword whose spend surges without conversions is paused (spend anomaly).",
}



# Bidding strategies that set bids per auction themselves and ignore ad
# schedule, device and location bid adjustments (Google's own documentation
# on bid adjustments and Smart Bidding).
SMART_BIDDING = {"TARGET_CPA", "TARGET_ROAS", "MAXIMIZE_CONVERSIONS",
                 "MAXIMIZE_CONVERSION_VALUE", "TARGET_IMPRESSION_SHARE"}

def _f(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _pct(v):
    return "unknown" if v is None else f"{v * 100:.0f}%"


def _money(v):
    return "unknown" if v is None else f"{v:,.2f}"


def _result(rid, status, scope, evidence, action=""):
    return {"id": rid, "rule": RULES.get(rid, ""), "status": status,
            "scope": scope, "evidence": evidence, "action": action,
            "version": VERSION}


def complete_months(months: list, today: dt.date) -> list[str]:
    """The last three complete months present in the data, oldest first."""
    this_month = today.strftime("%Y-%m")
    seen = sorted({m["month"] for m in months if m.get("month") and m["month"] < this_month})
    return seen[-3:]


def _sum(rows, key):
    vals = [_f(r.get(key)) for r in rows]
    vals = [v for v in vals if v is not None]
    return sum(vals) if vals else None


def _weighted(rows, key):
    """Impression share metrics are ratios; combine by impressions, never a
    plain mean of campaign rates."""
    num = den = 0.0
    for r in rows:
        v, w = _f(r.get(key)), _f(r.get("impressions"))
        if v is None or not w:
            continue
        num += v * w
        den += w
    return (num / den) if den else None


def evaluate(months: list, keywords: list | None, exclusions: dict | None,
             profile: dict | None, today: dt.date) -> list[dict]:
    profile = profile or {}
    out = []
    cm = complete_months(months, today)
    if len(cm) < 2:
        out.append(_result("M1", "data_needed", "account",
                           "Fewer than two complete months of campaign data were read.",
                           "Read again after the account has two full months."))
        return out + _keyword_rules(keywords, profile) + _exclusion_rule(months, exclusions)

    # M1: account macro review.
    by_month = {m: [r for r in months if r.get("month") == m] for m in cm}
    tot = {m: {"cost": _sum(rs, "cost"), "conv": _sum(rs, "conversions")} for m, rs in by_month.items()}
    trail = "; ".join(
        f"{m}: spend {_money(t['cost'])}, conversions {t['conv'] if t['conv'] is not None else 'unknown'}, "
        f"cost per conversion {_money((t['cost'] / t['conv']) if t['cost'] and t['conv'] else None)}"
        for m, t in tot.items())
    last, prev = cm[-1], cm[-2]
    cpa = lambda t: (t["cost"] / t["conv"]) if t["cost"] and t["conv"] else None  # noqa: E731
    c_last, c_prev = cpa(tot[last]), cpa(tot[prev])
    conv_drop = (tot[prev]["conv"] and tot[last]["conv"] is not None
                 and tot[last]["conv"] < tot[prev]["conv"] * 0.8)
    cpa_up = c_last and c_prev and c_last > c_prev * 1.2
    out.append(_result("M1", "flag" if (conv_drop or cpa_up) else "ok", "account", trail,
                       "Compare month over month before reading any week; the drop is real at this grain."
                       if (conv_drop or cpa_up) else ""))

    # Per campaign rules over the last two complete months.
    camps = {}
    for r in months:
        if r.get("month") in (prev, last):
            camps.setdefault(r.get("campaign_id") or r.get("campaign"), {})[r["month"]] = r
    for cid, pair in camps.items():
        a, b = pair.get(prev), pair.get(last)
        if not a or not b:
            continue
        name = b.get("campaign") or a.get("campaign") or str(cid)
        search = (b.get("channel") or "").upper() in ("SEARCH", "")
        cpc_a = (_f(a.get("cost")) / _f(a.get("clicks"))) if _f(a.get("clicks")) else None
        cpc_b = (_f(b.get("cost")) / _f(b.get("clicks"))) if _f(b.get("clicks")) else None
        conv_a, conv_b = _f(a.get("conversions")), _f(b.get("conversions"))
        cpa_a = (_f(a.get("cost")) / conv_a) if conv_a else None
        cpa_b = (_f(b.get("cost")) / conv_b) if conv_b else None
        if cpc_a and cpc_b and cpa_a and cpa_b and conv_a is not None and conv_b is not None \
                and cpc_b > cpc_a and cpa_b > cpa_a and conv_b < conv_a:
            out.append(_result("M2", "flag", name,
                               f"CPC {_money(cpc_a)} to {_money(cpc_b)}, cost per conversion "
                               f"{_money(cpa_a)} to {_money(cpa_b)}, conversions {conv_a:.0f} to {conv_b:.0f} ({prev} to {last}).",
                               "Check change history for keyword pauses or bid strategy changes first; "
                               "if none, confirm competition with impression share lost to rank."))
        if not search:
            continue
        is_a, is_b = _f(a.get("is_share")), _f(b.get("is_share"))
        if is_a is not None and is_b is not None and is_b < is_a - 0.10:
            out.append(_result("M3", "flag", name,
                               f"Search impression share {_pct(is_a)} to {_pct(is_b)} ({prev} to {last}).",
                               "Find out whether budget or rank took the share (M4 to M7)."))
        # Round 112 (Codex R12): one reconciled reading of budget per campaign.
        # Budget is limiting delivery only when the account says so (share
        # lost to budget) or spend runs at the cap; every budget sentence
        # below checks this same fact, so M5 and M7 can never disagree.
        bl_b = _f(b.get("budget_lost"))
        daily = _f(b.get("budget_daily"))
        spend_b = _f(b.get("cost"))
        capacity = daily * 30.4 if daily else None
        at_cap = bool(capacity and spend_b is not None and spend_b >= capacity * 0.9)
        budget_limited = (bl_b is not None and bl_b >= 0.10) or at_cap
        budget_idle = (bl_b is not None and bl_b < 0.02 and capacity and spend_b is not None
                       and spend_b < capacity * 0.6)
        bidding = str(b.get("bidding") or a.get("bidding") or "").upper()
        smart = bidding in SMART_BIDDING
        top_a, top_b = _f(a.get("top_is")), _f(b.get("top_is"))
        if (is_a is not None and is_b is not None and top_a is not None and top_b is not None
                and top_b > top_a and is_b < is_a):
            if budget_limited:
                out.append(_result("M4", "flag", name,
                                   f"Top of page share {_pct(top_a)} to {_pct(top_b)} while impression share "
                                   f"{_pct(is_a)} to {_pct(is_b)}, and {_pct(bl_b)} was lost to budget.",
                                   "Consistent with a budget constraint: the ads still win the top when they "
                                   "show, but show less often."))
            else:
                out.append(_result("M4", "flag", name,
                                   f"Top of page share {_pct(top_a)} to {_pct(top_b)} while impression share "
                                   f"{_pct(is_a)} to {_pct(is_b)}; little was lost to budget "
                                   f"({_pct(bl_b)}).",
                                   "Not a budget signature here: check targeting, eligible auctions and "
                                   "search volume before any budget move."))
        if budget_idle:
            out.append(_result("M5", "flag", name,
                               f"Lost to budget {_pct(bl_b)} yet spent {_money(spend_b)} of about "
                               f"{_money(capacity)} possible in {last}.",
                               "Budget is not the constraint here; look at rank, targeting or bids."))
        rl_a, rl_b = _f(a.get("rank_lost")), _f(b.get("rank_lost"))
        if rl_a is not None and rl_b is not None and rl_b >= max(rl_a * 2, rl_a + 0.15) and rl_b >= 0.10:
            out.append(_result("M6", "flag", name,
                               f"Impression share lost to rank {_pct(rl_a)} to {_pct(rl_b)}.",
                               "Refresh the ad copy around the winning keywords (CTR and Quality Score)."))
        if (rl_a is not None and rl_b is not None and rl_b > rl_a and cpc_a and cpc_b and cpc_b > cpc_a
                and is_a is not None and is_b is not None and is_b < is_a):
            grow = str(profile.get("budget_can_grow") or "").lower()
            evidence = (f"Lost to rank {_pct(rl_a)} to {_pct(rl_b)} while CPC {_money(cpc_a)} to "
                        f"{_money(cpc_b)} and share {_pct(is_a)} to {_pct(is_b)}"
                        + (f"; {_pct(bl_b)} lost to budget" if bl_b is not None else "") + ".")
            if budget_limited and grow != "no":
                action = ("Budget is limiting delivery as well, so more budget buys back the share lost "
                          "to budget; the rank loss itself needs bids or ad quality. Confirm the "
                          "competitor pressure in Auction Insights before moving money.")
            elif budget_limited:
                action = "Budget is limiting delivery and cannot grow: see M8."
            else:
                action = ("Competition or ad rank, not budget: budget is not limiting delivery, so a bigger "
                          "budget will not win this share back. Look at bids or targets, ad and landing "
                          "page quality, and Auction Insights (not read here) before acting.")
            out.append(_result("M7", "flag", name, evidence, action))
        if bl_b is not None and bl_b >= 0.20 and str(profile.get("budget_can_grow") or "").lower() == "no":
            if smart:
                action = (f"This campaign uses {bidding.replace('_', ' ').lower()}, which ignores ad schedule "
                          f"bid adjustments. Limit the schedule itself to the peak conversion hours (that "
                          f"still applies) and watch pacing daily so it does not spend out early.")
            elif bidding:
                action = ("Limit the schedule to the peak conversion hours, add +100% bid adjustments "
                          "there, and watch pacing daily so it does not spend out early.")
            else:
                action = ("Limit the schedule to the peak conversion hours; add bid adjustments only if the "
                          "campaign uses manual or enhanced CPC (the bidding strategy was not read).")
            out.append(_result("M8", "flag", name,
                               f"Lost {_pct(bl_b)} of impressions to budget in {last} and the profile says "
                               f"the budget cannot grow.", action))
    return out + _keyword_rules(keywords, profile, months, cm) + _exclusion_rule(months, exclusions)


def _keyword_rules(keywords, profile, months=None, cm=None) -> list[dict]:
    if keywords is None:
        return [_result("K1", "data_needed", "account", "Keyword spend was not read.", "")]
    rows = [k for k in keywords if (_f(k.get("cost")) or 0) > 0]
    if not rows:
        return [_result("K1", "ok", "account", "No keyword spent money in the last 90 days.", "")]
    total = sum(_f(k.get("cost")) or 0 for k in rows)
    zero = [k for k in rows if not (_f(k.get("conversions")) or 0)]
    zero_cost = sum(_f(k.get("cost")) or 0 for k in zero)
    out = []
    bloat = len(rows) > 150 or (total and zero_cost / total > 0.40)
    out.append(_result("K1", "flag" if bloat else "ok", "account",
                       f"{len(rows)} keywords spent {_money(total)} in 90 days; {len(zero)} of them "
                       f"({_money(zero_cost)}, {zero_cost / total * 100:.0f}% of spend) converted nothing.",
                       "Consolidate: fewer keywords concentrate budget on the ones that convert." if bloat else ""))
    target = _f(profile.get("target_cpa"))
    if target is None:
        conv = sum(_f(k.get("conversions")) or 0 for k in rows)
        # Round 134: the account's own cost per conversion; the floor below
        # doubles it once. It was doubled twice before (four times the cost
        # per conversion, and "twice twice" in the sentence).
        target = (total / conv) if conv else None
        basis = "the account's own cost per conversion"
    else:
        basis = "the target CPA"
    if target is None:
        out.append(_result("K2", "data_needed", "account",
                           "No target CPA in the business profile and no conversions to derive one.",
                           "Set the target CPA in the business profile."))
        return out
    # Round 112: the status gate doctrine's NO DATA line is twice the goal
    # cost with nothing back, and a keyword is judged with its search terms
    # and the business outcome, never on its own zero (Codex R12).
    floor = target * 2
    cut = sorted((k for k in zero if (_f(k.get("cost")) or 0) >= floor),
                 key=lambda k: -(_f(k.get("cost")) or 0))
    if cut:
        names = "; ".join(f"\"{k.get('keyword')}\" ({k.get('match_type', '').lower()}, {_money(_f(k.get('cost')))})"
                          for k in cut[:10])
        out.append(_result("K2", "flag", "account",
                           f"{len(cut)} keywords spent at least twice {basis} ({_money(floor)}) over 90 days "
                           f"with no conversion: {names}.",
                           "Before pausing, open each one's search terms on the Optimization tab: a keyword "
                           "whose terms convert under another keyword is feeding the account. Then check the "
                           "campaign's CRM wins. What still has nothing goes to a capped laggard ad group (F1)."))
    else:
        out.append(_result("K2", "ok", "account",
                           f"No keyword spent twice {basis} ({_money(floor)}) without converting.", ""))
    return out


def _exclusion_rule(months, exclusions) -> list[dict]:
    if exclusions is None:
        return [_result("X1", "data_needed", "account", "Audience exclusions were not read.", "")]
    search = {}
    for r in months or []:
        if (r.get("channel") or "").upper() == "SEARCH":
            search[r.get("campaign_id")] = r.get("campaign")
    missing = [n for cid, n in search.items() if not exclusions.get(str(cid))]
    if not search:
        return [_result("X1", "ok", "account", "No search campaigns in the window.", "")]
    if missing:
        return [_result("X1", "flag", "account",
                        f"{len(missing)} of {len(search)} search campaigns exclude no customer list: "
                        + ", ".join(sorted(str(m) for m in missing)[:8]) + ".",
                        "Upload the customer list and exclude it so budget goes to new customers.")]
    return [_result("X1", "ok", "account", "Every search campaign excludes a customer list.", "")]


def spend_anomalies(daily: list, min_spend: float = 100.0) -> list[dict]:
    """F2: a keyword whose last 7 days spent 3x its prior 21 day daily
    average and at least min_spend, with no conversion in those 7 days.
    daily rows: {keyword, date, cost, conversions}."""
    if not daily:
        return []
    days = sorted({str(r.get("date"))[:10] for r in daily})
    if len(days) < 14:
        return []
    last7 = set(days[-7:])
    base = set(days[-28:-7])
    out = []
    by_kw: dict = {}
    for r in daily:
        by_kw.setdefault(r.get("keyword"), []).append(r)
    for kw, rows in by_kw.items():
        recent = sum(_f(r.get("cost")) or 0 for r in rows if str(r.get("date"))[:10] in last7)
        conv = sum(_f(r.get("conversions")) or 0 for r in rows if str(r.get("date"))[:10] in last7)
        before = sum(_f(r.get("cost")) or 0 for r in rows if str(r.get("date"))[:10] in base)
        per_day_before = before / max(1, len(base))
        if recent >= min_spend and conv == 0 and recent / 7 >= 3 * max(per_day_before, 0.01):
            out.append(_result("F2", "flag", str(kw),
                               f"\"{kw}\" spent {_money(recent)} in the last 7 days against "
                               f"{_money(per_day_before)} a day before, with no conversion.",
                               "Pause it or cap it while the surge is explained."))
    return out


# ------------------------------------------------------------------ reads

def month_rows(results: list) -> list[dict]:
    out = []
    for r in results or []:
        c, m, s, b = r.get("campaign") or {}, r.get("metrics") or {}, r.get("segments") or {}, \
            r.get("campaignBudget") or {}
        cost = _f(m.get("costMicros"))
        out.append({
            "campaign_id": str(c.get("id") or ""), "campaign": c.get("name") or "",
            "channel": c.get("advertisingChannelType") or "",
            "bidding": c.get("biddingStrategyType") or "",
            "month": str(s.get("month") or "")[:7],
            "cost": cost / 1e6 if cost is not None else None,
            "conversions": _f(m.get("conversions")), "clicks": _f(m.get("clicks")),
            "impressions": _f(m.get("impressions")),
            "is_share": _f(m.get("searchImpressionShare")),
            "budget_lost": _f(m.get("searchBudgetLostImpressionShare")),
            "rank_lost": _f(m.get("searchRankLostImpressionShare")),
            "top_is": _f(m.get("searchTopImpressionShare")),
            "abs_top_is": _f(m.get("searchAbsoluteTopImpressionShare")),
            "budget_daily": (_f(b.get("amountMicros")) or 0) / 1e6 or None,
        })
    return out


def keyword_rows(results: list) -> list[dict]:
    out = []
    for r in results or []:
        k = ((r.get("adGroupCriterion") or {}).get("keyword")) or {}
        m = r.get("metrics") or {}
        cost = _f(m.get("costMicros"))
        out.append({"keyword": k.get("text") or "", "match_type": k.get("matchType") or "",
                    "campaign": (r.get("campaign") or {}).get("name") or "",
                    "ad_group": (r.get("adGroup") or {}).get("name") or "",
                    "cost": cost / 1e6 if cost is not None else None,
                    "conversions": _f(m.get("conversions")), "clicks": _f(m.get("clicks"))})
    return out


def exclusion_map(results: list) -> dict:
    out = {}
    for r in results or []:
        cid = str((r.get("campaign") or {}).get("id") or "")
        if cid and (r.get("campaignCriterion") or {}).get("negative"):
            out[cid] = True
    return out


def queries(today: dt.date) -> dict:
    """The three reads, 4 months back to the start of the earliest complete
    month so M1 always has three complete months plus this one."""
    first = (today.replace(day=1) - dt.timedelta(days=95)).replace(day=1)
    end = today - dt.timedelta(days=1)
    k_start = today - dt.timedelta(days=90)
    return {
        "months": (
            "SELECT campaign.id, campaign.name, campaign.advertising_channel_type, "
            "campaign.bidding_strategy_type, "
            "segments.month, metrics.cost_micros, metrics.conversions, metrics.clicks, "
            "metrics.impressions, metrics.search_impression_share, "
            "metrics.search_budget_lost_impression_share, metrics.search_rank_lost_impression_share, "
            "metrics.search_top_impression_share, metrics.search_absolute_top_impression_share, "
            "campaign_budget.amount_micros FROM campaign "
            f"WHERE segments.date BETWEEN '{first}' AND '{end}' AND campaign.status != 'REMOVED'"),
        "keywords": (
            "SELECT ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type, "
            "campaign.name, ad_group.name, metrics.cost_micros, metrics.conversions, metrics.clicks "
            f"FROM keyword_view WHERE segments.date BETWEEN '{k_start}' AND '{end}' "
            "AND metrics.cost_micros > 0"),
        "exclusions": (
            "SELECT campaign.id, campaign.name, campaign_criterion.negative, campaign_criterion.type "
            "FROM campaign_criterion WHERE campaign_criterion.type = 'USER_LIST' "
            "AND campaign_criterion.negative = TRUE"),
    }


def read_account(search, client: dict, today: dt.date) -> dict:
    """Run the reads through the given search callable. Each read fails
    alone; a failed read becomes None and its rules say data_needed."""
    q = queries(today)
    out = {"months": None, "keywords": None, "exclusions": None, "errors": {}}
    for key, shaper in (("months", month_rows), ("keywords", keyword_rows),
                        ("exclusions", exclusion_map)):
        try:
            rows = search(client, q[key], timeout=(4, 30))
        except Exception as exc:  # noqa: BLE001 - reported per read, never zero
            out["errors"][key] = type(exc).__name__
            continue
        rows = rows if isinstance(rows, list) else list(rows or [])
        if len(rows) >= PAGE:
            out["errors"][key] = ROW_LIMIT
            continue
        out[key] = shaper(rows)
    return out


def run(search, client: dict, profile: dict, today: dt.date | None = None) -> dict:
    today = today or dt.date.today()
    data = read_account(search, client, today)
    if data["months"] is None:
        return {"state": "unavailable", "results": [],
                "reason": "The campaign read did not answer (" + data["errors"].get("months", "unknown") + ").",
                "version": VERSION}
    return {"state": "complete" if not data["errors"] else "partial",
            "results": evaluate(data["months"], data["keywords"], data["exclusions"], profile, today),
            "errors": data["errors"], "version": VERSION}
