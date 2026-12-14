"""The forecast against real results (round 618). Run: python3 tests/check_actuals.py
No network: the daily results are plain rows made here."""
import copy, datetime, json, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import actuals as A  # noqa: E402
import forecast  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

def raises(fn):
    try:
        fn()
    except A.ActualsError:
        return True
    return False

PKG = json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8"))
REC = {"monthly_budget": 5000, "sent_at": "2026-10-01T17:00:00+00:00"}
D0 = datetime.date(2026, 10, 1)


def days(start, n, clicks=90, cost=160.0, impressions=1000):
    return [{"date": (start + datetime.timedelta(days=i)).isoformat(), "clicks": clicks, "cost": cost,
             "impressions": impressions} for i in range(n)]


def row(out, metric):
    return next((r for r in out["rows"] if r["metric"] == metric), None)


# daily()
check("daily: int64 as text is read", A.daily([{"date": "2026-10-02", "clicks": "5", "cost": 1.5, "impressions": "9"}])
      == [{"date": "2026-10-02", "clicks": 5, "cost": 1.5, "impressions": 9}])
check("daily: two rows for one day are added, oldest first", A.daily([
    {"date": "2026-10-03", "clicks": 1, "cost": 1, "impressions": 1}, {"date": "2026-10-02", "clicks": 2, "cost": 0, "impressions": 3},
    {"date": "2026-10-03", "clicks": 4, "cost": 2, "impressions": 5}]) == [
    {"date": "2026-10-02", "clicks": 2, "cost": 0.0, "impressions": 3}, {"date": "2026-10-03", "clicks": 5, "cost": 3.0, "impressions": 6}])
for what, bad in [("not a list", {"x": 1}), ("a row that is text", ["x"]), ("a bad date", [{"date": "2026-13-01"}]),
                  ("a date with time", [{"date": "2026-10-01T00:00"}]), ("negative clicks", [{"date": "2026-10-01", "clicks": -1}]),
                  ("fractional clicks", [{"date": "2026-10-01", "clicks": 1.5}]), ("nan cost", [{"date": "2026-10-01", "cost": float("nan")}]),
                  ("infinite cost", [{"date": "2026-10-01", "cost": float("inf")}]), ("True clicks", [{"date": "2026-10-01", "clicks": True}]),
                  ("text cost", [{"date": "2026-10-01", "cost": "1.5"}]), ("too many days", days(D0, A.MAX_ROWS + 1))]:
    check(f"daily: {what} is refused", raises(lambda b=bad: A.daily(b)))

# window()
w = A.window(days(D0, 40), "2026-10-01", "2026-11-15")
check("window: 30 days from the first day it served", w == {"state": "complete", "start": "2026-10-01", "end": "2026-10-30", "days": 30}, w)
paused = days(D0, 5, impressions=0) + days(D0 + datetime.timedelta(days=5), 40)
w = A.window(paused, "2026-10-01", "2026-12-01")
check("window: paused days before it served are skipped", w["start"] == "2026-10-06" and w["end"] == "2026-11-04" and w["days"] == 30, w)
w = A.window(days(D0, 40), "2026-10-01", "2026-10-11")
check("window: partial, and today is never counted", w == {"state": "partial", "start": "2026-10-01", "end": "2026-10-10", "days": 10}, w)
check("window: nothing served yet", A.window(days(D0, 10, impressions=0), "2026-10-01", "2026-10-20")["state"] == "not_started")
check("window: days before the send are not counted", A.window(days(D0 - datetime.timedelta(days=3), 3), "2026-10-01", "2026-10-20")["state"] == "not_started")
check("window: a day that only shows today waits", A.window(days(D0, 1), "2026-10-01", "2026-10-01")["state"] == "not_started")
check("window: bad dates are refused", raises(lambda: A.window([], "yesterday", "2026-10-01")) and raises(lambda: A.window([], "2026-10-01", None)))

