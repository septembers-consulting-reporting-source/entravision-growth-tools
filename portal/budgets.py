"""Revisioned account and campaign budget plans with explicit units and periods.

Amounts are decimal strings in the account currency. A daily plan reserves the
amount for every included calendar date; it is not an ad platform's delivery
limit. Saving a plan does not change a platform setting. Platform change drafts
are separate, based on an identified current platform resource.
"""
from __future__ import annotations

import calendar
import copy
import datetime as dt
from decimal import Decimal, InvalidOperation
import re
from zoneinfo import ZoneInfo

# Round 279 (Microsoft M2 slice 3): a dated Microsoft Ads plan, local to
# September. Microsoft budget changes are not prepared from it yet.
PLATFORMS = ("meta", "gads", "msads")
# Supported currencies have explicit minor units. Unknown currencies are not
# silently treated as dollars or divided by 100.
CURRENCY_SCALES = {k: 2 for k in ("USD", "CAD", "EUR", "GBP", "MXN", "AUD", "NZD", "CHF", "SEK", "NOK", "DKK",
                                 "SGD", "HKD", "INR", "BRL", "ZAR", "AED", "SAR", "CNY", "PLN", "ILS", "THB")}
CURRENCY_SCALES.update(JPY=0, KRW=0, BHD=3, KWD=3, OMR=3, TND=3)
MAX_AMOUNT = Decimal("1000000000000")


class BudgetValidationError(ValueError):
    def __init__(self, errors):
        self.errors = dict(errors)
        super().__init__("; ".join(f"{key}: {value}" for key, value in self.errors.items()))


class BudgetConflictError(RuntimeError):
    """Another revision or account update won. Reload before resubmitting."""


def _platform(platform):
    if platform not in PLATFORMS:
        raise BudgetValidationError({"platform": "Choose Meta, Google Ads or Microsoft Ads."})


def _date(value, field, errors):
    try:
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError()
        return dt.date.fromisoformat(value)
    except (ValueError, TypeError):
        errors[field] = "Enter a valid date as YYYY-MM-DD."
        return None


def _amount(value, currency, field, errors):
    if isinstance(value, bool) or isinstance(value, float):
        errors[field] = "Enter a plain decimal amount."
        return None
    try:
        raw = str(value).strip()
        if not re.fullmatch(r"\d+(?:\.\d+)?", raw) or len(raw) > 32:
            raise InvalidOperation()
        number = Decimal(raw)
        if not number.is_finite() or number < 0 or number > MAX_AMOUNT:
            raise InvalidOperation()
        scale = CURRENCY_SCALES[currency]
        quantum = Decimal(1).scaleb(-scale)
        if number != number.quantize(quantum):
            errors[field] = f"{currency} amounts support {scale} decimal places."
            return None
        return number.quantize(quantum)
    except (InvalidOperation, ValueError, KeyError):
        errors[field] = "Enter a nonnegative amount without separators, up to 1 trillion."
        return None


def _money(value, currency):
    return format(value, f".{CURRENCY_SCALES[currency]}f")


def _catalog(campaigns):
    """The route supplies its trusted catalog, never names posted by a browser."""
    out = {}
    if isinstance(campaigns, dict) and isinstance(campaigns.get("campaigns"), list):
        campaigns = campaigns["campaigns"]
    items = campaigns.items() if isinstance(campaigns, dict) else ((c.get("id") or c.get("campaign_id"), c) for c in campaigns or [] if isinstance(c, dict))
    for cid, entry in items:
        cid = str(cid or "")
        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", cid):
            out[cid] = dict(entry, id=cid) if isinstance(entry, dict) else {"id": cid, "name": str(entry)}
    return out


def resolve_account_currency(client_doc, platform, supplied=None):
    account = (client_doc or {}).get(platform) or {}
    value = supplied or account.get("currency") or account.get("customer_currency_code") or account.get("account_currency")
    return str(value or "").strip().upper()


def _account_timezone(doc, platform, supplied=None):
    block = (doc or {}).get(platform) or {}
    if platform == "msads" and not supplied:
        # Round 279: Microsoft records its own zone name (time_zone, as
        # "PacificTimeUSCanadaTijuana"). Its IANA zone, or "" when it is not
        # recorded or not known, so the plan says the timezone is not
        # recorded instead of borrowing the client's reporting zone.
        return _msads_zone(block.get("time_zone"))
    return supplied or block.get("timezone") or block.get("account_timezone") or (doc or {}).get("tz") or (doc or {}).get("timezone") or ""


def _msads_zone(name) -> str:
    if not str(name or "").strip():
        return ""
    try:
        try:
            from src import msads_api as _M
        except ImportError:  # pragma: no cover - package layout
            import importlib
            _M = importlib.import_module("src.msads_api")
        return _M.iana(str(name))
    except Exception:  # noqa: BLE001 - an unknown zone is not recorded, never guessed
        return ""


def _stated_flight(plan: dict) -> None:
    """Round 143 (Jefe, Oct 2): pacing covers only the flight a person stated.
    The account envelope's dates default to the calendar month, so a plan
    saved for one three day test (Example Nonprofit's HIT02, USD 291 a day, Sep 28 to
    30, envelope USD 873) read as a USD 873 September and paced the whole
    month's USD 9,261.68 against it. When the envelope is exactly the sum of
    its funded allocations, its flight is theirs: the first allocation's
    start to the last one's end. The saved plan is not rewritten."""
    acct = plan.get("account") or {}
    try:
        cap = Decimal(str(acct.get("amount")))
    except (InvalidOperation, ValueError, TypeError):
        return
    funded = []
    for a in plan.get("allocations") or []:
        try:
            r = Decimal(str(a.get("reserved") or a.get("total") or ""))
            if r > 0 and a.get("start") and a.get("end"):
                funded.append((r, str(a["start"])[:10], str(a["end"])[:10]))
        except (InvalidOperation, ValueError, TypeError):
            continue
    if not funded or not cap.is_finite() or abs(sum(f[0] for f in funded) - cap) > Decimal("0.01"):
        return
    lo, hi = min(f[1] for f in funded), max(f[2] for f in funded)
    # Round 433 review T433-1: a row may now sit outside the account dates.
    # The stated flight only ever narrows the envelope, never widens it.
    lo, hi = max(lo, str(acct.get("start"))[:10]), min(hi, str(acct.get("end"))[:10])
    if lo > hi:
        return
    if (lo, hi) != (str(acct.get("start"))[:10], str(acct.get("end"))[:10]):
        plan["account"] = dict(acct, start=lo, end=hi, envelope_start=acct.get("start"), envelope_end=acct.get("end"),
                               flight="the funded allocations' dates")


