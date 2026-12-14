"""Evidence-bound reach triage. No provider calls or account mutations.

Originally supplied in the Codex round 68 pack. Kept because it was right about
the things that matter: it is pure, it refuses a comparison whose entity does
not match on both sides, it excludes budget loss below campaign level, and it
treats Google's censored impression share values as absent rather than as
numbers.

Strengthened on 2026-09-14 against its author's own review, which listed what it
did not yet check: authorization, date equality, adjacency, timezone, period
overlap, and completeness. Those are in now. The author was right that "pure" is
not the same as "sufficient", and that a module which only proves the two sides
carry the same id has not proved they are comparable.

Inputs are matched entity and period snapshots carrying Google rate fractions,
not percentages. Output is a review signal, never a claim that correlation
proves causation.
"""
import math
from datetime import date, timedelta

# Google does not report impression share precisely at the extremes. Below ten
# percent it returns 0.0999 and above ninety percent it returns 0.9001. Both are
# markers meaning "we will not tell you", and doing arithmetic on either invents
# a figure with a decimal point on it. They are named here because a bare 0.9001
# in a condition is what a future reader deletes as a typo.
CENSORED_LOW = 0.0999
CENSORED_HIGH = 0.9001
CENSORED = (CENSORED_LOW, CENSORED_HIGH)

# How far apart two windows may sit and still be called adjacent. Zero means the
# previous window must end the day before the current one begins.
ADJACENCY_TOLERANCE_DAYS = 0


class ComparisonRefused(ValueError):
    """The two sides cannot be compared, with the reason a person can act on."""


def rate(value):
    """A Google rate fraction, or None when there is not one.

    None means absent or censored. It never means zero, and the caller must
    never treat it as a number.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or not 0 <= value <= 1 or value in CENSORED:
        return None
    return value


def censoring(value):
    """Why a rate is unusable, in Google's terms rather than ours."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "not returned"
    if not math.isfinite(value):
        return "not a number"
    if value == CENSORED_LOW:
        return "censored by Google as under 10 percent"
    if value == CENSORED_HIGH:
        return "censored by Google as over 90 percent"
    if not 0 <= value <= 1:
        return "outside the 0 to 1 range a rate must sit in"
    return ""


def _window(period):
    """A period as (start, end) dates, or a refusal naming what was wrong.

    Accepts 'YYYY-MM-DD..YYYY-MM-DD'. Anything else is refused rather than
    guessed at, because a guessed window is a comparison nobody can check.
    """
    if not isinstance(period, str) or ".." not in period:
        raise ComparisonRefused("A period must read as YYYY-MM-DD..YYYY-MM-DD.")
    start, _sep, end = period.partition("..")
    try:
        first = date.fromisoformat(start.strip())
        last = date.fromisoformat(end.strip())
    except ValueError as exc:
        raise ComparisonRefused(f"That period is not two dates: {exc}") from None
    if last < first:
        raise ComparisonRefused("A period ends after it begins.")
    return first, last


def check_periods(current_period, previous_period, *, account_today=None,
                  require_adjacent=True, require_equal_length=True):
    """Both windows, proved comparable, or a refusal saying why not.

    Four things are checked, and the author of the original module was right
    that none of them were:

    Equal length, because a 30 day window against a 14 day window is not a
    comparison, it is a longer window winning.

    No overlap, because a shared day is counted on both sides and moves the
    delta on its own.

    Adjacency, because two windows with a gap between them leave the gap
    unexplained and the reader assumes there was none.

    Completeness, because a window that includes today is still filling. A
    partial window compared against a whole one manufactures a fall that is not
    there, and that is the single easiest way for this panel to lie.
    """
    now_first, now_last = _window(current_period)
    was_first, was_last = _window(previous_period)

    now_days = (now_last - now_first).days + 1
    was_days = (was_last - was_first).days + 1
    if require_equal_length and now_days != was_days:
        raise ComparisonRefused(
            f"The windows are different lengths ({now_days} days against "
            f"{was_days}), so the change would be the length, not the account.")

    if was_last >= now_first:
        raise ComparisonRefused(
            "The windows overlap, so the shared days are counted on both sides.")

    gap = (now_first - was_last).days - 1
    if require_adjacent and gap > ADJACENCY_TOLERANCE_DAYS:
        raise ComparisonRefused(
            f"There are {gap} days between the two windows. A gap that is not "
            "shown is a gap the reader assumes is not there.")

    # Completeness is judged against the ACCOUNT's today, not the server's.
    # An account on America/New_York is a day behind one on Asia/Tokyo, and
    # using the server's clock silently truncates or over-reads the window.
    if account_today is not None:
        today = (account_today if isinstance(account_today, date)
                 else date.fromisoformat(str(account_today)))
        if now_last >= today:
            raise ComparisonRefused(
                "The current window is still filling, so it cannot be compared "
                "with a finished one. Choose a window that ended yesterday or "
                "earlier.")
    return {"currentDays": now_days, "previousDays": was_days, "gapDays": gap}


