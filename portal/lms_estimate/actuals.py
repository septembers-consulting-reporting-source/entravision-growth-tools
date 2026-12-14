"""The forecast against real results (round 618; MISSION "Push to account": the
estimate records which account and campaign it became, so the forecast can be
checked against real results after 30 days: clicks, cost per click and spend).

Plain functions on plain data. The host reads the campaign's daily results
from Google Ads (read only) and passes them in; this module never talks to
Google, holds no credential and imports no network module.

  daily(rows)                        checked daily rows, one per date
  window(rows, sent_on, today)       the comparison's 30 days: from the first
                                     day the campaign served (ads are created
                                     paused; a person turns them on), at most
                                     30 days, and never today (not finished)
  compare(pkg, record, rows, today)  the forecast for the tier sent, scaled to
                                     the days compared, against what happened

Why from the first day it served: the campaign is created paused, so the days
before a person turns it on say nothing about the forecast. Why the tier sent:
the estimate offered several tiers; only the one sent was bought. Why "clicks
for what it spent": a campaign that spent less than its budget (a late start,
a limited budget, ads turned off) is judged against the clicks the same curve
gives for what it actually spent, as well as against the full tier.

Standard library only."""
import copy
import datetime
import math
import os
import re
import sys

try:
    from . import forecast
except ImportError:
    try:
        import forecast
    except ImportError:  # run as a script under python3 -I
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import forecast

WINDOW_DAYS = 30
DAYS_PER_MONTH = 30.4          # the same month the daily budget is cut from (push.DAYS_PER_MONTH)
MAX_ROWS = 400                 # daily rows taken at most (a little over a year)
SPEND_LOW = 0.9                # under 90% of the planned spend: say so and lean on clicks for what it spent
SPEND_BAND = (0.9, 1.1)        # spend within 10% of the plan reads as on plan
WITHIN, ABOVE, BELOW = "within", "above", "below"
VERDICT_TEXT = {WITHIN: "Within", ABOVE: "Above", BELOW: "Below"}
NOT_STARTED, PARTIAL, COMPLETE = "not_started", "partial", "complete"
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class ActualsError(ValueError):
    """Results or a record that cannot be compared. The message is plain."""


def _day(v, what):
    if isinstance(v, datetime.date) and not isinstance(v, datetime.datetime):
        return v
    if not isinstance(v, str) or not DATE_RE.fullmatch(v):
        raise ActualsError(f"{what} is not a date")
    try:
        return datetime.date.fromisoformat(v)
    except ValueError:
        raise ActualsError(f"{what} is not a date") from None


def _count(v, what, money=False):
    """A count (or dollars when money) that is a finite number, not negative.
    Google sends int64 as text, so whole number text is read too."""
    if isinstance(v, str) and re.fullmatch(r"[0-9]{1,18}", v):
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        raise ActualsError(f"{what} is not a number")
    if not money and v != int(v):
        raise ActualsError(f"{what} is not a whole number")
    return float(v) if money else int(v)


def daily(rows):
    """[{date, clicks, cost, impressions}] checked and merged by date, oldest
    first. `cost` is in dollars. Raises ActualsError on anything odd, so a
    broken answer is never compared."""
    if not isinstance(rows, list):
        raise ActualsError("the results are not a list of days")
    if len(rows) > MAX_ROWS:
        raise ActualsError(f"the results hold more than {MAX_ROWS} days")
    out = {}
    for r in rows:
        if not isinstance(r, dict):
            raise ActualsError("a day of results is not readable")
        d = _day(r.get("date"), "a day's date")
        got = out.setdefault(d, {"date": d.isoformat(), "clicks": 0, "cost": 0.0, "impressions": 0})
        got["clicks"] += _count(r.get("clicks", 0), "clicks")
        got["cost"] += _count(r.get("cost", 0), "cost", money=True)
        got["impressions"] += _count(r.get("impressions", 0), "impressions")
    return [out[k] for k in sorted(out)]


