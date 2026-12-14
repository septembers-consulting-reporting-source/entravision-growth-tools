"""Round 361 (decision 10 of Oct 14 2026, slice 1): the long view forecast.

A second forecast beside the daily expected line (src/expected.py), made in
the nightly sept-expected job, never on page load: weekly totals 4 to 13
weeks ahead, for spend, CPM and link clicks, with an 80% band. The page
reads it in slice 2.

The daily expected line is not touched: it stays on the weekday model
(decision 7), and run_expected pins that engine now that Prophet is in the
pipeline's requirements.

Tiers (decision 10). Each is added on top; none replaces the one above it.
  2  12 months or more of history for that metric (52 weeks with spend, no
     gap over 4 weeks in the last 52): Prophet on the client's own weekly
     history, yearly season, US holidays mapped to their week, 80% band.
  3  3 to 12 months (13 weeks with spend, no gap over 4 weeks lately): the
     client's own trend (a straight line through its last 26 weeks at
     most) times a yearly season borrowed from every agency client with a
     full year, labeled "agency" so the page can say "season based on
     agency history". A client that reaches 12 months moves to tier 2 by
     itself.
  ?  under 3 months, or a long gap: no number and no weak guess, a row
     with status "unknown" and plain words for the page's "?".

Each tier must earn its place. Every night, before any forecast is stored,
the backtest runs on the last finished Q4 (13 weeks from the first Monday
of October), from data before it only:
  tier 2 on every client with a full year before that Q4, against "same
  week last year" and the weekday model (src/expected.py, summed to weeks);
  tier 3 on the same clients cut to their last 26 weeks, with a season
  borrowed only from data before that Q4, against a straight trend line.
A tier wins for a metric when its median miss across those clients is
below every baseline's median miss and it beats them on at least half the
clients. A tier that does not win is left off for that metric and its
clients get the "?" with the reason. Every miss is stored in
meta_longview_backtest so the round doc and the page can show them.

Results (the client's default result) are not in this slice: the decision
asks for them only where a client has 12 months of the same default result,
and the warehouse does not record which result each day counted.
Industry: the registry has no industry field, so the borrowed season is
from all agency clients.

Nothing here reads or writes by itself except run(), which the job calls:
one parameterized read per Meta client, then one replace per client in
meta_longview and meta_longview_backtest. Never raises; nothing is sent to
Meta; nothing is written to run_log (review R336-B1).
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import statistics

METRICS = ("spend", "cpm", "link_clicks")
LABEL = {"spend": "spend", "cpm": "CPM", "link_clicks": "link clicks"}
HORIZON = 13            # weeks ahead from this week's Monday
TIER2_WEEKS = 52        # weeks with spend for a client's own yearly season
TIER3_WEEKS = 13        # weeks with spend (3 months) for the borrowed season
MAX_GAP = 4             # a run of more missing weeks breaks the history
TREND_WEEKS = 26        # the most weeks a trend line looks back
SEASON_MIN_CLIENTS = 3  # clients with a full year before a borrowed season exists
SEASON_SPAN = 26        # weeks either side for a week's level in the season
HISTORY_DAYS = 800      # the read, at least; history_start() reaches back a full year before the backtest Q4
Q4_LIFT_NOTE = 0.10     # a Q4 rise this large or more is called out
TABLE = "meta_longview"
BT_TABLE = "meta_longview_backtest"
AGENCY = "_agency"      # the backtest verdict rows' client_slug


# ---------------------------------------------------------------- weeks

def monday(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=d.weekday())


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def weekly(daily, today: dt.date, start: dt.date | None = None) -> dict:
    """{monday: {"spend", "impressions", "link_clicks"}} for finished weeks
    only (the whole week before today). Bad values drop; a day with no row
    adds nothing, it is never read as a zero spend day on purpose. Review
    R361-O1: a week that starts before `start` (the read's first day) was
    read only in part and is left out."""
    weeks: dict = {}
    first = None
    if start is not None:   # the Monday on or after the read's first day
        first = start if start.weekday() == 0 else monday(start) + dt.timedelta(weeks=1)
    for r in daily or []:
        if not r:
            continue
        d = r.get("date")
        try:
            day = d if isinstance(d, dt.date) else dt.date.fromisoformat(str(d)[:10])
        except (TypeError, ValueError):
            continue
        w = monday(day)
        if w + dt.timedelta(days=6) >= today:
            continue   # this week is not finished
        if first is not None and w < first:
            continue   # the read started inside this week
        acc = weeks.setdefault(w, {"spend": 0.0, "impressions": 0.0, "link_clicks": 0.0})
        for k in acc:
            v = _num(r.get(k))
            if v is not None and v > 0:
                acc[k] += v
    return weeks


def series(weeks: dict, metric: str) -> dict:
    """{monday: value} for the weeks with spend; CPM also needs impressions."""
    out = {}
    for w, a in weeks.items():
        if a["spend"] <= 0:
            continue
        if metric == "cpm":
            if a["impressions"] > 0:
                out[w] = a["spend"] / a["impressions"] * 1000.0
        else:
            out[w] = a[metric]
    return out


def _weeks_back(origin: dt.date, n: int) -> list:
    return [origin - dt.timedelta(weeks=k) for k in range(n, 0, -1)]


def _longest_gap(s: dict, weeks: list) -> int:
    run = best = 0
    for w in weeks:
        run = 0 if w in s else run + 1
        best = max(best, run)
    return best


def history_check(s: dict, origin: dt.date) -> dict:
    """Which tier this metric's history allows at `origin` (a Monday):
    {"tier": 2, 3 or None, "have_weeks", "gap"}."""
    before = {w: v for w, v in s.items() if w < origin}
    have = len(before)
    last52 = _weeks_back(origin, TIER2_WEEKS)
    if have >= TIER2_WEEKS and _longest_gap(before, last52) <= MAX_GAP:
        return {"tier": 2, "have_weeks": have, "gap": _longest_gap(before, last52)}
    recent = _weeks_back(origin, TIER3_WEEKS)
    gap = _longest_gap(before, recent)
    if have >= TIER3_WEEKS and gap <= MAX_GAP:
        return {"tier": 3, "have_weeks": have, "gap": gap}
    return {"tier": None, "have_weeks": have, "gap": gap}


def months(weeks: int) -> int:
    return int(weeks * 7 // 30.4)


def unknown_reason(metric: str, check: dict) -> str:
    """Plain words for the page's "?" when the history is short or broken."""
    have = months(check["have_weeks"])
    if check["have_weeks"] < TIER3_WEEKS:
        return (f"Not enough history yet. This needs 3 months of {LABEL[metric]}; "
                f"this client has {have}.")
    return (f"Not enough steady history. {LABEL[metric][0].upper() + LABEL[metric][1:]} "
            f"stopped for {check['gap']} weeks recently; this needs no gap over {MAX_GAP} weeks.")


# ---------------------------------------------------------------- models

def _prophet():
    try:
        from prophet import Prophet  # noqa: PLC0415 - the pipeline's own dependency (decision 10)
    except Exception:  # noqa: BLE001 - not installed, or its compiled model failed to load
        return None
    return Prophet


def us_holiday_weeks(years) -> list[tuple[str, dt.date]]:
    """US holidays (and Black Friday, Cyber Monday) mapped to the Monday of
    their week, since the history is weekly totals."""
    out = []
    try:
        import holidays as hol  # noqa: PLC0415 - comes with Prophet
        days = dict(hol.US(years=list(years)))
    except Exception:  # noqa: BLE001
        days = {}
    for day, name in days.items():
        out.append((str(name), monday(day)))
        if "Thanksgiving" in str(name):
            out.append(("Black Friday", monday(day + dt.timedelta(days=1))))
            out.append(("Cyber Monday", monday(day + dt.timedelta(days=4))))
    return sorted(set(out), key=lambda x: (x[1], x[0]))


def prophet_weekly(s: dict, origin: dt.date, weeks: int, Prophet) -> tuple[list[dict], float | None]:
    """Tier 2: Prophet on the weekly history before `origin`, yearly season
    (multiplicative), US holiday weeks, 80% band. Returns (rows, Q4 lift)."""
    import logging  # noqa: PLC0415
    import pandas as pd  # noqa: PLC0415 - comes with Prophet
    for name in ("prophet", "cmdstanpy"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.ERROR)
        for h in lg.handlers:
            h.setLevel(logging.ERROR)
    hist = sorted((w, v) for w, v in s.items() if w < origin)
    vals = [v for _, v in hist]
    if max(vals) - min(vals) <= 1e-9 * max(abs(max(vals)), 1.0):
        # Review R361-O7: a flat history takes Stan half a minute and says
        # nothing more than its own value; no season, no lift.
        return [{"week": origin + dt.timedelta(weeks=i), "expected": max(vals[-1], 0.0),
                 "lo": max(vals[-1], 0.0), "hi": max(vals[-1], 0.0)} for i in range(weeks)], 0.0
    years = range(hist[0][0].year, origin.year + 2)
    hol = us_holiday_weeks(years)
    hdf = pd.DataFrame({"holiday": [n for n, _ in hol], "ds": [pd.Timestamp(w) for _, w in hol]})
    m = Prophet(weekly_seasonality=False, daily_seasonality=False, yearly_seasonality=10,
                seasonality_mode="multiplicative", interval_width=0.8, uncertainty_samples=200,
                holidays=hdf if len(hdf) else None)
    m.fit(pd.DataFrame({"ds": [pd.Timestamp(w) for w, _ in hist], "y": [v for _, v in hist]}))
    fut = pd.DataFrame({"ds": [pd.Timestamp(origin + dt.timedelta(weeks=i)) for i in range(weeks)]})
    fc = m.predict(fut)
    rows = []
    for r in fc.itertuples():
        vals = [float(r.yhat), float(r.yhat_lower), float(r.yhat_upper)]
        if not all(math.isfinite(v) for v in vals):
            continue
        rows.append({"week": r.ds.date(), "expected": max(vals[0], 0.0), "lo": max(vals[1], 0.0),
                     "hi": max(vals[2], 0.0)})
    # The Q4 lift from the fitted yearly season: Oct to Dec against the rest.
    lift = None
    try:
        yr = pd.DataFrame({"ds": pd.date_range(f"{origin.year}-01-01", f"{origin.year}-12-31", freq="W-MON")})
        ys = m.predict(yr)[["ds", "yearly"]]
        # Review R361-O9: Q4 is ISO week 40 on, as in season_q4_lift.
        q4 = [float(v) for d, v in zip(ys["ds"], ys["yearly"]) if _season_key(d.date()) >= 40]
        rest = [float(v) for d, v in zip(ys["ds"], ys["yearly"]) if _season_key(d.date()) < 40]
        if q4 and rest:
            lift = (1 + statistics.mean(q4)) / (1 + statistics.mean(rest)) - 1
    except Exception:  # noqa: BLE001 - the lift is a note, never a reason to drop the forecast
        lift = None
    return rows, lift


def _ols(points: list[tuple[float, float]]) -> tuple[float, float]:
    """(intercept, slope) of a least squares line; a flat line for one point."""
    n = len(points)
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    sxx = sum((x - mx) ** 2 for x, _ in points)
    if sxx == 0:
        return my, 0.0
    slope = sum((x - mx) * (y - my) for x, y in points) / sxx
    return my - slope * mx, slope


def _pct(vals: list, q: float) -> float:
    s = sorted(vals)
    if not s:
        return 0.0
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def _season_key(w: dt.date) -> int:
    return min(w.isocalendar()[1], 52)   # week 53 shares week 52's index


def agency_season(all_series: list[dict], before: dt.date) -> dict | None:
    """The borrowed yearly season: {iso week 1..52: index around 1.0} from
    every client with a full year of history before `before`. Each week's
    value is divided by that client's mean over the SEASON_SPAN weeks either
    side (only weeks before `before`), the median is taken per ISO week
    across all clients and years, smoothed over three weeks, then scaled
    to average 1. None with fewer than SEASON_MIN_CLIENTS such clients."""
    ratios: dict[int, list] = {}
    clients = 0
    for s in all_series:
        hist = {w: v for w, v in s.items() if w < before}
        if history_check(hist, before)["tier"] != 2:
            continue
        clients += 1
        for w, v in hist.items():
            near = [hist[x] for x in (w + dt.timedelta(weeks=k) for k in range(-SEASON_SPAN, SEASON_SPAN + 1))
                    if x in hist]
            if len(near) < SEASON_SPAN:
                continue
            mean = sum(near) / len(near)
            if mean > 0:
                ratios.setdefault(_season_key(w), []).append(v / mean)
    if clients < SEASON_MIN_CLIENTS:
        return None
    raw = {k: statistics.median(ratios[k]) if ratios.get(k) else None for k in range(1, 53)}
    known = [v for v in raw.values() if v is not None]
    if len(known) < 40:
        return None
    fill = statistics.median(known)
    raw = {k: (v if v is not None else fill) for k, v in raw.items()}
    smooth = {k: (raw[(k - 2) % 52 + 1] + raw[k] + raw[k % 52 + 1]) / 3 for k in range(1, 53)}
    avg = sum(smooth.values()) / 52
    return {k: v / avg for k, v in smooth.items()} if avg > 0 else None


def borrowed_forecast(s: dict, origin: dt.date, weeks: int, season: dict) -> list[dict]:
    """Tier 3: the client's own level and trend after taking the borrowed
    season out (a straight line through its last TREND_WEEKS weeks at most),
    put back with the season for each future week. The band is the 10th to
    90th percentile of the fit's own ratios, never below zero."""
    hist = sorted((w, v) for w, v in s.items() if w < origin)[-TREND_WEEKS:]
    pts = [((w - origin).days / 7.0, v / season[_season_key(w)]) for w, v in hist if season[_season_key(w)] > 0]
    if len(pts) < 2:
        return []
    a, b = _ols(pts)
    fit = [(y, a + b * x) for x, y in pts]
    ratios = [y / f for y, f in fit if f > 0]
    lo_r, hi_r = (_pct(ratios, 0.1), _pct(ratios, 0.9)) if ratios else (1.0, 1.0)
    out = []
    for i in range(weeks):
        w = origin + dt.timedelta(weeks=i)
        base = max(a + b * i, 0.0) * season[_season_key(w)]
        out.append({"week": w, "expected": base, "lo": max(base * min(lo_r, 1.0), 0.0),
                    "hi": max(base * max(hi_r, 1.0), 0.0)})
    return out


def season_q4_lift(season: dict) -> float | None:
    q4 = [v for k, v in season.items() if k >= 40]
    rest = [v for k, v in season.items() if k < 40]
    return (statistics.mean(q4) / statistics.mean(rest) - 1) if q4 and rest and statistics.mean(rest) > 0 else None


# ------------------------------------------------------------- baselines

def same_week_last_year(s: dict, origin: dt.date, weeks: int) -> list[dict]:
    out = []
    for i in range(weeks):
        w = origin + dt.timedelta(weeks=i)
        ly = w - dt.timedelta(weeks=52)
        if ly in s and ly < origin:
            out.append({"week": w, "expected": s[ly]})
    return out


def trend_line(s: dict, origin: dt.date, weeks: int) -> list[dict]:
    hist = sorted((w, v) for w, v in s.items() if w < origin)[-TREND_WEEKS:]
    if len(hist) < 2:
        return []
    a, b = _ols([((w - origin).days / 7.0, v) for w, v in hist])
    return [{"week": origin + dt.timedelta(weeks=i), "expected": max(a + b * i, 0.0)} for i in range(weeks)]


def weekday_weekly(daily, origin: dt.date, weeks: int, metric: str) -> list[dict]:
    """The weekday model (src/expected.py), each day forecast from the eight
    weeks before the origin, summed to weeks; CPM from spend and impressions."""
    from . import expected  # noqa: PLC0415

    def day_series(key):
        out = {}
        for r in daily or []:
            d = r.get("date")
            try:
                day = d if isinstance(d, dt.date) else dt.date.fromisoformat(str(d)[:10])
            except (TypeError, ValueError):
                continue
            v = _num(r.get(key))
            if v is not None and day < origin:
                out[day] = max(v, 0.0)
        return out

    def summed(key):
        rows = expected.weekday_model(day_series(key), origin, weeks * 7)
        tot: dict = {}
        for r in rows:
            tot[monday(r["date"])] = tot.get(monday(r["date"]), 0.0) + r["expected"]
        return tot

    if metric == "cpm":
        sp, im = summed("spend"), summed("impressions")
        return [{"week": w, "expected": sp[w] / im[w] * 1000.0} for w in sorted(sp) if im.get(w, 0) > 0]
    tot = summed(metric)
    return [{"week": w, "expected": v} for w, v in sorted(tot.items())]


def miss(rows: list[dict], actual: dict) -> tuple[float | None, int]:
    """(mean absolute percentage miss per week, weeks scored) over the weeks
    with a positive actual. None when no week can be scored, and (Codex
    C361-2) None when the forecast leaves out any of those weeks or gives a
    value that is not a finite number: every model is scored on the same
    weeks, and an incomplete forecast can never win."""
    need = {w for w, v in actual.items() if isinstance(v, (int, float)) and math.isfinite(v) and v > 0}
    got = {}
    for r in rows or []:
        w, x = r.get("week"), r.get("expected")
        if w in need:
            if not isinstance(x, (int, float)) or isinstance(x, bool) or not math.isfinite(x):
                return None, 0
            got[w] = x
    if not need or set(got) != need:
        return None, len(got)
    errs = [abs(got[w] - actual[w]) / actual[w] for w in need]
    return sum(errs) / len(errs), len(errs)


# --------------------------------------------------------------- backtest

def last_q4_origin(today: dt.date) -> dt.date:
    """The first Monday on or after Oct 1 of the last finished Q4: the
    latest such Monday whose HORIZON weeks all ended before today (review
    R361-O5: early January still tests the Q4 before)."""
    for year in (today.year - 1, today.year - 2):
        d = dt.date(year, 10, 1)
        d += dt.timedelta(days=(7 - d.weekday()) % 7)
        if d + dt.timedelta(weeks=HORIZON) <= monday(today):
            return d
    return d


def judge(scored: dict, model: str, bases) -> dict:
    """The verdict for one metric and tier from {client: {model: miss}}: it
    wins when its median miss is below every baseline's median miss and it
    beats every baseline on at least half the clients."""
    v = {"won": False, "model": None, "baselines": {}, "clients": len(scored), "wins": 0}
    if scored:
        v["model"] = statistics.median(ms[model] for ms in scored.values())
        v["baselines"] = {b: statistics.median(ms[b] for ms in scored.values()) for b in bases}
        v["wins"] = sum(1 for ms in scored.values() if all(ms[model] < ms[b] for b in bases))
        v["won"] = (all(v["model"] < m for m in v["baselines"].values())
                    and v["wins"] * 2 >= len(scored))
    return v


def backtest(clients: dict, today: dt.date, Prophet=None) -> dict:
    """clients: {slug: daily rows}. Returns {"origin", "rows" (one per
    client, metric, tier and model with its miss), "verdict" {(metric,
    tier): {"won", "model", "baselines", "clients"}}}. Every forecast sees
    only data before the origin; the actuals are the 13 weeks from it."""
    origin = last_q4_origin(today)
    Prophet = Prophet if Prophet is not None else _prophet()
    wk = {slug: weekly(d, today, history_start(today)) for slug, d in clients.items()}
    rows: list[dict] = []
    per: dict = {}
    for metric in METRICS:
        all_s = {slug: series(w, metric) for slug, w in wk.items()}
        for slug, s in sorted(all_s.items()):
            if history_check(s, origin)["tier"] != 2:
                continue
            actual = {w: v for w, v in s.items() if origin <= w < origin + dt.timedelta(weeks=HORIZON)}
            if not actual:
                continue
            cands = {}
            if Prophet is not None:
                try:
                    cands[(2, "prophet")] = prophet_weekly(s, origin, HORIZON, Prophet)[0]
                except Exception:  # noqa: BLE001 - a failed fit counts as no forecast, never a win
                    cands[(2, "prophet")] = []
            cands[(2, "same_week_last_year")] = same_week_last_year(s, origin, HORIZON)
            cands[(2, "weekday")] = weekday_weekly(clients[slug], origin, HORIZON, metric)
            # Tier 3: the same client cut to its last 26 weeks before the origin.
            cut = {w: v for w, v in s.items() if origin - dt.timedelta(weeks=TREND_WEEKS) <= w < origin}
            # Review R361-B2: the season is borrowed from the other clients
            # only, as it would be for a client with 6 months live.
            season = agency_season([o for k, o in all_s.items() if k != slug], origin)
            if season is not None:
                cands[(3, "borrowed_season")] = borrowed_forecast(cut, origin, HORIZON, season)
            cands[(3, "trend_line")] = trend_line(cut, origin, HORIZON)
            for (tier, model), fc in cands.items():
                m, n = miss(fc, actual)
                rows.append({"client_slug": slug, "metric": metric, "tier": tier, "model": model,
                             "miss": m, "weeks": n})
                per.setdefault((metric, tier), {}).setdefault(slug, {})[model] = m
    verdict = {}
    for metric in METRICS:
        for tier, model, bases in ((2, "prophet", ("same_week_last_year", "weekday")),
                                   (3, "borrowed_season", ("trend_line",))):
            got = per.get((metric, tier), {})
            scored = {slug: ms for slug, ms in got.items() if ms.get(model) is not None
                      and all(ms.get(b) is not None for b in bases)}
            verdict[(metric, tier)] = judge(scored, model, bases)
    return {"origin": origin, "rows": rows, "verdict": verdict}


# --------------------------------------------------------------- forecast

def build_rows(slug: str, daily, today: dt.date, verdict: dict, seasons: dict,
               Prophet=None) -> list[dict]:
    """The client's meta_longview rows for tonight: per metric either
    HORIZON forecast weeks from this week's Monday (status "forecast"), or
    one "unknown" row with the reason for the page's "?"."""
    origin = monday(today)
    Prophet = Prophet if Prophet is not None else _prophet()
    wk = weekly(daily, today, history_start(today))
    out = []
    for metric in METRICS:
        s = series(wk, metric)
        check = history_check(s, origin)
        tier, rows, lift, engine, season_src, reason = check["tier"], [], None, "", "", ""
        if tier == 2 and verdict.get((metric, 2), {}).get("won") and Prophet is not None:
            try:
                rows, lift = prophet_weekly(s, origin, HORIZON, Prophet)
                engine, season_src = "prophet", "own"
            except Exception:  # noqa: BLE001 - a failed fit is the "?", never a weaker guess
                rows, reason = [], "The long view could not be made tonight; it is tried again tomorrow."
        elif tier == 3 and verdict.get((metric, 3), {}).get("won") and seasons.get(metric):
            rows = borrowed_forecast(s, origin, HORIZON, seasons[metric])
            lift = season_q4_lift(seasons[metric])
            engine, season_src = "borrowed_season", "agency"
        elif tier is None:
            reason = unknown_reason(metric, check)
        elif tier == 3 and not seasons.get(metric):
            reason = ("Not enough history yet for a yearly season. This needs 12 months of "
                      f"{LABEL[metric]}; this client has {months(check['have_weeks'])}, and the agency "
                      f"has fewer than {SEASON_MIN_CLIENTS} clients with a full year to borrow one from.")
        elif tier == 2 and Prophet is None:
            reason = "The long view could not be made tonight; it is tried again tomorrow."
        elif not verdict.get((metric, tier), {}).get("clients"):
            # Review R361-O2: nothing to test on is not a loss.
            reason = (f"The long view for {LABEL[metric]} has not been tested yet: no client had the "
                      "history to test it on last year's Q4, so none is shown.")
        else:
            reason = (f"The long view for {LABEL[metric]} did not beat a simpler forecast in testing "
                      "on last year's Q4, so none is shown.")
        common = {"client_slug": slug, "metric": metric, "tier": str(tier or ""),
                  "have_months": float(months(check["have_weeks"])), "origin": origin.isoformat(),
                  "made_on": today.isoformat()}
        if rows:
            for r in rows:
                out.append({**common, "date": r["week"].isoformat(), "status": "forecast",
                            "expected": round(r["expected"], 4), "lo": round(r["lo"], 4),
                            "hi": round(r["hi"], 4), "engine": engine, "season": season_src,
                            "q4_lift": round(lift, 4) if lift is not None else None, "reason": ""})
        else:
            out.append({**common, "date": origin.isoformat(), "status": "unknown", "expected": None,
                        "lo": None, "hi": None, "engine": "", "season": "", "q4_lift": None,
                        "reason": reason or "The long view could not be made tonight; it is tried again tomorrow."})
    return out


def q4_note(metric: str, lift: float | None, season: str) -> str:
    """The page's call out when the model finds a Q4 rise in CPM."""
    if metric != "cpm" or lift is None or lift < Q4_LIFT_NOTE:
        return ""
    whose = "this client's history" if season == "own" else "agency history"
    return f"CPM usually rises about {round(lift * 100)}% in Q4 ({whose})."


# -------------------------------------------------------------------- job

DAILY_SQL = ("SELECT date, SUM(spend) AS spend, SUM(impressions) AS impressions, "
             "SUM(link_clicks) AS link_clicks FROM `{p}.meta_campaigns` "
             "WHERE client_slug = @slug AND date BETWEEN @start AND @end GROUP BY date ORDER BY date")


def history_start(today: dt.date) -> dt.date:
    """Review R361-B1: the first day read. HISTORY_DAYS back, or further when
    the backtest's Q4 needs a full year (plus a week) before it, so late
    December still has 52 weeks before last October."""
    return min(today - dt.timedelta(days=HISTORY_DAYS),
               last_q4_origin(today) - dt.timedelta(weeks=TIER2_WEEKS + 2))


def _read(slug: str, load_bq, config, today: dt.date) -> list[dict]:
    bq = load_bq.bigquery
    job = load_bq.bq().query(
        DAILY_SQL.format(p=f"{config.GCP_PROJECT}.{config.BQ_DATASET}"),
        job_config=bq.QueryJobConfig(query_parameters=[
            bq.ScalarQueryParameter("slug", "STRING", slug),
            bq.ScalarQueryParameter("start", "DATE", history_start(today)),
            bq.ScalarQueryParameter("end", "DATE", today - dt.timedelta(days=1))]))
    return [dict(r) for r in job.result()]


def run(clients: list[dict], run_id: str, load_bq, config, today: dt.date | None = None,
        Prophet=None) -> list[str]:
    """Every Meta client: read, backtest, then store tonight's rows. One
    client's read or write failure is its own line; the rest go on. Never
    raises."""
    today = today or dt.date.today()
    lines: list[str] = []
    daily: dict = {}
    for c in clients or []:
        slug = str(c.get("client_slug") or "") if isinstance(c, dict) else ""
        if not slug:
            continue
        try:
            daily[slug] = _read(slug, load_bq, config, today)
        except Exception as e:  # noqa: BLE001
            _say(run_id, slug, 0, "error", f"read {type(e).__name__}: {str(e)[:200]}")
            lines.append(f"longview/{slug}: ERROR ({type(e).__name__})")
    if not daily:
        return lines
    # Codex C361-1: one agency's clients never inform another's forecast.
    # Clients are grouped by their organization; a client whose organization
    # is not recorded is a group of its own (it borrows nothing and lends
    # nothing). Each group gets its own backtest, verdicts and seasons.
    orgs = {}
    for c in clients or []:
        slug = str(c.get("client_slug") or "") if isinstance(c, dict) else ""
        if slug in daily:
            orgs[slug] = org_key(c)
    groups: dict = {}
    for slug, d in daily.items():
        groups.setdefault(orgs.get(slug) or ("solo:" + slug), {})[slug] = d
    Prophet = Prophet if Prophet is not None else _prophet()
    for key, members in sorted(groups.items()):
        lines += _run_group(key, members, run_id, load_bq, today, Prophet)
    return lines


def org_key(client) -> str:
    """The group a client's history is shared in: its organization id, or
    "" when none is recorded (that client stands alone)."""
    oid = str((client or {}).get("org_id") or "").strip() if isinstance(client, dict) else ""
    return ("org:" + oid) if re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", oid) else ""


def verdict_slug(key: str) -> str:
    """The backtest verdict rows' client_slug for one group."""
    return AGENCY + ":" + key


def _run_group(key: str, daily: dict, run_id: str, load_bq, today: dt.date, Prophet) -> list[str]:
    lines: list[str] = []
    agency = verdict_slug(key)
    try:
        bt = backtest(daily, today, Prophet)
        origin = monday(today)
        wk = {slug: weekly(d, today, history_start(today)) for slug, d in daily.items()}
        seasons = {m: agency_season([series(w, m) for w in wk.values()], origin) for m in METRICS}
    except Exception as e:  # noqa: BLE001 - no backtest means no tier ships tonight
        _say(run_id, agency, 0, "error", f"backtest {type(e).__name__}: {str(e)[:200]}")
        return lines + [f"longview/{agency}: ERROR ({type(e).__name__})"]
    made = today.isoformat()
    bt_rows: dict = {}
    for r in bt["rows"]:
        bt_rows.setdefault(r["client_slug"], []).append({
            "date": bt["origin"].isoformat(), "client_slug": r["client_slug"], "metric": r["metric"],
            "tier": str(r["tier"]), "model": r["model"],
            "miss": round(r["miss"], 6) if r["miss"] is not None else None,
            "weeks": float(r["weeks"]), "verdict": "", "made_on": made})
    for (metric, tier), v in bt["verdict"].items():
        bt_rows.setdefault(agency, []).append({
            "date": bt["origin"].isoformat(), "client_slug": agency, "metric": metric, "tier": str(tier),
            "model": "prophet" if tier == 2 else "borrowed_season",
            "miss": round(v["model"], 6) if v["model"] is not None else None, "weeks": float(v["clients"]),
            "verdict": ("won" if v["won"] else "lost" if v["clients"] else "untested"), "made_on": made})
        for b, m in v["baselines"].items():
            bt_rows[agency].append({"date": bt["origin"].isoformat(), "client_slug": agency, "metric": metric,
                                    "tier": str(tier), "model": b, "miss": round(m, 6), "weeks": float(v["clients"]),
                                    "verdict": "baseline", "made_on": made})
    won = sorted(f"{m} tier {t}" for (m, t), v in bt["verdict"].items() if v["won"])
    try:
        load_bq.ensure_table(BT_TABLE)
        for slug, rows in sorted(bt_rows.items()):
            load_bq.replace_all(BT_TABLE, slug, rows)
        _say(run_id, agency, len(bt["rows"]), "ok", "won: " + (", ".join(won) or "none"))
    except Exception as e:  # noqa: BLE001 - the forecasts still go on; the line says what failed
        _say(run_id, agency, 0, "error", f"backtest write {type(e).__name__}: {str(e)[:200]}")
        lines.append(f"longview/{agency}: ERROR ({type(e).__name__})")
    ensured = False
    for slug, d in sorted(daily.items()):
        try:
            rows = build_rows(slug, d, today, bt["verdict"], seasons, Prophet)
            if not ensured:
                load_bq.ensure_table(TABLE)
                ensured = True
            n = load_bq.replace_all(TABLE, slug, rows)
            shown = sorted({r["metric"] for r in rows if r["status"] == "forecast"})
            _say(run_id, slug, n, "ok", "forecast: " + (", ".join(shown) or "none"))
            lines.append(f"longview/{slug}: {n} ({', '.join(shown) or 'all ?'})")
        except Exception as e:  # noqa: BLE001 - one client's failure never stops the loop
            _say(run_id, slug, 0, "error", f"{type(e).__name__}: {str(e)[:200]}")
            lines.append(f"longview/{slug}: ERROR ({type(e).__name__})")
    return lines


def _say(run_id: str, slug: str, n: int, state: str, note: str) -> None:
    """One structured line for Cloud Logging. Never raises."""
    try:
        print(json.dumps({"longview_run": {"run_id": run_id, "client": slug, "rows": n, "state": state,
                                           "note": note}}), flush=True)
    except Exception:  # noqa: BLE001
        pass
