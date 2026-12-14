"""Change a Google Ads account budget (round 435, item 1b round C, part 1).

Pure: no reads, no writes, no network, no clock unless one is passed.

Decisions Oct 16 item 1b and Oct 17 sections 3 and 4: an owner or admin
changes the spending limit, the end and, before the budget has started,
the start of an approved account budget, through an account budget proposal
of type UPDATE (AccountBudgetProposalOperation.create with an update mask).
A change keeps a purchase order number. "Use September Reporting" in the
differs dialog opens this form filled from the saved plan; Google Ads cannot
move a start that has already passed, so the preview then says so and keeps
Google's start.

Decisions Oct 18 section 4: the limit sent is the plan's full amount; Google
counts spend against it. Nothing is subtracted here. A limit below what the
budget has already served is refused, since Google refuses it too.

The send itself, its guards, the hold and the lost answer rules are round
431's (portal/app.py `_account_budget_send`, src/write/manage
.send_account_budget_proposal): one writer, one set of guards. With
gads_account_budget_send off (every client today) the confirm is a dry run.

Money is Decimal from the posted text; micros are Decimal times a million,
never a float. Ending a budget and cancelling a pending change are round 436.
"""
import datetime as dt
from decimal import Decimal, InvalidOperation
import re

try:
    import account_budget_proposal as abp
except ImportError:
    from portal import account_budget_proposal as abp

FIELDS = ("budget", "po", "limit_kind", "limit", "start_kind", "start_date", "end_kind", "end_date")
BUDGET_RN = re.compile(r"customers/(\d{10})/accountBudgets/(\d+)")
MASKABLE = ("proposedSpendingLimitMicros", "proposedSpendingLimitType", "proposedStartDateTime",
            "proposedEndDateTime", "proposedEndTimeType", "proposedPurchaseOrderNumber", "proposedNotes")

WORDS = {
    "none": ("Google Ads has no approved account budget running now or later on this account, so there is nothing "
             "to change here. Create one instead."),
    "ready": "Change the account budget below. You see a preview before anything is confirmed.",
}
PENDING = ("A change to this account budget is already waiting for approval in Google Ads. It can be changed again "
           "once Google Ads approves or refuses it.")
# Round 465 (R464-2): a budget that ended earlier today with a change still waiting.
ENDED_WAITING = ("This account budget has ended in Google Ads, and a change to it is still waiting for approval. "
                 "Cancel the waiting change if it should not apply.")
STARTED = "Google Ads cannot move a start date that has already passed, so the start stays {start}."
NOTHING = "Nothing would change. Change the spending limit, the dates or the purchase order number."


def _day(value):
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _amount(value):
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


def targets(context) -> list:
    """The account budgets a change may go to: APPROVED, with this account's
    own resource name and dates read, not yet ended in the account timezone."""
    today, acct = context.get("today"), str(context.get("account_id") or "")
    out = []
    for b in context.get("budgets") or []:
        if not isinstance(b, dict) or b.get("status") != "APPROVED":
            continue
        m = BUDGET_RN.fullmatch(str(b.get("resource_name") or ""))
        if not m or m.group(1) != acct:
            continue
        start, end = _day(b.get("start_date")), _day(b.get("end_date"))
        if start is None or (not b.get("open_end") and end is None):
            continue
        if today is not None and not b.get("open_end") and end < today:
            continue
        if ended(b, context):   # round 464 (R462-T5): ended earlier today
            continue
        out.append(b)
    return out


PROPOSAL_RN = re.compile(r"customers/(\d{10})/accountBudgetProposals/(\d+)")


def cancellable(context) -> list:
    """Round 436: budgets of this account (approved, or a new one waiting)
    with a proposal of this account waiting for approval in Google Ads."""
    acct = str(context.get("account_id") or "")
    out = []
    for b in context.get("budgets") or []:
        if not isinstance(b, dict) or b.get("status") not in ("APPROVED", "PENDING"):
            continue
        m = BUDGET_RN.fullmatch(str(b.get("resource_name") or ""))
        p = PROPOSAL_RN.fullmatch(str((b.get("pending") or {}).get("proposal") or "")) if isinstance(b.get("pending"), dict) else None
        if m and p and m.group(1) == acct and p.group(1) == acct:
            out.append(b)
    return out


