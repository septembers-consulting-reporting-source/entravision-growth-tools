"""Create a Google Ads account budget (round 379, item 1b, round A).

Pure: no reads, no writes, no network, no clock unless one is passed.

`offer` says whether the form is offered for this client, from the kept
Google Ads read (google_account_budget on the client doc, round 377, which
round 379 widens with the billing setups) and the client doc's own switch.
`check` turns a posted form into a proposal, or a list of plain word
errors. `operation` is the exact CREATE body for
customers/{cid}/accountBudgetProposals:mutate, shown with validateOnly true
(round 431's send sets validateOnly itself).

Billing type is set by a person (Confirmed item 11, Oct 9): the client doc's
`gads_monthly_invoice` switch, off unless a person turned it on, plus
exactly one APPROVED billing setup covering the start.

Round A never sent. Round 431 (round B): with `gads_account_budget_send`
on (a per client setting, off unless a person sets it True), the confirm
route sends the proposal through src/write/manage.send_account_budget_proposal
(the guards, validateOnly, then the real send). After a send, SENT on the
client doc holds the run until a read newer than it: `offer` then answers
"sent", so a second budget is never prepared over a read that cannot show
the first one yet.

Money is Decimal from the posted text; micros are Decimal times a million,
never a float.
"""
import datetime as dt
from decimal import Decimal, InvalidOperation
import re
from zoneinfo import ZoneInfo

try:
    from budgets import CURRENCY_SCALES, MAX_AMOUNT
except ImportError:
    from portal.budgets import CURRENCY_SCALES, MAX_AMOUNT
try:
    from google_account_budget import zone_of as _gab_zone_of, ZONE_MAX as _GAB_ZONE_MAX
except ImportError:  # pragma: no cover - package layout
    from portal.google_account_budget import zone_of as _gab_zone_of, ZONE_MAX as _GAB_ZONE_MAX

SWITCH = "gads_monthly_invoice"
SEND_FLAG = "gads_account_budget_send"
SENT = "gads_account_budget_sent"   # round 431: {run_id, at, state, resource, by}
NAME_MAX = 200
PO_MAX = 200
# A read older than this is read again (an agency visit to Budgets does it).
FRESH = dt.timedelta(hours=6)
RUN_ID = re.compile(r"abp_[0-9a-f]{20}")

PO_REQUIRED = "A purchase order number is required. Google Ads prints it on the monthly invoice."
SWITCH_OFF = ("This account is not marked as billed monthly by invoice. Accounts paid by card or automatic payments "
              "have no account budget, so there is nothing to create here.")
WORDS = {
    "switch_off": SWITCH_OFF,
    "unread": "The account budget has not been read from Google Ads yet. Open this page again to read it.",
    "stale": "The last read of Google Ads is more than 6 hours old. Open this page again to read it before creating an account budget.",
    "failed": "The latest read of Google Ads failed, so an account budget cannot be prepared from it. Open this page again to read it.",
    "billing_unread": "The billing setup could not be read from Google Ads, so an account budget cannot be prepared here.",
    "no_billing": "Google Ads has no approved billing setup for this account, so an account budget cannot be created here.",
    "currency": "The account currency is not one this page can check amounts in, so an account budget cannot be prepared here.",
    "ready": "Fill in the account budget below. You see a preview before anything is confirmed.",
    "sent": ("An account budget was sent to Google Ads and the last read does not show it yet, so another one is "
             "not prepared. Open this page again later to read Google Ads and see it."),
    # Round 435 (T435-4): the same hold after a change, in its own words.
    "sent_change": ("A change to an account budget was sent to Google Ads and the last read does not show it yet, so "
                    "nothing else is prepared. Open this page again later to read Google Ads and see it."),
    "sent_unknown": ("Google Ads did not answer the last account budget send, so it is not known whether it was "
                     "created and another one is not prepared. Check the account in Google Ads, then answer on the "
                     "check page."),
}


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _day(value):
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def switch_on(doc) -> bool:
    """Only a stored True counts; anything else is off."""
    return isinstance(doc, dict) and doc.get(SWITCH) is True


