"""Gate for the LMS search estimate tool. Run: python3 tests/check_fixture.py
Exits 1 on any failure. No network, no advertiserreports, no Google calls."""
import json, os, sys, tempfile

# Round 622: every temporary file this check makes, Playwright's own included
# (its driver leaves artifacts when a browser cannot start), lives under one
# folder of its own, removed when the file exits.
import atexit as _atexit, shutil as _shutil  # noqa: E401,E402
tempfile.tempdir = tempfile.mkdtemp(prefix="lms-check-")
for _k in ("TMPDIR", "TEMP", "TMP"):
    os.environ[_k] = tempfile.tempdir
_atexit.register(_shutil.rmtree, tempfile.tempdir, True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import forecast, negatives  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

pkg = json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json")))
r = forecast.plan(pkg)
m = r["model"]

# 1. Curve choice and fit
check("power curve wins", m["curve"] == "power", m["curve"])
check("r2 about 0.73", abs(m["r2"] - 0.73) < 0.02, m["r2"])
check("range ratios 0.795 to 1.191", abs(m["low_ratio"] - 0.795) < 0.01 and abs(m["high_ratio"] - 1.191) < 0.01,
      (m["low_ratio"], m["high_ratio"]))

# 2. Regular mode numbers (rounded to 10, as printed in the PDF)
exp = {2500: 2060, 5000: 2770, 10000: 3730}
for t in r["tiers"]:
    got = forecast.round_to(t["clicks"], 10)
    check(f"regular clicks at ${t['budget']}", got == exp[t["budget"]], got)

# 2b. Round 743: one recommended plan, the largest efficient tier by budget in any
# order; under 100 the printed figures round to the nearest 1.
def _rec(tiers):
    return [t["recommended"] for t in forecast.plan(dict(pkg, tiers=tiers))["tiers"]]
check("recommended is the largest efficient tier when tiers are out of order", _rec([5000, 2500, 10000]) == [True, False, False],
      _rec([5000, 2500, 10000]))
check("two tiers with one budget mark one plan", _rec([2500, 5000, 5000]) == [False, True, False], _rec([2500, 5000, 5000]))
check("ascending tiers keep their recommended plan", _rec([2500, 5000, 10000]) == [False, True, False], _rec([2500, 5000, 10000]))
import render as _render743  # noqa: E402
check("a figure under 100 prints to the nearest 1", (_render743.num(2.4), _render743.num(33.4)) == ("2", "33"),
      (_render743.num(2.4), _render743.num(33.4)))
check("a figure of 100 or more prints to the nearest 10", _render743.num(2083.6) == "2,080", _render743.num(2083.6))

# 2c. Round 859 (HANDOFF question 26, the owner's decision Nov 10 "build both"): no efficient
# tier marks no plan, and a limit with no budget above the floor ($500) is flagged and said so,
# never printed as "$500". The question's own points: 2500,30 / 5000,34 / 10000,36 / 27500,38.
_q26_pts = [{"budget": 2500, "clicks": 30}, {"budget": 5000, "clicks": 34}, {"budget": 10000, "clicks": 36},
            {"budget": 27500, "clicks": 38}]
_q26 = forecast.plan(dict(pkg, forecast_points=_q26_pts, tiers=[2500, 5000, 10000]))
check("R859 no efficient tier: no plan is marked recommended", [t["recommended"] for t in _q26["tiers"]] == [False] * 3,
      [(t["zone"], t["recommended"]) for t in _q26["tiers"]])
check("R859 both limits flagged none above the floor",
      _q26["efficient_limit"]["none_above_floor"] is True and _q26["competitive_limit"]["none_above_floor"] is True,
      (_q26["efficient_limit"], _q26["competitive_limit"]))
_q26_call = _render743.zone_callout(pkg, _q26)
check("R859 the print says no efficient and no competitive budget above $500, never 'up to $500'",
      "No efficient budget above $500/mo." in _q26_call and "No competitive budget above $500/mo." in _q26_call
      and "up to $500" not in _q26_call and "no plan is marked as recommended" in _q26_call, _q26_call)
check("R859 the print marks no plan when none is efficient",
      not any(_render743.is_rec(t, pkg) for t in _q26["tiers"]))
_q26_pkg = dict(pkg, forecast_points=_q26_pts, tiers=[2500, 5000, 10000])
_q26_page = _render743.page_summary(_q26_pkg, _q26, "E-1", "x")
check("R859 the plans page is titled Your plans when no plan is marked, Recommended plans for the sample",
      "Your plans" in _q26_page and "Recommended plans" not in _q26_page
      and "Recommended plans" in _render743.page_summary(pkg, r, "E-1", "x"))
check("R859 the Ford sample keeps its limits and its one plan (flags false)",
      r["efficient_limit"]["none_above_floor"] is False and r["competitive_limit"]["none_above_floor"] is False
      and "Efficient up to $6,250/mo." in _render743.zone_callout(pkg, r)
      and "Competitive up to $21,000/mo." in _render743.zone_callout(pkg, r))
# Bids scaled so the market rate sits between the next click's cost at $500 and half of it:
# no efficient budget above the floor, but a competitive limit above it.
_mc500 = forecast.marginal_cpc(m, forecast.MIN_BUDGET)
_scale = (0.75 * _mc500) / r["market_bid"]
_kv = {k: dict(v, bid_low=(v.get("bid_low") or 0) * _scale, bid_high=(v.get("bid_high") or 0) * _scale)
       for k, v in pkg["keyword_volumes"].items()}
_mid = forecast.plan(dict(pkg, keyword_volumes=_kv))
check("R859 only the efficient limit can be missing: competitive stays a real budget",
      _mid["efficient_limit"]["none_above_floor"] is True and _mid["competitive_limit"]["none_above_floor"] is False
      and _mid["competitive_limit"]["budget"] > forecast.MIN_BUDGET, (_mid["market_bid"], _mid["efficient_limit"],
                                                                     _mid["competitive_limit"]))
check("R859 the flag is exactly 'the next click at $500 costs more than the bid'",
      _mid["efficient_limit"]["none_above_floor"] == (forecast.marginal_cpc(m, 500) > _mid["market_bid"]))
_svg = _render743.curve_svg(_q26, dict(pkg, forecast_points=_q26_pts, tiers=[2500, 5000, 10000]))
_lab = lambda z: f'class="zl" fill="{_render743.ZONE_COLOR[z]}">{_render743.ZONE_LABEL[z]}<'
check("R859 the curve draws only the diminishing band when no budget above the floor is efficient or competitive",
      _lab("diminishing") in _svg and _lab("efficient") not in _svg and _lab("competitive") not in _svg, None)
_fsvg = _render743.curve_svg(r, pkg)
check("R859 the Ford curve keeps its three bands", all(_lab(z) in _fsvg for z in ("efficient", "competitive", "diminishing")))

# 3. Conservative mode: low is exactly high / 3
expc = {2500: (690, 2060), 5000: (920, 2770), 10000: (1240, 3730)}
for t in r["tiers"]:
    c = t["conservative"]
    got = (forecast.round_to(c["low"], 10), forecast.round_to(c["high"], 10))
    check(f"conservative range at ${t['budget']}", got == expc[t["budget"]], got)
    check(f"conservative divisor exact at ${t['budget']}", abs(c["high"] / c["low"] - 3.0) < 1e-9)
check("default tiers 25/50/75% of $55K", r["conservative"]["default_tiers"] == [13750, 27500, 41250],
      r["conservative"]["default_tiers"])

# 4. Market bid, zones, recommendation
check("market bid $4.82", round(r["market_bid"], 2) == 4.82, r["market_bid"])
check("efficient limit $6,250", r["efficient_limit"]["budget"] == 6250, r["efficient_limit"]["budget"])
check("competitive limit $21,000", r["competitive_limit"]["budget"] == 21000, r["competitive_limit"]["budget"])
rec = [t["budget"] for t in r["tiers"] if t["recommended"]]
check("recommended plan $5,000", rec == [5000], rec)

# 5. Category package shape
cat = pkg["category"]
check("26 positive keywords", len(cat["positives"]) == 26, len(cat["positives"]))
check("665 negatives", len(cat["negatives"]) == 665, len(cat["negatives"]))
check("no negative blocks a positive", not negatives.conflicts(cat["positives"], cat["negatives"]))

# 6. Conservative linear low end (Matchcraft: $2,500 gave exactly half its $5,000 figure)
check("linear anchor defaults to the smallest forecast budget", r["conservative"]["linear_anchor"] == 2500,
      r["conservative"]["linear_anchor"])
p2 = dict(pkg, linear_anchor_budget=5000)
r2 = forecast.plan(p2)
c2 = {t["budget"]: t["conservative"] for t in r2["tiers"]}
check("below the anchor clicks scale in a straight line", abs(c2[2500]["high"] * 2 - c2[5000]["high"]) < 1e-6,
      (c2[2500]["high"], c2[5000]["high"]))
check("linear flag only below the anchor", c2[2500]["linear"] and not c2[5000]["linear"] and not c2[10000]["linear"])
check("regular mode ignores the linear rule", [t["clicks"] for t in r2["tiers"]] == [t["clicks"] for t in r["tiers"]])
check("budgets $500 to the cap are allowed", all(t["conservative"]["allowed"] for t in r["tiers"]))
p3 = dict(pkg, tiers=[400, 60000])
check("budgets outside $500 to the cap are flagged",
      [t["conservative"]["allowed"] for t in forecast.plan(p3)["tiers"]] == [False, False])

# 6b. Bad or degenerate inputs are refused, never fitted into nonsense (review R318-T6)
def refused(p):
    try:
        forecast.plan(p)
    except ValueError:
        return True
    return False
pts = pkg["forecast_points"]
nan_pts = [dict(pts[0], clicks=float("nan"))] + pts[1:]
inf_pts = [dict(pts[0], budget=float("inf"))] + pts[1:]
cases = {
    "tier 0": dict(pkg, tiers=[0]),
    "tier 0.5": dict(pkg, tiers=[0.5]),
    "no tiers": dict(pkg, tiers=[]),
    "lead rate 0": dict(pkg, lead_rates=[0]),
    "divisor 0": dict(pkg, conservative_divisor=0),
    "NaN clicks": dict(pkg, forecast_points=nan_pts),
    "infinite budget point": dict(pkg, forecast_points=inf_pts),
    "all zero clicks": dict(pkg, forecast_points=[dict(p, clicks=0) for p in pts]),
    "one budget only": dict(pkg, forecast_points=[{"budget": 5000, "clicks": c} for c in (2000, 2100, 2200)]),
    "infinite anchor": dict(pkg, linear_anchor_budget=float("inf")),
    "text tier": dict(pkg, tiers=["abc"]),
}
for label, p in cases.items():
    check(f"refused: {label}", refused(p))
flat = forecast.fit([{"budget": b, "clicks": 1000} for b in (1000, 2000, 4000)])
check("flat data reports R squared as unknown, not perfect", flat["r2"] is None, flat["r2"])
logpts = [{"budget": b, "clicks": 3000 * __import__("math").log1p(b / 4000)} for b in (1000, 2500, 5000, 10000, 20000, 40000)]
check("data shaped like the log curve picks the log curve", forecast.fit(logpts)["curve"] == "log",
      forecast.fit(logpts)["curve"])
tiny = forecast.plan(dict(pkg, forecast_points=[{"budget": b, "clicks": c} for b, c in ((1000, 5), (2000, 6), (4000, 6.5))]))
check("efficient limit never falls below the $500 minimum", tiny["efficient_limit"]["budget"] >= 500,
      tiny["efficient_limit"]["budget"])

# 7. Stdlib only: the model must not need numpy or scipy
src = open(os.path.join(ROOT, "forecast.py")).read()
import re  # noqa: E402
check("forecast.py imports no numpy or scipy", not re.search(r"^\s*(import|from)\s+(numpy|scipy)\b", src, re.M))

# 8. PDF renders (needs Playwright with Chromium; skipped, never passed, without it)
# Round 621: a fresh machine often has the playwright module but not its
# browser (pip install ran, `python3 -m playwright install chromium` did not).
# That is the same missing tool as no playwright at all, so it is a SKIP with
# the command to fix it, not a FAIL. Only Playwright's own "Executable doesn't
# exist" answer counts; any other launch or render error still fails.
INSTALL_HINT = "python3 -m playwright install chromium"


def browser_missing(err):
    """True only when Playwright itself says its browser is not installed
    (review N621-3: the error must come from Playwright, not from our code)."""
    return type(err).__module__.startswith("playwright") and "Executable doesn't exist" in str(err)


class _PlaywrightError(Exception):
    """A stand in with Playwright's module name, for the check below only."""


_PlaywrightError.__module__ = "playwright._impl._errors"


check("a missing browser is told apart from a real launch error",
      browser_missing(_PlaywrightError("BrowserType.launch: Executable doesn't exist at /x/chrome"))
      and not browser_missing(_PlaywrightError("BrowserType.launch: Target page, context or browser has been closed"))
      and not browser_missing(Exception("BrowserType.launch: Executable doesn't exist at /x/chrome")))

skipped = []
try:
    import playwright  # noqa: F401
except ImportError:
    skipped.append("PDF renders (playwright is not installed)")
if skipped:
    print("SKIP " + skipped[0])
else:
  try:
    import render
    h, f = render.build(pkg)
    with tempfile.TemporaryDirectory() as pdf_dir:  # review N621-4: nothing left behind
        out = os.path.join(pdf_dir, "ford.pdf")
        render.to_pdf(h, out)
        size = os.path.getsize(out)
    check("PDF renders (over 100 KB)", size > 100_000, size)
  except Exception as e:  # noqa: BLE001
    if browser_missing(e):
        skipped.append(f"PDF renders (Chromium for Playwright is not installed: {INSTALL_HINT})")
        print("SKIP " + skipped[-1])
    else:
        check("PDF renders", False, repr(e))

note = f" ({len(skipped)} skipped: {'; '.join(skipped)})" if skipped else ""
print(f"\n{'ALL GREEN' + note if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