def offer(snap, doc, now=None, account_id=None) -> dict:
    """Round 431's offer (switch, hold, a fresh read of this account, a known
    currency and timezone), then the budgets that can be changed. A change
    needs no billing setup of its own: the budget already has one."""
    out = abp.offer(snap, doc, now=now, account_id=account_id)
    if out.get("state") in ("billing_unread", "no_billing"):
        out.update(state="ready")
    out["targets"] = targets(out) if out.get("state") == "ready" else []
    out["cancellable"] = cancellable(out) if out.get("state") == "ready" else []   # round 436
    if out.get("state") == "ready":
        some = bool(out["targets"] or out["cancellable"])
        out.update(state="ready" if some else "none", words=WORDS["ready" if some else "none"])
    return out


def find(context, resource):
    for b in (context or {}).get("targets") or []:
        if str(b.get("resource_name") or "") == str(resource or ""):
            return b
    return None


def prefill(target, plan_saved=None) -> dict:
    """The form for one budget: its own values, or, for "Use September
    Reporting", the saved plan's amount and dates (`plan_saved`: the differs
    dialog's {"amount", "start", "end"}). The purchase order number is the
    budget's own, kept."""
    form = {"budget": str(target.get("resource_name") or ""), "po": str(target.get("po") or ""),
            "limit_kind": "none" if target.get("unlimited") else "set",
            "limit": "" if target.get("unlimited") else str(target.get("amount") or ""),
            "start_kind": "keep", "start_date": "",
            "end_kind": "forever" if target.get("open_end") else "date",
            "end_date": "" if target.get("open_end") else str(target.get("end_date") or "")}
    if isinstance(plan_saved, dict):
        form.update(limit_kind="set", limit=str(plan_saved.get("amount") or ""),
                    end_kind="date", end_date=str(plan_saved.get("end") or "")[:10])
        start = str(plan_saved.get("start") or "")[:10]
        if start and start != str(target.get("start_date") or ""):
            form.update(start_kind="date", start_date=start)
    return form


def fingerprint(budget) -> str:
    return abp.fingerprint(budget)