def send_enabled(doc) -> bool:
    """The per client send flag, off unless a person set it True."""
    return isinstance(doc, dict) and doc.get(SEND_FLAG) is True


def _when(value):
    try:
        out = dt.datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=dt.timezone.utc)


def sent_since(doc, snap) -> bool:
    """Round 431: True while a send recorded on the client doc is not yet
    shown by the kept read. A "sent" mark lifts only on a read newer than it
    that lists an account budget the read used for the send did not (the new
    one, pending or approved); a read that came too soon to show it keeps the
    hold (T431-1). An "unknown" mark (Google did not answer) lifts only when
    a person checks the account (T431-4). A mark that cannot be read holds
    (fail closed)."""
    return mark_state(doc, snap) != ""


def mark_state(doc, snap) -> str:
    """"" when nothing holds, else "sent" or "unknown" (see sent_since)."""
    mark = doc.get(SENT) if isinstance(doc, dict) else None
    if not mark:
        return ""
    if not isinstance(mark, dict) or mark.get("state") not in ("sent", "unknown"):
        return "sent"
    if mark["state"] == "unknown":
        return "unknown"
    at = _when(mark.get("at"))
    read_at = _when((snap or {}).get("read_at")) if isinstance(snap, dict) else None
    known = mark.get("known")
    if at is None or read_at is None or read_at <= at or not isinstance(known, list):
        return "sent"
    # Round 445 (item 1b round D part 2): a read newer than the send lists a
    # proposal Google Ads rejected that carries exactly this run's note, so
    # nothing waits for this send any more; the Budgets page says it was not
    # approved. An "unknown" mark never lifts this way (above).
    if rejected_run(snap, mark.get("run_id"), mark.get("resource")):
        return ""
    if mark.get("kind") == "change":
        # Round 435: a change keeps the same account budget, so the hold
        # lifts on a newer read where that budget no longer reads as it did
        # when the change was sent (a pending change shows, the change was
        # approved, or the budget is gone). An unreadable mark holds.
        target = str(mark.get("budget") or "")
        if not target or len(known) != 1:
            return "sent"
        mine = [b for b in (snap.get("budgets") or [])
                if isinstance(b, dict) and str(b.get("resource_name") or "") == target]
        # Round 462 (T436-3): a mark that kept the budget's end time compares
        # with it, so an end on a budget ending today (same day, new time)
        # lifts the hold. A mark without it compares as before.
        # Reviews R462-S1 and S3: only a well formed known_end, and only
        # against a read where the budget has its end time; anything else
        # compares as before, so a missing end never lifts the hold by itself.
        # Round 475 (Codex C462-1): and only when both end times are well
        # formed and fall on the budget's end date as read. An unreadable or
        # inconsistent end (an hour of 99, a date part only, another day) is
        # no evidence the end arrived, so the plain fingerprint decides.
        known_end = mark.get("known_end")
        if (isinstance(known_end, list) and len(known_end) == 1 and isinstance(known_end[0], str)
                and known_end[0].startswith(str(known[0]) + "|") and len(mine) == 1
                and isinstance(mine[0].get("end"), str) and mine[0].get("end")
                and end_time_ok(mine[0].get("end"), mine[0].get("end_date"))
                and end_time_ok(known_end[0][len(str(known[0])) + 1:], mine[0].get("end_date"))):
            # Review R475-1: the two end times compare as moments, so the same
            # moment written another way ("T" or a space, ".0") never lifts it.
            return "" if (fingerprint(mine[0]) != str(known[0])
                          or end_moment(mine[0].get("end"), mine[0].get("end_date"))
                          != end_moment(known_end[0][len(str(known[0])) + 1:], mine[0].get("end_date"))) else "sent"
        now = [fingerprint(b) for b in mine]
        return "" if now != [str(known[0])] else "sent"
    seen = {str(b.get("resource_name") or "") for b in (snap.get("budgets") or []) if isinstance(b, dict)}
    return "" if seen - {str(k) for k in known} - {""} else "sent"


