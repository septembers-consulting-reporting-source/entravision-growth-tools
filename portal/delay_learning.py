"""How long each counted conversion action takes to finish arriving, learned
from this account's own reads (round 142, revised after Codex's review).

Every audit read (the Brain's pass runs one a day) records, per conversion
action (by its id, never its name) and per interaction day, the conversions
Google reports for that day as of the read. A day keeps growing while late
conversions and imports (GA4, offline uploads) land. Kept read after read,
that history says how long a day takes to stop changing.

  observe    folds one read into the record: only changes are kept per day,
             with the age (days since the interaction day) they were seen
             at, and the read day itself, so a missing read is a gap, never
             a zero
  estimate   from mature days only (seen from their first days and still
             followed at least MATURE_AGE days later): the age of each day's
             last material change, pooled across the counted actions and
             weighted by conversions, at the 95th percentile. The backtest is
             the share of those days' conversions that arrived after that
             age. Google's own lag split (counted from the impression, not the
             click) is kept beside it as a check, never added to it.
  promote    a person uses the learned delay after reading its backtest;
             until then it is shadow only and certifies nothing

A known longer delay is never replaced by a shorter one on thin data: with
fewer than MIN_DAYS mature days the status is collecting. Nothing here reads
or writes an account.
"""
from __future__ import annotations

import datetime as dt
import math

MATURE_AGE = 45        # a day is mature once followed this long
FIRST_SEEN = 7         # and first seen within this many days of itself
MIN_DAYS = 20          # mature days before an estimate is offered
KEEP_DAYS = 180        # interaction days kept
READS_KEPT = 200
MATERIAL = 0.01        # a change of 1% of the day's final count (at least half a conversion)
PCT = 0.95


def _d(value):
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _f(v):
    if isinstance(v, bool):
        return None
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) and out >= 0 else None


def observe(held: dict | None, signals: dict | None, today: dt.date, counted: list | None = None) -> dict:
    """The record after one read. `signals` is ads_reads.read_delay_signals;
    `counted` the ids of the actions the client counts (primary, in
    Conversions). A read that failed changes nothing but is listed."""
    rec = {"actions": {}, "reads": [], "lag": {}, "errors": {}}
    rec.update({k: v for k, v in (held or {}).items() if k in ("actions", "reads", "lag", "promoted", "summary")})
    rec["actions"] = {k: dict(v) for k, v in (rec.get("actions") or {}).items()}
    sig = signals or {}
    rec["errors"] = dict(sig.get("errors") or {})
    day = today.isoformat()
    cohorts = sig.get("cohorts")
    if cohorts is not None:
        if day not in rec["reads"]:
            rec["reads"] = (list(rec["reads"]) + [day])[-READS_KEPT:]
        keep = set(str(a) for a in counted) if counted is not None else None
        for aid, days in cohorts.items():
            if keep is not None and str(aid) not in keep:
                continue
            slot = rec["actions"].setdefault(str(aid), {"days": {}})
            slot["days"] = dict(slot.get("days") or {})
            slot["last_seen"] = dict(slot.get("last_seen") or {})
            for date, value in (days or {}).items():
                d0 = _d(date)
                v = _f(value)
                if d0 is None or v is None:
                    continue
                age = (today - d0).days
                if age < 0:
                    continue
                seen = list(slot["days"].get(date) or [])
                if seen and age < seen[-1][0]:
                    continue
                if not seen or abs(seen[-1][1] - v) > 1e-9:
                    seen.append([age, round(v, 4)])
                slot["days"][date] = seen
                slot["last_seen"][date] = age
    if sig.get("lag") is not None:
        rec["lag"] = {str(a): dict(v) for a, v in (sig.get("lag") or {}).items()
                      if counted is None or str(a) in set(str(c) for c in counted)}
    if counted is not None:
        rec["actions"] = {k: v for k, v in rec["actions"].items() if k in set(map(str, counted))}
    # Drop days past the horizon.
    cutoff = today - dt.timedelta(days=KEEP_DAYS)
    for slot in rec["actions"].values():
        slot["days"] = {k: v for k, v in (slot.get("days") or {}).items() if (_d(k) or today) >= cutoff}
        slot["last_seen"] = {k: v for k, v in (slot.get("last_seen") or {}).items() if k in slot["days"]}
    rec["updated_at"] = day
    rec["summary"] = estimate(rec, today)
    return rec


