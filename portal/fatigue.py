"""Primary fatigue policy. Exact account dates, one completed publication, Link CTR only."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def evaluate(row, now=None):
    result = {"state": "unavailable", "reason": "The matching report bundle is unavailable.",
              "frequency": None, "ctr": None, "baseline_ctr": None}
    try:
        tz = ZoneInfo(str(row.get("report_timezone") or ""))
        today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
        # The bundle must be internally consistent (seven complete days,
        # and the baseline the 23 days before them) and no older than one
        # account day: the daily read lands at 5:20 AM and a card that went
        # dark between midnight and the read would be honest about the
        # wrong thing. Anything older than that is unavailable, said so.
        f7_since = datetime.strptime(str(row.get("f7_since")), "%Y-%m-%d").date()
        f7_until = datetime.strptime(str(row.get("f7_until")), "%Y-%m-%d").date()
        b_since = datetime.strptime(str(row.get("baseline_since")), "%Y-%m-%d").date()
        b_until = datetime.strptime(str(row.get("baseline_until")), "%Y-%m-%d").date()
        if not (f7_until == f7_since + timedelta(days=6) and b_until == f7_since - timedelta(days=1)
                and b_since == f7_since - timedelta(days=23)):
            result["reason"] = "The report does not cover seven complete account days and their own days 8 to 30 baseline."
            return result
        # Three separate facts about the bundle, each carried on its own:
        # what it covers (period), whether its publication was confirmed
        # complete (completed), and how old it is (age; expired when older
        # than one account day). The mathematics below use only the bundle's
        # own operands. Whether a newer read ran, failed or is still to come
        # is decided by freshness() from the recorded run, never inferred
        # from the bundle's age.
        result["period"] = f"{f7_since} to {f7_until}"
        result["completed"] = bool((row.get("report_complete") is True or row.get("report_complete") == "true")
                                   and row.get("report_run_id"))
        age = (today - timedelta(days=1) - f7_until).days
        result["age"] = age
        result["expired"] = age < 0 or age > 1
        if result["expired"]:
            result["reason"] = (f"The read covers {f7_since} to {f7_until}; a read for the current seven complete "
                                "account days has not been published.")
            return result
        if not result["completed"]:
            result["reason"] = "The report's publication was not confirmed complete; it is not a completed read."
            return result
        values = {}
        for key in ("freq_7", "impr_7", "clicks_7", "baseline_impressions", "baseline_link_clicks"):
            raw = row.get(key)
            if raw is None or raw == "":
                result["reason"] = "A required report operand is missing. Missing evidence is not zero."
                return result
            value = Decimal(str(raw))
            if not value.is_finite() or value < 0:
                return result
            values[key] = value
    except (ValueError, TypeError, InvalidOperation, ZoneInfoNotFoundError):
        result["reason"] = "The report timezone or a required operand is invalid."
        return result
    freq, impr, clicks, bi, bc = (values[k] for k in
        ("freq_7", "impr_7", "clicks_7", "baseline_impressions", "baseline_link_clicks"))
    result["frequency"] = float(freq)
    if impr == 0:
        result.update(state="no delivery", reason="No impressions in the completed seven day read.")
        return result
    result["ctr"] = float(clicks / impr)
    if freq <= 0:
        return result
    if impr < 1000:
        result.update(state="low volume", reason=f"{impr:,.0f} impressions; the evidence floor is 1,000.")
        return result
    if bi <= 0 or bc <= 0:
        result["reason"] = "No positive Link CTR baseline on this ad's own days 8 to 30."
        return result
    result["baseline_ctr"] = float(bc / bi)
    # Cross multiplication avoids rounding a ratio onto the strict 15% boundary.
    fired_f = freq > Decimal("2.5")
    fired_c = clicks * bi * 100 < bc * impr * 85
    result["state"] = "refresh signal" if fired_f and fired_c else "not triggered"
    result["reason"] = (f"Seven day frequency {freq:.2f} is {'over' if fired_f else 'not over'} 2.5; "
                        f"Link CTR {clicks / impr * 100:.2f}% is {'more' if fired_c else 'not more'} than 15% below "
                        f"this ad's baseline {bc / bi * 100:.2f}%. Both must hold. "
                        "A signal proposes a fresh variant of the same message; do not pause it.")
    return result


def _instant(value, tz):
    """A timestamp as the warehouse hands it over (epoch seconds, possibly as a
    string, or an ISO text) in the account timezone; None when unreadable."""
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).astimezone(tz)
    except (ValueError, TypeError, OverflowError):
        pass
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(tz)
    except (ValueError, TypeError):
        return None


def freshness(policy, row, run=None, now=None):
    """The read's freshness, stated from evidence, beside the result.

    policy: evaluate()'s result. row: the bundle row (f7_date, report_pulled_at,
    report_timezone). run: the latest recorded ads_7d run for this client as
    {"status", "ts"} (ts in epoch seconds, UTC) or None when no run evidence
    was read. Returns {"label", "detail", "stale", "expired", "completed"}.

    Existence, completion and age are separate facts. A bundle that exists
    keeps its period and its report pull time (the extractor's time, in the
    account timezone; not a warehouse commit time) whatever its age: an
    expired one is labelled expired, never absent; an unconfirmed publication
    is labelled unconfirmed and never counted as a completed read. Only a
    bundle with no usable dates is "no completed read". What happened to a
    newer read is said only from the recorded run: recorded today (failed,
    ran without this ad, kept the previous rows), last recorded before today
    (not recorded yet), or recorded before this bundle's own pull time (no
    matching run log confirmation). Without run evidence the wording is
    neutral. Nothing infers from the bundle's age that no run occurred.
    """
    out = {"label": "no completed read", "detail": policy.get("reason", ""), "stale": False,
           "expired": False, "completed": False}
    if policy.get("age") is None:
        return out
    tz = None
    try:
        tz = ZoneInfo(str(row.get("report_timezone") or ""))
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        pass
    pulled = _instant(row.get("report_pulled_at"), tz) if tz else None
    read = (f"pulled {pulled.strftime('%Y-%m-%d %H:%M')} {pulled.tzname() or ''}".strip()
            if pulled else f"read {str(row.get('f7_date') or '').strip()}")
    out["completed"] = bool(policy.get("completed"))
    if not out["completed"]:
        out.update(label=f"{read}, publication unconfirmed",
                   detail="the report's publication was not confirmed complete; it is not counted as a completed read")
        return out
    if policy.get("expired"):
        out.update(label=f"{read}, expired", expired=True,
                   detail="this completed read is too old to support a current signal; a read for the current seven complete account days has not been published")
        return out
    age = policy.get("age")
    if age == 0:
        out.update(label=read, detail="the current account day's completed read")
        return out
    out.update(label=f"{read}, the previous account day's", stale=True,
               detail="a newer completed read is unavailable")
    if tz is None:
        return out
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()
    ran = _instant((run or {}).get("ts"), tz)
    if ran is None:
        return out
    when = ran.strftime("%H:%M")
    status = str((run or {}).get("status") or "").upper()
    if pulled and ran < pulled:
        out["detail"] = (f"no matching run log confirmation is available for this read "
                         f"(last recorded run {ran.date()} {when}, before this read's pull time)")
    elif ran.date() < today:
        out["detail"] = f"today's read is not recorded yet (last recorded {ran.date()} {when})"
    elif status == "ERROR":
        out["detail"] = f"today's read failed at {when}; the previous read stays until a completed one lands"
    elif status == "WARN":
        out["detail"] = f"today's read at {when} recorded no new rows and kept the previous read"
    elif status == "OK":
        out["detail"] = f"today's read at {when} completed without this ad"
    return out