def read_plan(client_doc: dict, platform: str, *, today=None, account_currency=None, account_timezone=None,
              now=None) -> dict:
    """Read a saved plan or clearly labeled editable legacy monthly values.

    No migration is written by a read. Saving validates and creates version 1
    independently, leaving old monthly_budget/manual_spent fields untouched.

    Round 405 (item 1 round B, Jefe Oct 17 2026: "it should always follow what
    it says in google ads if both exist"): for Google Ads, the kept Google Ads
    account budget read (doc["google_account_budget"]) becomes the account
    plan when exactly one dated, finite budget covers today in the account's
    timezone. See _google_account. `now` is that clock (default: now).
    """
    plan = _read_plan(client_doc, platform, today=today, account_currency=account_currency,
                      account_timezone=account_timezone)
    if platform == "gads":
        plan = _google_account(client_doc or {}, plan, now)
        if plan.get("account_source") == "google_ads":
            _follow_account(plan)
    if plan.get("kind") == "local_plan":
        # Round 433 review T433-2: the over and outside dates warnings are
        # worked out from the plan as read (Google's amount and dates when
        # Google is the plan), never taken from a stored copy.
        plan = dict(plan, warnings=_allocation_warnings(plan, platform, plan.get("warnings")))
    return plan


# Round 433 (decisions Oct 18 section 4, "406a, allocations: there is no fit
# check"): a campaign row does not need its own dates. A row saved with both
# dates blank carries this marker and always uses the account plan's period:
# its start and end are kept equal to that period at save time, and are set
# again from the account plan whenever the plan is read or its period changes.
ACCOUNT_DATES = "account"
FOLLOWS_ACCOUNT_HINT = "Uses the account plan's dates"
OVER_ACCOUNT_PLAIN = "Campaign allocations total more than the account plan."
OVER_ACCOUNT_WARNING = OVER_ACCOUNT_PLAIN + " Google Ads stops the campaigns when the account budget runs out."
OUTSIDE_DATES = "Campaign dates sit outside the account plan's dates"
# Round 441 (T433-7): one date alone is refused, so a row never fixes the
# account's other date silently and then stops following it.
BOTH_DATES = "Enter both campaign dates, or leave both blank to use the account plan's dates."
PACING_OUTSIDE = "Outside the account plan's dates"


def over_account_warning(platform) -> str:
    """Round 433 review S433-1: only Google Ads holds an account budget that
    stops the campaigns; Meta and Microsoft plans get the plain line."""
    return OVER_ACCOUNT_WARNING if platform == "gads" else OVER_ACCOUNT_PLAIN


def outside_account(row, plan) -> bool:
    """True for a row with its own dates that start before or end after the
    account plan's dates (the envelope, or Google's when Google is the plan)."""
    if not isinstance(row, dict) or follows_account(row):
        return False
    acct = (plan or {}).get("account") or {}
    start = str(acct.get("envelope_start") or acct.get("start") or "")[:10]
    end = str(acct.get("envelope_end") or acct.get("end") or "")[:10]
    first, last = str(row.get("start") or "")[:10], str(row.get("end") or "")[:10]
    return bool(start and end and first and last) and (first < start or last > end)


def _allocation_warnings(plan: dict, platform, warnings=None) -> list:
    """The plan's warnings with the over and outside dates lines worked out
    again from this plan; any stored copies of them are dropped."""
    out = [w for w in warnings or [] if w not in (OVER_ACCOUNT_WARNING, OVER_ACCOUNT_PLAIN)
           and not str(w).startswith(OUTSIDE_DATES)]
    rows = [r for r in plan.get("allocations") or [] if isinstance(r, dict)]
    try:
        cap = Decimal(str((plan.get("account") or {}).get("amount")))
        allocated = sum((_reserved(r) or Decimal(0)) for r in rows)
        if cap.is_finite() and allocated > cap:
            out.append(over_account_warning(platform))
    except (InvalidOperation, ValueError, TypeError):
        pass
    for r in rows:
        if outside_account(r, plan):
            out.append(f"{OUTSIDE_DATES}: {r.get('name') or r.get('campaign_id')} runs {str(r.get('start'))[:10]} "
                       f"to {str(r.get('end'))[:10]}.")
    return out


def follows_account(row) -> bool:
    return isinstance(row, dict) and row.get("dates") == ACCOUNT_DATES


def _follow_account(plan: dict) -> dict:
    """Rows marked "dates": "account" take the account plan's current period
    (the stated envelope, or Google's dates when Google is the plan); a daily
    row's reserved amount is counted over those days. Rows with their own
    dates are never touched. Changes `plan` in place (a copy the caller
    owns) and returns it."""
    acct = plan.get("account") or {}
    start = str(acct.get("envelope_start") or acct.get("start") or "")[:10]
    end = str(acct.get("envelope_end") or acct.get("end") or "")[:10]
    try:
        first, last = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    except ValueError:
        return plan
    currency = str(plan.get("currency") or "")
    changed = False
    for row in plan.get("allocations") or []:
        if not follows_account(row):
            continue
        row["start"], row["end"] = start, end
        changed = True
        if row.get("mode") == "daily" and currency in CURRENCY_SCALES and last >= first:
            try:
                amount = Decimal(str(row.get("amount")))
            except (InvalidOperation, ValueError, TypeError):
                continue
            if amount.is_finite():
                row["reserved"] = row["total"] = _money(amount * ((last - first).days + 1), currency)
    if changed and currency in CURRENCY_SCALES:
        allocated = sum((_reserved(r) or Decimal(0)) for r in plan.get("allocations") or [] if isinstance(r, dict))
        totals = dict(plan.get("totals") or {}, allocated=_money(allocated, currency))
        try:
            totals["unallocated"] = _money(Decimal(str(acct.get("amount"))) - allocated, currency)
        except (InvalidOperation, ValueError, TypeError):
            pass
        plan["totals"] = totals
    return plan


def dated_account_plan(plan) -> bool:
    """Round 407: True when the plan carries a dated account amount: a saved
    plan, or (round 405) the Google Ads account budget standing as the plan
    with no saved plan. The checks that read only the account amount and
    dates (B04, the Google Ads pages' plan line, the projection) use this;
    anything that needs campaign allocations keeps asking for a saved plan."""
    return isinstance(plan, dict) and plan.get("kind") in ("local_plan", "google_account_budget")