def check(form, context):
    """A list of plain word errors, or the change dict. `context` is what
    `offer` returned; nothing is offered unless its state is "ready"."""
    if not isinstance(context, dict) or context.get("state") != "ready":
        return [str((context or {}).get("words") or abp.WORDS["unread"])]
    errors = []
    currency, tz, today = context["currency"], context["timezone"], context["today"]
    text = abp._text
    run_id = text(form, "run_id").strip()
    if not abp.RUN_ID.fullmatch(run_id):
        errors.append("This preview is not valid. Prepare it again.")
    target = find(context, text(form, "budget"))
    if target is None:
        return errors + ["Choose an account budget in Google Ads to change. It may have ended or changed since the "
                         "page was read; open the Budgets page again."]
    if isinstance(target.get("pending"), dict) and target["pending"]:
        return errors + [PENDING]
    po = text(form, "po").strip()
    if not abp._visible(po):
        errors.append(abp.PO_REQUIRED)
    elif len(po) > abp.PO_MAX:
        errors.append(f"The purchase order number can be at most {abp.PO_MAX} characters.")
    elif abp.bad_chars(po):
        errors.append("The purchase order number cannot contain line breaks or control characters.")

    cur_start, cur_end = _day(target.get("start_date")), (None if target.get("open_end") else _day(target.get("end_date")))
    # Round 458 (R458-3): started as the end and the change page decide it,
    # so a budget starting later today can still have its start moved.
    has_started = started(target, context)

    limit_kind = text(form, "limit_kind") or "set"
    limit = None
    if limit_kind == "set":
        limit = abp._limit(text(form, "limit"), currency, errors)
        served = _amount(target.get("served"))
        if limit is not None and served is not None and limit < served:
            scale = abp.CURRENCY_SCALES.get(currency, 2)
            errors.append(f"The spending limit cannot be below what this budget has already spent, "
                          f"{currency} {served:,.{scale}f}.")
            limit = None
    elif limit_kind != "none":
        errors.append("Choose a set spending limit or No spending limit.")

    start_kind = text(form, "start_kind") or "keep"
    new_start, start_note = cur_start, ""
    if start_kind == "date":
        raw = text(form, "start_date")
        want = _day(raw) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw) else None
        if want is None:
            errors.append("Enter a valid start date, or keep the current start.")
        elif want != cur_start:
            if has_started:
                start_note = STARTED.format(start=cur_start.isoformat())
            elif want <= today:
                errors.append(f"Choose a start date after today in the account timezone, {tz}, or keep the current start.")
            else:
                new_start = want
    elif start_kind != "keep":
        errors.append("Choose when the account budget starts.")

    end_kind = text(form, "end_kind")
    new_end, end_ok = cur_end, True
    if end_kind == "date":
        raw = text(form, "end_date")
        new_end = _day(raw) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw) else None
        if new_end is None:
            errors.append("Enter a valid end date, or choose No end date.")
            end_ok = False
        elif new_end < today:
            errors.append(f"The end date cannot be before today in the account timezone, {tz}.")
            end_ok = False
        elif new_end <= new_start:
            errors.append("The end date must be after the start date.")
            end_ok = False
    elif end_kind == "forever":
        new_end = None
    else:
        errors.append("Choose when the account budget ends.")
        end_ok = False

    if end_ok and new_start is not None:
        for b in context.get("budgets") or []:
            if not isinstance(b, dict) or str(b.get("resource_name") or "") == str(target.get("resource_name")):
                continue
            # Round 444 (R438-3): a new budget waiting counts on its proposed dates.
            b_start, b_end, readable = abp.budget_dates(b)
            if b.get("status") in ("APPROVED", "PENDING"):
                if not readable or abp._overlaps(new_start, new_end, b_start, b_end):
                    errors.append("Another account budget in Google Ads already covers some of these dates. "
                                  "Google Ads keeps one account budget at a time.")
                    break

    if errors:
        return errors
    # What changes: only these go in the update mask.
    change = {}
    if limit_kind == "none" and not target.get("unlimited"):
        change["limit"] = "INFINITE"
    elif limit_kind == "set":
        current = None if target.get("unlimited") else _amount(target.get("amount"))
        if current is None or current != limit:
            change["limit"] = format(limit, "f")
    if new_start != cur_start:
        change["start"] = new_start.isoformat()
    if (new_end is None) != (cur_end is None) or (new_end is not None and new_end != cur_end):
        change["end"] = "FOREVER" if new_end is None else new_end.isoformat()
    po_changed = po != str(target.get("po") or "").strip()
    if not change and not po_changed:
        return [NOTHING]
    return {"kind": "change", "budget": str(target["resource_name"]), "budget_id": str(target.get("id") or ""),
            "budget_name": str(target.get("name") or "Account budget"),
            "limit": change.get("limit"),
            "limit_micros": (str(int(Decimal(change["limit"]) * Decimal(1000000)))
                             if change.get("limit") not in (None, "INFINITE") else None),
            "start": change.get("start"), "end": change.get("end"), "po": po, "po_changed": po_changed,
            "start_note": start_note,
            "current": {"amount": "INFINITE" if target.get("unlimited") else str(target.get("amount") or ""),
                        "start": cur_start.isoformat(), "end": "FOREVER" if cur_end is None else cur_end.isoformat(),
                        "po": str(target.get("po") or ""), "served": str(target.get("served") or "0")},
            "currency": currency, "timezone": tz, "account_id": context["account_id"], "run_id": run_id,
            "fingerprint": fingerprint(target)}


def operation(change, customer_id) -> dict:
    """The exact body for customers/{cid}/accountBudgetProposals:mutate, an
    UPDATE proposal with an update mask naming only what changes (plus the
    purchase order number and the run's note), shown as the dry run with
    validateOnly true. The send sets validateOnly itself."""
    cid = abp._digits(customer_id)
    if not re.fullmatch(r"\d{10}", cid):
        raise ValueError("No Google Ads account is connected")
    m = BUDGET_RN.fullmatch(str(change.get("budget") or ""))
    if not m or m.group(1) != cid or abp._digits(change.get("account_id")) != cid:
        raise ValueError("The account budget is not on this account")
    create = {"proposalType": "UPDATE", "accountBudget": change["budget"]}
    mask = []
    limit = change.get("limit")
    if limit == "INFINITE":
        create["proposedSpendingLimitType"] = "INFINITE"
        mask.append("proposedSpendingLimitType")
    elif limit is not None:
        micros = Decimal(str(limit)) * Decimal(1000000)
        if micros != micros.to_integral_value() or micros <= 0:
            raise ValueError("The spending limit is not a whole number of micros")
        create["proposedSpendingLimitMicros"] = str(int(micros))
        mask.append("proposedSpendingLimitMicros")
    if change.get("start"):
        create["proposedStartDateTime"] = f"{change['start']} 00:00:00"
        mask.append("proposedStartDateTime")
    if change.get("end") == "FOREVER":
        create["proposedEndTimeType"] = "FOREVER"
        mask.append("proposedEndTimeType")
    elif change.get("end"):
        create["proposedEndDateTime"] = f"{change['end']} 23:59:59"
        mask.append("proposedEndDateTime")
    create["proposedPurchaseOrderNumber"] = str(change["po"]).strip()
    create["proposedNotes"] = f"Account budget run {change['run_id']}"
    mask += ["proposedPurchaseOrderNumber", "proposedNotes"]
    return {"operation": {"updateMask": ",".join(mask), "create": create}, "validateOnly": True}


