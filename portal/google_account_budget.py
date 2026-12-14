"""The Google Ads account budget, read once and kept (round 377, queue item 1,
round A). Pure: no reads, no writes, no clock unless one is passed.

A complete Google Ads catalog read (platform_catalog.fetch) already carries
the account's budgets. `snapshot` trims that read to what is kept, `changed`
says whether a new read is worth writing, and `summary` says what the kept
read means today, in the account's own timezone.

Amounts stay the decimal strings the catalog made from micros; nothing here
turns them into floats, adds them up or converts a currency. Several budgets
covering today are listed, never summed.
"""
import datetime as dt
import re
from zoneinfo import ZoneInfo

STATES = ("none", "one", "several", "open", "unread", "unavailable")
_KEEP = ("id", "name", "status", "amount", "adjusted", "served", "po", "start_date", "end_date", "unlimited", "open_end",
         # Round 378: kept for account budget proposals (item 1b).
         "resource_name", "billing_setup", "pending",
         # Round 438: what a budget waiting for approval (status PENDING) asks for.
         "proposed",
         # Round 458 (T436-1): the approved start with its time of day, so a
         # budget starting later today is not taken as started.
         "start",
         # Round 462 (T436-3): the approved end with its time, so ending a
         # budget that ends today reads differently.
         "end")
# Round 379: the billing setups a new account budget is created under.
_SETUP_KEEP = ("id", "resource_name", "status", "start_date", "end_date", "open_end")
_CONTENT = ("account_id", "currency", "timezone", "budgets", "billing_setups", "billing_setups_status",
            # Round 445: proposals Google Ads did not approve.
            "rejected", "rejected_status")
_REJECTED_KEEP = ("resource_name", "id", "account_budget", "type", "name", "run", "created", "amount", "start_date",
                  "end_date", "open_end", "unlimited")
REJECTED_KEPT = 20     # the catalog reads at most 20, newest first
REJECTED_DAYS = 30     # the page lists those made in the last 30 days
REJECTED_SHOWN = 3     # at most three


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _refresh():
    # One refresh interval for Flightdeck and the client doc. Imported late:
    # adflow_engine imports this module for its own wrapper.
    try:
        from adflow_engine import GOOGLE_REFRESH
    except ImportError:
        from portal.adflow_engine import GOOGLE_REFRESH
    return GOOGLE_REFRESH


def _day(value):
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def snapshot(catalog, now=None):
    """What a complete Google Ads catalog read says about the account's
    budgets. None when the read was not complete or not Google's own."""
    if (not isinstance(catalog, dict) or catalog.get("platform") != "gads" or catalog.get("status") != "complete"
            or catalog.get("source") == "reporting_rows" or catalog.get("account_budgets_status") != "complete"):
        return None
    rows = [{k: (dict(b[k]) if k in ("pending", "proposed") and isinstance(b.get(k), dict) else b.get(k)) for k in _KEEP}
            for b in catalog.get("account_budgets") or [] if isinstance(b, dict)]
    for r in rows:   # review R462-S2: the end time is kept only as a short string
        if not (isinstance(r.get("end"), str) and 0 < len(r["end"]) <= 40):
            r["end"] = None
    rows.sort(key=lambda b: str(b.get("start_date") or ""), reverse=True)
    setups = None
    if catalog.get("billing_setups_status") == "complete" and isinstance(catalog.get("billing_setups"), list):
        setups = [{k: s.get(k) for k in _SETUP_KEEP} for s in catalog["billing_setups"] if isinstance(s, dict)]
    rejected = None
    if catalog.get("rejected_proposals_status") == "complete" and isinstance(catalog.get("rejected_proposals"), list):
        rejected = sorted(({k: p.get(k) for k in _REJECTED_KEEP} for p in catalog["rejected_proposals"]
                           if isinstance(p, dict)), key=_rejected_order, reverse=True)[:REJECTED_KEPT]
    clock = now or dt.datetime.now(dt.timezone.utc)
    return {"read_at": clock.astimezone(dt.timezone.utc).isoformat(), "account_id": _digits(catalog.get("account_id")),
            "currency": str(catalog.get("currency") or "").upper(), "timezone": str(catalog.get("timezone") or ""),
            # The catalog already bounds a complete read to 100 budgets.
            # Future budgets must not push today's budget out of the snapshot.
            "budgets": rows,
            # Round 379: kept only from a complete billing setup read; an
            # unread or failed one keeps nothing and says so.
            "billing_setups": setups, "billing_setups_status": "complete" if setups is not None else "unavailable",
            # Round 445: kept only from a complete read, newest first; an
            # unread or failed one keeps nothing and says so.
            "rejected": rejected, "rejected_status": "complete" if rejected is not None else "unavailable",
            # Round 450 (R450-1): always written, so a later complete read
            # clears a carried mark (the store merges maps key by key).
            "rejected_carried_from": ""}


