"""Forecast model.

Two modes, both built from the same Google forecast runs:
  regular       our optimized model: fitted curve, range from Google's own run to run spread,
                budget zones from the market bid, a recommended plan.
  conservative  the Matchcraft method: high = Google's forecast, low = high / 3,
                maximum = clicks at a fixed budget cap (default $55,000), default tiers 25/50/75% of the cap.
  both          (default) show regular as the headline and conservative alongside.


Input: Keyword Planner forecast points (monthly budget -> clicks) for the category's
positive keywords in the target geography. Repeated runs at the same budget are welcome;
Google's simulation varies run to run and that variance becomes the range.

Curves tried: power (clicks = a * budget^k) and log (clicks = a * ln(1 + budget / b)).
The one with the lower squared error wins.

Budget zones use the market price of a click: Google's top of page bid (high range),
weighted by monthly search volume across the category's keywords.
  efficient    : one more click costs no more than that bid
  competitive  : one more click costs up to 2x that bid
  diminishing  : beyond that
"""
import math

# Stdlib only (no numpy or scipy) so the package loads fast and lifts into any
# Python 3.10+ app without a scientific stack. Each curve has two parameters;
# for a fixed shape parameter the best scale is closed form least squares, so
# the fit is a one dimensional search over the shape parameter inside the same
# bounds the scipy version used (power k 0.05 to 1.0, log b 1 to 1e7, scale
# clipped to its bounds). That finds the global least squares optimum inside
# the bounds, where a local optimizer could stop early.


def _power(B, a, k):
    return a * (float(B) ** k)


def _log(B, a, b):
    return a * math.log1p(float(B) / b)


# name: (function, shape bounds, scale bounds, search shape in log space?)
CURVES = {
    "power": (_power, (0.05, 1.0), (1e-6, 1e7), False),
    "log": (_log, (1.0, 1e7), (1.0, 1e7), True),
}


def _best_scale(f, x, y, shape, scale_bounds):
    basis = [f(b, 1.0, shape) for b in x]
    den = sum(v * v for v in basis)
    a = sum(v * w for v, w in zip(basis, y)) / den if den else scale_bounds[0]
    a = min(max(a, scale_bounds[0]), scale_bounds[1])
    sse = sum((w - a * v) ** 2 for v, w in zip(basis, y))
    return a, sse


def _fit_curve(name, x, y):
    f, (lo, hi), sb, logspace = CURVES[name]
    t = (math.log if logspace else float)
    u = (math.exp if logspace else float)
    tlo, thi = t(lo), t(hi)

    def cost(s):
        return _best_scale(f, x, y, u(s), sb)[1]
    # coarse scan, then golden section refinement around the best cell
    n = 400
    grid = [tlo + (thi - tlo) * i / n for i in range(n + 1)]
    costs = [cost(s) for s in grid]
    i = min(range(len(grid)), key=costs.__getitem__)
    a_, b_ = grid[max(i - 1, 0)], grid[min(i + 1, n)]
    g = (math.sqrt(5) - 1) / 2
    c, d = b_ - g * (b_ - a_), a_ + g * (b_ - a_)
    fc, fd = cost(c), cost(d)
    for _ in range(200):
        if fc < fd:
            b_, d, fd = d, c, fc
            c = b_ - g * (b_ - a_)
            fc = cost(c)
        else:
            a_, c, fc = c, d, fd
            d = a_ + g * (b_ - a_)
            fd = cost(d)
        if abs(b_ - a_) < 1e-12 * max(1.0, abs(a_)):
            break
    s = (a_ + b_) / 2
    if costs[i] < cost(s):
        s = grid[i]
    shape = u(s)
    a, sse = _best_scale(f, x, y, shape, sb)
    return [a, shape], sse


def percentile(values, q):
    """Linear interpolation percentile, the same as numpy's default method."""
    v = sorted(values)
    if not v:
        raise ValueError("no values")
    pos = (len(v) - 1) * q / 100.0
    lo = math.floor(pos)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def _clip(v, lo, hi):
    return min(max(v, lo), hi)


def _finite(v, what):
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a number") from None
    if not math.isfinite(v):
        raise ValueError(f"{what} must be a finite number")
    return v