def digest_input(change, customer_id, read_at="", send=None) -> dict:
    """The exact operation, the read facts it was checked against, the time
    of the read and the budget as read, so a preview shown before a newer
    read, or over a budget that changed, is out of date."""
    out = {"operation": operation(change, customer_id), "currency": change.get("currency"),
           "timezone": change.get("timezone"), "customer": abp._digits(customer_id),
           "fingerprint": change.get("fingerprint"), "start_note": change.get("start_note")}
    if read_at:
        out["read_at"] = str(read_at)
    if send is not None:   # S435-1: a dry run preview is out of date once sending is on
        out["send"] = bool(send)
    return out


def changeable(context) -> list:
    """T435-7: the budgets the Budgets page links to: no change waiting."""
    return [b for b in (context or {}).get("targets") or []
            if not (isinstance(b.get("pending"), dict) and b["pending"])]


# ------------------------------------------------------------------ round 436
# Item 1b round C, part 2 (decisions Oct 16 item 1b, Oct 17 section 3 item
# 6): end an approved budget (proposal type END once it has started, REMOVE
# before), and cancel a change waiting for approval (the proposal's remove
# operation). The send, the hold and the lost answer rules are round 431's.

STOP_WORDS = {
    # S436-2: say plainly what ending does to the account.
    "end": ("End this account budget now. Once it ends, no ad on this account serves unless another account budget "
            "covers the dates."),
    "remove": ("Remove this account budget before it starts. It never serves, so no ad on this account serves on its "
               "dates unless another account budget covers them."),
    "cancel": "Cancel the change waiting for approval in Google Ads. The account budget stays as it is.",
    # Round 444 (R438-4): a new account budget waiting (its proposal is a CREATE).
    "cancel_new": "Cancel this new account budget waiting for approval in Google Ads. It never starts.",
}
STOP_ACTIONS = ("end", "cancel")


def stop_check(form, context):
    """A list of plain word errors, or the stop dict {"kind": "stop",
    "action": "end" | "remove" | "cancel", ...}."""
    if not isinstance(context, dict) or context.get("state") != "ready":
        return [str((context or {}).get("words") or abp.WORDS["unread"])]
    errors = []
    run_id = abp._text(form, "run_id").strip()
    if not abp.RUN_ID.fullmatch(run_id):
        errors.append("This preview is not valid. Prepare it again.")
    action = abp._text(form, "action")
    resource = abp._text(form, "budget")
    if action not in STOP_ACTIONS:
        return errors + ["Choose to end the account budget or to cancel the change waiting for approval."]
    if action == "cancel":
        target = next((b for b in context.get("cancellable") or [] if str(b.get("resource_name")) == resource), None)
        if target is None:
            return errors + ["No change to this account budget is waiting for approval in Google Ads now. Open the "
                             "Budgets page again."]
        proposal, kind = str(target["pending"]["proposal"]), "cancel"
    else:
        target = find(context, resource)
        if target is None:
            return errors + ["Choose an account budget in Google Ads to end. It may have ended or changed since the "
                             "page was read; open the Budgets page again."]
        if isinstance(target.get("pending"), dict) and target["pending"]:
            return errors + ["A change to this account budget is waiting for approval in Google Ads. Cancel it first, "
                             "then end the budget."]
        proposal = ""
        kind = "end" if started(target, context) else "remove"   # round 458 (T436-1)
    if errors:
        return errors
    return {"kind": "stop", "action": kind, "budget": str(target["resource_name"]),
            "budget_id": str(target.get("id") or ""), "budget_name": str(target.get("name") or "Account budget"),
            "proposal": proposal, "pending_type": str((target.get("pending") or {}).get("type") or "")
            if isinstance(target.get("pending"), dict) else "",
            "words": STOP_WORDS["cancel_new" if kind == "cancel" and _new_waiting(target) else kind],
            "account_name": str(target.get("name") or ""), "new_budget": _new_waiting(target),
            # Round 439 (S436-4): a budget with no name is confirmed by
            # typing "Account budget" and its id, so the words typed are
            # this budget's own and never a generic label.
            "confirm_text": confirm_text(target),
            "current": _current(target),
            "currency": context["currency"], "timezone": context["timezone"],
            "account_id": context["account_id"], "run_id": run_id, "fingerprint": fingerprint(target)}