def window(rows, sent_on, today):
    """The days compared: from the first day on or after the send with
    impressions, for at most 30 days, ending yesterday at the latest.
    {state, start, end, days}; state is not_started, partial or complete."""
    sent_on, today = _day(sent_on, "the send day"), _day(today, "today")
    served = [r for r in daily(rows) if r["impressions"] > 0 and sent_on <= _day(r["date"], "a day") < today]
    if not served:
        return {"state": NOT_STARTED, "start": "", "end": "", "days": 0}
    start = _day(served[0]["date"], "a day")
    end = min(start + datetime.timedelta(days=WINDOW_DAYS - 1), today - datetime.timedelta(days=1))
    days = (end - start).days + 1
    return {"state": COMPLETE if days >= WINDOW_DAYS else PARTIAL, "start": start.isoformat(),
            "end": end.isoformat(), "days": days}


def _verdict(actual, low, high):
    if actual is None or low is None or high is None:
        return ""
    if actual < low:
        return BELOW
    if actual > high:
        return ABOVE
    return WITHIN


PER_CAMPAIGN_LATER = ("this send made one campaign per category; compare each campaign with its share of the "
                      "forecast on its own")


def _tier(record):
    if isinstance(record, dict) and record.get("campaigns") is not None:
        # Round 638: the whole plan against one of several campaigns would mislead; round 640 compares each (compare_campaign).
        raise ActualsError(PER_CAMPAIGN_LATER)
    t = record.get("monthly_budget") if isinstance(record, dict) else None
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or t <= 0:
        raise ActualsError("the tier sent was not recorded, so there is nothing to compare against")
    return float(t)


def _sent_on(record):
    at = record.get("sent_at") if isinstance(record, dict) else None
    try:
        t = datetime.datetime.fromisoformat(str(at))
        if t.tzinfo is None:
            raise ValueError
        return t.astimezone(datetime.timezone.utc).date()
    except (ValueError, OverflowError):
        raise ActualsError("the record does not say when it was sent") from None


def compare(pkg, record, rows, today, sent_on=None):
    """The forecast for the tier sent against the campaign's real results.

    pkg: the saved version's package as it was sold. record: its sent record
    (estimates.record_sent). rows: the campaign's daily results from the send
    day on. today: the date today (the host passes its own day); sent_on
    optionally the send day in the host's time zone.

    Returns {state, window, tier, rows, notes}. With state not_started there
    is nothing to compare yet. rows lists, each with forecast, low, high,
    actual and verdict (within, above, below or "" when it cannot be judged):
    Clicks (Regular's likely range), Clicks for what it spent, Conservative
    clicks, Cost per click and Spend. Every forecast is the monthly figure
    times days / 30.4."""
    tier = _tier(record)
    sent = _day(sent_on, "the send day") if sent_on is not None else _sent_on(record)
    return _compare(pkg, tier, 1.0, rows, today, sent)


def _plan_of(record):
    t = record.get("monthly_budget") if isinstance(record, dict) else None
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or t <= 0:
        raise ActualsError("the tier sent was not recorded, so there is nothing to compare against")
    return float(t)


def campaign_share(record, campaign):
    """Round 640: (the campaign's row, its share of the plan) for one campaign of a
    one campaign per category send. `campaign` is its resource name as recorded."""
    plan = _plan_of(record)
    rows = record.get("campaigns") if isinstance(record, dict) else None
    if not isinstance(rows, list) or len(rows) < 2:
        raise ActualsError("this send made one campaign; compare it as a whole")
    row = next((r for r in rows if isinstance(r, dict) and r.get("campaign") == campaign), None)
    if row is None:
        raise ActualsError("that campaign is not one this send made")
    part = row.get("monthly_budget")
    if isinstance(part, bool) or not isinstance(part, (int, float)) or not math.isfinite(part) or not 0 < part <= plan:
        raise ActualsError("the campaign's budget was not recorded, so there is nothing to compare against")
    return row, part / plan