def rejected_run(snap, run_id, resource="") -> bool:
    """Round 445: True when a complete kept read lists a proposal Google Ads
    rejected that carries this run's note ("Account budget run abp_...",
    written on every create and change sent from here; the catalog keeps
    only the run id). Review S445-1: when the send kept the proposal's
    resource name (`resource`, the mark's), the rejected proposal must be
    that one too, so a note copied onto another proposal never lifts it. A
    run id that is not one of ours, or a missing or unread list: False."""
    run = str(run_id or "")
    if (not RUN_ID.fullmatch(run) or not isinstance(snap, dict) or snap.get("rejected_status") != "complete"
            or not isinstance(snap.get("rejected"), list)):
        return False
    sent = {r.strip() for r in str(resource or "").split(",") if r.strip()}
    return any(isinstance(p, dict) and str(p.get("run") or "") == run
               and (not sent or str(p.get("resource_name") or "") in sent) for p in snap["rejected"])


# Round 468 (R459-3, review R468-1): the one reader of an account timezone
# lives in google_account_budget (standard library only), so the kept read's
# summary, the offer and the change checks never disagree on a timezone.
zone_of = _gab_zone_of
ZONE_MAX = _GAB_ZONE_MAX


def fingerprint(budget) -> str:
    """Round 435: an account budget as read, in one line: its resource,
    status, limit, dates and any change waiting for approval."""
    b = budget if isinstance(budget, dict) else {}
    pending = b.get("pending") if isinstance(b.get("pending"), dict) else {}
    return "|".join(str(x) for x in (
        b.get("resource_name") or "", b.get("status") or "", b.get("amount") or "", bool(b.get("unlimited")),
        b.get("start_date") or "", b.get("end_date") or "", bool(b.get("open_end")), b.get("po") or "",
        (pending or {}).get("proposal") or "", (pending or {}).get("type") or ""))


# Round 475 (Codex C462-1): Google Ads writes an approved end as
# "yyyy-MM-dd HH:mm:ss" in the account timezone (a T between and fractions of a
# second are taken too, as for the start in account_budget_change.START_AT).
# Round 477 (review R477-1): ASCII digits only; int() would read other scripts' digits.
END_AT = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.\d{1,6})?", re.ASCII)


def wall_time(m):
    """Round 477: the date and time an END_AT match names, to the second, as
    a datetime without a zone, or None when it is not a real one. Built field
    by field: fromisoformat on Python 3.14 takes 24:00:00 as the next
    midnight, which is not a time Google Ads writes, and the gate runs on
    3.12 to 3.14. account_budget_change reads starts and ends with it too."""
    try:
        day = m.group(1)
        return dt.datetime(int(day[:4]), int(day[5:7]), int(day[8:10]),
                           int(m.group(2)), int(m.group(3)), int(m.group(4)))
    except (ValueError, TypeError, AttributeError, IndexError):
        return None


def end_moment(value, end_date):
    """Round 475 (Codex C462-1): the end as a datetime without a zone (with
    any fraction of a second), or None unless `value` is a real date and time
    whose date is the budget's own end date (`end_date`, as read)."""
    m = END_AT.fullmatch(value) if isinstance(value, str) and len(value) <= 40 else None
    if not m or m.group(1) != str(end_date or ""):
        return None
    moment = wall_time(m)
    if moment is None:
        return None
    frac = value[20:]   # the digits after the dot, if any (the pattern is anchored)
    return moment.replace(microsecond=int(frac.ljust(6, "0"))) if frac else moment


def end_time_ok(value, end_date) -> bool:
    """Round 475: True when end_moment reads `value`."""
    return end_moment(value, end_date) is not None


def fingerprint_end(budget) -> str:
    """Round 462 (T436-3): the fingerprint plus the approved end as read,
    with its time ("" when it was not read). Google Ads ends a budget at the
    moment the end is approved, so a budget that ended today keeps its end
    date and reads differently only here."""
    b = budget if isinstance(budget, dict) else {}
    return fingerprint(b) + "|" + str(b.get("end") or "")