# Round 458 (T436-1): Google Ads writes a budget's start as
# "yyyy-MM-dd HH:mm:ss" in the account timezone (a T between is taken too).
# Round 477 (review R475-2): one pattern and one reader, shared with the hold
# in account_budget_proposal (abp.END_AT, abp.wall_time).
START_AT = abp.END_AT


def _start_at(target):
    """The approved start as a datetime without a zone, or None when the read
    kept no time of day (a read from before round 458) or the time does not
    belong to the budget's own start date."""
    m = START_AT.fullmatch(str(target.get("start") or "").strip())
    if not m or m.group(1) != str(target.get("start_date") or ""):
        return None
    return abp.wall_time(m)


def _zone(name):
    """Round 459: the account's timezone, or None when it cannot be read.
    Round 468 (R459-3): read by account_budget_proposal.zone_of, the same
    reader the offer uses, so the two never disagree on a timezone."""
    return abp.zone_of(name)


def started(target, context) -> bool:
    """Round 458 (T436-1): has the approved budget started, in the account
    timezone? Google Ads takes END only once it has and REMOVE only before.
    With the start's time of day and the account's time now, a budget dated
    to start later today has not started. Without either, the day decides,
    as before round 458 (a budget starting today counts as started); Google
    Ads' own check refuses a wrong type before anything is sent."""
    start, now = _start_at(target), context.get("now")
    if start is not None and isinstance(now, dt.datetime) and now.tzinfo is None:
        zone = _zone(context.get("timezone"))
        if zone is not None:
            # Round 459 (R458-2): compared as instants in the account
            # timezone, so the hour the clocks repeat in autumn is read
            # right. Now keeps the account clock's own fold (the offer's
            # astimezone sets it); a start written inside that hour is read as
            # its first occurrence. If Google Ads means the second, its own
            # check refuses the END before anything is sent.
            # Both go to UTC first: Python compares two times of one zone
            # by their clock readings alone, fold ignored.
            utc = dt.timezone.utc
            try:
                return start.replace(tzinfo=zone, fold=0).astimezone(utc) <= now.replace(tzinfo=zone).astimezone(utc)
            except OverflowError:   # R459-1: a start at the very ends of the calendar
                pass
        return start <= now
    day, today = _day(target.get("start_date")), context.get("today")
    return day is not None and today is not None and day <= today


def _end_at(target):
    """Round 464 (R462-T5): the approved end as a datetime without a zone, or
    None for an open end, a read from before round 462 (no "end"), or an end
    time that does not belong to the budget's own end date."""
    if target.get("open_end"):
        return None
    m = START_AT.fullmatch(str(target.get("end") or "").strip())
    if not m or m.group(1) != str(target.get("end_date") or ""):
        return None
    return abp.wall_time(m)


def ended(target, context) -> bool:
    """Round 464 (R462-T5): has an approved budget already ended, in the
    account timezone, at its end time today? Google Ads ends a budget at the
    moment an END is approved, so after one its end date is still today and
    only its time says it ended. Without the end time or the account's time
    now it has not ended (the day decides, as before). Compared as instants
    in the account timezone; an end inside the hour the clocks repeat, or in
    the spring hour that does not happen, is read at its later reading, so a
    budget is never taken as ended early."""
    end, now = _end_at(target), context.get("now")
    if end is None or not isinstance(now, dt.datetime) or now.tzinfo is not None:
        return False
    zone = _zone(context.get("timezone"))
    if zone is not None:
        utc = dt.timezone.utc
        try:
            # Review R464-1: the later of the two readings, so an end inside
            # the repeated autumn hour or the spring gap is never early.
            late = max(end.replace(tzinfo=zone, fold=f).astimezone(utc) for f in (0, 1))
            return late < now.replace(tzinfo=zone).astimezone(utc)
        except OverflowError:
            pass
    return end < now


GENERIC_NAME = "Account budget"


CONFIRM_MAX = 200
# R440-2: characters Unicode files as letters or symbols that print blank.
BLANKS = {"\u115f", "\u1160", "\u3164", "\uffa0", "\u2800"}


