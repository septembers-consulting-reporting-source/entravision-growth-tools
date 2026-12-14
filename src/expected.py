"""Round 336 (Meta 2, the expected line, slice 1): what each day was expected
to bring, worked out in the nightly job and stored, never on page load.

The Meta plan (claude/september-reporting-meta-plan-2026-10-09.md, "Take
next", item 4) asks for an expected line per day and per account so the
verdict can say "results 22% below what we expected for a Tuesday", pacing
can forecast month end spend, and the silent failure alerts can catch a
sudden drop. This module is the engine and its rows; the page reads them in
the next slice.

How a forecast is made
  * History: the account's daily spend and Meta's default result (the
    client's own primary result) from meta_campaigns, finished days only.
  * Engine: Prophet (github.com/facebook/prophet, MIT) with weekly
    seasonality when it is installed in the job; otherwise a weekday model:
    the median of the same weekday over the last eight weeks, with the 10th
    and 90th percentiles of those days as the band. Both never go below zero.
    Each row names its engine, so the page can say which made it.
  * Honest origins: every forecast is made only from days before its
    origin. Tonight's origin is today (the next 14 days); thirteen weekly
    origins, each a Monday, cover the last thirteen weeks, so a verdict for
    a recent window compares each day with what was expected before it
    happened. Monday origins keep a past day's expected value the same
    from one night to the next for a whole week.
  * Too little history (fewer than 28 days with spend before the origin)
    makes no forecast, for spend and results alike; so does an account
    with no spend in the 7 days before the origin (paused: a day with no
    row is not counted as a zero, so a forecast would expect the old
    level). Days with no row are left out, never counted as zero.

Nothing here reads or writes by itself except run(), which the job calls:
one parameterized read of the client's daily rows and one replace of the
client's rows in meta_expected. The job writes nothing to run_log (review
R336-B1: the client page judges a platform's freshness and its health
checks from run_log, so this job's rows would stand in for the Meta pull);
its lines are the scheduler's response and one structured log line.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import statistics

MIN_DAYS = 28          # days with spend before any forecast is made
HORIZON = 14           # days ahead from tonight's origin
BACK_ORIGINS = 13      # weekly origins (Mondays) before tonight, 7 days each: the last 13 weeks
BACK_DAYS = 7
HISTORY_DAYS = 400     # the read
STALE_DAYS = 7         # no spend this many days before an origin: paused, so no forecast
METRICS = ("spend", "results")
TABLE = "meta_expected"


def _clean(history) -> dict:
    """{date: float} from (date or ISO text, value) pairs; bad values drop."""
    out = {}
    for d, v in history or []:
        try:
            day = d if isinstance(d, dt.date) else dt.date.fromisoformat(str(d)[:10])
            val = float(v)
        except (TypeError, ValueError):
            continue
        if val != val or val in (float("inf"), float("-inf")):
            continue
        out[day] = max(val, 0.0)
    return out


def _pct(vals: list, q: float) -> float:
    s = sorted(vals)
    if not s:
        return 0.0
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def weekday_model(series: dict, origin: dt.date, days: int) -> list[dict]:
    """The fallback: per future day, the same weekday's median over the last
    eight weeks before the origin, banded by its 10th and 90th percentiles.
    A weekday with no history in those weeks is left out."""
    out = []
    for i in range(days):
        day = origin + dt.timedelta(days=i)
        last = day - dt.timedelta(days=7)
        while last >= origin:
            last -= dt.timedelta(days=7)   # the latest same weekday before the origin
        same = [series[d] for d in (last - dt.timedelta(days=7 * k) for k in range(8)) if d in series]
        if not same:
            continue
        out.append({"date": day, "expected": statistics.median(same), "lo": _pct(same, 0.1),
                    "hi": _pct(same, 0.9)})
    return out


def _prophet():
    try:
        from prophet import Prophet  # noqa: PLC0415 - optional, the job's own dependency
    except Exception:  # noqa: BLE001 - not installed, or its compiled model failed to load
        return None
    return Prophet


def prophet_model(series: dict, origin: dt.date, days: int, Prophet) -> list[dict]:
    """Prophet with weekly seasonality, yearly only past two years of
    history, an 80% band; only days before the origin are fitted."""
    import logging  # noqa: PLC0415
    import pandas as pd  # noqa: PLC0415 - comes with Prophet
    for name in ("prophet", "cmdstanpy"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.ERROR)
        for h in lg.handlers:
            h.setLevel(logging.ERROR)
    hist = sorted((d, v) for d, v in series.items() if d < origin)
    df = pd.DataFrame({"ds": [pd.Timestamp(d) for d, _ in hist], "y": [v for _, v in hist]})
    # Review R336-S4: the read is 400 days, too short for a yearly cycle.
    m = Prophet(weekly_seasonality=True, yearly_seasonality=False, daily_seasonality=False,
                interval_width=0.8, uncertainty_samples=200)
    m.fit(df)
    fut = pd.DataFrame({"ds": [pd.Timestamp(origin + dt.timedelta(days=i)) for i in range(days)]})
    fc = m.predict(fut)
    out = []
    for r in fc.itertuples():
        vals = [float(r.yhat), float(r.yhat_lower), float(r.yhat_upper)]
        if not all(math.isfinite(v) for v in vals):
            continue   # review R336-N1: a value that is not a number is left out, never stored
        out.append({"date": r.ds.date(), "expected": max(vals[0], 0.0), "lo": max(vals[1], 0.0),
                    "hi": max(vals[2], 0.0)})
    return out


def eligible(spend_history, origin: dt.date) -> bool:
    """Whether an origin gets a forecast: at least MIN_DAYS days with spend
    before it, and spend within STALE_DAYS before it (review R336-S1, S2)."""
    spent = [d for d, v in _clean(spend_history).items() if d < origin and v > 0]
    return len(spent) >= MIN_DAYS and (origin - max(spent)).days <= STALE_DAYS


def forecast(history, origin: dt.date, days: int, engine: str = "auto",
             spend_history=None) -> tuple[list[dict], str]:
    """(rows, engine used) for `days` days from `origin`, from history
    strictly before it. engine: "auto" (Prophet when installed), "prophet"
    or "weekday". The gate is the spend history (`spend_history`, else this
    history): too little of it, or none lately, gives ([], "")."""
    series = {d: v for d, v in _clean(history).items() if d < origin}
    if not eligible(spend_history if spend_history is not None else history, origin):
        return [], ""
    Prophet = _prophet() if engine in ("auto", "prophet") else None
    if Prophet is not None:
        try:
            return prophet_model(series, origin, days, Prophet), "prophet"
        except Exception:  # noqa: BLE001 - a failed fit falls back, never no line
            pass
    if engine == "prophet":
        return [], ""
    return weekday_model(series, origin, days), "weekday"


def build_rows(slug: str, daily: list[dict], today: dt.date, engine: str = "auto") -> list[dict]:
    """The client's meta_expected rows for tonight: tonight's origin (today,
    HORIZON days) and BACK_ORIGINS weekly origins before it (BACK_DAYS
    each). `daily` rows carry date, spend and results; only finished days
    (before today) are used."""
    out = []
    monday = today - dt.timedelta(days=today.weekday() or 7)   # the latest Monday before today
    origins = [(today, HORIZON)] + [(monday - dt.timedelta(days=BACK_DAYS * k), BACK_DAYS)
                                    for k in range(BACK_ORIGINS)]
    spend = [(r.get("date"), r.get("spend")) for r in daily or [] if r]
    for metric in METRICS:
        hist = [(r.get("date"), r.get(metric)) for r in daily or [] if r]
        for origin, days in origins:
            rows, used = forecast(hist, origin, days, engine, spend_history=spend)
            if origin != today:
                rows = [r for r in rows if r["date"] < today]   # from today on, tonight's origin speaks
            for r in rows:
                out.append({"date": r["date"].isoformat(), "client_slug": slug, "metric": metric,
                            "expected": round(r["expected"], 4), "lo": round(r["lo"], 4), "hi": round(r["hi"], 4),
                            "origin": origin.isoformat(), "engine": used, "made_on": today.isoformat()})
    return out


DAILY_SQL = ("SELECT date, SUM(spend) AS spend, SUM(primary_conversions) AS results "
             "FROM `{p}.meta_campaigns` WHERE client_slug = @slug AND date BETWEEN @start AND @end "
             "GROUP BY date ORDER BY date")


def run(c: dict, run_id: str, load_bq, config, today: dt.date | None = None, engine: str = "weekday") -> list[str]:
    """One client: read its daily rows, build tonight's rows, replace its
    rows in meta_expected. Round 361: the engine defaults to the weekday
    model (decision 7 of Oct 14), since Prophet is now in the job's image. Never raises: a failure is a log line and a run
    line, and the client's previous rows stand."""
    slug = str(c.get("client_slug") or "")
    if not slug:
        return []
    today = today or dt.date.today()
    try:
        bq = load_bq.bigquery
        job = load_bq.bq().query(
            DAILY_SQL.format(p=f"{config.GCP_PROJECT}.{config.BQ_DATASET}"),
            job_config=bq.QueryJobConfig(query_parameters=[
                bq.ScalarQueryParameter("slug", "STRING", slug),
                bq.ScalarQueryParameter("start", "DATE", today - dt.timedelta(days=HISTORY_DAYS)),
                bq.ScalarQueryParameter("end", "DATE", today - dt.timedelta(days=1))]))
        daily = [dict(r) for r in job.result()]
        rows = build_rows(slug, daily, today, engine)
        if not rows:
            _say(run_id, slug, 0, "none", "too little recent spend")
            return [f"expected/{slug}: 0 (too little recent spend)"]
        load_bq.ensure_table(TABLE)
        n = load_bq.replace_all(TABLE, slug, rows)
        engines = sorted({r["engine"] for r in rows})
        _say(run_id, slug, n, "ok", ", ".join(engines))
        return [f"expected/{slug}: {n} ({', '.join(engines)})"]
    except Exception as e:  # noqa: BLE001 - one client's failure never stops the loop
        _say(run_id, slug, 0, "error", f"{type(e).__name__}: {str(e)[:200]}")
        return [f"expected/{slug}: ERROR ({type(e).__name__})"]


def _say(run_id: str, slug: str, n: int, state: str, note: str) -> None:
    """One structured line for Cloud Logging. Never raises."""
    try:
        print(json.dumps({"expected_run": {"run_id": run_id, "client": slug, "rows": n, "state": state,
                                           "note": note}}), flush=True)
    except Exception:  # noqa: BLE001
        pass