def _covers(setup, day) -> bool:
    start, end = _day(setup.get("start_date")), _day(setup.get("end_date"))
    return (setup.get("status") == "APPROVED" and start is not None and start <= day
            and (bool(setup.get("open_end")) or (end is not None and day <= end)))


def setups_for(context, day):
    """The APPROVED billing setups whose dates hold `day`."""
    return [s for s in context.get("billing_setups") or [] if isinstance(s, dict) and _covers(s, day)]


def offer(snap, doc, now=None, account_id=None) -> dict:
    """{state, words, currency, timezone, today, budgets, billing_setups,
    account_id}. `snap` is the kept read (google_account_budget), `doc` the
    client doc. state is "ready" only when the form may be shown."""
    out = {"state": "unread", "words": WORDS["unread"], "currency": "", "timezone": "", "today": None, "now": None,
           "budgets": [], "billing_setups": [], "account_id": "", "send": send_enabled(doc),
           "read_at": str((snap or {}).get("read_at") or "") if isinstance(snap, dict) else ""}

    def say(state):
        out.update(state=state, words=WORDS[state])
        return out
    if not switch_on(doc):
        return say("switch_off")
    held = mark_state(doc, snap)
    if held:
        out["run_id"] = str((doc.get(SENT) or {}).get("run_id") or "") if isinstance(doc.get(SENT), dict) else ""
        kind = (doc.get(SENT) or {}).get("kind") if isinstance(doc.get(SENT), dict) else None
        say("sent_change" if held == "sent" and kind == "change" else "sent" if held == "sent" else "sent_unknown")
        if out["state"] == "sent_change":
            out["state"] = "sent"   # one hold state; only the words differ
        return out
    if not isinstance(snap, dict) or not isinstance(snap.get("budgets"), list) or not snap.get("read_at"):
        return say("unread")
    want = _digits(account_id)
    if want and snap.get("account_id") and _digits(snap.get("account_id")) != want:
        return say("unread")
    if snap.get("last_error_at"):
        return say("failed")
    clock = now or dt.datetime.now(dt.timezone.utc)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=dt.timezone.utc)
    try:
        read_at = dt.datetime.fromisoformat(str(snap.get("read_at")))
        if read_at.tzinfo is None:
            read_at = read_at.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return say("unread")
    if clock - read_at >= FRESH:
        return say("stale")
    zone = zone_of(snap.get("timezone"))   # round 468 (R459-3): one reader
    if zone is None:
        return say("unread")
    currency = str(snap.get("currency") or "").upper()
    out.update(currency=currency, timezone=str(snap.get("timezone")), account_id=_digits(snap.get("account_id")),
               today=clock.astimezone(zone).date(),
               # Round 458 (T436-1): the time of day in the account timezone,
               # without the zone, as Google Ads writes a budget's start.
               now=clock.astimezone(zone).replace(tzinfo=None, microsecond=0),
               budgets=[b for b in snap["budgets"] if isinstance(b, dict)])
    if currency not in CURRENCY_SCALES:
        return say("currency")
    if snap.get("billing_setups_status") != "complete" or not isinstance(snap.get("billing_setups"), list):
        return say("billing_unread")
    out["billing_setups"] = [s for s in snap["billing_setups"] if isinstance(s, dict)]
    if not any(s.get("status") == "APPROVED" for s in out["billing_setups"]):
        return say("no_billing")
    return say("ready")


def _visible(text) -> bool:
    """True when the text has at least one character a person can see."""
    import unicodedata
    return any(not ch.isspace() and unicodedata.category(ch) not in ("Cf", "Cc", "Zs", "Zl", "Zp") for ch in text)


def bad_chars(text) -> bool:
    """Round 435 (S435-4): line breaks, control and invisible format
    characters (Unicode Cc, Cf, Zl, Zp) a person cannot see on an invoice."""
    import unicodedata
    return any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in str(text))


def _text(form, key) -> str:
    value = form.get(key) if hasattr(form, "get") else None
    return value if isinstance(value, str) else ""