def account_budget_prefill(plan, today, currency=None, timezone=None) -> dict:
    """Round 408 (decisions Oct 17 section 4): the "Send to Google Ads as an
    account budget" button on a saved plan opens item 1b's create form filled
    from the plan. Returns {"form": {...}} or {"reason": plain words}. The
    purchase order number is never guessed: the person types it. Read only."""
    if not isinstance(plan, dict) or plan.get("kind") != "local_plan" or plan.get("account_source") == "google_ads":
        return {"reason": "Only a saved plan that is not already the Google Ads account budget can be sent."}
    # T408-2: nothing is converted. The account's currency and timezone come from Google's read.
    if currency and str(plan.get("currency") or "").upper() != str(currency).upper():
        return {"reason": f"The saved plan is in {plan.get('currency') or 'no recorded currency'} and the Google Ads "
                          f"account in {currency}, so it is not sent. No conversion is applied."}
    if timezone and plan.get("timezone") and plan.get("timezone") != timezone:
        return {"reason": f"The saved plan is dated in {plan.get('timezone')} and the Google Ads account in {timezone}, "
                          "so it is not sent. Review the plan's timezone."}
    acct = plan.get("account") or {}
    amount = str(acct.get("amount") or "")
    # The saved envelope's dates (what `differs` compares), not a stated flight inside it (T408-5).
    start = str(acct.get("envelope_start") or acct.get("start") or "")[:10]
    end = str(acct.get("envelope_end") or acct.get("end") or "")[:10]
    if not (re.fullmatch(r"\d+(\.\d+)?", amount) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", start)
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end)):
        return {"reason": "The saved plan has no readable amount and dates to send."}
    try:
        first, last = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
        value = Decimal(amount)
    except (ValueError, InvalidOperation):
        return {"reason": "The saved plan has no readable amount and dates to send."}
    if not value.is_finite() or value <= 0:
        return {"reason": "The saved plan has no amount to send."}
    if last <= today:
        return {"reason": f"The saved plan ends on {end}, so there is nothing left to send to Google Ads."}
    later = first > today
    return {"form": {"name": f"Account plan {start} to {end}", "po": "", "limit": amount,
                     "start_kind": "date" if later else "now", "start_date": start if later else "",
                     "end_kind": "date", "end_date": end}}


def _gab():
    try:
        import google_account_budget as mod
    except ImportError:  # pragma: no cover - package layout
        from portal import google_account_budget as mod
    return mod


def _reads_several(block) -> bool:
    try:
        from src import accounts as _acc
    except ImportError:  # pragma: no cover - package layout
        import importlib
        _acc = importlib.import_module("src.accounts")
    return _acc.reads_several(block)


def _google_account(doc: dict, plan: dict, now=None) -> dict:
    """Round 405: the Google Ads account budget is the client's account plan.

    Taken only when it is plainly the same account and one number:
    - the kept read is of the client's main Google Ads account, and the client
      reads that whole account (no campaign scope, no extra accounts);
    - exactly one approved budget covers today in the account's timezone, with
      an end date and a spending limit (open end or no limit is never paced);
    - its currency is supported and equals the plan's, and a saved plan's
      timezone equals the account's. Nothing is converted.
    Otherwise the plan is returned as it was, with a warning when Google has
    several budgets or a currency or timezone that does not match.

    A saved plan keeps its kind, revision and campaign allocations; only the
    account amount and dates become Google's, and the saved values stay in
    `saved_account` (`differs` says whether amount or dates differ). With no
    saved plan the kind is "google_account_budget". Nothing is written.
    """
    snap = doc.get("google_account_budget")
    block = doc.get("gads") if isinstance(doc.get("gads"), dict) else {}
    main = re.sub(r"\D", "", str(block.get("customer_id") or ""))
    if not isinstance(snap, dict) or not main or re.sub(r"\D", "", str(snap.get("account_id") or "")) != main:
        return plan
    if _reads_several(block):
        return plan
    gab = _gab()
    info = gab.summary(snap, now, main)
    if info["state"] == "several":
        plan = dict(plan, warnings=list(plan.get("warnings") or []) + [
            f"Google Ads has {len(info['active'])} account budgets covering today. They are listed, not added "
            "together; none is used as the account plan until one is chosen."])
        return plan
    if info["state"] != "one":
        return plan
    budget = info["active"][0]
    if budget.get("unlimited") or budget.get("open_end") or not budget.get("end_date"):
        return plan
    cur = str(info.get("currency") or "").upper()
    saved = plan.get("kind") == "local_plan"
    want = str(plan.get("currency") or "").upper()
    if cur not in CURRENCY_SCALES or (want and want != cur):
        plan = dict(plan, warnings=list(plan.get("warnings") or []) + [
            f"The Google Ads account budget is in {cur or 'an unknown currency'} and this plan is in "
            f"{want or 'no recorded currency'}, so it is not used as the account plan. No conversion is applied."])
        return plan
    tz = str(info.get("timezone") or "")
    if saved and plan.get("timezone") and plan.get("timezone") != tz:
        plan = dict(plan, warnings=list(plan.get("warnings") or []) + [
            f"The Google Ads account budget is dated in {tz} and this saved plan in {plan.get('timezone')}, so it is "
            "not used as the account plan. Review the plan's timezone."])
        return plan
    # The adjusted spending limit is what the account may spend (round 385,
    # Codex C377-1), as the Budgets page shows; the approved limit otherwise.
    errs = {}
    amount = _amount(budget.get("adjusted"), cur, "amount", errs) if budget.get("adjusted") not in (None, "") else None
    if amount is None:
        amount = _amount(budget.get("amount"), cur, "amount", {})
    if amount is None:
        return plan
    google = {"amount": _money(amount, cur), "start": str(budget.get("start_date"))[:10],
              "end": str(budget.get("end_date"))[:10]}
    out = copy.deepcopy(plan)
    before = dict(out.get("account") or {}) if saved else None
    out["account"] = dict(google)
    out["account_source"] = "google_ads"
    out["saved_account"] = before
    if saved:
        dates = (str(before.get("envelope_start") or before.get("start") or "")[:10],
                 str(before.get("envelope_end") or before.get("end") or "")[:10])
        out["differs"] = dates != (google["start"], google["end"]) or _same_amount(before.get("amount"), amount) is not True
    else:
        out["differs"] = False
    out["google"] = {"budget_id": str(budget.get("id") or ""), "name": str(budget.get("name") or ""),
                     "po": str(budget.get("po") or ""), "read_at": info.get("read_at"), "failed": bool(info.get("failed"))}
    if saved:
        allocated = (out.get("totals") or {}).get("allocated")
        try:
            out["totals"] = dict(out.get("totals") or {}, unallocated=_money(amount - Decimal(str(allocated)), cur))
        except (InvalidOperation, ValueError, TypeError):
            pass
    else:
        out.update(kind="google_account_budget", revision=0, currency=cur, timezone=tz, currency_source="account",
                   allocations=[], totals={"allocated": None, "unallocated": None},
                   requires_currency_confirmation=False,
                   warnings=[w for w in out.get("warnings") or [] if not w.startswith("Legacy monthly values")])
    return out


def _same_amount(value, amount) -> bool | None:
    try:
        return Decimal(str(value)) == amount
    except (InvalidOperation, ValueError, TypeError):
        return None


# Round 406 (decisions Oct 17 section 4, the dialog with "Use Google Ads"):
# when a saved Google Ads plan and the Google Ads account budget differ in
# amount or dates, an owner or admin chooses which one both sides follow.
# "Use Google Ads" is a local write: the saved plan takes Google's amount and
# dates, nothing is sent to Google. "Use September Reporting" sends an UPDATE
# proposal and comes with item 1b round C; it is not offered yet.
USE_GOOGLE_ACTION = "budget_plan_use_google"


