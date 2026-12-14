"""Geo holdout readout (round 111).

Example Nonprofit launched Meta in nine California cities and held three out on
purpose (Stockton, Victorville, Eureka) "so we can compare them to the ad
cities and prove the ads create real members". Nothing in the product read
that test. This does, from GA4's own city rows, with the business profile
naming the ad cities, the holdout cities and the start date.

Method: difference in differences on the goal count per day. For each group,
the average daily count after the start against the same number of days
before it; the lift is how much more the ad cities grew than the holdout
cities did, expressed against what the ad cities would have done had they
grown like the holdouts. It is an estimate with stated limits (city level
GA4 attribution, small holdout volumes, anything else that changed in only
one group), and it says so every time.

Round 132 (L43): a readout is only a conclusion when its design holds.

  pretrend   the window before the start is split in two; the ad cities'
             growth from the first half to the second, over the holdout
             cities', must sit inside PRETREND_BAND. Outside it the cities
             were already moving apart, and the state is invalid_pretrend:
             no estimate is given.
  coverage   the GA4 city report's collection receipts must be complete for
             every day of both windows (gate); otherwise the state is
             incomplete and no estimate is given.
  design     the cities, the start and the outcome are a versioned design
             record (clients/<slug>/holdout_designs/<version id>), so a
             readout always says which design it read.
  candidate  a finding is a candidate only from a complete, valid readout
             whose interval leaves out zero, scoped to the design's cities.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math


def _norm(s: str) -> str:
    return " ".join(str(s or "").lower().replace(",", " ").split())


def matches(city: str, names: list) -> bool:
    c = _norm(city)
    return any(c == _norm(n) or c.startswith(_norm(n) + " ") for n in names)


MIN_CELL = 10


def readout(rows: list, ad: list, holdout: list, start: dt.date,
            end: dt.date, pre_days: int | None = None, outcome: str = "", coverage: dict | None = None) -> dict:
    """rows: [{date, city, key_events}] (key_events is the outcome count,
    the goal event's count when `outcome` names it). ad/holdout: city names
    from the business profile.

    Round 112 (Codex R11). The estimate is a ratio of growth rates: how much
    the ad cities' daily rate grew after the start, over how much the
    holdout cities' grew (a multiplicative difference in differences). It is
    only made when every one of the four cells (ad before, ad after, holdout
    before, holdout after) holds at least MIN_CELL events; below that the
    readout says which cell is too thin instead of printing a certain looking
    number. Days with no rows for any city are not recorded, which is not
    zero: they are left out of both groups and counted."""
    if not ad or not holdout:
        return {"state": "needs_setup",
                "reason": "Name the ad cities and the holdout cities in the business profile."}
    both = sorted({_norm(c) for c in ad} & {_norm(c) for c in holdout})
    if both:
        return {"state": "needs_setup",
                "reason": f"{', '.join(both)} is in both the ad list and the holdout list; a city can "
                          f"only be one."}
    post_window = (end - start).days + 1
    if post_window < 7:
        return {"state": "too_early", "reason": "Fewer than 7 days since the start date."}
    pre_window = pre_days or min(post_window, 60)
    recorded = set()
    for r in rows or []:
        try:
            recorded.add(dt.date.fromisoformat(str(r.get("date"))[:10]))
        except ValueError:
            pass
    earliest = min(recorded) if recorded else start
    pre_start = max(start - dt.timedelta(days=pre_window), earliest)
    pre_span = [pre_start + dt.timedelta(days=i) for i in range((start - pre_start).days)]
    post_span = [start + dt.timedelta(days=i) for i in range(post_window)]
    pre_days_n = sum(1 for d in pre_span if d in recorded)
    post_days_n = sum(1 for d in post_span if d in recorded)
    unrecorded = (len(pre_span) - pre_days_n) + (len(post_span) - post_days_n)
    if pre_days_n < 7:
        return {"state": "no_baseline",
                "reason": "Fewer than 7 recorded days before the start date, so there is no "
                          "baseline to compare against."}
    if post_days_n < 7:
        return {"state": "too_early", "reason": "Fewer than 7 recorded days since the start date."}
    agg = {"ad": {"pre": 0.0, "post": 0.0}, "hold": {"pre": 0.0, "post": 0.0}}
    seen = {"ad": set(), "hold": set()}
    for r in rows or []:
        try:
            d = dt.date.fromisoformat(str(r.get("date"))[:10])
        except ValueError:
            continue
        group = "ad" if matches(r.get("city"), ad) else "hold" if matches(r.get("city"), holdout) else None
        if group is None:
            continue
        period = "pre" if pre_start <= d < start else "post" if start <= d <= end else None
        if period is None:
            continue
        agg[group][period] += float(r.get("key_events") or 0)
        seen[group].add(r.get("city"))
    rate = {g: {"pre": agg[g]["pre"] / pre_days_n, "post": agg[g]["post"] / post_days_n} for g in agg}
    label = outcome or "key events"
    thin = [f"{'ad' if g == 'ad' else 'holdout'} cities {'before' if p_ == 'pre' else 'after'} the start "
            f"recorded {agg[g][p_]:.0f}"
            for g in ("ad", "hold") for p_ in ("pre", "post") if agg[g][p_] < MIN_CELL]
    base = {"pre_days": pre_days_n, "post_days": post_days_n, "unrecorded_days": unrecorded,
            "rates": rate, "totals": agg, "cities": {g: sorted(seen[g]) for g in seen},
            "outcome": label, "method": "ratio of growth rates (multiplicative difference in differences)"}
    if thin:
        return dict(base, state="insufficient",
                    reason=(f"Too few {label} to estimate: " + "; ".join(thin)
                            + f". Each of the four cells needs at least {MIN_CELL}; a zero or a thin cell "
                              f"would print a certain looking number that is not."))
    trend = pretrend(rows, ad, holdout, pre_start, start, recorded)
    base["pretrend"] = trend
    if not trend.get("valid"):
        return dict(base, state="invalid_pretrend", reason=trend["reason"])
    growth_ad = rate["ad"]["post"] / rate["ad"]["pre"]
    growth_hold = rate["hold"]["post"] / rate["hold"]["pre"]
    ratio = growth_ad / growth_hold
    lift = ratio - 1
    expected = rate["ad"]["pre"] * growth_hold
    incremental_per_day = rate["ad"]["post"] - expected
    se = math.sqrt(sum(1 / agg[g][p_] for g in ("ad", "hold") for p_ in ("pre", "post")))
    band = (ratio * math.exp(-1.96 * se) - 1, ratio * math.exp(1.96 * se) - 1)
    caveats = ["City comes from GA4's own location of each session, not the ad platform's.",
               "Anything that changed in only one group (a local event, a price, a store) biases it.",
               "An estimate under the design's assumptions, not proof that the ads caused the difference."]
    if min(agg["hold"].values()) < 30:
        caveats.insert(0, "The holdout recorded fewer than 30 events in a period; the interval is wide.")
    if unrecorded:
        caveats.append(f"{unrecorded} day{'s' if unrecorded != 1 else ''} in the windows had no GA4 city "
                       f"rows at all; they are left out of both groups, not counted as zero.")
    if not outcome:
        caveats.append("This counts every GA4 key event, not the business's chosen goal; set the goal "
                       "event in the business profile to read the goal itself.")
    out = dict(base, state="complete", lift=lift, band=band, ratio=ratio,
               incremental_per_day=incremental_per_day, caveats=caveats,
               sentence=(f"Ad cities recorded {rate['ad']['post']:.1f} {label} a day after the start against "
                         f"{expected:.1f} expected had they grown like the holdout cities: an estimated "
                         f"{lift * 100:+.0f}% ({band[0] * 100:+.0f}% to {band[1] * 100:+.0f}%), about "
                         f"{incremental_per_day:.1f} a day more than the holdout's growth would predict."))
    return gate(out, coverage) if coverage is not None else out


# ------------------------------------------------------------------ round 132 (L43): validity

# Before the start, the ad cities' growth over the holdout cities' growth
# must sit inside this band; outside it, the two groups were not tracking.
PRETREND_BAND = (0.8, 1.25)
PRETREND_MIN_DAYS = 3
RESULT_FIELDS = ("lift", "band", "ratio", "incremental_per_day", "sentence")


def pretrend(rows: list, ad: list, holdout: list, pre_start: dt.date, start: dt.date, recorded=None) -> dict:
    """The pre window split in two halves by date: each group's daily rate in
    the second half over its first half, and the ad cities' growth over the
    holdout cities'. {valid, ratio, growth: {ad, hold}, halves, reason}. A
    half with fewer than PRETREND_MIN_DAYS recorded days, or a group with
    none of the outcome in a half, cannot be checked, which is not valid."""
    if recorded is None:
        recorded = set()
        for r in rows or []:
            try:
                recorded.add(dt.date.fromisoformat(str(r.get("date"))[:10]))
            except ValueError:
                pass
    span = [pre_start + dt.timedelta(days=i) for i in range((start - pre_start).days)]
    mid = pre_start + dt.timedelta(days=len(span) // 2)
    first = [d for d in span if d < mid and d in recorded]
    second = [d for d in span if d >= mid and d in recorded]
    halves = {"first": [str(mid - dt.timedelta(days=len(span) // 2)), str(mid - dt.timedelta(days=1))],
              "second": [str(mid), str(start - dt.timedelta(days=1))], "days": [len(first), len(second)]}
    if len(first) < PRETREND_MIN_DAYS or len(second) < PRETREND_MIN_DAYS:
        return {"valid": False, "ratio": None, "halves": halves, "checked": False,
                "reason": (f"The window before the start has {len(first)} and {len(second)} recorded days in its "
                           f"two halves, fewer than {PRETREND_MIN_DAYS} in one, so whether the cities tracked each "
                           f"other before the start cannot be checked. No estimate is given.")}
    agg = {"ad": {"a": 0.0, "b": 0.0}, "hold": {"a": 0.0, "b": 0.0}}
    for r in rows or []:
        try:
            d = dt.date.fromisoformat(str(r.get("date"))[:10])
        except ValueError:
            continue
        if not pre_start <= d < start:
            continue
        group = "ad" if matches(r.get("city"), ad) else "hold" if matches(r.get("city"), holdout) else None
        if group:
            agg[group]["a" if d < mid else "b"] += float(r.get("key_events") or 0)
    if any(v == 0 for g in agg.values() for v in g.values()):
        return {"valid": False, "ratio": None, "halves": halves, "checked": False, "totals": agg,
                "reason": ("A group recorded none of the outcome in one half of the window before the start, so "
                           "whether the cities tracked each other cannot be checked. No estimate is given.")}
    growth = {g: (agg[g]["b"] / len(second)) / (agg[g]["a"] / len(first)) for g in agg}
    ratio = growth["ad"] / growth["hold"]
    low, high = PRETREND_BAND
    valid = low <= ratio <= high
    return {"valid": valid, "ratio": ratio, "growth": growth, "halves": halves, "checked": True, "totals": agg,
            "reason": "" if valid else
            (f"Before the start, the ad cities' daily rate changed {(growth['ad'] - 1) * 100:+.0f}% from the first "
             f"half of the window to the second, against {(growth['hold'] - 1) * 100:+.0f}% for the holdout cities: "
             f"they were already moving apart (a ratio of {ratio:.2f}, outside {low:.2f} to {high:.2f}), so a "
             f"difference after the start cannot be read as the ads' effect. No estimate is given.")}


def gate(ro: dict, coverage: dict | None) -> dict:
    """A complete readout whose GA4 city report is not proven collected for
    every day of both windows becomes incomplete, with no estimate. coverage
    is coverage.window_state's answer (None: not read, which is incomplete)."""
    ro = dict(ro or {})
    if ro.get("state") != "complete":
        return ro
    state = (coverage or {}).get("state")
    if state == "complete" and (coverage or {}).get("read_complete", True):
        ro["coverage"] = "complete"
        return ro
    missing = (coverage or {}).get("missing") or []
    days = "; ".join(f"{a} to {b}" if a != b else str(a) for a, b in missing[:4])
    for k in RESULT_FIELDS:
        ro.pop(k, None)
    ro.update(state="incomplete", coverage=state or "unread",
              reason=("The GA4 city report is not proven collected for every day of the two windows"
                      + (f" (missing {days})" if days else " (its collection receipts could not be read)")
                      + ", so no estimate is given."))
    return ro


def design(ad: list, holdout: list, start, outcome: str = "", pre_days: int | None = None,
           method: str = "ratio") -> dict:
    """The design a readout reads: the cities (sorted, as named), the start,
    the outcome, the pre window and (round 363) the method. Its version id
    is a hash of those; the method joins the hash only when it is not the
    default, so every design kept before round 363 keeps its version id."""
    method = method_of(method)
    body = {"ad": sorted(str(c).strip() for c in ad or [] if str(c).strip()),
            "holdout": sorted(str(c).strip() for c in holdout or [] if str(c).strip()),
            "start": str(start)[:10], "outcome": str(outcome or ""), "pre_days": pre_days, "method": method}
    hashed = {k: body[k] for k in ("ad", "holdout", "start", "outcome", "pre_days")}
    if method != "ratio":
        hashed["method"] = method
    body["version_id"] = hashlib.sha256(json.dumps(hashed, sort_keys=True).encode()).hexdigest()[:16]
    return body


def _designs(db, slug):
    return db.collection("clients").document(slug).collection("holdout_designs")


def save_design(db, slug: str, d: dict, *, actor: str, now: dt.datetime) -> dict:
    """The versioned design record, written once per version (the same
    design is the same record). Returns the record: {version, design,
    recorded_at, recorded_by, supersedes}."""
    ref = _designs(db, slug).document(d["version_id"])
    snap = ref.get()
    if getattr(snap, "exists", False):
        return snap.to_dict() or {}
    held = [x.to_dict() or {} for x in _designs(db, slug).stream()]
    latest = max(held, key=lambda x: int(x.get("version") or 0), default=None)
    rec = {"version": int((latest or {}).get("version") or 0) + 1, "design": dict(d),
           "recorded_at": now.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
           "recorded_by": str(actor or "")[:160], "supersedes": (latest or {}).get("design", {}).get("version_id")}
    try:
        ref.create(rec)
    except Exception:  # noqa: BLE001 - another pass wrote the same version first
        again = ref.get()
        return (again.to_dict() or rec) if getattr(again, "exists", False) else rec
    return rec


def result_of(ro: dict) -> str:
    """improved, worse, or "" (no conclusion): only a complete, valid readout
    whose interval leaves out zero concludes anything."""
    if (ro or {}).get("state") != "complete" or not (ro.get("pretrend") or {}).get("valid") \
            or ro.get("coverage") != "complete":
        return ""
    low, high = (ro.get("band") or (None, None))[:2]
    if low is None or high is None:
        return ""
    return "improved" if low > 0 else "worse" if high < 0 else ""


def candidate_for(slug: str, loop_id: str, d: dict, ro: dict, *, observed_on, premises=None):
    """The candidate finding a valid readout makes, scoped to the design's
    cities, or None. The claim states the estimate and its interval as an
    estimate under the design's assumptions."""
    result = result_of(ro)
    if not result:
        return None
    try:
        import findings as F
    except ImportError:  # pragma: no cover
        from portal import findings as F
    band = ro["band"]
    # Round 363 (review O1): a synthetic control design is read against the
    # matched mix of holdout cities, and the claim says so.
    against = "the matched mix of holdout cities'" if ro.get("method") == SC_METHOD else "the holdout cities'"
    claim = (f"With the design of {d.get('start')} (version {d.get('version_id')}), the ad cities' "
             f"{ro.get('outcome') or 'key events'} per day grew an estimated {ro['lift'] * 100:+.0f}% more than "
             f"{against} ({band[0] * 100:+.0f}% to {band[1] * 100:+.0f}%), an estimate under the design's "
             f"assumptions, not proof of cause.")
    evidence = json.dumps({"design": d, "rates": ro.get("rates"), "totals": ro.get("totals"),
                           "pretrend": {k: (ro.get("pretrend") or {}).get(k) for k in ("ratio", "growth", "halves")},
                           "coverage": ro.get("coverage"), "method": ro.get("method"),
                           "caveats": ro.get("caveats")}, sort_keys=True, default=str)[:3900]
    return F.candidate(slug, claim=claim[:300], evidence=evidence,
                       applies_to={"kind": "holdout", "geo": d.get("ad") or [], "holdout_geos": d.get("holdout") or [],
                                   "design": d.get("version_id")},
                       source_ref={"loop_id": loop_id, "change_id": "design:" + str(d.get("version_id"))},
                       result=result, premises=premises or {}, observed_on=observed_on, confounded=False)


def fetch(dash, slug: str, token: str, start: dt.date, end: dt.date, event: str = "") -> tuple:
    """(rows, outcome label). The goal event by city when the pipeline has
    read it (ga4_geo_events) and one is named; otherwise every key event by
    city, labelled as such. A failed goal read falls back and says so."""
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    params = [dash._p("slug", slug), dash._p("s", start, "DATE"), dash._p("e", end, "DATE")]
    if event:
        try:
            rows = dash._rows(
                f"SELECT CAST(date AS STRING) AS date, city, SUM(eventCount) AS key_events "
                f"FROM `{p}.ga4_geo_events` WHERE client_slug=@slug AND eventName=@ev "
                f"AND date BETWEEN @s AND @e GROUP BY date, city",
                params + [dash._p("ev", event)], token)
            cover = dash._rows(
                f"SELECT DISTINCT CAST(date AS STRING) AS date, '' AS city, 0 AS key_events "
                f"FROM `{p}.ga4_geo_events` WHERE client_slug=@slug AND date BETWEEN @s AND @e",
                params, token)
            if rows or cover:
                return rows + cover, event
        except Exception:  # noqa: BLE001 - fall back to all key events, labelled
            pass
    rows = dash._rows(
        f"SELECT CAST(date AS STRING) AS date, city, SUM(keyEvents) AS key_events, "
        f"SUM(sessions) AS sessions FROM `{p}.ga4_geo` WHERE client_slug=@slug "
        f"AND date BETWEEN @s AND @e GROUP BY date, city", params, token)
    return rows, ""


# ------------------------------------------------------------------ round 362 (Meta 5, slice C): synthetic control
#
# GeoLift's idea (github.com/facebookincubator/GeoLift, MIT), rebuilt here in
# plain Python: instead of one holdout total, the ad cities are matched before
# the start by a weighted mix of the holdout cities (weights at least zero,
# adding to one), each city scaled by its own level before the start. After the
# start that mix is what the ad cities would have done without the change. The
# readout keeps every guard of readout() (setup, thin cells, the pretrend, the
# coverage gate) and returns the same result fields, so result_of() and
# candidate_for() read it unchanged. It shows a direction with a confidence
# band, not proof. Nothing calls it yet; slice D wires it into the holdout
# design and the Meta follow up measure.

SC_METHOD = "synthetic control (weighted holdout cities, GeoLift style)"
SC_MAX_FIT_ERROR = 0.25   # mean absolute miss before the start, scaled; above it the mix does not track
SC_ITERATIONS = 2000


def _daily(rows, names, days):
    """{city (as recorded): {date: count}} for the cities in `names`, on `days`."""
    out: dict = {}
    for r in rows or []:
        try:
            d = dt.date.fromisoformat(str(r.get("date"))[:10])
        except ValueError:
            continue
        if d not in days or not matches(r.get("city"), names):
            continue
        try:
            v = float(r.get("key_events") or 0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(v):
            continue
        key = _norm(r.get("city"))
        out.setdefault(key, {})
        out[key][d] = out[key].get(d, 0.0) + max(v, 0.0)
    return out


def simplex_weights(target: list, donors: list, iterations: int = SC_ITERATIONS) -> list:
    """Weights w (each >= 0, adding to 1) that make sum(w_j * donors[j][t])
    closest to target[t] in squared error: exponentiated gradient on the
    simplex, deterministic, no libraries. One donor gets weight 1."""
    k = len(donors)
    if k == 0:
        return []
    if k == 1:
        return [1.0]
    n = len(target)
    w = [1.0 / k] * k
    # Review R362-1: the step follows the loss's curvature (each donor's mean
    # square), not its single largest day, so one sparse city's spike does
    # not freeze the weights.
    scale = max(1e-9, max(sum(x * x for x in d) / max(len(d), 1) for d in donors))
    step = 1.0 / scale
    for _ in range(iterations):
        fit = [sum(w[j] * donors[j][t] for j in range(k)) for t in range(n)]
        grad = [2.0 * sum((fit[t] - target[t]) * donors[j][t] for t in range(n)) / n for j in range(k)]
        top = max(-step * g for g in grad)
        new = [w[j] * math.exp(-step * grad[j] - top) for j in range(k)]
        total = sum(new)
        if total <= 0 or not math.isfinite(total):
            break
        w = [x / total for x in new]
    return w


def readout_sc(rows: list, ad: list, holdout: list, start: dt.date, end: dt.date,
               pre_days: int | None = None, outcome: str = "", coverage: dict | None = None) -> dict:
    """The synthetic control readout. Same inputs and states as readout();
    when readout() would conclude, the estimate is made by the weighted mix of
    holdout cities instead of their total, and the mix must track the ad
    cities before the start (SC_MAX_FIT_ERROR) or the state is
    invalid_pretrend. Adds `weights` (city: share) and `fit_error`."""
    base = readout(rows, ad, holdout, start, end, pre_days, outcome, None)
    if base.get("state") != "complete":
        return base
    for k in RESULT_FIELDS:
        base.pop(k, None)
    recorded = set()
    for r in rows or []:
        try:
            recorded.add(dt.date.fromisoformat(str(r.get("date"))[:10]))
        except ValueError:
            pass
    post_window = (end - start).days + 1
    pre_window = pre_days or min(post_window, 60)
    pre_start = max(start - dt.timedelta(days=pre_window), min(recorded))
    pre = sorted(d for d in recorded if pre_start <= d < start)
    post = sorted(d for d in recorded if start <= d <= end)
    ad_city = _daily(rows, ad, set(pre) | set(post))
    hold_city = _daily(rows, holdout, set(pre) | set(post))
    a = {d: sum(c.get(d, 0.0) for c in ad_city.values()) for d in pre + post}
    a_level = sum(a[d] for d in pre) / len(pre)
    donors, names = [], []
    for name, series in sorted(hold_city.items()):
        level = sum(series.get(d, 0.0) for d in pre) / len(pre)
        if level <= 0:
            continue   # a holdout city with nothing before the start cannot be scaled
        donors.append({d: series.get(d, 0.0) / level for d in pre + post})
        names.append(name)
    if not donors or a_level <= 0:
        return dict(base, state="insufficient", method=SC_METHOD,
                    reason="No holdout city recorded the outcome before the start, so no mix can be made.")
    target = [a[d] / a_level for d in pre]
    w = simplex_weights(target, [[dn[d] for d in pre] for dn in donors])
    synth = {d: sum(w[j] * donors[j][d] for j in range(len(donors))) for d in pre + post}
    fit_error = sum(abs(target[i] - synth[d]) for i, d in enumerate(pre)) / len(pre)
    out = dict(base, method=SC_METHOD, fit_error=fit_error,
               weights={names[j]: round(w[j], 4) for j in range(len(names)) if w[j] >= 0.0005})
    if fit_error > SC_MAX_FIT_ERROR:
        return dict(out, state="invalid_pretrend",
                    reason=(f"Before the start, the best mix of holdout cities missed the ad cities by "
                            f"{fit_error * 100:.0f}% a day on average (more than {SC_MAX_FIT_ERROR * 100:.0f}%), so "
                            f"the mix does not track them and a difference after the start cannot be read as the "
                            f"change's effect. No estimate is given."))
    actual_post = sum(a[d] for d in post)
    expected_post = a_level * sum(synth[d] for d in post)
    if expected_post <= 0:
        return dict(out, state="insufficient",
                    reason="The holdout mix recorded nothing after the start, so there is nothing to compare with.")
    ratio = actual_post / expected_post
    # The band: the day to day misses of the mix before the start (log ratio of
    # actual to the mix), carried to the after window's average with a lag one
    # correction, plus the uncertainty of the before window's own level.
    logs = [math.log(target[i] / synth[d]) for i, d in enumerate(pre) if target[i] > 0 and synth[d] > 0]
    if len(logs) >= 3:
        mean = sum(logs) / len(logs)
        # Degrees of freedom: the weights were fitted on these same days, so
        # their misses look smaller than the misses after the start will be.
        used = sum(1 for x in w if x >= 0.0005)   # review R362-O1: the cities that carry weight
        var = sum((x - mean) ** 2 for x in logs) / max(len(logs) - 1 - used, 1)
        dev = [x - mean for x in logs]
        rho = (sum(dev[i] * dev[i - 1] for i in range(1, len(dev))) / sum(x * x for x in dev)) if var > 0 else 0.0
        rho = min(max(rho, 0.0), 0.9)
        se = math.sqrt(var * (1 + rho) / (1 - rho) * (1 / len(post) + 1 / len(logs)))
    else:
        # Round 363 (review R362, slice D note): too few usable days to size
        # the band is no estimate, never an endless band that a store would
        # keep as a value that is not a number.
        return dict(out, state="insufficient",
                    reason="Too few days before the start had the outcome in both the ad cities and the mix to "
                           "size the band, so no estimate is given.")
    band = (ratio * math.exp(-1.96 * se) - 1, ratio * math.exp(1.96 * se) - 1)
    lift = ratio - 1
    per_day = (actual_post - expected_post) / len(post)
    label = base.get("outcome") or "key events"
    caveats = list(base.get("caveats") or [])
    caveats = [c for c in caveats if "holdout recorded fewer than 30" not in c]
    caveats.insert(0, "A direction with a confidence band, not proof: the mix of holdout cities stands in for what "
                      "the ad cities would have done.")
    if len(donors) == 1:
        caveats.append("Only one holdout city recorded the outcome before the start, so the mix is that city alone.")
    out.update(state="complete", lift=lift, band=band, ratio=ratio, incremental_per_day=per_day, caveats=caveats,
               sentence=(f"Ad cities recorded {actual_post / len(post):.1f} {label} a day after the start against "
                         f"{expected_post / len(post):.1f} expected from the matched mix of holdout cities: an "
                         f"estimated {lift * 100:+.0f}% ({band[0] * 100:+.0f}% to "
                         + f"{band[1] * 100:+.0f}%), about {per_day:.1f} a day more than the mix predicts."))
    return gate(out, coverage) if coverage is not None else out


# ------------------------------------------------------------------ round 363 (Meta 5, slice D): the method
#
# A design names how it is read: "ratio" (readout(), the default and every
# design before round 363) or "synthetic_control" (readout_sc()). The
# business profile's holdout_method chooses it; anything else is the default.

METHODS = ("ratio", "synthetic_control")


def method_of(value) -> str:
    v = str(value or "").strip().lower().replace(" ", "_")
    return v if v in METHODS else "ratio"


def readout_for(method, rows: list, ad: list, holdout: list, start: dt.date, end: dt.date,
                pre_days: int | None = None, outcome: str = "", coverage: dict | None = None) -> dict:
    """The readout the design's method names."""
    fn = readout_sc if method_of(method) == "synthetic_control" else readout
    return fn(rows, ad, holdout, start, end, pre_days, outcome, coverage)