def _limit(raw, currency, errors):
    raw = raw.strip()
    if not re.fullmatch(r"\d+(?:\.\d+)?", raw) or len(raw) > 32:
        errors.append("Enter the spending limit as a number above 0, without separators.")
        return None
    try:
        number = Decimal(raw)
    except InvalidOperation:
        errors.append("Enter the spending limit as a number above 0, without separators.")
        return None
    if not number.is_finite() or number <= 0:
        errors.append("Enter the spending limit as a number above 0, without separators.")
        return None
    # Round 385 (Codex C379-1): the maximum is checked before quantize, and
    # a quantize Decimal cannot do is an input error, never a server error.
    if number > MAX_AMOUNT:
        errors.append("The spending limit can be at most 1 trillion.")
        return None
    scale = CURRENCY_SCALES[currency]
    quantum = Decimal(1).scaleb(-scale)
    try:
        exact = number.quantize(quantum)
    except InvalidOperation:
        errors.append("Enter the spending limit as a number above 0, without separators.")
        return None
    if number != exact:
        errors.append(f"{currency} amounts have no decimal places." if scale == 0
                      else f"{currency} amounts allow at most {scale} decimal places.")
        return None
    return exact


def _overlaps(a_start, a_end, b_start, b_end) -> bool:
    """Closed date ranges; None as an end is open."""
    return (b_end is None or a_start <= b_end) and (a_end is None or b_start <= a_end)


def budget_dates(b):
    """Round 444 (R438-3): (start, end, readable) for an account budget in the
    overlap checks. APPROVED: its approved dates. PENDING (a new budget
    waiting for approval): Google leaves the approved dates empty, so its
    proposed dates (round 438) count. readable is False when no start, or no
    end and no open end, was read; the checks then treat the budget as
    covering every date (fail closed, as before)."""
    if not isinstance(b, dict):
        return None, None, False

    def read(src):
        start, open_end = _day(src.get("start_date")), bool(src.get("open_end"))
        end = None if open_end else _day(src.get("end_date"))
        return start, end, start is not None and (open_end or end is not None)
    own = read(b)
    p = b.get("proposed") if isinstance(b.get("proposed"), dict) else None
    if b.get("status") == "APPROVED":
        return _with_waiting_change(own, b.get("pending"))
    if b.get("status") != "PENDING" or not p:
        return own
    asked = read(p)
    if not b.get("start_date"):
        return asked
    # Review R444-1: approved and proposed dates both read: the widest span,
    # and unreadable if either is.
    if not (own[2] and asked[2]):
        return None, None, False
    end = None if own[1] is None or asked[1] is None else max(own[1], asked[1])
    return min(own[0], asked[0]), end, True


def _with_waiting_change(own, pending):
    """Round 445 (R444-3): an approved budget with a change waiting for
    approval (an UPDATE) counts on the widest span of its approved dates and
    the dates the change asks for, so a change that would move its start
    earlier or its end later is seen before it is approved. A date the
    change leaves empty is unchanged; an open end is open. An END or REMOVE
    only shortens, so the approved span stays. Unreadable approved dates
    stay unreadable (fail closed)."""
    start, end, readable = own
    if not readable or not isinstance(pending, dict) or pending.get("type") != "UPDATE":
        return own
    # Review R445-6, S445-4: a kept read from before round 445 never read the
    # change's start, and an end Google sent that does not read as a date is
    # not "unchanged": both are unreadable (fail closed; a refresh reads them).
    if "start_date" not in pending:
        return None, None, False
    if pending.get("end") and not pending.get("open_end") and _day(pending.get("end_date")) is None:
        return None, None, False
    ask_start = _day(pending.get("start_date"))
    if ask_start is not None and ask_start < start:
        start = ask_start
    if end is not None:
        if pending.get("open_end"):
            end = None
        else:
            ask_end = _day(pending.get("end_date"))
            if ask_end is not None and ask_end > end:
                end = ask_end
    return start, end, True