def _saved_envelope(plan: dict) -> dict:
    sa = plan.get("saved_account") or {}
    return {"amount": str(sa.get("amount") or ""),
            "start": str(sa.get("envelope_start") or sa.get("start") or "")[:10],
            "end": str(sa.get("envelope_end") or sa.get("end") or "")[:10]}


def _reserved(row: dict):
    for key in ("reserved", "total"):
        try:
            value = Decimal(str(row.get(key)))
            if value.is_finite():
                return value
        except (InvalidOperation, ValueError, TypeError):
            continue
    try:   # an older row: a period amount reserves itself; a daily one needs its days
        value = Decimal(str(row.get("amount")))
        if not value.is_finite():
            return None
        if row.get("mode") == "daily":
            days = (dt.date.fromisoformat(str(row.get("end"))[:10]) - dt.date.fromisoformat(str(row.get("start"))[:10])).days + 1
            return value * days if days > 0 else None
        return value
    except (InvalidOperation, ValueError, TypeError):
        return None


def _shown(value, currency: str) -> str:
    """Money the way the Budgets page writes it: "USD 2,505.00"."""
    try:
        amount = Decimal(str(value))
        scale = CURRENCY_SCALES.get(currency, 2)
        return f"{currency} {amount:,.{scale}f}".strip()
    except (InvalidOperation, ValueError, TypeError):
        return str(value)