def compare_campaign(pkg, record, campaign, rows, today, sent_on=None):
    """Round 640 (the owner's decision Oct 29 item 11): one campaign of a one
    campaign per category send against its share of the forecast. The forecast
    is one curve for every keyword of the estimate, so a campaign's share of it
    is the share of the plan's budget it was given: clicks, conservative clicks
    and spend are the estimate's figures times that share; cost per click and
    "clicks for what it spent" are read on the same curve at the whole plan's
    equivalent of what this campaign spent. Same window and rows as compare()."""
    row, k = campaign_share(record, campaign)
    sent = _day(sent_on, "the send day") if sent_on is not None else _sent_on(record)
    out = _compare(pkg, _plan_of(record), k, rows, today, sent)
    out["campaign"] = {"campaign": row.get("campaign"), "campaign_name": row.get("campaign_name") or "",
                       "monthly_budget": row.get("monthly_budget"), "share": k}
    if out["state"] != NOT_STARTED:
        pct = f"{round(100 * k)}%" if k >= 0.01 else "under 1%"   # review R640-1
        out["notes"].insert(0, f"This campaign had {pct} of the plan, so its forecast is that share of the "
                               "estimate's forecast.")
    return out


def _compare(pkg, tier, k, rows, today, sent):
    """compare() and compare_campaign(): `tier` is the whole plan, `k` this
    campaign's share of it (1 for a one campaign send)."""
    w = window(rows, sent, today)
    out = {"state": w["state"], "window": w, "tier": tier * k, "rows": [], "notes": []}
    if w["state"] == NOT_STARTED:
        out["notes"].append("The campaign has not served yet. Ads are created paused; the comparison starts the "
                            "first day it shows.")
        return out
    p = copy.deepcopy(pkg)
    p["tiers"] = [tier]
    try:
        f = forecast.plan(p)
    except (ValueError, ArithmeticError, KeyError, TypeError) as exc:
        raise ActualsError(f"the forecast for the tier sent could not be worked out: {str(exc)[:160]}") from None
    t, m = f["tiers"][0], f["model"]
    start, end = w["start"], w["end"]
    days = [r for r in daily(rows) if start <= r["date"] <= end]
    clicks = sum(r["clicks"] for r in days)
    cost = round(sum(r["cost"] for r in days), 2)
    share = w["days"] / DAYS_PER_MONTH
    exp, low, high = t["clicks"] * share * k, t["clicks_low"] * share * k, t["clicks_high"] * share * k
    out["rows"].append({"metric": "Clicks", "forecast": exp, "low": low, "high": high, "actual": clicks,
                        "verdict": _verdict(clicks, low, high)})
    if cost > 0:
        monthly = cost / share / k   # the whole plan's equivalent of this spend
        fexp = forecast.clicks_at(m, monthly) * share * k
        out["rows"].append({"metric": "Clicks for what it spent", "forecast": fexp, "low": fexp * m["low_ratio"],
                            "high": fexp * m["high_ratio"], "actual": clicks,
                            "verdict": _verdict(clicks, fexp * m["low_ratio"], fexp * m["high_ratio"])})
    c = t.get("conservative") or {}
    if c.get("allowed"):
        clow, chigh = c["low"] * share * k, c["high"] * share * k
        out["rows"].append({"metric": "Conservative clicks", "forecast": chigh, "low": clow, "high": chigh,
                            "actual": clicks, "verdict": _verdict(clicks, clow, chigh)})
    cpc = cost / clicks if clicks else None
    # Review R618-B2: the curve's cost per click falls as spend falls, so a
    # campaign that spent anything is judged at what it spent (as a month),
    # never at the full tier; with no spend the tier's own figure is shown.
    basis = cost / share / k if cost > 0 else tier
    at = forecast.clicks_at(m, basis)
    if not (isinstance(at, float) or isinstance(at, int)) or not math.isfinite(at) or at <= 0:
        raise ActualsError("the forecast has no clicks at that spend")
    cpc_exp, cpc_low, cpc_high = basis / at, basis / (at * m["high_ratio"]), basis / (at * m["low_ratio"])
    out["rows"].append({"metric": "Cost per click", "forecast": cpc_exp, "low": cpc_low, "high": cpc_high,
                        "actual": cpc, "verdict": _verdict(cpc, cpc_low, cpc_high)})
    plan_spend = tier * share * k
    out["rows"].append({"metric": "Spend", "forecast": plan_spend, "low": plan_spend * SPEND_BAND[0],
                        "high": plan_spend * SPEND_BAND[1], "actual": cost,
                        "verdict": _verdict(cost, plan_spend * SPEND_BAND[0], plan_spend * SPEND_BAND[1])})
    if k < 1 and cost > 0:
        # Review R640-1: a small campaign that spent far over its share reads the curve past the plan cap,
        # where it says nothing; those two rows are then not judged.
        try:
            cap = float(pkg.get("max_budget_cap", 55000))
        except (TypeError, ValueError):
            cap = 55000.0
        if cost / share / k > cap:
            for r in out["rows"]:
                if r["metric"] in ("Clicks for what it spent", "Cost per click"):
                    r["verdict"] = ""
            out["notes"].append("This campaign spent far more than its share of the plan, so its clicks for what it "
                                "spent and its cost per click are not judged.")
    if w["state"] == PARTIAL:
        out["notes"].append(f"{w['days']} of {WINDOW_DAYS} days so far; every forecast is scaled to those days.")
    if cost < plan_spend * SPEND_LOW:
        pct = round(100 * cost / plan_spend) if plan_spend else 0
        out["notes"].append(f"It spent {pct}% of the planned budget for these days, so judge clicks by "
                            "\"Clicks for what it spent\".")
    if not clicks:
        out["notes"].append("No clicks yet, so the cost per click cannot be judged.")
    return out