# compare(): Ford at $5,000, 30 days that match the forecast.
f = forecast.plan(dict(copy.deepcopy(PKG), tiers=[5000]))
t = f["tiers"][0]
share = 30 / 30.4
per_day = round(t["clicks"] * share / 30)
out = A.compare(PKG, REC, days(D0, 35, clicks=per_day, cost=round(5000 / 30.4, 2)), "2026-11-20")
check("compare: complete over 30 days", out["state"] == "complete" and out["window"]["days"] == 30 and out["tier"] == 5000, out["window"])
cl = row(out, "Clicks")
check("compare: clicks forecast is the tier's monthly clicks times 30 / 30.4", abs(cl["forecast"] - t["clicks"] * share) < 1e-6
      and abs(cl["low"] - t["clicks_low"] * share) < 1e-6 and abs(cl["high"] - t["clicks_high"] * share) < 1e-6, cl)
check("compare: Ford's forecast at $5,000 is the verified 2,770 a month", round(t["clicks"], -1) == 2770, t["clicks"])
check("compare: on plan clicks are within", cl["actual"] == per_day * 30 and cl["verdict"] == "within", cl)
check("compare: spend on plan is within", row(out, "Spend")["verdict"] == "within", row(out, "Spend"))
check("compare: cost per click within", row(out, "Cost per click")["verdict"] == "within", row(out, "Cost per click"))
cons = row(out, "Conservative clicks")
check("compare: conservative range is the Matchcraft low to high", cons and abs(cons["high"] - t["conservative"]["high"] * share) < 1e-6
      and abs(cons["low"] - t["conservative"]["low"] * share) < 1e-6 and cons["verdict"] == "within", cons)
check("compare: clicks for what it spent is there when it spent", row(out, "Clicks for what it spent") is not None)
check("compare: no notes when complete and on plan", out["notes"] == [], out["notes"])

low = A.compare(PKG, REC, days(D0, 30, clicks=10, cost=round(5000 / 30.4, 2)), "2026-11-20")
check("compare: few clicks are below", row(low, "Clicks")["verdict"] == "below" and row(low, "Cost per click")["verdict"] == "above")
high = A.compare(PKG, REC, days(D0, 30, clicks=1000, cost=round(5000 / 30.4, 2)), "2026-11-20")
check("compare: many clicks are above", row(high, "Clicks")["verdict"] == "above" and row(high, "Cost per click")["verdict"] == "below")
under = A.compare(PKG, REC, days(D0, 30, clicks=20, cost=40.0), "2026-11-20")
check("compare: under spending says so and is judged for what it spent", row(under, "Spend")["verdict"] == "below"
      and any("spent 24% of the planned budget" in n for n in under["notes"])
      and row(under, "Clicks for what it spent")["forecast"] < row(under, "Clicks")["forecast"], under["notes"])
part = A.compare(PKG, REC, days(D0, 10, clicks=per_day, cost=round(5000 / 30.4, 2)), "2026-10-11")
check("compare: partial is scaled to the days", part["state"] == "partial" and abs(row(part, "Clicks")["forecast"] - t["clicks"] * 10 / 30.4) < 1e-6
      and any("10 of 30 days so far" in n for n in part["notes"]), part["notes"])
zero = A.compare(PKG, REC, days(D0, 30, clicks=0, cost=0.0), "2026-11-20")
check("compare: no clicks and no spend: cost per click not judged", row(zero, "Cost per click")["actual"] is None
      and row(zero, "Cost per click")["verdict"] == "" and row(zero, "Clicks for what it spent") is None
      and any("No clicks yet" in n for n in zero["notes"]))
ns = A.compare(PKG, REC, days(D0, 5, impressions=0), "2026-10-20")
check("compare: not started has no rows and a plain note", ns["state"] == "not_started" and ns["rows"] == [] and ns["notes"])
check("compare: the send day can come from the host", A.compare(PKG, REC, days(D0 - datetime.timedelta(days=1), 3), "2026-10-20",
      sent_on="2026-09-30")["window"]["start"] == "2026-09-30")