def _choice_digest(plan: dict) -> str:
    import hashlib
    import json
    g = plan.get("google") or {}
    a = plan.get("account") or {}
    raw = json.dumps([plan.get("revision"), g.get("budget_id"), a.get("amount"), a.get("start"), a.get("end"),
                      _saved_envelope(plan)], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def differs_choice(plan: dict) -> dict | None:
    """Round 406: what the differs dialog shows, from a read plan, or None
    when there is nothing to choose (no saved plan, Google is not the plan,
    or they already match). Read only."""
    plan = plan or {}
    if plan.get("account_source") != "google_ads" or plan.get("kind") != "local_plan" or not plan.get("differs"):
        return None
    if plan.get("platform") not in (None, "gads"):
        return None
    google = {k: str((plan.get("account") or {}).get(k) or "") for k in ("amount", "start", "end")}
    currency = str(plan.get("currency") or "")
    return {"saved": _saved_envelope(plan), "google": google, "currency": currency,
            "revision": plan.get("revision"), "budget_id": str((plan.get("google") or {}).get("budget_id") or ""),
            "digest": _choice_digest(plan)}


def use_google(store, slug: str, *, expected_revision: int, expected_digest: str, actor: str, now=None) -> dict:
    """Round 406, "Use Google Ads": the saved Google Ads plan takes the Google
    Ads account budget's amount and dates, so both are the same.

    A local write only (no Google call). It is a compare and swap like
    save_plan: the stored revision, the document's update time, and the exact
    numbers the dialog showed (expected_digest) must all still hold. Campaign
    allocations are kept as saved.

    Round 433 (decisions Oct 18 section 4): there is no fit check. The Google
    Ads account budget is the ceiling and Google stops the campaigns when it
    runs out, so this always works and keeps every campaign row exactly as
    saved (no scaling, no trimming). Only rows saved without dates
    ("dates": "account") take Google's dates, as they always use the account
    plan's period. Returns {"plan", "before", "google"}. Failures propagate."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(slug or "")):
        raise BudgetValidationError({"client": "Choose a valid client."})
    if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 1:
        raise BudgetValidationError({"revision": "Reload the current plan revision."})
    if not isinstance(actor, str) or len(actor) > 320 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", actor.strip()):
        raise BudgetValidationError({"actor": "A signed-in agency actor is required."})
    if not re.fullmatch(r"[0-9a-f]{24}", str(expected_digest or "")):
        raise BudgetConflictError("The choice could not be read. Reload the page and choose again.")
    client = store.db()
    ref = client.collection(store.COLLECTION).document(slug)
    snap = ref.get(timeout=5.0, retry=None)
    if not snap.exists:
        raise BudgetValidationError({"client": "This client does not exist."})
    if not snap.update_time:
        raise BudgetConflictError("The current document version could not be verified. Reload before choosing.")
    doc = snap.to_dict() or {}
    stored = ((doc.get("budget_plans") or {}).get("gads"))
    main = re.sub(r"\D", "", str(((doc.get("gads") or {}) if isinstance(doc.get("gads"), dict) else {}).get("customer_id") or ""))
    done = (stored or {}).get("adopted") if isinstance(stored, dict) else None
    if (isinstance(done, dict) and done.get("digest") == expected_digest
            and stored.get("revision") == expected_revision + 1):
        # T406-5: the same choice posted twice (a double click) says it was saved, and writes nothing again.
        return {"plan": copy.deepcopy(stored), "before": dict(done.get("before") or {}),
                "google": dict(stored.get("account") or {}), "customer_id": main, "already": True}
    if not isinstance(stored, dict) or stored.get("version") != 1 or stored.get("revision", 0) != expected_revision:
        raise BudgetConflictError("The plan changed after the page opened. Reload and review it again.")
    choice = differs_choice(read_plan(doc, "gads", now=now))
    if choice is None:
        raise BudgetConflictError("Your saved plan and Google Ads no longer differ, or Google Ads no longer has one "
                                  "budget for today. Reload the page.")
    if choice["digest"] != expected_digest:
        raise BudgetConflictError("The plan or the Google Ads budget changed after the page opened. Reload and "
                                  "review them again.")
    google, currency = choice["google"], choice["currency"]
    plan = copy.deepcopy(stored)
    before = dict(stored.get("account") or {})
    cap = Decimal(google["amount"])
    days = (dt.date.fromisoformat(google["end"]) - dt.date.fromisoformat(google["start"])).days + 1
    clock = now or dt.datetime.now(dt.timezone.utc)
    plan["account"] = dict(google)
    _follow_account(plan)
    allocated = sum((_reserved(r) or Decimal(0)) for r in plan.get("allocations") or [] if isinstance(r, dict))
    plan["totals"] = dict(plan.get("totals") or {}, allocated=_money(allocated, currency),
                          unallocated=_money(cap - allocated, currency), days=days)
    plan.update(revision=expected_revision + 1, updated_by=actor.strip().lower(), updated_at=clock.isoformat(),
                adopted={"source": "google_ads", "budget_id": choice["budget_id"], "by": actor.strip().lower(),
                         "at": clock.isoformat(), "before": before, "digest": expected_digest})
    from google.api_core.exceptions import FailedPrecondition, Conflict, NotFound
    try:
        ref.update({"budget_plans.gads": plan}, option=client.write_option(last_update_time=snap.update_time),
                   timeout=5.0, retry=None)
    except (FailedPrecondition, Conflict, NotFound) as exc:
        raise BudgetConflictError("The account changed during this choice. Reload and choose again.") from exc
    return {"plan": copy.deepcopy(plan), "before": before, "google": dict(google), "customer_id": main, "already": False}


def _read_plan(client_doc: dict, platform: str, *, today=None, account_currency=None, account_timezone=None) -> dict:
    _platform(platform)
    doc = client_doc or {}
    current = ((doc.get("budget_plans") or {}).get(platform))
    if isinstance(current, dict) and current.get("version") == 1:
        result = copy.deepcopy(current)
        result["kind"] = "local_plan"
        _follow_account(result)
        _stated_flight(result)
        result.setdefault("warnings", [])
        if account_timezone and result.get("timezone") != account_timezone:
            result["warnings"].append(f"This saved plan uses {result.get('timezone')}; the account now reports in {account_timezone}. Review the dates and timezone before saving.")
        if account_currency and result.get("currency") != account_currency:
            result["warnings"].append(f"This saved plan uses {result.get('currency')}; the account now reports in {account_currency}. Re-enter amounts in the verified currency; no conversion was applied.")
        return result
    block = doc.get(platform) or {}
    tz = _account_timezone(doc, platform, account_timezone)
    try:
        local_today = today or dt.datetime.now(ZoneInfo(tz)).date()
    except (KeyError, ValueError):
        local_today = today or dt.datetime.now(dt.timezone.utc).date()
    if isinstance(local_today, dt.datetime):
        local_today = local_today.date()
    start = local_today.replace(day=1)
    end = local_today.replace(day=calendar.monthrange(local_today.year, local_today.month)[1])
    legacy = block.get("monthly_budget")
    rows = block.get("campaign_budgets") or []
    rows = [{"id": k, "budget": v} for k, v in rows.items()] if isinstance(rows, dict) else rows
    currency = resolve_account_currency(doc, platform, account_currency)
    allocations = [{"campaign_id": str(row.get("id") or ""), "name": str(row.get("name") or row.get("id") or ""),
                    "mode": "period", "amount": str(row.get("budget", "")), "start": start.isoformat(), "end": end.isoformat()}
                   for row in rows if isinstance(row, dict) and row.get("id")]
    warnings = []
    if legacy is not None or allocations:
        warnings.append("Legacy monthly values are shown for review. They were previously labeled USD; verify the account currency and dates before saving this plan.")
    if not currency:
        warnings.append("The account currency is not recorded. Confirm it from the ad account before saving.")
    if not tz:
        warnings.append("The account timezone is not recorded. Choose its reporting timezone before saving.")
    return {"version": 1, "revision": 0, "platform": platform, "kind": "legacy_monthly" if legacy is not None or allocations else "empty",
            "currency": currency, "timezone": tz, "currency_source": "account" if currency else "unknown",
            "account": {"amount": str(legacy) if legacy is not None else "", "start": start.isoformat(), "end": end.isoformat()},
            "allocations": allocations, "totals": {"allocated": None, "unallocated": None}, "warnings": warnings,
            "requires_currency_confirmation": not bool(currency)}


def validate_plan(payload: dict, platform: str, *, client_doc: dict, campaigns, account_currency=None, account_timezone=None) -> dict:
    """Validate a complete replacement of one platform's local budget plan."""
    _platform(platform)
    if not isinstance(payload, dict):
        raise BudgetValidationError({"plan": "Submit a budget plan."})
    errors = {}
    currency = str(payload.get("currency") or "").strip().upper()
    known_currency = resolve_account_currency(client_doc, platform, account_currency)
    old = ((client_doc or {}).get("budget_plans") or {}).get(platform) or {}
    if currency not in CURRENCY_SCALES:
        errors["currency"] = "Choose a supported account currency."
    elif known_currency and known_currency != currency:
        errors["currency"] = f"This account reports in {known_currency}; amounts cannot be relabeled as {currency}."
    elif not known_currency and not (payload.get("currency_confirmed") is True or
                                     old.get("currency") == currency and old.get("currency_source") == "operator_confirmed"):
        errors["currency_confirmed"] = "Confirm the currency shown in the ad account."
    tz = str(payload.get("timezone") or "").strip()
    try:
        ZoneInfo(tz)
    except (ValueError, KeyError):
        errors["timezone"] = "Choose a valid IANA account timezone."
    configured_tz = _account_timezone(client_doc, platform, account_timezone)
    if configured_tz and tz != configured_tz:
        errors["timezone"] = f"This account's reporting timezone is {configured_tz}; use the same calendar."
    account = payload.get("account") or {}
    if not isinstance(account, dict):
        raise BudgetValidationError({"account": "Submit the account amount and dates."})
    start = _date(account.get("start"), "account.start", errors)
    end = _date(account.get("end"), "account.end", errors)
    if start and end and (end < start or (end - start).days > 3660):
        errors["account.end"] = "Choose an end on or after the start, within ten years."
    cap = _amount(account.get("amount"), currency, "account.amount", errors) if currency in CURRENCY_SCALES else None
    catalog = _catalog(campaigns)
    catalog_available = not isinstance(campaigns, dict) or "status" not in campaigns or campaigns.get("status") == "complete"
    allocations, seen = [], set()
    reserved = Decimal(0)
    raw_rows = payload.get("allocations") or []
    if not isinstance(raw_rows, list) or len(raw_rows) > 1000:
        raise BudgetValidationError({"allocations": "Submit at most 1000 campaign allocations."})
    for index, item in enumerate(raw_rows):
        key = f"allocations.{index}"
        if not isinstance(item, dict):
            errors[key] = "Choose a campaign and enter its budget."
            continue
        # Clearing an amount removes this local allocation, not the platform's budget.
        if item.get("amount") is None or str(item.get("amount")).strip() == "":
            continue
        cid = str(item.get("campaign_id") or "")
        if not catalog_available:
            errors[key + ".campaign_id"] = "Refresh the current campaign catalog before changing its allocations."
        elif cid not in catalog:
            errors[key + ".campaign_id"] = "Choose a campaign from this account's current catalog."
        elif cid in seen:
            errors[key + ".campaign_id"] = "A campaign can have one allocation in this plan."
        seen.add(cid)
        mode = item.get("mode")
        if mode not in ("period", "daily"):
            errors[key + ".mode"] = "Choose a daily allocation or a total for the period."
        # Round 433: dates are optional. Both blank (or the marker) means the
        # row uses the account plan's period. A row's own dates may sit
        # outside the account period. Round 441 (T433-7): one date alone is
        # refused on the blank field.
        has_start, has_end = bool(str(item.get("start") or "").strip()), bool(str(item.get("end") or "").strip())
        own = not (item.get("dates") == ACCOUNT_DATES or (not has_start and not has_end))
        if own and has_start != has_end:
            errors[key + (".end" if has_start else ".start")] = BOTH_DATES
            row_start = row_end = None
        elif own:
            row_start = _date(item.get("start") or account.get("start"), key + ".start", errors)
            row_end = _date(item.get("end") or account.get("end"), key + ".end", errors)
        else:
            row_start, row_end = start, end
        if row_start and row_end and row_end < row_start:
            errors[key + ".end"] = "Choose a campaign end on or after its start."
        amount = _amount(item.get("amount"), currency, key + ".amount", errors) if currency in CURRENCY_SCALES else None
        if amount is not None and row_start and row_end and row_end >= row_start and mode in ("daily", "period"):
            amount_reserved = amount * ((row_end - row_start).days + 1 if mode == "daily" else 1)
            reserved += amount_reserved
            row = {"campaign_id": cid, "name": str(catalog.get(cid, {}).get("name") or cid), "mode": mode,
                   "amount": _money(amount, currency), "start": row_start.isoformat(), "end": row_end.isoformat(),
                   "reserved": _money(amount_reserved, currency), "total": _money(amount_reserved, currency)}
            if not own:
                row["dates"] = ACCOUNT_DATES
            allocations.append(row)
    # Round 433 (decisions Oct 18 section 4): campaign allocations need not
    # add up to the account amount; Google Ads stops the campaigns when the
    # account budget runs out. A total above it is a plain warning, not an error.
    if errors:
        raise BudgetValidationError(errors)
    plan = {"version": 1, "revision": old.get("revision", 0), "platform": platform, "kind": "local_plan",
            "currency": currency, "timezone": tz, "currency_source": "account" if known_currency else "operator_confirmed",
            "account": {"amount": _money(cap, currency), "start": start.isoformat(), "end": end.isoformat()},
            "allocations": allocations,
            "totals": {"allocated": _money(reserved, currency), "unallocated": _money(cap - reserved, currency), "days": (end-start).days + 1},
            "warnings": ["Daily allocations reserve an amount for each included calendar day; platform daily budgets may deliver differently."],
            "requires_currency_confirmation": False}
    plan["warnings"] = _allocation_warnings(plan, platform, plan["warnings"])
    return plan


def save_plan(store, slug: str, platform: str, payload: dict, *, expected_revision: int, actor: str, campaigns, account_currency=None, account_timezone=None) -> dict:
    """Compare-and-swap one nested plan using Firestore's server precondition.

    Both plan revision and the document update_time must match. A concurrent
    change to any client field causes a conflict, never a lost update. Failures
    propagate, so a caller cannot announce a successful save after an outage.
    """
    _platform(platform)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(slug or "")):
        raise BudgetValidationError({"client": "Choose a valid client."})
    if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 0:
        raise BudgetValidationError({"revision": "Reload the current plan revision."})
    if not isinstance(actor, str) or len(actor) > 320 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", actor.strip()):
        raise BudgetValidationError({"actor": "A signed-in agency actor is required."})
    client = store.db()
    ref = client.collection(store.COLLECTION).document(slug)
    snap = ref.get(timeout=5.0, retry=None)
    if not snap.exists:
        raise BudgetValidationError({"client": "This client does not exist."})
    doc = snap.to_dict() or {}
    current = ((doc.get("budget_plans") or {}).get(platform)) or {}
    if current.get("revision", 0) != expected_revision:
        raise BudgetConflictError("The plan changed after it was opened. Reload and review the new revision.")
    if not snap.update_time:
        raise BudgetConflictError("The current document version could not be verified. Reload before saving.")
    plan = validate_plan(payload, platform, client_doc=doc, campaigns=campaigns, account_currency=account_currency, account_timezone=account_timezone)
    plan.update(revision=expected_revision + 1, updated_by=actor.strip().lower(), updated_at=dt.datetime.now(dt.timezone.utc).isoformat())
    from google.api_core.exceptions import FailedPrecondition, Conflict, NotFound
    try:
        ref.update({f"budget_plans.{platform}": plan}, option=client.write_option(last_update_time=snap.update_time), timeout=5.0, retry=None)
    except (FailedPrecondition, Conflict, NotFound) as exc:
        raise BudgetConflictError("The account changed during this save. Reload before saving your plan.") from exc
    return copy.deepcopy(plan)