def check(form, context):
    """A list of plain word errors, or the proposal dict. `context` is what
    `offer` returned; nothing is offered unless its state is "ready"."""
    if not isinstance(context, dict) or context.get("state") != "ready":
        return [str((context or {}).get("words") or WORDS["unread"])]
    errors = []
    currency, tz, today = context["currency"], context["timezone"], context["today"]
    run_id = _text(form, "run_id").strip()
    if not RUN_ID.fullmatch(run_id):
        errors.append("This preview is not valid. Prepare it again.")
    name = _text(form, "name").strip()
    if not name:
        errors.append("A name is required.")
    elif len(name) > NAME_MAX:
        errors.append(f"The name can be at most {NAME_MAX} characters.")
    elif re.search(r"[\x00-\x1f\x7f]", name):
        errors.append("The name cannot contain line breaks or control characters.")
    po = _text(form, "po").strip()
    if not _visible(po):
        # Review N3: only spaces or invisible format characters (a zero width
        # space, for example) is no purchase order number.
        errors.append(PO_REQUIRED)
    elif len(po) > PO_MAX:
        errors.append(f"The purchase order number can be at most {PO_MAX} characters.")
    elif bad_chars(po):
        errors.append("The purchase order number cannot contain line breaks or control characters.")
    # Round 409 (decisions Oct 17 section 3, item 2): "No spending limit" is a
    # choice the person makes (Google's spending limit type INFINITE); a set
    # limit stays the default, and anything else is refused.
    limit_kind = _text(form, "limit_kind") or "set"
    if limit_kind == "none":
        limit = None
    elif limit_kind == "set":
        limit = _limit(_text(form, "limit"), currency, errors)
    else:
        limit = None
        errors.append("Choose a set spending limit or No spending limit.")

    start_kind = _text(form, "start_kind")
    start_day = None
    if start_kind == "now":
        start_day = today
    elif start_kind == "date":
        start_day = _day(_text(form, "start_date")) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", _text(form, "start_date")) else None
        if start_day is None or start_day <= today:
            errors.append(f"Choose Now, or a start date after today in the account timezone, {tz}.")
            start_day = None
    else:
        errors.append("Choose when the account budget starts.")
    end_kind = _text(form, "end_kind")
    end_day = None
    if end_kind == "date":
        end_day = _day(_text(form, "end_date")) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", _text(form, "end_date")) else None
        if end_day is None:
            errors.append("Enter a valid end date, or choose No end date.")
        elif start_day is not None and end_day <= start_day:
            errors.append("The end date must be after the start date.")
            end_day = None
    elif end_kind != "forever":
        errors.append("Choose when the account budget ends.")

    setup = None
    if start_day is not None and (end_kind == "forever" or end_day is not None):
        for b in context.get("budgets") or []:
            # Round 444 (R438-3): a new budget waiting counts on its proposed dates.
            b_start, b_end, readable = budget_dates(b)
            if b.get("status") in ("APPROVED", "PENDING"):
                # A budget whose dates were not read is treated as covering them.
                if not readable or _overlaps(start_day, end_day, b_start, b_end):
                    errors.append("An account budget in Google Ads already covers some of these dates. "
                                  "Google Ads keeps one account budget at a time.")
                    break
        # Review R445-5: one reason is enough; a budget already refused above
        # is not refused again for its waiting change.
        for b in ([] if errors and errors[-1].startswith("An account budget in Google Ads already covers") else
                  context.get("budgets") or []):
            pending = b.get("pending")
            if not isinstance(pending, dict) or not pending:
                continue
            if b.get("status") == "PENDING" and not b.get("start_date"):
                # Round 444 (R438-3): a new budget waiting is its own proposal;
                # the loop above checked it on its proposed dates.
                continue
            p_start = _day(b.get("start_date"))
            p_end = None if pending.get("open_end") else (_day(pending.get("end_date")) or
                                                          (None if b.get("open_end") else _day(b.get("end_date"))))
            if p_start is None or _overlaps(start_day, end_day, p_start, p_end):
                errors.append("A change to an account budget is waiting for approval in Google Ads for some of these dates.")
                break
        found = setups_for(context, start_day)
        if not found:
            errors.append("Google Ads has no approved billing setup that covers the start date.")
        elif len(found) > 1:
            errors.append("Google Ads has more than one approved billing setup for the start date, so the one to use "
                          "is not clear. Settle it in Google Ads first.")
        elif not re.fullmatch(r"customers/\d{10}/billingSetups/\d+", str(found[0].get("resource_name") or "")) \
                or _digits(str(found[0].get("resource_name")).split("/")[1]) != context.get("account_id"):
            errors.append("The billing setup read from Google Ads is not one this account can use.")
        else:
            setup = found[0]
    if name and po:
        key = (name.casefold(), po.casefold())
        for b in context.get("budgets") or []:
            seen = [(str(b.get("name") or "").strip().casefold(), str(b.get("po") or "").strip().casefold())]
            if isinstance(b.get("pending"), dict) and b["pending"]:
                seen.append((str(b["pending"].get("name") or "").strip().casefold(),
                             str(b["pending"].get("po") or "").strip().casefold()))
            if key in seen:
                errors.append("An account budget with this name and purchase order number is already in Google Ads.")
                break
    if errors:
        return errors
    return {"name": name, "po": po, "limit": "INFINITE" if limit_kind == "none" else format(limit, "f"),
            "limit_micros": None if limit_kind == "none" else str(int(limit * Decimal(1000000))),
            "currency": currency, "timezone": tz,
            "start": "NOW" if start_kind == "now" else start_day.isoformat(),
            "start_day": start_day.isoformat(),
            "end": "FOREVER" if end_kind == "forever" else end_day.isoformat(),
            "billing_setup": str(setup["resource_name"]), "billing_setup_id": str(setup.get("id") or ""),
            "account_id": context["account_id"], "run_id": run_id}


