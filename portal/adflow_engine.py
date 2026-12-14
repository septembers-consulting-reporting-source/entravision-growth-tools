"""Flightdeck's pacing engine: plans at the ad account level, never the client level.

Jefe, Oct 2 and 3 2026: "our version of adflo is at the account level never
at the client level"; Flightdeck is a separate product for agencies, switched on
per agency. The client level keeps basic pacing (budgets.py, pacing.py: one
budget with one start and end, campaign budgets inside it). Everything built
around pacing lives here and only appears inside Flightdeck:

  * two pacing modes. Account pacing paces the whole ad account against one
    budget with one start and one end, the way Google Ads holds one account
    budget at a time. Campaign pacing paces each campaign line against its
    own budget inside its own dates; several lines run in a month with
    different dates (an agency's order lines), and a campaign can have more
    than one line when they do not overlap. Spend outside a line's dates is
    never in its pacing;
  * an optional line ID on every line (the order line it delivers);
  * the Google Ads account budget: read on an agency visit, kept on the
    account's Flightdeck record, used to pace the account when no plan is saved,
    and compared with the plan by the setup checks;
  * the no spend in two days flag.

A plan is kept on the account's own Flightdeck record (adflow.py), so it follows
the ad account, whichever client reads it. `doc` below is the client record
of a client that reads the account (for its currency, timezone and which of
its accounts this is); `record` is the account's Flightdeck record
({plan, google}).
"""
import calendar
import copy
import datetime as dt
import re
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

try:
    import budgets, budget_reporting as reporting, client_reporting as money, dashboard
    import google_account_budget as account_budget
except ImportError:
    from portal import budgets, budget_reporting as reporting, client_reporting as money, dashboard
    from portal import google_account_budget as account_budget

BudgetValidationError = budgets.BudgetValidationError  # one error type for both levels

PLATFORMS = {"gads": "Google Ads", "meta": "Meta"}
PACING_MODES = ("account", "campaign")
VIEW_BACK_DAYS = 45      # an ended line stays on the pacing page this long
VIEW_AHEAD_DAYS = 45     # a line starting within this many days is shown
RECENT_END_DAYS = 7      # with nothing running, lines that ended this recently lead
QUIET_DAYS = 2           # the QA sheet's "spend in the last two days" check
LINE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._#/-]{0,63}")
GOOGLE_REFRESH = dt.timedelta(hours=6)
HEADER_LABEL = {"running": "Lines running", "ended": "Lines just ended", "upcoming": "Next lines to start",
                "none": "No line running"}
# An account pacing plan saved while a client read the whole account, kept
# after every client was limited to some of its campaigns: its spend read
# would be those campaigns alone, so it is never paced as the account.
SPLIT_ACCOUNT_PLAN = ("Clients now read only some of this account's campaigns, so its account pacing plan is not paced: "
                      "campaigns nobody here reads spend in the same account. Choose campaign pacing and save the plan again.")
ID_FIELD = {"gads": "customer_id", "meta": "ad_account_id"}


# ------------------------------------------------------------- small helpers