def _plain(text) -> str:
    """NFKC, with format characters (zero width and the like, Unicode Cf)
    and blank fillers removed and runs of spaces as one (R440-1)."""
    import unicodedata
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf" and ch not in BLANKS)
    return " ".join(text.split())


def typed_form(text) -> str:
    """Round 440 (R439-4): typed and expected words compared in one form:
    Unicode NFKC, no invisible characters, runs of spaces as one, case
    folded."""
    return _plain(text).casefold()


def confirm_text(target) -> str:
    """Round 439 (S436-4, S439-1): what the person types to end a budget.
    Its name, or "Account budget <id>" when it has none. The catalog read
    fills a missing name with "Account budget", so that label (any case,
    any spacing) counts as no name. The id comes from the resource name,
    which every target carries. Round 440 (R439-4, R439-5): a name with no
    character a person can see, or longer than the field takes, is treated
    as no name too, so the words asked for can always be typed."""
    name = _plain(target.get("name"))
    # R440-3: the field counts UTF-16 units, so the limit does too.
    if (name and abp._visible(name) and len(name.encode("utf-16-le")) // 2 <= CONFIRM_MAX
            and name.casefold() != GENERIC_NAME.casefold()):
        return name
    m = BUDGET_RN.fullmatch(str(target.get("resource_name") or ""))
    bid = m.group(2) if m else re.sub(r"\D", "", str(target.get("id") or ""))
    return f"{GENERIC_NAME} {bid}" if bid else ""


def stop_operation(stop, customer_id) -> dict:
    """END or REMOVE as an account budget proposal on the budget, or the
    remove operation on the waiting proposal. Shown with validateOnly true."""
    cid = abp._digits(customer_id)
    if not re.fullmatch(r"\d{10}", cid) or abp._digits(stop.get("account_id")) != cid:
        raise ValueError("No Google Ads account is connected")
    m = BUDGET_RN.fullmatch(str(stop.get("budget") or ""))
    if not m or m.group(1) != cid:
        raise ValueError("The account budget is not on this account")
    if stop.get("action") == "cancel":
        p = PROPOSAL_RN.fullmatch(str(stop.get("proposal") or ""))
        if not p or p.group(1) != cid:
            raise ValueError("The waiting change is not on this account")
        return {"operation": {"remove": stop["proposal"]}, "validateOnly": True}
    if stop.get("action") not in ("end", "remove"):
        raise ValueError("Nothing to send")
    # Round 499 (R445-1, Jefe Oct 22): an end or a removal carries this run's
    # note, as a new budget and a change do, so a rejection Google Ads lists
    # with that note lifts the hold (account_budget_proposal.rejected_run).
    run = str(stop.get("run_id") or "")
    if not abp.RUN_ID.fullmatch(run):
        raise ValueError("Nothing to send")
    return {"operation": {"create": {"proposalType": stop["action"].upper(), "accountBudget": stop["budget"],
                                     "proposedNotes": f"Account budget run {run}"}},
            "validateOnly": True}


def stop_digest_input(stop, customer_id, read_at="", send=None) -> dict:
    # S436-1: a cancel carries no note (round 499: an end or a removal does), so the run id is covered here.
    out = {"operation": stop_operation(stop, customer_id), "customer": abp._digits(customer_id),
           "fingerprint": stop.get("fingerprint"), "action": stop.get("action"), "run_id": stop.get("run_id")}
    if read_at:
        out["read_at"] = str(read_at)
    if send is not None:
        out["send"] = bool(send)
    return out


def _new_waiting(target) -> bool:
    """Round 444: a new account budget waiting for approval. Review R444-2:
    its own status alone, as on the Budgets page; a budget whose own status
    is PENDING can only be waiting on its own creation."""
    return target.get("status") == "PENDING"


def _current(target) -> dict:
    """What the stop preview shows as the budget now. Round 444: a new budget
    waiting has no approved values yet, so its proposed ones (round 438)."""
    src = target
    p = target.get("proposed") if isinstance(target.get("proposed"), dict) else None
    if target.get("status") == "PENDING" and not target.get("start_date") and p:
        src = p
    return {"amount": "INFINITE" if src.get("unlimited") else str(src.get("amount") or ""),
            "start": str(src.get("start_date") or ""),
            "end": "FOREVER" if src.get("open_end") else str(src.get("end_date") or ""),
            "served": str(target.get("served") or "0")}