def operation(proposal, customer_id) -> dict:
    """The exact body for customers/{cid}/accountBudgetProposals:mutate,
    shown as the dry run with validateOnly true. Round 431: the send sets
    validateOnly itself (true, then false)."""
    cid = _digits(customer_id)
    if not re.fullmatch(r"\d{10}", cid):
        raise ValueError("No Google Ads account is connected")
    if _digits(proposal.get("account_id")) != cid or not str(proposal.get("billing_setup") or "").startswith(f"customers/{cid}/"):
        raise ValueError("The billing setup is not on this account")
    unlimited = proposal["limit"] == "INFINITE"
    if not unlimited:
        micros = Decimal(str(proposal["limit"])) * Decimal(1000000)
        if micros != micros.to_integral_value() or micros <= 0:
            raise ValueError("The spending limit is not a whole number of micros")
    create = {"proposalType": "CREATE", "billingSetup": proposal["billing_setup"], "proposedName": proposal["name"]}
    if proposal["start"] == "NOW":
        create["proposedStartTimeType"] = "NOW"
    else:
        create["proposedStartDateTime"] = f"{proposal['start']} 00:00:00"
    if proposal["end"] == "FOREVER":
        create["proposedEndTimeType"] = "FOREVER"
    else:
        create["proposedEndDateTime"] = f"{proposal['end']} 23:59:59"
    if unlimited:   # round 409: Google's own "no spending limit"
        create["proposedSpendingLimitType"] = "INFINITE"
    else:
        create["proposedSpendingLimitMicros"] = str(int(micros))
    create["proposedPurchaseOrderNumber"] = proposal["po"].strip()
    create["proposedNotes"] = f"Account budget run {proposal['run_id']}"
    return {"operation": {"create": create}, "validateOnly": True}


def digest_input(proposal, customer_id, read_at="", send=None) -> dict:
    """What the confirmation digest covers: the exact operation and the
    read facts it was checked against. Round 431 (T431-2): the time of the
    read too, so a preview shown before a newer read is out of date. Round
    435 (S435-1): and whether confirm sends, so a preview shown as a dry run
    is out of date once sending is turned on."""
    out = {"operation": operation(proposal, customer_id), "currency": proposal.get("currency"),
           "timezone": proposal.get("timezone"), "customer": _digits(customer_id)}
    if send is not None:
        out["send"] = bool(send)
    if read_at:
        out["read_at"] = str(read_at)
    return out