def fit(points):
    if not points:
        raise ValueError("no forecast points")
    x = [_finite(p["budget"], "forecast budget") for p in points]
    y = [_finite(p["clicks"], "forecast clicks") for p in points]
    if len(x) < 3:
        raise ValueError("at least 3 forecast points are needed")
    if any(b <= 0 for b in x) or any(c < 0 for c in y):
        raise ValueError("forecast budgets must be positive and clicks not negative")
    if len(set(x)) < 3:
        raise ValueError("forecast points must cover at least 3 different budgets")
    if not any(c > 0 for c in y):
        raise ValueError("every forecast point has zero clicks: there is nothing to fit")
    best = None
    for name in CURVES:
        params, sse = _fit_curve(name, x, y)
        if best is None or sse < best["sse"]:
            best = {"curve": name, "params": [float(v) for v in params], "sse": sse}
    f = CURVES[best["curve"]][0]
    pred = [f(b, *best["params"]) for b in x]
    ratio = [w / p for w, p in zip(y, pred)]
    best["low_ratio"] = float(_clip(percentile(ratio, 10), 0.5, 0.95))
    best["high_ratio"] = float(_clip(percentile(ratio, 90), 1.05, 1.6))
    mean = sum(y) / len(y)
    sst = sum((w - mean) ** 2 for w in y)
    # No variance in the clicks means R squared is undefined, not perfect.
    best["r2"] = float(1 - sum((w - p) ** 2 for w, p in zip(y, pred)) / sst) if sst else None
    best["n"] = len(points)
    best["budgets_tested"] = sorted(set(int(v) for v in x))
    return best


def clicks_at(m, budget):
    return float(CURVES[m["curve"]][0](budget, *m["params"]))


def marginal_cpc(m, budget):
    budget = float(budget)
    h = max(1e-6, min(1.0, budget / 2) if budget < 1000 else budget * 1e-3)
    dc = clicks_at(m, budget + h) - clicks_at(m, max(budget - h, 0.0))
    span = (budget + h) - max(budget - h, 0.0)
    return span / dc if dc > 0 else float("inf")


def market_bid(volumes):
    num = den = 0.0
    for v in volumes.values():
        if v.get("bid_high") and v.get("monthly_searches"):
            num += v["bid_high"] * v["monthly_searches"]
            den += v["monthly_searches"]
    return num / den if den else None


def budget_where_marginal(m, target, hi=500000):
    f = lambda b: marginal_cpc(m, b) - target
    lo = float(MIN_BUDGET)
    if f(lo) > 0:
        return lo
    if f(hi) < 0:
        return float(hi)
    hi = float(hi)
    for _ in range(200):  # bisection: the marginal cost rises with budget on both curves
        mid = (lo + hi) / 2
        if f(mid) > 0:
            hi = mid
        else:
            lo = mid
        if hi - lo < 1e-6:
            break
    return (lo + hi) / 2


def round_to(v, step):
    return int(step * round(v / step))


# Conservative mode, observed Matchcraft behaviour: budgets below a point scale in
# a straight line at one cost per click ($2,500 gave exactly half the $5,000
# figure). Below the anchor budget, clicks = budget / (cost per click at the
# anchor). The anchor is `linear_anchor_budget` in the package when set, else
# the smallest budget Google actually forecast, so the model never reads the
# fitted curve below the data it was fitted on. Matchcraft's own anchor is an
# open question (HANDOFF.md section 11); set the key to match it once known.
MIN_BUDGET = 500
DEFAULT_LEAD_RATES = (0.03, 0.05, 0.08)


def linear_anchor(pkg, m):
    v = pkg.get("linear_anchor_budget")
    if v is None:
        return float(min(m["budgets_tested"]))
    v = _finite(v, "linear_anchor_budget")
    if not v > 0:
        raise ValueError("linear_anchor_budget must be positive")
    return v


def conservative_high(m, budget, anchor):
    if budget >= anchor:
        return clicks_at(m, budget)
    return clicks_at(m, anchor) * float(budget) / anchor


def zone(m, budget, bid):
    mc = marginal_cpc(m, budget)
    if mc <= bid:
        return "efficient"
    if mc <= 2 * bid:
        return "competitive"
    return "diminishing"