def changed(old, new, now=None) -> bool:
    """A new read is written when what it says differs, when the kept one is
    GOOGLE_REFRESH old or more, or when the kept one says the latest read
    failed; an unchanged fresh read does not write every visit."""
    if not new:
        return False
    if not isinstance(old, dict):
        return True
    if old.get("last_error_at"):
        return True
    same = all(old.get(k) == new.get(k) for k in _CONTENT)
    # Round 450 (R450-2): a read that starts or stops carrying the list is written.
    if bool(old.get("rejected_carried_from")) != bool(new.get("rejected_carried_from")):
        return True
    try:
        read_at = dt.datetime.fromisoformat(str(old.get("read_at")))
        if read_at.tzinfo is None:
            read_at = read_at.replace(tzinfo=dt.timezone.utc)
        age = (now or dt.datetime.now(dt.timezone.utc)) - read_at
    except (TypeError, ValueError):
        return True
    return not same or age >= _refresh()


def failed(old, account_id, now=None):
    """The record to keep after a read that did not return the budgets, or
    None when nothing needs writing. A good kept read stays exactly as it
    was, marked that the latest read failed; it is never replaced by nothing.
    The mark is written once, at the first failure after a good read."""
    clock = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).isoformat()
    want = _digits(account_id)
    if isinstance(old, dict) and (not want or not old.get("account_id") or old.get("account_id") == want):
        if old.get("last_error_at"):
            return None
        return dict(old, last_error_at=clock)
    return {"read_at": None, "account_id": want, "currency": "", "timezone": "", "budgets": None, "last_error_at": clock}


def covers(budget, day) -> bool:
    """An approved budget whose dates hold `day`, its end open or not."""
    start, end = _day(budget.get("start_date")), _day(budget.get("end_date"))
    return (budget.get("status") == "APPROVED" and start is not None and start <= day
            and (bool(budget.get("open_end")) or (end is not None and day <= end)))


# Round 468 (R459-3): the one reader of an account timezone for the account
# budget pages. IANA names are short (the longest is 30 characters); anything
# longer is not a timezone.
ZONE_MAX = 64


def zone_of(name):
    """The account's timezone as a ZoneInfo, or None when it cannot be read:
    not text, empty, longer than ZONE_MAX, or not a timezone this host knows.
    zoneinfo raises KeyError or ValueError for most bad names, and other
    errors on odd ones; none of them reaches a page."""
    if not isinstance(name, str) or not name or len(name) > ZONE_MAX:
        return None
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - an unreadable timezone is "unavailable", never a crash
        return None