def _day(value):
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except (TypeError, ValueError):
        return None


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def amount_or_none(value):
    """A finite figure, or nothing (pacing.amount_or_none's rule)."""
    if value is None or value == "":
        return None
    try:
        out = Decimal(str(value))
    except (ArithmeticError, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


def account_label(platform, digits) -> str:
    """An account's number the way its platform writes it."""
    d = _digits(digits)
    if platform == "gads" and len(d) == 10:
        return f"{d[:3]}-{d[3:6]}-{d[6:]}"
    return f"act_{d}" if platform == "meta" and d else d


def _scoped(value) -> bool:
    """Reads only some campaigns of the account. Anything stored but empty
    (an empty list, None) is the whole account; anything else, readable or
    not, is treated as some campaigns, which is the safe reading."""
    return not (value is None or (isinstance(value, (list, tuple)) and len(value) == 0))


def accounts(doc, platform) -> list:
    """The ad accounts one client reads on a platform, main first:
    [{id, main, scoped, label, campaign_ids}]."""
    if platform not in PLATFORMS:
        raise ValueError("Choose Meta or Google Ads.")
    block = (doc or {}).get(platform) or {}
    main = _digits(block.get(ID_FIELD[platform]))
    out = []
    seen = set()
    if main:
        seen.add(main)
        out.append({"id": main, "main": True, "scoped": _scoped(block.get("campaign_ids")),
                    "campaign_ids": block.get("campaign_ids"), "label": account_label(platform, main)})
    extras = block.get("accounts")
    for x in extras if isinstance(extras, (list, tuple)) else []:
        if not isinstance(x, dict):
            continue
        d = _digits(x.get(ID_FIELD[platform]))
        if not d or d in seen:
            continue
        seen.add(d)
        out.append({"id": d, "main": False, "scoped": _scoped(x.get("campaign_ids")),
                    "campaign_ids": x.get("campaign_ids"), "label": account_label(platform, d)})
    return out


def account_entry(doc, platform, account):
    """This client's entry for one account, or None when it does not read it."""
    want = _digits(account)
    if not want:
        return None
    return next((a for a in accounts(doc, platform) if a["id"] == want), None)


def scope_ids(entry) -> set:
    """The campaign ids a client that reads some campaigns of the account
    reads (empty: the whole account, or a scope that cannot be read)."""
    ids = (entry or {}).get("campaign_ids")
    if not isinstance(ids, (list, tuple)):
        return set()
    return {str(i) for i in ids if str(i)}


# ------------------------------------------------------------- lines

def flights(plan: dict) -> list:
    """The plan's campaign lines with a budget above zero and valid dates:
    [{campaign_id, name, line_id, mode, amount, reserved (Decimal), start,
    end (dates)}], sorted by start, then campaign. A daily amount saved
    without its total is multiplied by its days."""
    out = []
    for a in (plan or {}).get("allocations") or []:
        if not isinstance(a, dict):
            continue
        start, end = _day(a.get("start")), _day(a.get("end"))
        if not start or not end or end < start:
            continue
        raw = a.get("reserved") if a.get("reserved") not in (None, "") else a.get("total")
        try:
            if raw in (None, ""):
                amount = Decimal(str(a.get("amount")))
                raw = amount * ((end - start).days + 1) if a.get("mode") == "daily" else amount
            reserved = Decimal(str(raw))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if not reserved.is_finite() or reserved <= 0:
            continue
        out.append({"campaign_id": str(a.get("campaign_id") or ""), "name": str(a.get("name") or a.get("campaign_id") or ""),
                    "line_id": str(a.get("line_id") or ""), "mode": a.get("mode"), "amount": a.get("amount"),
                    "reserved": reserved, "start": start, "end": end})
    out.sort(key=lambda f: (f["start"], f["campaign_id"], f["end"]))
    return out


def pacing_mode(plan: dict) -> str:
    """'account' or 'campaign', as the plan was saved (an Flightdeck plan always
    says which)."""
    mode = (plan or {}).get("pacing")
    return mode if mode in PACING_MODES else "account"


def _campaign_account(plan: dict) -> None:
    """Campaign pacing: the account block is the lines' own span and sum,
    derived on every read and never typed."""
    lines = flights(plan)
    if not lines:
        return
    scale = budgets.CURRENCY_SCALES.get(str(plan.get("currency") or ""), 2)
    total = sum((f["reserved"] for f in lines), Decimal(0)).quantize(Decimal(1).scaleb(-scale))
    plan["account"] = {"amount": format(total, "f"), "start": min(f["start"] for f in lines).isoformat(),
                       "end": max(f["end"] for f in lines).isoformat(), "derived": "campaign_lines"}


def line_state(line: dict, today) -> str:
    """'running' (today is inside its dates), 'ended' or 'upcoming'."""
    if line["end"] < today:
        return "ended"
    if line["start"] > today:
        return "upcoming"
    return "running"


def lines_in_view(plan: dict, today) -> list:
    """The lines the pacing page shows: running, starting within
    VIEW_AHEAD_DAYS, or ended within VIEW_BACK_DAYS."""
    lo, hi = today - dt.timedelta(days=VIEW_BACK_DAYS), today + dt.timedelta(days=VIEW_AHEAD_DAYS)
    return [f for f in flights(plan) if f["end"] >= lo and f["start"] <= hi]


def header_lines(lines: list, today) -> tuple:
    """(which, lines) for the campaign pacing header: the running lines; with
    none running, the lines that ended within RECENT_END_DAYS; with none of
    those, the next lines to start; else nothing."""
    running = [f for f in lines if line_state(f, today) == "running"]
    if running:
        return "running", running
    recent = [f for f in lines if line_state(f, today) == "ended" and (today - f["end"]).days <= RECENT_END_DAYS]
    if recent:
        return "ended", recent
    upcoming = [f for f in lines if line_state(f, today) == "upcoming"]
    if upcoming:
        first = min(f["start"] for f in upcoming)
        return "upcoming", [f for f in upcoming if f["start"] == first]
    return "none", []


def pacing_window(plan: dict, today) -> tuple:
    """(start, end) of the dates one spend read must cover for this plan:
    the account flight, or in campaign pacing the lines in view."""
    acct = (plan or {}).get("account") or {}
    if pacing_mode(plan) == "campaign":
        lines = lines_in_view(plan, today)
        if lines:
            return min(f["start"] for f in lines), max(f["end"] for f in lines)
    start, end = _day(acct.get("start")), _day(acct.get("end"))
    if start and end and end >= start:
        return start, end
    first = today.replace(day=1)
    return first, first.replace(day=calendar.monthrange(first.year, first.month)[1])


def only_campaigns(plan: dict, ids: set) -> dict:
    """The plan as a client that reads only these campaigns of the account
    sees it: its lines alone (round 130's fence: never another client's
    campaigns), and in campaign pacing the account block is theirs added
    up. An account plan is the whole account's, so it is not theirs."""
    out = copy.deepcopy(plan or {})
    out["allocations"] = [a for a in out.get("allocations") or [] if str((a or {}).get("campaign_id") or "") in ids]
    if pacing_mode(out) == "campaign":
        _campaign_account(out)
    return out


# ------------------------------------------------------------- the Google Ads account budget

def google_budget_snapshot(catalog, *, now=None):
    """What a complete Google Ads catalog read says about that account's
    budgets, kept on the account's Flightdeck record so pacing can use it
    without reading Google again (Jefe, Oct 2). None when the read was not
    complete or not Google's own. Round 377: the one snapshot function,
    google_account_budget.snapshot, also writes the client doc's copy."""
    return account_budget.snapshot(catalog, now=now)


def google_snapshot_changed(old, new, now=None) -> bool:
    """A new read is kept when what it says differs, or the kept one is older
    than GOOGLE_REFRESH; an unchanged read does not write every visit."""
    return account_budget.changed(old, new, now)


def google_snapshot(record, account):
    """The kept account budget read, only when it was read from this account."""
    snap = (record or {}).get("google")
    if not isinstance(snap, dict) or not isinstance(snap.get("budgets"), list):
        return None
    if snap.get("account_id") and _digits(account) and snap.get("account_id") != _digits(account):
        return None
    return snap


def _google_budget_covers(budget, day):
    """An approved budget whose dates hold `day`, its end open or not (Codex,
    round 144b). Coverage only: google_budget_for decides what may pace."""
    start, end = _day(budget.get("start_date")), _day(budget.get("end_date"))
    return (budget.get("status") == "APPROVED" and start is not None and start <= day
            and (bool(budget.get("open_end")) or (end is not None and day <= end)))


def google_budget_for(snap, day):
    """The approved, dated, finite account budget whose dates hold `day`."""
    for b in (snap or {}).get("budgets") or []:
        start, end = _day(b.get("start_date")), _day(b.get("end_date"))
        try:
            amount = Decimal(str(b.get("amount")))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if (b.get("status") == "APPROVED" and not b.get("unlimited") and not b.get("open_end") and start and end
                and amount.is_finite() and amount > 0 and start <= day <= end):
            return b
    return None


def _google_plan(record, today, entry):
    """No saved plan: the account budget Google Ads holds today paces the
    account, labeled as Google's (Jefe, Oct 2). Never for an account no
    client reads whole: its account budget also covers campaigns this
    account's readers do not."""
    if entry is None or entry["scoped"]:
        return None
    snap = google_snapshot(record, entry["id"])
    if not snap or snap.get("currency") not in budgets.CURRENCY_SCALES:
        return None
    try:
        day = dt.datetime.now(ZoneInfo(snap.get("timezone") or "")).date() if today is None else _day(today)
    except (KeyError, ValueError):
        return None
    budget = google_budget_for(snap, day)
    if not budget:
        return None
    return {"version": 1, "revision": 0, "platform": "gads", "kind": "google_account_budget", "pacing": "account",
            "account_id": entry["id"], "currency": snap["currency"], "timezone": snap.get("timezone") or "",
            "currency_source": "account",
            "account": {"amount": str(budget.get("amount")), "start": str(budget.get("start_date")),
                        "end": str(budget.get("end_date")), "source": "google_account_budget",
                        "budget_id": str(budget.get("id") or ""), "name": str(budget.get("name") or "Account budget"),
                        "po": str(budget.get("po") or ""), "read_at": snap.get("read_at")},
            "allocations": [], "totals": {"allocated": None, "unallocated": None},
            "warnings": ["No plan is saved, so pacing uses the Google Ads account budget. Saving a plan here makes one of your own."],
            "requires_currency_confirmation": False}


# ------------------------------------------------------------- the plan

def _empty(platform, entry, currency, tz, today, warning=""):
    local = today or dt.date.today()
    start = local.replace(day=1)
    end = local.replace(day=calendar.monthrange(local.year, local.month)[1])
    return {"version": 1, "revision": 0, "platform": platform, "pacing": "account", "kind": "empty",
            "account_id": (entry or {}).get("id", ""), "currency": currency, "timezone": tz,
            "currency_source": "account" if currency else "unknown",
            "account": {"amount": "", "start": start.isoformat(), "end": end.isoformat()}, "allocations": [],
            "totals": {"allocated": None, "unallocated": None}, "warnings": [warning] if warning else [],
            "requires_currency_confirmation": not bool(currency)}


def account_currency(doc, platform, entry, supplied=None) -> str:
    if entry and entry["main"]:
        return budgets.resolve_account_currency(doc, platform, supplied)
    return str(supplied or "").upper()


def account_timezone(doc, platform, entry, supplied=None) -> str:
    if entry and entry["main"]:
        return budgets._account_timezone(doc, platform, supplied)  # noqa: SLF001 - the client level's own rule
    return str(supplied or "")


def read_plan(doc, platform, record, *, account, today=None, account_currency_=None, account_timezone_=None) -> dict:
    """The account's Flightdeck plan; with none saved, the Google Ads account
    budget covering today (Google Ads only); else an empty plan. A plan is
    optional: an empty one is never a fault."""
    if platform not in PLATFORMS:
        raise ValueError("Choose Meta or Google Ads.")
    entry = account_entry(doc, platform, account)
    if entry is None:
        return _empty(platform, None, "", "", _day(today), "This client does not read that ad account.")
    saved = (record or {}).get("plan")
    if isinstance(saved, dict) and saved.get("version") == 1:
        result = copy.deepcopy(saved)
        result["kind"] = "local_plan"
        result["pacing"] = pacing_mode(result)
        if result["pacing"] == "campaign":
            _campaign_account(result)
        result.setdefault("warnings", [])
        result["account_id"] = entry["id"]
        if result["pacing"] == "account" and entry["scoped"]:
            result["warnings"].append(SPLIT_ACCOUNT_PLAN)
        if account_timezone_ and result.get("timezone") != account_timezone_:
            result["warnings"].append(f"This saved plan uses {result.get('timezone')}; the account now reports in {account_timezone_}. Review the dates and timezone before saving.")
        if account_currency_ and result.get("currency") != account_currency_:
            result["warnings"].append(f"This saved plan uses {result.get('currency')}; the account now reports in {account_currency_}. Enter the amounts again in the verified currency; no conversion was applied.")
        return result
    if platform == "gads":
        google = _google_plan(record, today, entry)
        if google:
            return google
    currency = account_currency(doc, platform, entry, account_currency_)
    tz = account_timezone(doc, platform, entry, account_timezone_)
    try:
        local = _day(today) or dt.datetime.now(ZoneInfo(tz)).date()
    except (KeyError, ValueError):
        local = dt.datetime.now(dt.timezone.utc).date()
    return _empty(platform, entry, currency, tz, local)


def validate_plan(payload: dict, platform: str, *, client_doc: dict, campaigns, account, record=None,
                  account_currency_=None, account_timezone_=None) -> dict:
    """Validate a complete replacement of one ad account's Flightdeck plan."""
    if platform not in PLATFORMS:
        raise ValueError("Choose Meta or Google Ads.")
    if not isinstance(payload, dict):
        raise BudgetValidationError({"plan": "Submit a budget plan."})
    entry = account_entry(client_doc, platform, account)
    if entry is None:
        raise BudgetValidationError({"account_id": "Choose an ad account a client of yours reads."})
    _date, _amount, _money = budgets._date, budgets._amount, budgets._money  # noqa: SLF001 - the shared field rules
    errors = {}
    currency = str(payload.get("currency") or "").strip().upper()
    known_currency = account_currency(client_doc, platform, entry, account_currency_)
    old = (record or {}).get("plan") or {}
    if currency not in budgets.CURRENCY_SCALES:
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
    configured_tz = account_timezone(client_doc, platform, entry, account_timezone_)
    if configured_tz and tz != configured_tz:
        errors["timezone"] = f"This account's reporting timezone is {configured_tz}; use the same calendar."
    account_block = payload.get("account") or {}
    if not isinstance(account_block, dict):
        raise BudgetValidationError({"account": "Submit the account amount and dates."})
    # Account pacing needs its one budget and dates; campaign pacing needs
    # neither, because every line carries its own.
    pacing = payload.get("pacing") or "account"
    if pacing not in PACING_MODES:
        errors["pacing"] = "Choose account pacing or campaign pacing."
        pacing = "account"
    if pacing == "account" and entry["scoped"]:
        errors["pacing"] = ("No client reads this whole account, only some of its campaigns, so it paces by campaign: "
                            "campaigns nobody here reads spend in the same account.")
    by_account = pacing == "account"
    start = end = cap = None
    if by_account:
        start = _date(account_block.get("start"), "account.start", errors)
        end = _date(account_block.get("end"), "account.end", errors)
        if start and end and (end < start or (end - start).days > 3660):
            errors["account.end"] = "Choose an end on or after the start, within ten years."
        cap = _amount(account_block.get("amount"), currency, "account.amount", errors) if currency in budgets.CURRENCY_SCALES else None
    catalog = budgets._catalog(campaigns)  # noqa: SLF001
    catalog_available = not isinstance(campaigns, dict) or "status" not in campaigns or campaigns.get("status") == "complete"
    allocations, spans = [], {}
    reserved = Decimal(0)
    raw_rows = payload.get("allocations") or []
    if not isinstance(raw_rows, list) or len(raw_rows) > 1000:
        raise BudgetValidationError({"allocations": "Submit at most 1000 campaign lines."})
    for index, item in enumerate(raw_rows):
        key = f"allocations.{index}"
        if not isinstance(item, dict):
            errors[key] = "Choose a campaign and enter its budget."
            continue
        # Clearing an amount removes this line, not the platform's budget.
        if item.get("amount") is None or str(item.get("amount")).strip() == "":
            continue
        cid = str(item.get("campaign_id") or "")
        if not catalog_available:
            errors[key + ".campaign_id"] = "Refresh the current campaign catalog before changing its lines."
        elif cid not in catalog:
            errors[key + ".campaign_id"] = "Choose a campaign from this account's current catalog."
        mode = item.get("mode")
        if mode not in ("period", "daily"):
            errors[key + ".mode"] = "Choose a daily amount or a total for the period."
        if by_account:
            row_start = _date(item.get("start") or account_block.get("start"), key + ".start", errors)
            row_end = _date(item.get("end") or account_block.get("end"), key + ".end", errors)
        else:
            row_start = _date(item.get("start"), key + ".start", errors) if item.get("start") else None
            row_end = _date(item.get("end"), key + ".end", errors) if item.get("end") else None
            if not item.get("start"):
                errors[key + ".start"] = "Each campaign line needs its own start date."
            if not item.get("end"):
                errors[key + ".end"] = "Each campaign line needs its own end date."
        if by_account and cid in spans:
            # One budget, one flight: a campaign has one line in it. Several
            # lines for one campaign are campaign pacing.
            errors[key + ".campaign_id"] = ("In account pacing a campaign has one line; choose campaign pacing for a "
                                           "campaign with several lines.")
        elif by_account and row_start and row_end and (row_end < row_start or start and row_start < start or end and row_end > end):
            errors[key + ".end"] = "Campaign dates must be in order and inside the account period."
        elif row_start and row_end and (row_end < row_start or (row_end - row_start).days > 3660):
            errors[key + ".end"] = "Choose a line end on or after its start, within ten years."
        elif row_start and row_end and cid:
            # One campaign can have several lines (a September line and an
            # October line); two lines for one campaign never overlap.
            clash = next(((s, e) for s, e in spans.get(cid, []) if row_start <= e and s <= row_end), None)
            if clash:
                errors[key + ".campaign_id"] = (f"This campaign already has a line from {clash[0].isoformat()} to "
                                               f"{clash[1].isoformat()}; two lines for one campaign cannot overlap.")
        if cid and row_start and row_end:
            spans.setdefault(cid, []).append((row_start, row_end))
        line_id = str(item.get("line_id") or "").strip()
        if line_id and not LINE_ID_RE.fullmatch(line_id):
            errors[key + ".line_id"] = "Use up to 64 letters, numbers, spaces and . _ # / - for the line ID."
        amount = _amount(item.get("amount"), currency, key + ".amount", errors) if currency in budgets.CURRENCY_SCALES else None
        if amount is not None and row_start and row_end and row_end >= row_start and mode in ("daily", "period"):
            amount_reserved = amount * ((row_end - row_start).days + 1 if mode == "daily" else 1)
            reserved += amount_reserved
            row = {"campaign_id": cid, "name": str(catalog.get(cid, {}).get("name") or cid), "mode": mode,
                   "amount": _money(amount, currency), "start": row_start.isoformat(), "end": row_end.isoformat(),
                   "reserved": _money(amount_reserved, currency), "total": _money(amount_reserved, currency)}
            if line_id:
                row["line_id"] = line_id
            allocations.append(row)
    if cap is not None and reserved > cap:
        errors["allocations"] = f"Campaign lines exceed the account budget by {_money(reserved - cap, currency)} {currency}."
    if not by_account and not errors and not any(Decimal(a["reserved"]) > 0 for a in allocations):
        errors["allocations"] = "Campaign pacing needs at least one campaign line with its own dates and a budget above zero."
    if errors:
        raise BudgetValidationError(errors)
    warnings = ["Daily amounts reserve an amount for each included calendar day; platform daily budgets may deliver differently."]
    plan = {"version": 1, "revision": old.get("revision", 0), "platform": platform, "kind": "local_plan", "pacing": pacing,
            "account_id": entry["id"],
            "currency": currency, "timezone": tz, "currency_source": "account" if known_currency else "operator_confirmed",
            "allocations": allocations, "warnings": warnings, "requires_currency_confirmation": False}
    if by_account:
        plan["account"] = {"amount": _money(cap, currency), "start": start.isoformat(), "end": end.isoformat()}
        plan["totals"] = {"allocated": _money(reserved, currency), "unallocated": _money(cap - reserved, currency), "days": (end - start).days + 1}
        return plan
    plan["account"] = {}
    _campaign_account(plan)
    first, last = dt.date.fromisoformat(plan["account"]["start"]), dt.date.fromisoformat(plan["account"]["end"])
    plan["totals"] = {"allocated": _money(reserved, currency), "unallocated": None, "days": (last - first).days + 1,
                      "lines": len(allocations)}
    return plan


# ------------------------------------------------------------- pacing

def _today(doc, plan, now):
    try:
        zone = ZoneInfo((plan or {}).get("timezone") or (doc or {}).get("tz") or "America/Los_Angeles")
    except (KeyError, ValueError):
        zone = ZoneInfo("America/Los_Angeles")
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(zone).date()


def spend_window(doc, platform, record, *, account, now=None):
    """(plan, today, start, end, through): the one spend read this account's
    pacing needs, so the read always matches what build() checks."""
    plan = read_plan(doc, platform, record, account=account, today=_today(doc, {}, now))
    today = _today(doc, plan, now)
    plan = read_plan(doc, platform, record, account=account, today=today)
    start, end = pacing_window(plan, today)
    return plan, today, start, end, dashboard.plan_clock(start, end, today)["through"]


def narrow_to(doc, platform, account):
    """The account a client's spend read is narrowed to: only when that
    client reads several accounts on the platform (its rows are otherwise
    all this account's)."""
    listed = accounts(doc, platform)
    return _digits(account) if len(listed) > 1 else None


def identity(platform, account, cid=None) -> str:
    """Flightdeck's own line ids: never the client level's (`gads:account`,
    `gads:<campaign>`), so owners and follow ups there never read them."""
    base = f"adflow:{platform}:{_digits(account)}"
    return base + (f":{cid}" if cid else "")


def quiet(spend, campaign_id, through, days=QUIET_DAYS):
    """True when the last `days` completed days carry no recorded spend for
    this campaign (None: the whole account). Only asked of a valid read."""
    if through is None:
        return False
    want = {through - dt.timedelta(days=i) for i in range(days)}
    rows = (spend.get("daily_rows") or []) if campaign_id is None else \
        ((spend.get("_by_campaign") or {}).get(str(campaign_id)) or [])
    return not any(r.get("date") in want and (r.get("spend") or 0) > 0 for r in rows)


def line(label, amount, spent, clock, currency, settings, *, identity, campaign_status="Unknown",
         expected=None, daily=None, forecast=None, phase="", line_id="", no_forecast=False):
    budget = amount_or_none(amount)
    spent = amount_or_none(spent)
    elapsed, days = clock["elapsed"], clock["dim"]
    if expected is None:
        expected = budget * Decimal(elapsed) / days if budget is not None else None
    remaining = budget - spent if budget is not None and spent is not None else None
    ratio = spent / expected * 100 if spent is not None and expected and expected > 0 else None
    fulfilment = float(spent / budget * 100) if spent is not None and budget and budget > 0 else None
    time_used = float(expected / budget * 100) if expected is not None and budget and budget > 0 else clock.get("time_used")
    word, tone = dashboard.pace_verdict(fulfilment, time_used, elapsed)
    if budget is None:
        word, tone = "Not in the plan", "muted"
    elif not elapsed:
        word, tone = "Not started", "muted"
    elif spent is None:
        word, tone = "Data needed", "muted"
    elif budget == 0:
        word, tone = ("Overpace", "neg") if spent > 0 else ("Zero budget", "muted")

    def display(value):
        converted = money.convert(value, currency, settings, clock["start"].isoformat(), clock["end"].isoformat())
        return money.format_money(converted, settings["currency"])

    def _num(value):
        converted = money.convert(value, currency, settings, clock["start"].isoformat(), clock["end"].isoformat())
        return float(converted) if converted is not None else None
    if not elapsed and budget is not None and spent is None:
        # A line with no completed day has spent nothing inside its dates
        # yet; its whole budget remains.
        remaining = budget
    if daily is None and remaining is not None and clock["left"]:
        daily = max(remaining, Decimal(0)) / clock["left"]
    if forecast is None and spent is not None and elapsed and not no_forecast:
        forecast = spent / elapsed * days
    return dict(id=identity, label=label, owner="", campaign_status=campaign_status,
                nums={"budget": _num(budget), "spent": _num(spent), "expected": _num(expected)},
                time_used=time_used, phase=phase, line_id=line_id,
                start=str(clock["start"]), end=str(clock["end"]), through=str(clock["through"] or ""),
                budget=display(budget), spent=display(spent) if (spent is not None or elapsed or budget is None) else "Not started",
                expected=display(expected), remaining=display(remaining),
                daily=display(daily), forecast=display(forecast),
                ratio=f"{ratio:.1f}%" if ratio is not None else "\u2014", status=word, tone=tone,
                progress=max(0, min(100, fulfilment or 0)), ended=clock["ended"], quiet=False,
                detail="Recorded spend; day and campaign completeness unverified. Forecast uses the average of completed days.")


def build(doc, platform, record, spend, *, account, now=None, catalog=(), plan=None):
    """One ad account's Flightdeck pacing view. `plan` replaces the account's own
    (the client level's readout of a client that reads some campaigns)."""
    entry = account_entry(doc, platform, account)
    fields = {"account_id": (entry or {}).get("id", _digits(account)), "account_label": account_label(platform, account),
              "account_main": False, "title": f"{PLATFORMS[platform]} · {account_label(platform, account)}"}
    reader = (lambda today: plan) if plan is not None else (lambda today: read_plan(doc, platform, record, account=account, today=today))
    plan0 = reader(_today(doc, {}, now))
    settings = money.resolve(doc)
    if plan0.get("kind") == "empty" or entry is None:
        return dict(platform=platform, label=PLATFORMS[platform], account=None, campaigns=[], no_plan=True, mode="account",
                    currency=settings["currency"], plan=plan0, coverage="", catalog_note="", **fields)
    today = _today(doc, plan0, now)
    plan = reader(today)
    mode = pacing_mode(plan)
    start, end = pacing_window(plan, today)
    clock = dashboard.plan_clock(start, end, today)
    currency = plan.get("currency") or ""
    spend = spend or {}
    valid = (spend.get("state") == "ok" and spend.get("currency") == currency and spend.get("start") == start
             and spend.get("through") == clock["through"])
    if entry["main"]:
        # The client's main account block is this account's own settings; an
        # extra account's currency was checked against its catalog on save,
        # and its rows carry their currency, which the read checks.
        cfg = doc.get(platform) or {}
        mismatch = ((budgets.resolve_account_currency(doc, platform) or currency) != currency or
                    (cfg.get("timezone") or cfg.get("account_timezone") or plan.get("timezone")) != plan.get("timezone"))
        valid = valid and not mismatch
    # A split account's account plan (saved before the split) is never paced
    # against some campaigns' spend as if it were the whole account's.
    split = mode == "account" and bool(entry["scoped"])
    if split:
        valid = False
    known = {str(r["id"]): r for r in catalog}
    if mode == "campaign":
        return dict(_campaign_view(platform, account, plan, spend if valid else None, clock, today, currency, settings, known),
                    **fields)
    total = spend.get("total") if valid else None
    block = plan.get("account") or {}
    google = block.get("source") == "google_account_budget"
    account_line = line("Google Ads account budget" if google else "Account budget", block.get("amount"), total, clock,
                        currency, settings, identity=identity(platform, account),
                        campaign_status="Google Ads account budget" if google else "Account plan")
    if split:
        account_line.update(status="Choose campaign pacing", tone="warn")
    if valid and not clock["ended"] and clock["elapsed"] >= QUIET_DAYS:
        account_line["quiet"] = quiet(spend, None, clock["through"])
    allocations = {str(a["campaign_id"]): a for a in plan.get("allocations") or []}
    observed = {str(r["id"]): r for r in spend.get("rows") or []} if valid else {}
    rows = []
    # Only what the plan funds is paced (round 143); a campaign the plan does
    # not fund shows only when a person asks for the running catalog.
    funded = {cid for cid, a in allocations.items() if amount_or_none(a.get("reserved") or a.get("total"))}
    for cid in sorted(funded | set(known)):
        a, c = allocations.get(cid) if cid in funded else None, known.get(cid) or observed.get(cid) or {}
        row_clock = dashboard.plan_clock(dt.date.fromisoformat(a["start"]), dt.date.fromisoformat(a["end"]), today) if a else clock
        value = reporting.slice_campaign_spend(spend, cid, row_clock["start"], row_clock["through"]).get("spend") if valid else None
        rows.append(line(c.get("name") or (a or {}).get("name") or cid,
                         (a.get("reserved") or a.get("total")) if a else None, value, row_clock, currency, settings,
                         identity=identity(platform, account, cid), campaign_status=c.get("status") or "Unknown",
                         line_id=str((a or {}).get("line_id") or "")))
    view = dict(platform=platform, label=PLATFORMS[platform], account=account_line, campaigns=rows, mode="account",
                currency=settings["currency"], plan=plan, coverage=spend.get("detail") or "Source coverage unavailable",
                catalog_note="Running status requires a current catalog; Unknown is not assumed active.", **fields)
    if google:
        view["source"] = {"name": block.get("name"), "po": block.get("po"), "read_at": block.get("read_at")}
    return view


def _order(rows_with_state):
    """Running lines by start, then lines to start by start, then ended
    lines, the latest first."""
    rank = {"running": 0, "upcoming": 1, "ended": 2}
    return sorted(rows_with_state, key=lambda p: (rank[p[0]], p[1]["start"].toordinal() if p[0] != "ended"
                                                  else -p[1]["end"].toordinal(), p[1]["campaign_id"]))


def _campaign_view(platform, account, plan, spend, clock, today, currency, settings, known):
    """Campaign pacing: one row per line in view, each over its own dates;
    the header adds up only the lines it names (running, else just ended,
    else the next to start)."""
    lines = lines_in_view(plan, today)
    observed = {str(r["id"]): r for r in (spend or {}).get("rows") or []}
    rows, numbers = [], {}
    for state, f in _order([(line_state(f, today), f) for f in lines]):
        cid = f["campaign_id"]
        c = known.get(cid) or observed.get(cid) or {}
        row_clock = dashboard.plan_clock(f["start"], f["end"], today)
        value = (reporting.slice_campaign_spend(spend, cid, row_clock["start"], row_clock["through"]).get("spend")
                 if spend is not None else None)
        r = line(c.get("name") or f["name"] or cid, f["reserved"], value, row_clock, currency, settings,
                 identity=identity(platform, account, cid), campaign_status=c.get("status") or "Unknown", phase=state,
                 line_id=f["line_id"])
        if spend is not None and state == "running" and row_clock["elapsed"] >= QUIET_DAYS:
            r["quiet"] = quiet(spend, cid, row_clock["through"])
        rows.append(r)
        numbers[id(f)] = (row_clock, value)
    lined = {f["campaign_id"] for f in lines}
    for cid in sorted(set(known) - lined):
        c = known[cid]
        rows.append(line(c.get("name") or cid, None, None, clock, currency, settings,
                         identity=identity(platform, account, cid), campaign_status=c.get("status") or "Unknown"))
    which, head = header_lines(lines, today)
    account_line = _roll_up(head, numbers, which, today, currency, settings, identity(platform, account))
    return dict(platform=platform, label=PLATFORMS[platform], account=account_line, campaigns=rows, mode="campaign",
                header=which, currency=settings["currency"], plan=plan,
                coverage=(spend or {}).get("detail") or "Source coverage unavailable",
                catalog_note="Running status requires a current catalog; Unknown is not assumed active.")


def _roll_up(head, numbers, which, today, currency, settings, acct_id):
    """The header line of campaign pacing: the named lines added up, each
    expected over its own dates, so lines with different dates never read
    as one straight month. A named line with no completed day has spent
    nothing inside its dates yet and needs its whole budget over its days
    left; with none of them started, the header is not started either."""
    label = HEADER_LABEL[which]
    ident = dict(identity=acct_id, campaign_status="Campaign lines")
    if not head:
        empty = dashboard.plan_clock(today, today, today)
        out = line(label, None, None, empty, currency, settings, **ident)
        out.update(status="No line running", tone="muted", start="", end="")
        return out
    lo, hi = min(f["start"] for f in head), max(f["end"] for f in head)
    span = dashboard.plan_clock(lo, hi, today)
    budget = expected = Decimal(0)
    spent, daily, forecast, elapsed, left = Decimal(0), Decimal(0), Decimal(0), 0, 0
    started = waiting = 0
    for f in head:
        row_clock, value = numbers[id(f)]
        budget += f["reserved"]
        expected += f["reserved"] * Decimal(row_clock["elapsed"]) / row_clock["dim"]
        elapsed = max(elapsed, row_clock["elapsed"])
        left = max(left, row_clock["left"])
        if not row_clock["elapsed"]:
            waiting += 1
            if row_clock["left"]:
                daily += f["reserved"] / row_clock["left"]
            continue
        started += 1
        if spent is not None and value is not None:
            spent += Decimal(str(value))
            if row_clock["left"]:
                daily += max(f["reserved"] - Decimal(str(value)), Decimal(0)) / row_clock["left"]
            forecast += Decimal(str(value)) / row_clock["elapsed"] * row_clock["dim"]
        else:
            spent = None
    if not started:
        # Nothing named has a completed day: not started, its budget ahead.
        spent = None
    roll = dict(span, elapsed=elapsed, left=left, time_used=float(expected / budget * 100) if budget else 0.0)
    # With a named line still waiting for its first day, no straight line
    # through the span projects the whole: the projection waits too.
    out = line(label, budget, spent, roll, currency, settings, expected=expected,
               daily=daily if (spent is not None or not started) and left else None,
               forecast=forecast if spent is not None and started and not waiting else None, phase=which,
               no_forecast=bool(waiting) or spent is None, **ident)
    out["lines"] = len(head)
    return out


# ------------------------------------------------------------- setup checks

def _money_text(value, currency):
    try:
        return money.format_money(Decimal(str(value)), currency)
    except (InvalidOperation, ValueError, TypeError):
        return str(value)


def _within(f, lo, hi):
    """The share of a line's budget inside [lo, hi], by its calendar days."""
    a, b = max(f["start"], lo), min(f["end"], hi)
    if b < a:
        return Decimal(0)
    return f["reserved"] * Decimal((b - a).days + 1) / Decimal((f["end"] - f["start"]).days + 1)


def _in_po(line_id, po) -> bool:
    """A line ID is in the purchase order when the order holds it whole,
    between separators (a space, comma or semicolon) or at either end:
    "100" is not in "1001", and "LI 1001" is in "LI 1001, LI 1002"."""
    return re.search(r"(?:^|[\s,;])" + re.escape(line_id) + r"(?=$|[\s,;])", po or "") is not None


def qa(doc, platform, plan, record, today, *, account):
    """Setup checks for the agency (Jefe, Oct 2: QA teams run in the platform
    to make sure everything is set up correctly), for one ad account: an
    account plan kept after the account was split, and on Google Ads the
    account budget against the plan, its dates against the lines' dates and
    its purchase order against the line IDs. [{tone, text}]."""
    if not isinstance(plan, dict):
        return []
    entry = account_entry(doc, platform, account)
    if entry is None:
        return []
    out = []
    if plan.get("kind") == "local_plan" and pacing_mode(plan) == "account" and entry["scoped"]:
        out.append({"tone": "warn", "text": SPLIT_ACCOUNT_PLAN})
    if platform == "gads":
        out += _google_checks(plan, record, today, entry)
    return out


def _google_checks(plan, record, today, entry):
    """qa()'s Google Ads account budget checks."""
    snap = google_snapshot(record, entry["id"])
    if snap is None:
        return [{"tone": "muted", "text": "The Google Ads account budget has not been read yet. It is read when "
                                          "someone at the agency opens this account in Flightdeck."}]
    budgets_seen = snap.get("budgets") or []
    if not budgets_seen:
        return []
    out, cur = [], snap.get("currency") or plan.get("currency") or ""
    read = str(snap.get("read_at") or "")[:10]
    if entry["scoped"]:
        out.append({"tone": "muted", "text": "No client reads this whole account, only some of its campaigns, so its "
                                             "account budget also covers campaigns nobody here reads and is never "
                                             "compared with these lines alone."})
        return out
    budget = google_budget_for(snap, today)
    if not budget:
        # Codex, round 144b: an approved budget with no end date or no
        # spending limit covers today; it is never turned into a finite plan.
        # Said for what it is, never as a nudge to save a plan (plans are
        # optional), and never as "use a saved plan" when one is saved.
        open_cover = next((b for b in budgets_seen if _google_budget_covers(b, today)
                           and (b.get("open_end") or b.get("unlimited"))), None)
        if open_cover:
            limit = ("has no end date and no spending limit" if open_cover.get("open_end") and open_cover.get("unlimited")
                     else "has no end date" if open_cover.get("open_end") else "has no spending limit")
            tail = ("so it is not compared with this plan" if plan.get("kind") == "local_plan"
                    else "so it does not pace this account on its own")
            return [{"tone": "muted", "text": f"An approved Google Ads account budget covers today but {limit}, {tail}. "
                                              f"(Read {read}.)"}]
        ended = sorted((b for b in budgets_seen if _day(b.get("end_date")) and _day(b.get("end_date")) < today),
                       key=lambda b: str(b.get("end_date")))
        last = f" The last one ended {ended[-1]['end_date']}." if ended else ""
        out.append({"tone": "warn", "text": f"No Google Ads account budget covers today.{last} On monthly invoicing, "
                                            f"ads stop without one. (Read {read}.)"})
        return out
    lo, hi = _day(budget["start_date"]), _day(budget["end_date"])
    amount = Decimal(str(budget["amount"]))
    name = f"The Google Ads account budget ({_money_text(amount, cur)}, {lo.isoformat()} to {hi.isoformat()})"
    if plan.get("kind") == "google_account_budget":
        out.append({"tone": "pos", "text": f"{name} paces this account, because no plan is saved. (Read {read}.)"})
        return out
    if plan.get("kind") != "local_plan":
        # A plan is optional: with none to compare, the budget is only said.
        out.append({"tone": "muted", "text": f"{name} covers today. (Read {read}.)"})
        return out
    if pacing_mode(plan) == "account":
        acct = plan.get("account") or {}
        same = (amount_or_none(acct.get("amount")) == amount and (acct.get("start"), acct.get("end")) == (lo.isoformat(), hi.isoformat()))
        out.append({"tone": "pos" if same else "warn",
                    "text": (f"{name} matches the plan." if same else
                             f"{name} differs from the plan ({_money_text(acct.get('amount'), cur)}, {acct.get('start')} to "
                             f"{acct.get('end')}).") + f" (Read {read}.)"})
        return out
    lines = [f for f in flights(plan) if f["end"] >= lo and f["start"] <= hi]
    if not lines:
        out.append({"tone": "warn", "text": f"{name} covers no campaign line in the plan. (Read {read}.)"})
        return out
    total = sum((_within(f, lo, hi) for f in lines), Decimal(0)).quantize(Decimal("0.01"))
    crossing = [f for f in lines if f["start"] < lo or f["end"] > hi]
    share = " (the lines that cross its dates counted for their days inside)" if crossing else ""
    if abs(total - amount) <= Decimal("0.01"):
        out.append({"tone": "pos", "text": f"{name} equals the {len(lines)} campaign line{'s' if len(lines) != 1 else ''} "
                                           f"in its dates{share}. (Read {read}.)"})
    elif total > amount:
        out.append({"tone": "warn", "text": f"{name} is {_money_text(total - amount, cur)} less than the {len(lines)} lines in "
                                            f"its dates ({_money_text(total, cur)}){share}. Google stops every campaign when "
                                            f"the account budget runs out, so lines can end short. (Read {read}.)"})
    else:
        out.append({"tone": "warn", "text": f"{name} is {_money_text(amount - total, cur)} more than the {len(lines)} lines in "
                                            f"its dates ({_money_text(total, cur)}){share}. Only each campaign's own "
                                            f"budget stops spend past the lines. (Read {read}.)"})
    for f in crossing:
        when = (f"ends {f['end'].isoformat()}, after the account budget ends" if f["end"] > hi
                else f"starts {f['start'].isoformat()}, before the account budget starts")
        out.append({"tone": "warn", "text": f"{f['name']} {when}; it needs the next account budget to keep serving."})
    ids = [f["line_id"] for f in lines if f["line_id"]]
    po = str(budget.get("po") or "")
    if ids:
        found = {i for i in ids if _in_po(i, po)}
        missing = [i for i in ids if i not in found]
        if missing:
            out.append({"tone": "warn", "text": "Line IDs missing from the account budget's purchase order: "
                                                + ", ".join(missing) + "."})
        else:
            out.append({"tone": "pos", "text": f"The purchase order lists every line ID ({po})."})
    return out
