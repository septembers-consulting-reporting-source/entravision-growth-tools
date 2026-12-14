"""Native currency planning and recorded spend with explicit date scopes.

These helpers do not write budgets or certify platform ingestion completeness.
Monthly allocation is a planning estimate, never an invoice or revenue event.
"""
from __future__ import annotations

import calendar
import datetime as dt
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from zoneinfo import ZoneInfo

try:
    from budgets import CURRENCY_SCALES, MAX_AMOUNT, read_plan, resolve_account_currency
except ImportError:
    from portal.budgets import CURRENCY_SCALES, MAX_AMOUNT, read_plan, resolve_account_currency


class ManualSpendConflict(RuntimeError):
    """The plan, completed dates or client document changed before the save."""


def _date(value):
    if isinstance(value, dt.datetime):
        raise ValueError("A calendar date is required.")
    if isinstance(value, dt.date):
        return value
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("A calendar date is required.")
    return dt.date.fromisoformat(value)


def _amount(value):
    if value is None or isinstance(value, bool):
        raise ValueError("An amount is required.")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("An amount is required.") from None
    if not number.is_finite() or number < 0 or number > MAX_AMOUNT:
        raise ValueError("A finite nonnegative amount is required.")
    return number


def _currency(value):
    code = str(value or "").strip().upper()
    if code not in CURRENCY_SCALES:
        raise ValueError("A supported native currency is required.")
    return code


def _count(value):
    if isinstance(value, bool) or not re.fullmatch(r"\d+", str(value)):
        raise ValueError("A complete source count is required.")
    return int(value)


def parse_daily_spend(rows, start, through, currency):
    """Validate one campaign/date/currency query and retain its granularity.

    Empty results and missing dates are never inferred zero. ``ok`` means the
    returned amounts passed validation, not that ingestion coverage is proven.
    Decimal values remain native money until an explicit presentation step.
    """
    result = {"total": None, "rows": [], "daily_rows": [], "_by_campaign": {},
              "start": start, "through": through, "currency": currency,
              "state": "unavailable", "coverage": "unverified",
              "detail": "Pacing needs dated campaign amounts in the plan's exact currency."}
    try:
        first = _date(start)
        # Round 4u (Claude): a legacy monthly plan may carry no recorded
        # currency. The platform's own rows carry theirs; when every row
        # agrees, that is the read's currency and the card says so. Two
        # currencies in one read stay unavailable.
        want = _currency(currency) if currency else None
        result.update(start=first, currency=want or "")
        if through is None:
            result.update(state="not_started", detail="No completed day in this plan yet.")
            return result
        last = _date(through)
        result["through"] = last
        if last < first:
            raise ValueError()
        daily, campaigns, seen = [], {}, set()
        for row in rows:
            day = _date(row.get("date"))
            cid = str(row.get("id") or "")
            row_currency = _currency(row.get("currency"))
            if want is None:
                want = row_currency
                result["currency"] = want
                result["currency_source"] = "rows"
            if not cid or not first <= day <= last or row_currency != want:
                raise ValueError()
            amount = _amount(row.get("s"))
            count = _count(row.get("n"))
            if count < 1 or count != _count(row.get("valued_rows")) or (cid, day) in seen:
                raise ValueError()
            seen.add((cid, day))
            item = {"id": cid, "date": day, "name": str(row.get("name") or cid), "spend": amount}
            daily.append(item)
            campaigns.setdefault(cid, []).append(item)
        aggregate = [{"id": cid, "name": values[-1]["name"],
                      "spend": sum((v["spend"] for v in values), Decimal(0)), "days": len(values)}
                     for cid, values in campaigns.items()]
        aggregate.sort(key=lambda r: r["spend"], reverse=True)
        if want is None:
            raise ValueError()
        result.update(total=sum((r["spend"] for r in aggregate), Decimal(0)) if aggregate else None,
                      rows=aggregate, daily_rows=daily, _by_campaign=campaigns,
                      state="ok" if aggregate else "missing",
                      detail="Recorded spend only; completeness of every campaign and day is not confirmed." if aggregate else
                             "No campaign rows for these dates; zero delivery is not confirmed.")
    except (ValueError, TypeError, AttributeError, InvalidOperation, OverflowError):
        pass
    return result