# Round 830 (circles audit Nov 14, rank 19, slice 2 of 2: "show the calibration next
# time"): how the comparisons kept on OTHER estimates of the same category came out,
# read only. The forecast is never changed by it: this only summarises kept records.
CALIBRATION_MAX = 500          # comparisons looked at, at most (the host reads fewer)
CALIBRATION_TITLE = "How past estimates in this category did"
CALIBRATION_NOTE = "This is for reference only. It does not change the forecast."
_CAL_CPC = "Cost per click"


def _cal_number(v):
    return v if (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)) else None


def _cal_category(v):
    if isinstance(v, str) and re.fullmatch(r"[0-9]{1,12}", v):
        v = int(v)
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 10 ** 12 else None


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def _cal_rank(c):
    """Which comparison of a campaign is the latest: the latest account day, then a
    complete one over a partial one, then the higher version (rounds 830 and 837)."""
    version = c.get("version") if isinstance(c.get("version"), int) and not isinstance(c.get("version"), bool) else 0
    return (str(c.get("compared_on") or ""), c.get("state") == COMPLETE, version)


def latest_comparisons(comparisons):
    """Round 837 (review C830-1): the latest comparison (by the same precedence as
    `calibration`) of each estimate, account, campaign and category ids, newest
    first; the first of equals stands. What `calibration` counts is the same for
    any category and any left out estimate, because each of those keeps whole
    groups; a host can so cut the list to a size after this, not before, and keep
    the newest results. Entries that are not dicts are dropped; nothing is copied
    or changed."""
    best = {}
    for i, c in enumerate(comparisons if isinstance(comparisons, (list, tuple)) else []):
        if not isinstance(c, dict):
            continue
        ids = c.get("category_ids") if isinstance(c.get("category_ids"), list) else []
        key = (c.get("id"), c.get("customer_id"), c.get("campaign"), tuple(repr(x) for x in ids))
        rank = _cal_rank(c)
        if key not in best or rank > best[key][0]:
            best[key] = (rank, i, c)
    return [c for _r, _i, c in sorted(best.values(), key=lambda t: (t[0], -t[1]), reverse=True)]