def required_spend_scope(plan: dict, *, now=None) -> dict:
    """The exact completed-day read needed for the account's plan period."""
    clock = now or dt.datetime.now(dt.timezone.utc)
    if not isinstance(clock, dt.datetime) or clock.tzinfo is None:
        raise BudgetValidationError({"clock": "A timezone-aware clock is required."})
    start, end = dt.date.fromisoformat(plan["account"]["start"]), dt.date.fromisoformat(plan["account"]["end"])
    today = clock.astimezone(ZoneInfo(plan["timezone"])).date()
    through = min(end, today - dt.timedelta(days=1))
    return {"start": start.isoformat(), "end": through.isoformat() if through >= start else None,
            "currency": plan["currency"], "timezone": plan["timezone"],
            "elapsed_days": max(0, (through - start).days + 1), "total_days": (end - start).days + 1}


def pacing_summary(plan: dict, evidence: dict | None, *, now=None) -> dict:
    """Withhold remaining/pacing unless the exact spend scope is complete.

    evidence contract: start/end/currency/timezone must match required scope;
    state='complete', account_spent is a decimal string. Missing campaign rows
    remain unknown unless their exact date scopes are separately certified.
    A recorded subtotal can be shown independently, but is never subtracted
    from the whole account cap as though the rest of spend were zero.
    """
    scope = required_spend_scope(plan, now=now)
    result = {"scope": scope, "state": "unavailable", "spent": None, "remaining": None, "time_used": None,
              "fulfilment": None, "difference": None, "daily_to_finish": None, "campaigns": [],
              "detail": "Complete spend for this plan's exact currency, dates and timezone has not been confirmed."}
    if scope["end"] is None:
        result.update(state="not_started", detail="No day in this plan has completed yet.")
        return result
    data = evidence or {}
    if data.get("state") != "complete" or any(data.get(key) != scope[key] for key in ("start", "end", "currency", "timezone")):
        return result
    errors = {}
    spent = _amount(data.get("account_spent"), plan["currency"], "spent", errors)
    if errors:
        return result
    cap = Decimal(plan["account"]["amount"])
    elapsed, days = scope["elapsed_days"], scope["total_days"]
    used = Decimal(elapsed) / days * 100
    fulfilment = spent / cap * 100 if cap else None
    remaining = cap - spent
    result.update(state="complete", spent=_money(spent, plan["currency"]), remaining=_money(remaining, plan["currency"]),
                  time_used=format(used.quantize(Decimal(".01")), "f"), fulfilment=format(fulfilment.quantize(Decimal(".01")), "f") if fulfilment is not None else None,
                  difference=format((used-fulfilment).quantize(Decimal(".01")), "f") if fulfilment is not None else None,
                  daily_to_finish=format((max(remaining, Decimal(0)) / (days-elapsed)).quantize(Decimal(1).scaleb(-CURRENCY_SCALES[plan["currency"]])), "f") if days > elapsed else None,
                  detail="Spend covers the completed days of this plan in the account currency and timezone.")
    for allocation in plan.get("allocations", []):
        entry = (data.get("campaigns") or {}).get(allocation["campaign_id"]) or {}
        start = allocation["start"]
        end = min(allocation["end"], scope["end"])
        row = {"campaign_id": allocation["campaign_id"], "spent": None, "remaining": None, "state": "unavailable"}
        if start > end:
            row["state"] = "not_started"
        elif isinstance(entry, dict) and entry.get("state") == "complete" and entry.get("start") == start and entry.get("end") == end and entry.get("currency") == plan["currency"] and entry.get("timezone") == plan["timezone"]:
            row_errors = {}
            amount = _amount(entry.get("spent"), plan["currency"], "spent", row_errors)
            if not row_errors:
                row.update(state="complete", spent=_money(amount, plan["currency"]), remaining=_money(Decimal(allocation["reserved"]) - amount, plan["currency"]))
        result["campaigns"].append(row)
    return result