def slice_campaign_spend(spend, campaign_id, start, through):
    """Recorded spend for only this campaign and its completed allocation dates.

    An account window aggregate cannot substitute for absent daily evidence.
    """
    result = {"spend": None, "days": 0, "state": "unavailable"}
    if through is None:
        return dict(result, state="not_started")
    try:
        first, last = _date(start), _date(through)
        if (spend.get("state") != "ok" or not _date(spend.get("start")) <= first <= last <= _date(spend.get("through"))
                or not isinstance(spend.get("_by_campaign"), dict)):
            return result
        values = [r for r in spend["_by_campaign"].get(str(campaign_id), []) if first <= r["date"] <= last]
        if not values:
            return dict(result, state="missing")
        return {"spend": sum((r["spend"] for r in values), Decimal(0)), "days": len(values), "state": "ok"}
    except (ValueError, TypeError, AttributeError, KeyError):
        return result


def monthly_plan_allocation(plan, month_start):
    """Allocate a dated cap across calendar months, proportionally by days.

    Cumulative rounding at month boundaries preserves the original cap across
    all months, including currencies with zero or three minor units.
    """
    result = {"amount": None, "currency": str((plan or {}).get("currency") or ""),
              "overlap_days": None, "plan_days": None, "basis": "calendar_day_proration",
              "estimate": True, "state": "unavailable"}
    try:
        currency = _currency(plan.get("currency"))
        account = plan.get("account") or {}
        first, last = _date(account.get("start")), _date(account.get("end"))
        cap = _amount(account.get("amount"))
        month = _date(month_start).replace(day=1)
        month_end = month.replace(day=calendar.monthrange(month.year, month.month)[1])
        if last < first:
            raise ValueError()
        total_days = (last - first).days + 1
        overlap = max(0, (min(last, month_end) - max(first, month)).days + 1)
        before = min(total_days, max(0, (month - first).days))
        after = before + overlap
        quantum = Decimal(1).scaleb(-CURRENCY_SCALES[currency])
        if cap != cap.quantize(quantum):
            raise ValueError()
        allocation = ((cap * after / total_days).quantize(quantum, rounding=ROUND_HALF_UP)
                      - (cap * before / total_days).quantize(quantum, rounding=ROUND_HALF_UP))
        result.update(amount=format(allocation, "f"), currency=currency, overlap_days=overlap,
                      plan_days=total_days, month=month.isoformat(), state="ok",
                      detail="Planning estimate: account cap allocated by its included calendar days; not an invoice.")
    except (ValueError, TypeError, AttributeError, InvalidOperation):
        pass
    return result


def manual_spend_scope(plan, through):
    """Canonical exact scope for a manual total; raises on an invalid plan."""
    account = plan.get("account") or {}
    first, last, completed = _date(account.get("start")), _date(account.get("end")), _date(through)
    if not first <= completed <= last:
        raise ValueError("Manual spend needs completed dates inside the plan.")
    currency = _currency(plan.get("currency"))
    timezone = str(plan.get("timezone") or "")
    try:
        ZoneInfo(timezone)
    except (KeyError, ValueError):
        raise ValueError("The account timezone is required.") from None
    revision = plan.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("The exact plan revision is required.")
    return {"revision": revision, "start": first.isoformat(), "end": last.isoformat(),
            "through": completed.isoformat(), "currency": currency, "timezone": timezone}


def matched_manual_spend(plan, record, through):
    """Return Decimal only for an exact current scope and valid native amount.

    Legacy month only fields and stale revisions/dates are deliberately ignored.
    Zero is a valid manual total; blank is a clear, handled by the save route.
    """
    try:
        scope = manual_spend_scope(plan, through)
        # Round 4u (Claude): the figure belongs to the plan's period and
        # money (start, end, currency, timezone). It is not dropped when
        # the day rolls over or the plan's allocations are revised; the
        # record keeps the revision and the completed day it was said
        # for, and the pacing card says both.
        if not isinstance(record, dict) or any(record.get(k) != v for k, v in scope.items() if k in ("start", "end", "currency", "timezone")):
            return None
        if isinstance(record.get("revision"), bool):
            return None
        return _manual_amount(record.get("amount"), scope["currency"])
    except (ValueError, TypeError, AttributeError, InvalidOperation):
        return None