def calibration(comparisons, category_id, exclude_id=None):
    """The summary of kept comparisons (estimates.comparisons records) for one
    category id, leaving out those of the estimate `exclude_id`.

    A comparison counts when its category_ids hold the id. Each campaign (account
    and campaign) counts once, by its latest comparison (the latest account day,
    then a complete one over a partial one, then the higher version). Clicks: real
    clicks over the forecast clicks for the days compared, when the forecast is
    above 0 and the real figure is known. Cost per click: the "Cost per click"
    row's real figure over its forecast, only when that row was judged. Returns
    {"category_id", "campaigns", "estimates", "clicks", "cpc"}; clicks and cpc are
    {"ratio": median real over forecast, "campaigns": how many} or None. Bad
    entries are skipped, never an error; at most CALIBRATION_MAX are looked at."""
    cat = _cal_category(category_id)
    out = {"category_id": cat, "campaigns": 0, "estimates": 0, "clicks": None, "cpc": None}
    if cat is None or not isinstance(comparisons, (list, tuple)):
        return out
    latest = {}
    for c in list(comparisons)[:CALIBRATION_MAX]:
        if not isinstance(c, dict) or (exclude_id is not None and c.get("id") == exclude_id):
            continue
        ids = c.get("category_ids") if isinstance(c.get("category_ids"), list) else []
        if cat not in [_cal_category(i) for i in ids]:
            continue
        key = (c.get("customer_id"), c.get("campaign"))
        if not all(isinstance(k, str) and k for k in key):
            continue
        rank = _cal_rank(c)
        if key not in latest or rank > latest[key][0]:
            latest[key] = (rank, c)
    clicks, cpc, estimates = [], [], set()
    for _rank, c in latest.values():
        estimates.add(c.get("id"))
        t = c.get("clicks") if isinstance(c.get("clicks"), dict) else {}
        f, a = _cal_number(t.get("forecast")), _cal_number(t.get("actual"))
        if f and f > 0 and a is not None and a >= 0:
            clicks.append(a / f)
        rows = c.get("rows") if isinstance(c.get("rows"), list) else []
        r = next((x for x in rows if isinstance(x, dict) and x.get("metric") == _CAL_CPC), None)
        if r and r.get("verdict") in (WITHIN, ABOVE, BELOW):
            f, a = _cal_number(r.get("forecast")), _cal_number(r.get("actual"))
            if f and f > 0 and a is not None and a > 0:
                cpc.append(a / f)
    out["campaigns"], out["estimates"] = len(latest), len(estimates)
    if clicks:
        out["clicks"] = {"ratio": _median(clicks), "campaigns": len(clicks)}
    if cpc:
        out["cpc"] = {"ratio": _median(cpc), "campaigns": len(cpc)}
    return out


def _campaigns_text(n):
    return "in 1 campaign" if n == 1 else f"across {n:,} campaigns"


def calibration_lines(summary):
    """The plain sentences for a calibration summary (empty when nothing counts),
    for example "Real clicks ran at 82% of the forecast across 3 campaigns."."""
    if not isinstance(summary, dict) or not summary.get("campaigns"):
        return []
    n, e = int(summary["campaigns"]), int(summary.get("estimates") or 0)
    lines = [f"{n:,} campaign{'' if n == 1 else 's'} from {e:,} other estimate{'' if e == 1 else 's'} "
             "in this category had a 30 day comparison kept."]
    for key, what in (("clicks", "Real clicks"), ("cpc", "Real cost per click")):
        s = summary.get(key)
        if isinstance(s, dict) and s.get("campaigns"):
            lines.append(f"{what} ran at {round(100 * s['ratio']):,}% of the forecast {_campaigns_text(int(s['campaigns']))}.")
    if len(lines) == 1:
        lines.append("None of them has enough results yet to say how the forecast did.")
    return lines