def _check_inputs(pkg):
    tiers = pkg.get("tiers") or []
    if not tiers:
        raise ValueError("at least one budget tier is needed")
    for t in tiers:
        if _finite(t, "budget tier") < 1:
            raise ValueError("budget tiers must be at least $1")
    for r in pkg.get("lead_rates", []):
        if not 0 < _finite(r, "lead rate") <= 1:
            raise ValueError("lead rates must be above 0 and at most 1")
    if _finite(pkg.get("conservative_divisor", 3), "conservative divisor") <= 0:
        raise ValueError("the conservative divisor must be positive")
    if _finite(pkg.get("max_budget_cap", 55000), "budget cap") < MIN_BUDGET:
        raise ValueError("the budget cap must be at least $500")


def plan(pkg):
    _check_inputs(pkg)
    m = fit(pkg["forecast_points"])
    bid = market_bid(pkg.get("keyword_volumes", {})) or 5.0
    eff = round_to(budget_where_marginal(m, bid), 250)
    comp = round_to(budget_where_marginal(m, 2 * bid), 250)
    # Round 859 (HANDOFF question 26, the owner's decision Nov 10: "build both"): when the
    # next click already costs more than the limit at the floor of the search (MIN_BUDGET),
    # budget_where_marginal answers the floor itself. That is not a limit, so it is flagged:
    # the screen and the print then say there is no such budget above the floor.
    eff_none = marginal_cpc(m, MIN_BUDGET) > bid
    comp_none = marginal_cpc(m, MIN_BUDGET) > 2 * bid
    tiers = []
    for budget in pkg["tiers"]:
        exp = clicks_at(m, budget)
        tiers.append({
            "budget": budget,
            "clicks": exp,
            "clicks_low": exp * m["low_ratio"],
            "clicks_high": exp * m["high_ratio"],
            "cpc": budget / exp,
            "marginal_cpc": marginal_cpc(m, budget),
            "zone": zone(m, budget, bid),
            "leads": [{"rate": r, "leads": exp * r, "cpl": budget / (exp * r)} for r in pkg.get("lead_rates", DEFAULT_LEAD_RATES)],
        })
    # Recommend the largest tier still in the efficient zone, else none (round 859)
    # Conservative mode: the Matchcraft method. Google's forecast is the high end,
    # the low end is that number divided by 3, the ceiling is a fixed budget cap.
    cap = pkg.get("max_budget_cap", 55000)
    div = pkg.get("conservative_divisor", 3)
    anchor = linear_anchor(pkg, m)
    for t in tiers:
        high = conservative_high(m, t["budget"], anchor)
        t["conservative"] = {"high": high, "low": high / div, "cpc_at_low": t["budget"] / (high / div),
                             "linear": t["budget"] < anchor,
                             "allowed": MIN_BUDGET <= t["budget"] <= cap}
    conservative = {"cap": cap, "divisor": div, "cap_high": clicks_at(m, cap), "cap_low": clicks_at(m, cap) / div,
                    "linear_anchor": anchor, "min_budget": MIN_BUDGET,
                    "default_tiers": [round_to(cap * r, 50) for r in (0.25, 0.5, 0.75)]}
    # Round 743: the largest efficient tier by budget, whatever order the tiers were
    # typed in, and exactly one plan (two tiers with the same budget marked both).
    # Round 859 (question 26): when no tier is efficient, no plan is marked (before,
    # the first tier was, though its next click cost more than the market bid).
    eff_idx = [i for i, t in enumerate(tiers) if t["zone"] == "efficient"]
    rec = max(eff_idx, key=lambda i: (float(tiers[i]["budget"]), -i)) if eff_idx else None
    for i, t in enumerate(tiers):
        t["recommended"] = i == rec
    return {
        "model": m,
        "market_bid": bid,
        "efficient_limit": {"budget": eff, "clicks": clicks_at(m, eff), "none_above_floor": eff_none},
        "competitive_limit": {"budget": comp, "clicks": clicks_at(m, comp), "none_above_floor": comp_none},
        "tiers": tiers,
        "conservative": conservative,
        "mode": pkg.get("forecast_mode", "both"),
    }


if __name__ == "__main__":
    import json, sys
    pkg = json.load(open(sys.argv[1]))
    print(json.dumps(plan(pkg), indent=1, default=float))