def _manual_amount(value, currency):
    if not isinstance(value, str) or len(value) > 32 or not re.fullmatch(r"\d+(?:\.\d+)?", value):
        raise ValueError("Enter a nonnegative decimal amount without separators.")
    amount = _amount(value)
    quantum = Decimal(1).scaleb(-CURRENCY_SCALES[currency])
    if amount != amount.quantize(quantum):
        raise ValueError(f"{currency} amounts support {CURRENCY_SCALES[currency]} decimal places.")
    return amount.quantize(quantum)


def save_manual_spend(store, slug, platform, record_or_none, *, expected_scope, actor, now=None):
    """Save or clear one exact manual total with a document precondition.

    Authentication/CSRF are the route's responsibility. The current native
    plan, account calendar, revision and last completed day are read again
    before writing; a stale form cannot silently overwrite a changed plan.
    """
    if platform not in ("meta", "gads") or not isinstance(actor, str) or "@" not in actor:
        raise ValueError("Sign in to save a platform's manual spend.")
    clock = now or dt.datetime.now(dt.timezone.utc)
    if not isinstance(clock, dt.datetime) or clock.tzinfo is None:
        raise ValueError("A timezone aware current time is required.")
    client = store.db()
    ref = client.collection(store.COLLECTION).document(slug)
    snapshot = ref.get(timeout=5.0, retry=None)
    if not snapshot.exists:
        raise ValueError("This client does not exist.")
    doc = snapshot.to_dict() or {}
    plan = read_plan(doc, platform, today=clock.date())
    try:
        timezone = ZoneInfo(plan.get("timezone") or "")
    except (KeyError, ValueError):
        raise ValueError("The account timezone must be verified before entering spend.") from None
    today = clock.astimezone(timezone).date()
    # Legacy monthly plans must resolve to the account's local month, too.
    plan = read_plan(doc, platform, today=today)
    native = doc.get(platform) or {}
    known_currency = resolve_account_currency(doc, platform)
    known_timezone = native.get("account_timezone") or native.get("timezone")
    if ((known_currency and known_currency != plan.get("currency"))
            or (known_timezone and known_timezone != plan.get("timezone"))):
        raise ValueError("The saved plan no longer matches the account currency or timezone. Review the budget plan first.")
    try:
        through = min(_date((plan.get("account") or {}).get("end")), today - dt.timedelta(days=1))
        scope = manual_spend_scope(plan, through)
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Manual spend requires a valid plan with at least one completed day.") from None
    if (not isinstance(expected_scope, dict) or isinstance(expected_scope.get("revision"), bool)
            or expected_scope != scope or not snapshot.update_time):
        raise ManualSpendConflict("The plan or its completed dates changed. Reload and reconcile the manual amount before saving.")
    saved = None
    if record_or_none is not None:
        if not isinstance(record_or_none, dict):
            raise ValueError("Submit a decimal amount, or clear the field.")
        amount = _manual_amount(record_or_none.get("amount"), scope["currency"])
        saved = dict(scope, amount=format(amount, "f"), updated_by=actor.lower(),
                     updated_at=clock.astimezone(dt.timezone.utc).isoformat())
    from google.api_core.exceptions import FailedPrecondition, Conflict, NotFound
    try:
        ref.update({f"{platform}.manual_spend_record": saved},
                   option=client.write_option(last_update_time=snapshot.update_time), timeout=5.0, retry=None)
    except (FailedPrecondition, Conflict, NotFound) as exc:
        raise ManualSpendConflict("The client changed during this save. Reload and reconcile the manual amount before saving.") from exc
    return saved