def summary(snap, today_or_now=None, account_id=None):
    """{state, budgets, active, read_at, currency, timezone, account_id,
    failed, last_error_at, today}. `today_or_now` is a date already in the
    account timezone, or a datetime (or None for now) read in the account
    timezone. `account_id`, when given, must match the kept read's account."""
    out = {"state": "unread", "budgets": [], "active": [], "read_at": None, "currency": "", "timezone": "",
           "account_id": "", "failed": False, "last_error_at": None, "today": None,
           # Round 445: proposals Google Ads did not approve lately.
           "rejected": []}
    if not isinstance(snap, dict):
        return out
    want = _digits(account_id)
    if want and snap.get("account_id") and snap.get("account_id") != want:
        return out  # a read of another account says nothing about this one
    out.update(read_at=snap.get("read_at"), currency=str(snap.get("currency") or ""),
               timezone=str(snap.get("timezone") or ""), account_id=str(snap.get("account_id") or ""),
               failed=bool(snap.get("last_error_at")), last_error_at=snap.get("last_error_at"))
    budgets = snap.get("budgets")
    if not isinstance(budgets, list) or not snap.get("read_at"):
        out["state"] = "unavailable"
        return out
    out["budgets"] = [b for b in budgets if isinstance(b, dict)]
    if isinstance(today_or_now, dt.date) and not isinstance(today_or_now, dt.datetime):
        day = today_or_now
    else:
        zone = zone_of(out["timezone"])   # round 468 (R459-3, review R468-1)
        if zone is None:
            out["state"] = "unavailable"
            return out
        clock = today_or_now or dt.datetime.now(dt.timezone.utc)
        if clock.tzinfo is None:
            clock = clock.replace(tzinfo=dt.timezone.utc)
        day = clock.astimezone(zone).date()
    out["today"] = day.isoformat()
    active = [b for b in out["budgets"] if covers(b, day)]
    out["active"] = active
    out["rejected"] = recent_rejected(snap.get("rejected") if snap.get("rejected_status") == "complete" else None, day)
    # Round 450 (R447-2): a list kept from an earlier read says so on the page.
    out["rejected_carried_from"] = str(snap.get("rejected_carried_from") or "") if out["rejected"] else ""
    if not active:
        out["state"] = "none"
    elif len(active) > 1:
        out["state"] = "several"
    elif active[0].get("open_end") or active[0].get("unlimited"):
        out["state"] = "open"
    else:
        out["state"] = "one"
    return out


def carry_rejected(old, new):
    """Round 447 (R445-2): a new read whose rejected proposals read failed
    keeps the last complete list of the same account, so a hold lifted by a
    rejection does not come back for one failed read, and the page keeps
    saying what Google Ads did not approve. Safe for the hold: a run id is
    unique to one send, so a rejection carrying it in an older list still
    happened after that send. Anything else: `new` unchanged."""
    if (not isinstance(new, dict) or new.get("rejected_status") == "complete" or not isinstance(old, dict)
            or old.get("rejected_status") != "complete" or not isinstance(old.get("rejected"), list)
            or not new.get("account_id") or old.get("account_id") != new.get("account_id")):
        return new
    # Round 450 (R447-2): the list says which read it is from. A list carried
    # again keeps the first read it came from.
    since = str(old.get("rejected_carried_from") or old.get("read_at") or "")
    return dict(new, rejected=[dict(p) for p in old["rejected"] if isinstance(p, dict)], rejected_status="complete",
                rejected_carried_from=since)


def recent_rejected(rejected, day) -> list:
    """Round 445 (item 1b round D part 2): proposals Google Ads did not
    approve, made in the last REJECTED_DAYS days up to `day` (the date part
    of their creation time, as Google writes it in the account timezone),
    newest first, at most REJECTED_SHOWN. Anything unreadable is left out."""
    if not isinstance(rejected, list):
        return []
    out = []
    for p in rejected:
        made = _day(p.get("created")) if isinstance(p, dict) else None
        if made is not None and day - dt.timedelta(days=REJECTED_DAYS) <= made <= day:
            out.append(p)
    return sorted(out, key=_rejected_order, reverse=True)[:REJECTED_SHOWN]


def _rejected_order(p):
    # The creation time, then the id, so equal times keep one order.
    return (str(p.get("created") or ""), str(p.get("id") or "").rjust(30, "0"))


# ------------------------------------------------- refresh from Google Ads (round 432)
# Decisions Oct 18 section 3: a "Refresh from Google Ads" button beside the
# read line. A failed read says why in one plain line and what fixes it, and
# the last good read stays the plan with its age.