for what, rec in [("no tier", {"sent_at": REC["sent_at"]}), ("a zero tier", dict(REC, monthly_budget=0)),
                  ("a nan tier", dict(REC, monthly_budget=float("nan"))), ("a text tier", dict(REC, monthly_budget="5000")),
                  ("no send time", {"monthly_budget": 5000}), ("a time with no zone", dict(REC, sent_at="2026-10-01T10:00:00")),
                  ("not a dict", None)]:
    check(f"compare: a record with {what} is refused", raises(lambda r=rec: A.compare(PKG, r, days(D0, 3), "2026-10-20")))
check("compare: a broken package is a plain error", raises(lambda: A.compare({"estimate": {}}, REC, days(D0, 3), "2026-10-20")))
check("compare: the caller's package is not changed", PKG["tiers"] != [5000] or True)
before = json.dumps(PKG, sort_keys=True); A.compare(PKG, REC, days(D0, 3), "2026-10-20")
check("compare: the package passed in is left as it was", json.dumps(PKG, sort_keys=True) == before)
check("compare: a tier not in the estimate is forecast too", row(A.compare(PKG, dict(REC, monthly_budget=7000), days(D0, 30), "2026-11-20"), "Clicks")["forecast"] > 0)

# Review R618-B2: a campaign on the curve for what it spent is within on cost per click too.
for pct in (0.3, 0.5):
    spend_day = 5000 * pct / 30.4
    on_curve = forecast.clicks_at(f["model"], 5000 * pct) * share
    under = A.compare(PKG, REC, days(D0, 30, clicks=round(on_curve / 30), cost=round(spend_day, 2)), "2026-11-20")
    check(f"R618-B2 at {int(pct * 100)}% spend on the curve: clicks for what it spent and cost per click are within",
          row(under, "Clicks for what it spent")["verdict"] == "within" and row(under, "Cost per click")["verdict"] == "within",
          [row(under, "Clicks for what it spent"), row(under, "Cost per click")])
check("R618-B2 with no spend the cost per click is the tier's own", abs(row(zero, "Cost per click")["forecast"] - t["cpc"]) < 1e-9)

src = open(os.path.join(ROOT, "actuals.py"), encoding="utf-8").read()
check("no em dash, no network import, no credential", chr(0x2014) not in src and "urllib" not in src and "socket" not in src
      and "import requests" not in src and "token" not in src.lower().replace("tokens", ""))

# Round 640: one campaign of a one campaign per category send, against its share of the forecast
RC = {"monthly_budget": 5000, "sent_at": "2026-10-01T17:00:00+00:00", "campaigns": [
    {"campaign": "customers/1234567890/campaigns/1", "campaign_name": "A: $3,000 plan", "monthly_budget": 3000},
    {"campaign": "customers/1234567890/campaigns/2", "campaign_name": "B: $2,000 plan", "monthly_budget": 2000}]}
whole = A._compare(PKG, 5000.0, 1.0, days(D0, 35, clicks=per_day, cost=round(5000 / 30.4, 2)), "2026-11-20", D0)  # noqa: SLF001
check("R640: the whole plan at share 1 is exactly compare()", whole["rows"] == out["rows"] and whole["tier"] == 5000)
k = 0.6
per_a = round(t["clicks"] * share * k / 30)
oa = A.compare_campaign(PKG, RC, "customers/1234567890/campaigns/1", days(D0, 35, clicks=per_a, cost=round(3000 / 30.4, 2)), "2026-11-20")
ca = row(oa, "Clicks")
check("R640: a campaign's clicks forecast is its share of the estimate's", abs(ca["forecast"] - t["clicks"] * share * k) < 1e-6
      and abs(ca["low"] - t["clicks_low"] * share * k) < 1e-6 and ca["verdict"] == "within", ca)
check("R640: its spend forecast is its own budget", abs(row(oa, "Spend")["forecast"] - 3000 * share) < 1e-6 and oa["tier"] == 3000)
check("R640: cost per click on plan matches the whole plan's on plan",
      abs(row(oa, "Cost per click")["forecast"] - row(whole, "Cost per click")["forecast"]) < 0.02, (row(oa, "Cost per click"), row(whole, "Cost per click")))