def check_authorization(current, authorized_customer_id):
    """The entity belongs to the account this request is authorized for.

    Two browser supplied identities matching each other proves only that the
    browser is consistent with itself. The original module checked that and
    stopped there. What matters is that both sides belong to the customer whose
    credentials are about to be used, which only the server knows.
    """
    held = str(authorized_customer_id or "").strip()
    if not held:
        raise ComparisonRefused("No authorized account was supplied.")
    if str(current.get("customer_id") or "").strip() != held:
        raise ComparisonRefused(
            "That resource does not belong to the account this request is "
            "authorized for.")
    resource = str(current.get("resource_name") or "")
    if not resource.startswith(f"customers/{held}/"):
        raise ComparisonRefused(
            "The resource name is not under the authorized account.")


def diagnose(current, previous, context, *, authorized_customer_id=None,
             account_today=None, require_adjacent=True,
             require_equal_length=True):
    """One entity, two comparable windows, a direction and its limits.

    Returns findings, never a recommendation to spend. A worsening loss is an
    adverse direction and a reason to look; it is not evidence that the budget
    should go up, and the limitations say so.
    """
    identity = ("customer_id", "level", "resource_name")
    if any(not current.get(k) or current.get(k) != previous.get(k)
           for k in identity):
        raise ComparisonRefused(
            "Comparison must use the same account, level and resource.")
    if current["level"] not in ("campaign", "adgroup", "keyword"):
        raise ComparisonRefused("Unsupported diagnosis level.")
    if not current.get("period") or not previous.get("period"):
        raise ComparisonRefused("Both date windows are required.")
    if authorized_customer_id is not None:
        check_authorization(current, authorized_customer_id)
    windows = check_periods(current["period"], previous["period"],
                            account_today=account_today,
                            require_adjacent=require_adjacent,
                            require_equal_length=require_equal_length)

    findings = []
    for metric in ("lost_rank", "lost_budget"):
        # Budget loss is a campaign fact. A keyword does not have a budget, and
        # attributing a campaign's budget loss to one of its keywords would be
        # the panel inventing a cause.
        if metric == "lost_budget" and current["level"] != "campaign":
            continue
        raw_now, raw_before = current.get(metric), previous.get(metric)
        now, before = rate(raw_now), rate(raw_before)
        if now is None or before is None:
            why = " / ".join(x for x in (censoring(raw_now), censoring(raw_before)) if x)
            findings.append(dict(
                metric=metric, state="unavailable",
                reason=f"No precise delta: {why or 'missing on one side'}.",
                current=None, previous=None))
            continue
        delta = (now - before) * 100
        findings.append(dict(
            metric=metric, state="complete", current=now, previous=before,
            delta_pp=delta,
            direction="worse" if delta > 0 else "better" if delta < 0 else "unchanged",
            why=("More eligible impressions were lost." if delta > 0
                 else "Loss did not increase."),
            checks=(["Budget and shared budget history", "Demand and CPC changes"]
                    if metric == "lost_budget" else
                    ["Imported Auction Insights for this scope, if any",
                     "Quality Score history on the keywords underneath",
                     "Bid targets and change history"])))

    return dict(
        identity={k: current[k] for k in identity},
        period=current["period"], previous_period=previous["period"],
        windows=windows, findings=findings,
        context_version=context.get("version"),
        recommendation_state="review" if context.get("version") else "needs_business_context",
        limitations=[
            "Loss direction is not a confirmed cause.",
            "A worsening loss is a reason to look, not a reason to raise a budget.",
            "Check conversion lag, tracking and comparable periods.",
            "Quality Score is a diagnostic, not the auction calculation.",
            "Competitor spending is not inferred from budget loss.",
        ],
        writes=[])