REFRESH_SECONDS = 60   # one refresh per client a minute (the rate limit)
DAILY_CAP = 30         # review S432-2: refreshes per client per UTC day
REFRESH = "google_account_budget_refresh"   # client doc: {"at", "by"}

WHY = {
    "expired": "The Google Ads connection has expired. Reconnect Google Ads on Connections.",
    "no_sign_in": "No Google Ads sign in is set up for this client. Connect Google Ads on Connections.",
    "no_account": "No Google Ads account is chosen for this client. Choose one on Connections.",
    "no_access": "The Google Ads sign in no longer has access to this account. Reconnect Google Ads with a sign in "
                 "that can see it, on Connections.",
    "not_approved": ("Google has not yet approved this software's access to Google Ads for this account. Reconnecting "
                     "will not fix it; it waits on Google."),
    "not_enabled": "This Google Ads account is not active in Google Ads. Check its status in Google Ads.",
    "daily_cap": "This client's Google Ads account was read many times today. The next refresh opens tomorrow.",
    "slow_down": "Google Ads asked for fewer reads just now. Try again in a few minutes.",
    "no_answer": "Google Ads did not answer. Try again in a few minutes.",
    "no_budgets": ("Google Ads answered but did not return the account budget. It is returned only for an account "
                   "billed by monthly invoice, to a sign in that can see its billing."),
    "fenced": "This client reads only some campaigns of this account, so its account budget is not read here.",
    "other": "Google Ads could not be read just now. Try again in a few minutes.",
}


def refresh_reason(exc) -> str:
    """The WHY key for an exception raised while reading Google Ads. Only the
    exception's class, its HTTP status and the first words of its message
    are looked at; nothing from it is shown."""
    names = {c.__name__ for c in type(exc).__mro__}
    status = getattr(getattr(exc, "response", None), "status_code", None)
    text = str(exc or "")[:200].lower()
    if "UnresolvedIdentityError" in names:
        return "no_sign_in"
    if isinstance(status, int):
        if status == 401:
            return "expired"
        if status == 403:
            # Review T432-2: Google's own error code, matched and never shown.
            body = str(getattr(getattr(exc, "response", None), "text", "") or "")[:4000].upper()
            if "DEVELOPER_TOKEN" in body:
                return "not_approved"
            if "CUSTOMER_NOT_ENABLED" in body:
                return "not_enabled"
            return "no_access"
        if status == 429:
            return "slow_down"
        if status >= 500 or status == 408:
            return "no_answer"
        return "other"
    if names & {"Timeout", "ConnectionError", "ConnectTimeout", "ReadTimeout"}:
        return "no_answer"
    if ("token refresh failed" in text and "invalid_client" not in text) or "RefreshError" in names:
        return "expired"
    if "no google ads account is connected" in text:
        return "no_account"
    return "other"


def refresh_wait(doc, now=None) -> int:
    """Seconds until this client may be refreshed again (0: now). A record
    that cannot be read does not block."""
    mark = doc.get(REFRESH) if isinstance(doc, dict) else None
    if not isinstance(mark, dict):
        return 0
    try:
        at = dt.datetime.fromisoformat(str(mark.get("at") or ""))
    except ValueError:
        return 0
    if at.tzinfo is None:
        at = at.replace(tzinfo=dt.timezone.utc)
    clock = now or dt.datetime.now(dt.timezone.utc)
    left = REFRESH_SECONDS - (clock - at).total_seconds()
    # Review T432-4: a time a little ahead (another server's clock) still holds.
    return min(int(left) + 1, REFRESH_SECONDS) if left > 0 else 0


def refresh_count(doc, now=None) -> int:
    """Refreshes recorded for this client today (UTC); 0 for another day."""
    mark = doc.get(REFRESH) if isinstance(doc, dict) else None
    clock = now or dt.datetime.now(dt.timezone.utc)
    if not isinstance(mark, dict) or mark.get("day") != clock.date().isoformat():
        return 0
    try:
        return max(0, int(mark.get("count") or 0))
    except (TypeError, ValueError):
        return DAILY_CAP