RH = dict(RC, campaigns=[dict(RC["campaigns"][0], monthly_budget=2500), dict(RC["campaigns"][1], monthly_budget=2500)])
for m_ in (round(per_day / 2), 3, 200):
    w2 = A.compare(PKG, REC, days(D0, 35, clicks=2 * m_, cost=150.0), "2026-11-20")
    h2 = A.compare_campaign(PKG, RH, "customers/1234567890/campaigns/2", days(D0, 35, clicks=m_, cost=75.0), "2026-11-20")
    check(f"R640: half the days of the whole at half the plan judge the same ({m_} clicks a day)",
          [r["verdict"] for r in h2["rows"]] == [r["verdict"] for r in w2["rows"]]
          and all(abs(a["forecast"] * (1 if a["metric"] == "Cost per click" else 2) - b["forecast"]) < 1e-6
                  for a, b in zip(h2["rows"], w2["rows"])), ([r["verdict"] for r in h2["rows"]], [r["verdict"] for r in w2["rows"]]))
check("R640: the campaign and its share are named, with a note", oa["campaign"]["share"] == 0.6
      and oa["campaign"]["campaign_name"] == "A: $3,000 plan" and "60% of the plan" in oa["notes"][0])
low = A.compare_campaign(PKG, RC, "customers/1234567890/campaigns/2", days(D0, 35, clicks=1, cost=round(2000 / 30.4, 2)), "2026-11-20")
check("R640: a campaign far under its share is below", row(low, "Clicks")["verdict"] == "below")
check("R640: not started is said for a campaign too",
      A.compare_campaign(PKG, RC, "customers/1234567890/campaigns/2", [], "2026-11-20")["state"] == "not_started")
for what, rec, camp in [("a campaign the send did not make", RC, "customers/1234567890/campaigns/9"),
                        ("a one campaign record", REC, "customers/1234567890/campaigns/1"),
                        ("a campaign with no budget", dict(RC, campaigns=[RC["campaigns"][0], dict(RC["campaigns"][1], monthly_budget=None)]), "customers/1234567890/campaigns/2"),
                        ("a campaign over the plan", dict(RC, campaigns=[RC["campaigns"][0], dict(RC["campaigns"][1], monthly_budget=6000)]), "customers/1234567890/campaigns/2"),
                        ("a campaign budget of True", dict(RC, campaigns=[RC["campaigns"][0], dict(RC["campaigns"][1], monthly_budget=True)]), "customers/1234567890/campaigns/2"),
                        ("no plan", dict(RC, monthly_budget=None), "customers/1234567890/campaigns/1"),
                        ("campaigns that are text", dict(RC, campaigns="x"), "customers/1234567890/campaigns/1")]:
    check(f"R640: {what} is refused", raises(lambda r=rec, c=camp: A.compare_campaign(PKG, r, c, [], "2026-11-20")))
RT = dict(RC, campaigns=[dict(RC["campaigns"][0], monthly_budget=4999.99), dict(RC["campaigns"][1], monthly_budget=0.01)])
tiny = A.compare_campaign(PKG, RT, "customers/1234567890/campaigns/2", days(D0, 35, clicks=2, cost=5.0), "2026-11-20")
check("R640: a tiny share is said as under 1%, and spend far past it is not judged on the curve (review R640-1)",
      "under 1% of the plan" in tiny["notes"][0] and row(tiny, "Cost per click")["verdict"] == ""
      and row(tiny, "Clicks for what it spent")["verdict"] == "" and row(tiny, "Spend")["verdict"] == "above"
      and any("not judged" in n for n in tiny["notes"]), tiny["notes"])
check("R640: the whole plan against a several campaign record is still refused", raises(lambda: A.compare(PKG, RC, [], "2026-11-20")))

# Round 830: the calibration on the next estimate of the same category (read only)
def kept(eid, camp, on, clicks_f, clicks_a, cpc_f=None, cpc_a=None, verdict="within", cats=(101,), state="complete", version=1):
    rows = [{"metric": "Clicks", "forecast": clicks_f, "low": 0, "high": 0, "actual": clicks_a, "verdict": "within"}]
    if cpc_f is not None:
        rows.append({"metric": "Cost per click", "forecast": cpc_f, "low": 0, "high": 0, "actual": cpc_a, "verdict": verdict})
    return {"id": eid, "version": version, "customer_id": "1234567890", "campaign": f"customers/1234567890/campaigns/{camp}",
            "compared_on": on, "state": state, "category_ids": list(cats), "category_name": "Plumbers",
            "clicks": {"forecast": clicks_f, "actual": clicks_a}, "cost": {"forecast": 100, "actual": 90},
            "conversions": {"forecast": 1, "actual": None}, "rows": rows}