def _fresh_platform_state(state, currency, now):
    """A draft needs identified, recently read settings, not a guessed baseline."""
    if not isinstance(state, dict) or str(state.get("currency") or "").upper() != currency:
        return "Current settings in the account currency are required."
    try:
        at = dt.datetime.fromisoformat(str(state.get("fetched_at") or "").replace("Z", "+00:00"))
        if at.tzinfo is None or not dt.timedelta(0) <= now - at <= dt.timedelta(minutes=5):
            return "Refresh platform settings before preparing this change."
    except (TypeError, ValueError):
        return "Refresh platform settings before preparing this change."
    amount = state.get("amount")
    try:
        if isinstance(amount, bool) or not Decimal(str(amount)).is_finite() or Decimal(str(amount)) < 0:
            raise InvalidOperation()
    except InvalidOperation:
        return "The current platform budget amount is unavailable."
    return ""


def _budget_knowledge(knowledge) -> list:
    """Round 132 (L17): the reviewed findings a budget intent may cite, from
    findings.context_for: only findings about a budget change (their
    applies_to names the budget change kind or the pacing loop)."""
    items = (knowledge or {}).get("items") if isinstance(knowledge, dict) else knowledge
    out = []
    for it in items or []:
        if not isinstance(it, dict) or not it.get("id"):
            continue
        applies = it.get("applies_to") or {}
        if applies.get("change_kind") == "budget" or applies.get("kind") == "pacing":
            out.append(it)
    return out