def _followed(rec: dict, d0: dt.date, today: dt.date) -> bool:
    """Seen from its first days and still followed at MATURE_AGE: reads
    exist near both ends (a missing read is a gap, not a zero)."""
    reads = [x for x in (_d(r) for r in rec.get("reads") or []) if x]
    early = any(0 <= (r - d0).days <= FIRST_SEEN for r in reads)
    late = any((r - d0).days >= MATURE_AGE for r in reads)
    return early and late and (today - d0).days >= MATURE_AGE


def _settle(seen: list) -> tuple[int, float] | None:
    """(age of the last material change, final count) for one day."""
    if not seen:
        return None
    final = seen[-1][1]
    if final <= 0:
        return None
    step = max(MATERIAL * final, 0.5)
    last, prev = seen[0][0], seen[0][1]
    for age, v in seen[1:]:
        if abs(v - prev) >= step:
            last = age
            # Compare against the last material observation, so repeated small
            # revisions accumulate instead of disappearing from the estimate.
            prev = v
    return int(last), float(final)


def _value_at(seen: list, age: int) -> float:
    v = 0.0
    for a, x in seen:
        if a <= age:
            v = x
    return v


def lag_p95(lag: dict) -> int | None:
    """Google's own split, pooled across the counted actions: the top of the
    bucket holding the 95th percentile, in days (counted from the impression)."""
    try:
        from ads_reads import LAG_BUCKET_DAYS
    except ImportError:  # pragma: no cover
        from portal.ads_reads import LAG_BUCKET_DAYS
    tot = {}
    for buckets in (lag or {}).values():
        for b, v in (buckets or {}).items():
            if b in LAG_BUCKET_DAYS and _f(v):
                tot[LAG_BUCKET_DAYS[b]] = tot.get(LAG_BUCKET_DAYS[b], 0.0) + float(v)
    s = sum(tot.values())
    if s <= 0:
        return None
    run = 0.0
    for days in sorted(tot):
        run += tot[days]
        if run >= PCT * s:
            return days
    return max(tot)


def estimate(rec: dict, today: dt.date) -> dict:
    """{status: collecting | established, days, late_share, mature_days,
    lag_p95, basis}."""
    pts, mature, dates = [], [], set()
    for aid, slot in (rec.get("actions") or {}).items():
        for date, seen in (slot.get("days") or {}).items():
            d0 = _d(date)
            # Global read dates do not prove this particular cohort was seen.
            # Legacy records use their last actual change as the conservative
            # endpoint until a fresh observation supplies last_seen.
            last_seen = (slot.get("last_seen") or {}).get(date, seen[-1][0] if seen else -1)
            if (d0 is None or not seen or not 0 <= seen[0][0] <= FIRST_SEEN
                    or last_seen < MATURE_AGE or (today - d0).days < MATURE_AGE):
                continue
            got = _settle(seen)
            if got is None:
                continue
            pts.append(got)
            mature.append(seen)
            dates.add(date)
    out = {"mature_days": len(dates), "lag_p95": lag_p95(rec.get("lag") or {}), "status": "collecting",
           "basis": "interaction day to the read where its count stopped changing, 95th percentile by conversions"}
    if len(dates) < MIN_DAYS:
        out.update(days=None, late_share=None,
                   why=f"{len(dates)} of {MIN_DAYS} mature days so far; a day matures after {MATURE_AGE} days of reads.")
        return out
    total = sum(w for _a, w in pts)
    run, days = 0.0, None
    for age, w in sorted(pts):
        run += w
        if run >= PCT * total:
            days = age
            break
    days = days if days is not None else max(a for a, _w in pts)
    finals = sum(s[-1][1] for s in mature)
    late = sum(max(0.0, s[-1][1] - _value_at(s, days)) for s in mature)
    out.update(status="established", days=int(days), late_share=round(late / finals, 4) if finals else None)
    return out


def promote(rec: dict, actor: str, now: dt.datetime) -> dict:
    """A person uses the learned delay, after reading its backtest."""
    s = (rec or {}).get("summary") or {}
    if s.get("status") != "established" or s.get("days") is None:
        raise ValueError("The learned delay is not established yet, so there is nothing to use.")
    late = _f(s.get("late_share"))
    if late is None or late > 1 - PCT + 1e-9:
        raise ValueError("More than 5% of conversions still arrived after this delay, or the backtest is unknown.")
    out = dict(rec)
    out["promoted"] = {"by": actor, "at": now.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
                       "days": s["days"], "late_share": s.get("late_share")}
    # The promoted figure is the one the summary had when a person read it.
    out["summary"] = dict(s)
    return out