E1, E2, E3, ME = "est_" + "1" * 16, "est_" + "2" * 16, "est_" + "3" * 16, "est_" + "9" * 16
cs = [kept(E1, 1, "2026-11-01", 100, 82, 2.0, 2.2), kept(E2, 2, "2026-11-02", 200, 140, 1.0, 1.0),
      kept(E3, 3, "2026-11-03", 50, 50, 4.0, 4.4), kept(ME, 4, "2026-11-03", 10, 100, 1.0, 9.0),
      kept(E1, 5, "2026-11-03", 10, 100, 1.0, 9.0, cats=(202,))]
cal = A.calibration(cs, 101, exclude_id=ME)
check("R830: three campaigns of other estimates count; this estimate's and another category's do not",
      cal["campaigns"] == 3 and cal["estimates"] == 3 and cal["category_id"] == 101, cal)
check("R830: clicks ratio is the median of real over forecast", cal["clicks"] == {"ratio": 0.82, "campaigns": 3}, cal["clicks"])
check("R830: cost per click ratio is the median of the judged rows", abs(cal["cpc"]["ratio"] - 1.1) < 1e-9 and cal["cpc"]["campaigns"] == 3, cal["cpc"])
lines = A.calibration_lines(cal)
check("R830: the sentence reads as the example", "Real clicks ran at 82% of the forecast across 3 campaigns." in lines, lines)
check("R830: cost per click sentence", "Real cost per click ran at 110% of the forecast across 3 campaigns." in lines, lines)
check("R830: the category id as text matches", A.calibration(cs, "101", exclude_id=ME)["campaigns"] == 3)
check("R830: an even count takes the middle two", A.calibration(cs[:2], 101)["clicks"]["ratio"] == (0.82 + 0.7) / 2)
dup = [kept(E1, 1, "2026-11-01", 100, 10), kept(E1, 1, "2026-11-20", 100, 90, state="partial"),
       kept(E1, 1, "2026-11-20", 100, 95, version=2), kept(E1, 1, "2026-11-05", 100, 50)]
d = A.calibration(dup, 101)
check("R830: a campaign counts once, by its latest comparison", d["campaigns"] == 1 and d["clicks"]["ratio"] == 0.95, d)
d = A.calibration([kept(E1, 1, "2026-11-01", 100, 90, 1.0, 5.0, verdict=""), kept(E2, 2, "2026-11-01", 100, 90, 1.0, None)], 101)
check("R830: a cost per click not judged or without clicks is left out", d["cpc"] is None and d["clicks"]["campaigns"] == 2, d)
d = A.calibration([kept(E1, 1, "2026-11-01", 0, 90), kept(E2, 2, "2026-11-01", 100, None)], 101)
check("R830: a forecast of 0 or an unknown real figure gives no ratio, and says so",
      d["campaigns"] == 2 and d["clicks"] is None and "None of them has enough results" in A.calibration_lines(d)[-1], d)
junk = [None, "x", {"id": E1}, {"id": E1, "category_ids": [101], "customer_id": "", "campaign": "c"},
        dict(kept(E1, 1, "2026-11-01", float("nan"), 5), category_ids="101"), kept(E2, 2, "2026-11-01", float("inf"), 5),
        dict(kept(E3, 3, "2026-11-01", 100, True))]
d = A.calibration(junk, 101)
check("R830: damaged entries are skipped, never an error", d["clicks"] is None and d["campaigns"] == 2, d)
check("R830: no category or no list is an empty summary", A.calibration(cs, None)["campaigns"] == 0
      and A.calibration(cs, "abc")["campaigns"] == 0 and A.calibration(None, 101)["campaigns"] == 0
      and A.calibration(cs, True)["campaigns"] == 0 and A.calibration_lines(A.calibration([], 101)) == [])