def platform_change_intents(plan: dict, client_doc: dict, catalog, *, now=None, knowledge=None,
                            measured=None) -> dict:
    """Pure review drafts, never platform calls or a claim of application.

    Round 132 (L17): each campaign intent names its campaign_id, the reviewed
    findings about that campaign's earlier budget changes it cites
    (knowledge: findings.context_for's answer) and the last measured result
    of a budget change on it (measured: {campaign id: line}). Neither ever
    changes an amount, a status or a reason: a finding is context for the
    person reviewing, never a reallocation.

    The trusted catalog is the platform_catalog.fetch result: status,
    account_id, currency, timezone, fetched_at, campaigns (id/name/budget),
    and account_budgets. Campaign budget fields are mode/amount/resource_name,
    shared and owner. Google account proposals additionally require catalog
    billing_type=monthly_invoicing and billing_setup. Meta budget ownership
    must explicitly be campaign. A stale/missing/unsupported baseline creates
    a blocked intent rather than guessing the platform operation.

    This deliberately does not treat a dated Meta account plan as a lifetime
    spend_cap, or divide a campaign period allocation into a Google daily
    setting. The publisher must refresh and compare exact settings again.
    """
    platform = plan.get("platform")
    _platform(platform)
    if platform == "msads":
        # Round 279: the Microsoft plan is local; its budget changes go through
        # the Microsoft change path, not this draft.
        raise BudgetValidationError({"platform": "Microsoft Ads budget changes are not prepared from the plan yet."})
    clock = now or dt.datetime.now(dt.timezone.utc)
    if not isinstance(clock, dt.datetime) or clock.tzinfo is None:
        raise BudgetValidationError({"clock": "A timezone-aware clock is required."})
    account = (client_doc or {}).get(platform) or {}
    raw_account_id = account.get("customer_id") if platform == "gads" else account.get("ad_account_id")
    account_id = str(raw_account_id or "").replace("-", "") if platform == "gads" else str(raw_account_id or "").removeprefix("act_")
    currency = plan.get("currency") or ""
    if currency not in CURRENCY_SCALES:
        raise BudgetValidationError({"currency": "The plan needs a supported account currency."})
    known = resolve_account_currency(client_doc, platform, (catalog or {}).get("currency") if isinstance(catalog, dict) else None)
    identity_error = "" if account_id.isdigit() and account_id else "The platform account ID is not confirmed."
    if known and known != currency:
        identity_error = "The plan currency differs from the platform account."
    if not isinstance(catalog, dict) or catalog.get("status") != "complete":
        identity_error = "Refresh the complete platform catalog before preparing changes."
    else:
        catalog_id = str(catalog.get("account_id") or "").removeprefix("act_").replace("-", "")
        if catalog_id != account_id or str(catalog.get("currency") or "").upper() != currency:
            identity_error = "The platform catalog does not match this account and currency."
        elif catalog.get("timezone") != plan.get("timezone"):
            identity_error = "The catalog and budget plan must use the same account timezone."
    entries = _catalog(catalog)
    fetched = (catalog or {}).get("fetched_at") if isinstance(catalog, dict) else None
    for cid, entry in entries.items():
        budget = entry.get("budget") or {}
        if isinstance(budget, dict) and budget:
            mode = budget.get("mode")
            entry["budget_state"] = {"amount": budget.get("amount"), "currency": currency,
                "fetched_at": fetched, "resource_name": budget.get("resource_name"),
                "shared": budget.get("shared"), "owner": budget.get("owner"),
                "type": "average_daily" if platform == "gads" and mode == "daily" else mode,
                "start": budget.get("start"), "end": budget.get("end")}
            if platform == "gads" and cid.isdigit():
                entry.setdefault("resource_name", f"customers/{account_id}/campaigns/{cid}")
    intents = []

    cited = _budget_knowledge(knowledge)
    measured = measured if isinstance(measured, dict) else {}

    def intent(scope, target_id, name, before, after, error="", operation="", campaign_id=""):
        if not error:
            error = identity_error or _fresh_platform_state(before, currency, clock)
        record = {"scope": scope, "target_id": target_id, "name": name, "account_id": account_id,
                  "currency": currency, "before": copy.deepcopy(before or {}), "after": copy.deepcopy(after),
                  "status": "blocked" if error else "draft", "reason": error, "operation": operation,
                  "applied": False, "campaign_id": campaign_id, "cites": [], "knowledge": [],
                  "last_measured": None}
        if campaign_id:
            mine = [it for it in cited
                    if campaign_id in {str(x) for x in ((it.get("applies_to") or {}).get("campaign_ids") or [])}
                    or (str(target_id) and (it.get("applies_to") or {}).get("resource") == str(target_id))]
            record["cites"] = [str(it["id"]) for it in mine][:10]
            record["knowledge"] = [{"id": str(it["id"]), "claim": str(it.get("claim") or "")[:300],
                                    "status": str(it.get("status") or "")} for it in mine][:10]
            record["last_measured"] = copy.deepcopy(measured.get(campaign_id)) if measured.get(campaign_id) else None
        intents.append(record)
        return record

    account_state = {}
    account_budgets = (catalog or {}).get("account_budgets") or [] if isinstance(catalog, dict) else []
    eligible = [b for b in account_budgets if isinstance(b, dict) and b.get("status") in ("APPROVED", "approved")]
    if len(eligible) == 1:
        b = eligible[0]
        account_state = {"type": "period_account", "amount": b.get("amount"), "currency": currency,
            "start": b.get("start"), "end": b.get("end"), "fetched_at": fetched,
            # Round 378: the catalog row now carries its own resource name
            # and billing setup. Billing type is not read yet, so the
            # proposal stays refused for its monthly invoicing reason.
            "resource_name": b.get("resource_name") or b.get("id"),
            "billing_type": catalog.get("billing_type"),
            "billing_setup": b.get("billing_setup") or catalog.get("billing_setup"),
            "pending": copy.deepcopy(b.get("pending"))}
    desired_account = dict(plan.get("account") or {}, type="period_account", timezone=plan.get("timezone"))
    if platform == "meta":
        intent("account", account_id, "Account period plan", account_state, desired_account,
               "Meta's account spend cap has no equivalent dated period. This remains a local plan; do not replace its lifetime cap with this amount.")
    else:
        error = ""
        if account_state.get("billing_type") != "monthly_invoicing" or not account_state.get("billing_setup"):
            error = "Google account budget proposals require a confirmed monthly invoicing billing setup."
        if account_state.get("type") != "period_account":
            error = "The current Google account budget and its period are required."
        resource = str(account_state.get("resource_name") or "")
        if not re.fullmatch(rf"customers/{re.escape(account_id)}/accountBudgets/\d+", resource):
            error = "The current account budget resource must belong to this Google Ads account."
        if plan.get("account_source") == "google_ads":
            # Round 405 (T405-2): the account plan is Google's own budget, so
            # there is nothing to propose back to Google. Sending the saved
            # plan's numbers is "Use September Reporting", a later round.
            desired_account = dict(plan.get("saved_account") or {}, type="period_account", timezone=plan.get("timezone"))
            error = ("The account plan follows the Google Ads account budget, so no account budget proposal is "
                     "prepared from it.")
        intent("account", resource or account_id, "Google account budget proposal", account_state, desired_account,
               error, "review_account_budget_proposal")
    for allocation in plan.get("allocations") or []:
        cid = str(allocation.get("campaign_id") or "")
        entry = entries.get(cid) or {}
        state = entry.get("budget_state") or {}
        mode = allocation.get("mode")
        after = {"amount": allocation.get("amount"), "type": "average_daily" if platform == "gads" and mode == "daily" else
                 "daily" if mode == "daily" else "period", "start": allocation.get("start"), "end": allocation.get("end"),
                 "timezone": plan.get("timezone")}
        error, operation = "", ""
        if cid not in entries:
            error = "Refresh this account's campaign catalog before preparing changes."
        if entry.get("account_id") and str(entry["account_id"]).removeprefix("act_").replace("-", "") != account_id:
            error = "The campaign belongs to a different platform account."
        if platform == "gads":
            resource = str(state.get("resource_name") or "")
            if mode != "daily" or state.get("type") != "average_daily":
                error = "A period allocation cannot be substituted for Google's average daily campaign budget."
            elif state.get("shared") is not False:
                error = "Shared or unknown Google campaign budget ownership requires review of every affected campaign."
            elif not re.fullmatch(rf"customers/{re.escape(account_id)}/campaignBudgets/\d+", resource):
                error = "The campaign budget resource must belong to this Google Ads account."
            elif not entry.get("resource_name") or not re.fullmatch(rf"customers/{re.escape(account_id)}/campaigns/{re.escape(cid)}", str(entry["resource_name"])):
                error = "The exact Google campaign resource is required."
            operation = "update_campaign_average_daily_budget"
            after["amount_micros"] = int(Decimal(str(allocation["amount"])) * 1000000)
            # Dates define the reviewed local planning period. Updating a daily
            # amount does not schedule a future start, expiry or restoration.
            after["schedule_note"] = "Applying a daily amount takes effect when published; plan dates do not schedule its expiry or restore an old budget."
            target = resource or cid
        else:
            target = cid
            if state.get("owner") != "campaign":
                error = "This campaign does not have a verified campaign-owned budget. Ad-set budgets require a separate review."
            elif mode == "daily" and state.get("type") != "daily":
                error = "Changing the platform budget type requires a separate review."
            elif mode == "period" and (state.get("type") != "lifetime" or state.get("start") != allocation.get("start") or state.get("end") != allocation.get("end")):
                error = "A period plan requires an existing lifetime budget with the same verified delivery dates."
            operation = "update_campaign_daily_budget" if mode == "daily" else "update_campaign_lifetime_budget"
            after["amount_minor"] = int(Decimal(str(allocation["amount"])) * (10 ** CURRENCY_SCALES[currency]))
            if mode == "daily":
                after["schedule_note"] = "Applying a daily amount takes effect when published; plan dates do not schedule its expiry or restore an old budget."
        if Decimal(str(allocation["amount"])) == 0:
            error = "A zero local allocation does not pause a campaign. Review a status change rather than publishing a zero budget."
        today = clock.astimezone(ZoneInfo(plan["timezone"])).date().isoformat()
        if mode == "daily" and not allocation["start"] <= today <= allocation["end"]:
            error = "This daily plan is outside its active dates. Publishing a budget amount is immediate, not a scheduled future change."
        intent("campaign", target, str(entry.get("name") or cid), state, after, error, operation, campaign_id=cid)
    target_counts = {}
    for row in intents:
        if row["scope"] == "campaign":
            target_counts[row["target_id"]] = target_counts.get(row["target_id"], 0) + 1
    for row in intents:
        if row["scope"] == "campaign" and target_counts[row["target_id"]] > 1:
            row.update(status="blocked", reason="Multiple campaigns refer to this budget resource. Review its shared ownership before preparing changes.")
    return {"kind": "platform_change_draft", "platform": platform, "account_id": account_id, "currency": currency,
            "plan_revision": plan.get("revision", 0), "status": "draft", "applied": False,
            "ready": bool(intents) and all(row["status"] == "draft" for row in intents), "intents": intents,
            "notice": "These are review drafts. Nothing has been applied. A publisher must reread the platform resources, compare the before values, check permissions and obtain approval for the exact changes."}