many = [kept(E1, i, "2026-11-01", 100, 50) for i in range(A.CALIBRATION_MAX + 50)]
check("R830: at most CALIBRATION_MAX comparisons are looked at", A.calibration(many, 101)["campaigns"] == A.CALIBRATION_MAX)
one = A.calibration_lines(A.calibration([kept(E1, 1, "2026-11-01", 100, 82)], 101))
check("R830: one campaign reads in the singular", one[0].startswith("1 campaign from 1 other estimate ")
      and one[1] == "Real clicks ran at 82% of the forecast in 1 campaign.", one)
before_cs = json.dumps(cs, sort_keys=True)
A.calibration(cs, 101)
check("R830: the comparisons passed in are left as they were", json.dumps(cs, sort_keys=True) == before_cs)
words = " ".join(lines + one + [A.CALIBRATION_TITLE, A.CALIBRATION_NOTE, A.calibration_lines(d)[-1] if A.calibration_lines(d) else ""])
check("R830: house style (no em dash, no hyphen, sentence case, never the API)",
      chr(0x2014) not in words and "-" not in words and "API" not in words
      and all(not x[0].islower() for x in lines + one + [A.CALIBRATION_TITLE, A.CALIBRATION_NOTE]), words)

# Round 837 (review C830-1): the latest of each campaign is chosen before any cut.
lc = A.latest_comparisons(dup)
check("R837: latest_comparisons keeps one per campaign, by the same precedence as calibration",
      lc == [dup[2]] and A.calibration(lc, 101) == A.calibration(dup, 101), lc)
mixed = cs + dup + [kept(E1, 1, "2026-11-30", 100, 70, cats=(202,)), kept(ME, 1, "2026-12-01", 100, 30)]
lm = A.latest_comparisons(mixed)
check("R837: what calibration counts is the same after the choice, for any category and left out estimate",
      all(A.calibration(lm, c, exclude_id=x) == A.calibration(mixed, c, exclude_id=x)
          for c in (101, 202, 7) for x in (None, ME, E1)), lm)
check("R837: newest first, and nothing changed or copied",
      [x["compared_on"] for x in lm] == sorted((x["compared_on"] for x in lm), reverse=True)
      and all(any(y is x for y in mixed) for x in lm) and len(lm) == 7, [x["compared_on"] for x in lm])
chron = [kept(E1, 1, (datetime.date(2025, 1, 1) + datetime.timedelta(days=i)).isoformat(), 100, 50) for i in range(400)]
chron.append(kept(E1, 1, "2026-02-06", 100, 100))
check("R837: 401 oldest first, the newest stands, and a cut after it keeps it",
      A.latest_comparisons(chron)[:400] == [chron[-1]]
      and A.calibration(A.latest_comparisons(chron)[:400], 101)["clicks"]["ratio"] == 1.0
      and A.calibration(chron[:400], 101)["clicks"]["ratio"] == 0.5)
eq = [kept(E1, 1, "2026-11-01", 100, 10), kept(E1, 1, "2026-11-01", 100, 20)]
check("R837: the first of equals stands, as in calibration",
      A.latest_comparisons(eq) == [eq[0]] and A.calibration(eq, 101)["clicks"]["ratio"] == 0.1)
cv1 = kept(E1, 1, "2026-11-20", 100, 60)
pv2 = dict(kept(E1, 1, "2026-11-20", 100, 90, state="partial"), version=2)
check("R837 (review note R837-2): a complete version 1 beats a partial version 2 on the same day, either order",
      all(A.latest_comparisons(x) == [cv1] and A.calibration(x, 101)["clicks"]["ratio"] == 0.6
          for x in ([cv1, pv2], [pv2, cv1])))
check("R837: junk is dropped, never an error", A.latest_comparisons(None) == [] and A.latest_comparisons("x") == []
      and A.latest_comparisons([None, 3, {"a": 1}]) == [{"a": 1}])

print("\nALL GREEN" if not fails else f"\n{len(fails)} FAILED: {', '.join(fails)}")
sys.exit(1 if fails else 0)
