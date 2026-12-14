"""Server-rendered budget planning. Persistence and platform writes are not UI jobs."""
import html
import json
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

try:
    from budgets import CURRENCY_SCALES as CURRENCIES
    import budgets as _budgets
except ImportError:
    from portal.budgets import CURRENCY_SCALES as CURRENCIES
    from portal import budgets as _budgets

# Round 132 (L17): who reads each allocation's follow up (the last measured
# budget change and the drawer's button). loop_budget.install binds it to the
# portal; a render outside a request, or in a test, has none and shows none.
follow_ups_reader = None


def _slug_of(base_url) -> str:
    path = urlsplit(str(base_url or "")).path
    parts = path.split("/")
    return parts[2] if len(parts) > 2 and parts[1] == "c" else ""


def _follow_ups(follow_ups, base_url, slug, platform, cids) -> dict:
    if follow_ups is not None:
        return follow_ups if isinstance(follow_ups, dict) else {}
    reader = follow_ups_reader
    if reader is None or not cids:
        return {}
    try:
        return reader(slug or _slug_of(base_url), platform, list(cids)) or {}
    except Exception:  # noqa: BLE001 - a follow up line is never a reason to fail the plan
        return {}


def _e(value):
    return html.escape(str(value if value is not None else ""), quote=True)


def _money(value, currency):
    try:
        number = Decimal(str(value))
        if not number.is_finite() or currency not in CURRENCIES:
            return "Not calculated"
        return f"{currency} {number:,.{CURRENCIES[currency]}f}"
    except (InvalidOperation, ValueError, TypeError):
        return "Not calculated"


FOLLOWS_ACCOUNT_HINT = "Uses the account plan's dates"


def _negative(value) -> bool:
    try:
        number = Decimal(str(value))
        return number.is_finite() and number < 0
    except (InvalidOperation, ValueError, TypeError):
        return False


def _limit(value, currency):
    """An amount in the read's own currency; never converted, never a float."""
    if currency in CURRENCIES:
        return _money(value, currency)
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return "Not read"
    return f"{currency} {number}".strip() if number.is_finite() else "Not read"


def _finite_amount(value):
    """True when the value is a finite decimal amount."""
    return _same_amount(value, value) is True


def _same_amount(a, b):
    """True or False when both are amounts; None when either is not."""
    try:
        x, y = Decimal(str(a)), Decimal(str(b))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not (x.is_finite() and y.is_finite()):
        return None
    return x == y


def _refresh_button(view):
    """Round 432: "Refresh from Google Ads" for a signed in viewer (the view
    carries refresh_url only for them). A plain form; no script."""
    url = (view or {}).get("refresh_url") if isinstance(view, dict) else ""
    if not url:
        return ""
    return (f"<form method='post' action='{_e(url)}' class='budget-refresh' data-google-refresh data-turbo='false' style='margin:4px 0 12px'>"
            "<button class='budget-secondary' type='submit'>Refresh from Google Ads</button></form>")


def _account_budget_section(view):
    """Round 377: the Google Ads account budget as Google holds it, from the
    kept read. Read only; no request, no script."""
    if not isinstance(view, dict):
        return ""
    head = "<section class='budget-section' data-google-account-budget><div class='budget-section-heading'><h2>Account budget in Google Ads</h2></div>"
    state = view.get("state")
    if state == "fenced":
        return (head + "<p class='budget-note'>This client reads only some campaigns of this account, so its account "
                "budget is not shown here.</p></section>")
    if state == "unread":
        return (head + "<p class='budget-note'>The account budget has not been read from Google Ads yet.</p>"
                + _refresh_button(view) + "</section>")
    lines = ""
    if view.get("read_at"):
        try:
            import ads_pages as _pages
        except ImportError:
            from portal import ads_pages as _pages
        import datetime as _dt
        now = view.get("now") or _dt.datetime.now(_dt.timezone.utc)
        lines += f"<p class='budget-note'>Read from Google Ads {_e(_pages.ago(view.get('read_at'), now))}.</p>"
    lines += _refresh_button(view)
    if view.get("failed"):
        lines += ("<p class='budget-notice' role='status'>The latest read failed. This is the last read.</p>" if view.get("read_at")
                  else "<p class='budget-notice' role='status'>The account budget could not be read from Google Ads.</p>")
    if state == "unavailable":
        return head + lines + "</section>"
    currency = str(view.get("currency") or "")
    active = view.get("active") or []
    if state == "none":
        lines += ("<p class='budget-note'>No account budget in Google Ads.</p>" if not view.get("budgets") else
                  "<p class='budget-note'>No account budget in Google Ads covers today.</p>")
    elif state == "several":
        lines += (f"<p class='budget-note'>Google Ads has {len(active)} account budgets covering today. "
                  "They are listed, not added together.</p>")
    for b in active:
        # Round 385 (Codex C377-1): Google's adjusted spending limit is what
        # the account may spend; the approved limit shows on its own line
        # only when the two differ. No adjusted value read: the approved one.
        approved = None if b.get("unlimited") else _limit(b.get("amount"), currency)
        adjusted = None
        if not b.get("unlimited") and _finite_amount(b.get("adjusted")):
            adjusted = _limit(b.get("adjusted"), currency)
        limit = "No spending limit" if b.get("unlimited") else (adjusted or approved)
        end = "No end date" if b.get("open_end") or not b.get("end_date") else str(b.get("end_date"))
        rows = (f"<div><dt>Spending limit</dt><dd data-google-budget-limit>{_e(limit)}</dd></div>"
                f"<div><dt>Amount served</dt><dd>{_e(_limit(b.get('served') or '0', currency))}</dd></div>"
                f"<div><dt>Dates</dt><dd>{_e(b.get('start_date') or 'Not read')} to {_e(end)}</dd></div>")
        if adjusted is not None and approved not in (None, "Not read") and _same_amount(b.get("adjusted"), b.get("amount")) is False:
            rows += (f"<div><dt>Approved limit</dt><dd data-google-budget-approved>{_e(approved)}</dd></div>"
                     "<div><dt>Why they differ</dt><dd>Google adjusted the approved limit. The spending limit above is the adjusted one.</dd></div>")
        if b.get("po"):
            rows += f"<div><dt>Purchase order</dt><dd>{_e(b.get('po'))}</dd></div>"
        waiting = _ended_today_note(b, view) + _waiting_change_note(b.get("pending"), currency)   # rounds 378, 461, 465
        lines += (f"<article class='budget-campaign' data-google-budget><p><strong>{_e(b.get('name') or 'Account budget')}</strong></p>"
                  f"<dl class='budget-readout'>{rows}</dl>{waiting}{_change_link(view.get('change'), b)}</article>")
    waiting_cards = [_waiting_budget_card(b, currency, view.get("change")) for b in view.get("budgets") or []
                     if isinstance(b, dict) and b.get("status") == "PENDING"]
    lines += "".join(waiting_cards)
    listed, more = _upcoming(view)   # round 461
    upcoming = "".join(_upcoming_budget_card(b, currency, view.get("change")) for b in listed)
    if more:
        upcoming += (f"<p class='budget-note' data-google-budget-upcoming-more>"
                     f"{_e(UPCOMING_MORE_ONE if more == 1 else UPCOMING_MORE.format(n=more))}</p>")
    lines += upcoming
    refused = _rejected_cards(view, currency)   # round 445
    lines += refused
    if view.get("timezone") and (active or waiting_cards or upcoming or refused):
        lines += f"<p class='budget-note'>Dates are in the account timezone, {_e(view.get('timezone'))}.</p>"
    return head + lines + "</section>"


# Round 461 (T436-4): approved account budgets that start after today. They
# were not listed, so a change waiting on one had no cancel link anywhere.
UPCOMING_LINE = "Approved in Google Ads. Starts {start}. Nothing serves under it before then."
UPCOMING_CAP = 10


UPCOMING_MORE = "{n} more approved account budgets start later. They are not listed here."
UPCOMING_MORE_ONE = "1 more approved account budget starts later. It is not listed here."


def _start_day(b):
    import datetime as _dt
    try:
        return _dt.date.fromisoformat(str(b.get("start_date") or "")[:10])
    except ValueError:
        return None


def _upcoming(view):
    """(listed, left out): approved budgets of the kept read whose start is
    after today in the account timezone, soonest first. At most UPCOMING_CAP
    are listed, and a budget with a change waiting (one the change view can
    cancel) is always listed (review R461-1). Read only."""
    import datetime as _dt
    try:
        today = _dt.date.fromisoformat(str(view.get("today") or ""))
    except ValueError:
        return [], 0
    found = []
    for b in view.get("budgets") or []:
        if not isinstance(b, dict) or b.get("status") != "APPROVED":
            continue
        start = _start_day(b)
        if start is not None and start > today:
            found.append((start, str(b.get("name") or ""), b))
    found.sort(key=lambda t: (t[0], t[1]))
    change = view.get("change") if isinstance(view.get("change"), dict) else {}
    cancel = set(change.get("cancel") or [])
    listed = [b for i, (_, _, b) in enumerate(found)
              if i < UPCOMING_CAP or str(b.get("resource_name") or "") in cancel]
    return listed, len(found) - len(listed)


def _upcoming_budgets(view):
    return _upcoming(view)[0]


def _waiting_change_note(pending, currency):
    """Round 378's line for a change waiting for approval on an approved
    budget, shared by today's card and the upcoming card (review R461-4).
    Review R461-3: an amount that is not a number names no limit."""
    if not (isinstance(pending, dict) and pending):
        return ""
    proposed = ""
    if pending.get("unlimited"):
        proposed = " Proposed spending limit: no spending limit."
    elif pending.get("amount") is not None and _finite_amount(pending.get("amount")) \
            and _limit(pending.get("amount"), currency) not in ("Not read", "Not calculated"):
        proposed = f" Proposed spending limit {_limit(pending.get('amount'), currency)}."
    return (f"<p class='budget-note' data-google-budget-pending>{_e('A change is waiting for approval in Google Ads.' + proposed)}</p>")


def _upcoming_budget_card(b, currency, change=None):
    """Round 461: one approved account budget still to start: its limit, its
    dates, its purchase order, a change waiting on it, and the change or
    cancel link the change page takes (rounds 435 and 436)."""
    # As on today's card (round 385): Google's adjusted limit when it was read.
    amount = b.get("adjusted") if _finite_amount(b.get("adjusted")) else b.get("amount")
    limit = "No spending limit" if b.get("unlimited") else _limit(amount, currency)
    end = "No end date" if b.get("open_end") or not b.get("end_date") else str(b.get("end_date"))
    start = _start_day(b).isoformat()   # review R461-2: one reading of the start
    rows = (f"<div><dt>Spending limit</dt><dd data-google-budget-limit>{_e(limit)}</dd></div>"
            f"<div><dt>Dates</dt><dd>{_e(start)} to {_e(end)}</dd></div>")
    if b.get("po"):
        rows += f"<div><dt>Purchase order</dt><dd>{_e(b.get('po'))}</dd></div>"
    waiting = _waiting_change_note(b.get("pending"), currency)
    line = UPCOMING_LINE.format(start=start)
    return (f"<article class='budget-campaign' data-google-budget-upcoming><p><strong>{_e(b.get('name') or 'Account budget')}</strong></p>"
            f"<p class='budget-note'>{_e(line)}</p><dl class='budget-readout'>{rows}</dl>{waiting}{_change_link(change, b)}</article>")


# Round 445 (item 1b round D part 2): proposals Google Ads did not approve
# lately, in plain words. Read only; nothing here links to a send.
REJECTED_HEADING = "Not approved by Google Ads"
REJECTED_WORDS = {
    "CREATE": "Google Ads did not approve this new account budget. Nothing serves under it.",
    "UPDATE": "Google Ads did not approve this change. The account budget stays as it was.",
    "END": "Google Ads did not approve ending this account budget. It stays as it was.",
    "REMOVE": "Google Ads did not approve removing this account budget. It stays as it was.",
    "OTHER": "Google Ads did not approve this account budget proposal.",
}
REJECTED_MINE = " It was sent from this workspace."
# Round 450 (R447-2): a list kept from an earlier complete read.
REJECTED_CARRIED = ("The latest read could not get this list from Google Ads, so this is the list read {ago}. "
                    "Refresh from Google Ads to read it again.")


def _rejected_cards(view, currency):
    """Round 445: up to three proposals Google Ads rejected in the last 30
    days (google_account_budget.recent_rejected), newest first."""
    refused = [p for p in (view.get("rejected") or []) if isinstance(p, dict)]
    if not refused:
        return ""
    names = {str(b.get("resource_name") or ""): str(b.get("name") or "") for b in view.get("budgets") or []
             if isinstance(b, dict) and b.get("resource_name")}
    mine = {str(r) for r in view.get("sent_runs") or [] if r}   # review S445-2: decided by the server
    out = f"<h3 data-google-budget-rejected>{_e(REJECTED_HEADING)}</h3>"
    since = str(view.get("rejected_carried_from") or "")
    if since:
        # Round 450 (R447-2): the latest read could not get this list, so the
        # last complete one is shown, and says how old it is.
        try:
            import ads_pages as _pages
        except ImportError:
            from portal import ads_pages as _pages
        import datetime as _dt
        now = view.get("now") or _dt.datetime.now(_dt.timezone.utc)
        out += (f"<p class='budget-note' data-google-budget-rejected-carried>"
                f"{_e(REJECTED_CARRIED.format(ago=_pages.ago(since, now)))}</p>")
    for p in refused:
        kind = str(p.get("type") or "")
        name = str(p.get("name") or names.get(str(p.get("account_budget") or "")) or "Account budget")
        words = REJECTED_WORDS.get(kind, REJECTED_WORDS["OTHER"])
        if p.get("run") and str(p.get("run")) in mine:
            words += REJECTED_MINE
        facts = f"<div><dt>Asked on</dt><dd>{_e(str(p.get('created') or '')[:10] or 'Not read')}</dd></div>"
        if kind in ("CREATE", "UPDATE") and p.get("unlimited") is True:
            facts += f"<div><dt>Spending limit asked</dt><dd>{_e(NO_LIMIT)}</dd></div>"
        elif kind in ("CREATE", "UPDATE") and p.get("amount") not in (None, "") and _finite_amount(p.get("amount")):
            asked = _limit(p.get("amount"), currency)
            if asked not in ("Not read", "Not calculated"):
                facts += f"<div><dt>Spending limit asked</dt><dd>{_e(asked)}</dd></div>"
        open_end = p.get("open_end") is True
        if kind in ("CREATE", "UPDATE") and (p.get("start_date") or p.get("end_date") or open_end):
            # Review R445-8: an open end reads "No end date".
            facts += (f"<div><dt>Dates asked</dt><dd>{_e(p.get('start_date') or 'Not changed')} to "
                      f"{_e('No end date' if open_end else (p.get('end_date') or 'Not changed'))}</dd></div>")
        out += (f"<article class='budget-campaign' data-google-budget-rejected-item='{_e(kind if kind in REJECTED_WORDS else 'OTHER')}'>"
                f"<p><strong>{_e(name)}</strong></p><p class='budget-note'>{_e(words)}</p>"
                f"<dl class='budget-readout'>{facts}</dl></article>")
    return out


WAITING_LINE = "Waiting for approval in Google Ads."
WAITING_UNREAD = "Google Ads has not shown the proposed values yet."
# Review R438-2: a kept read from before round 438 has no "proposed" key.
WAITING_OLD_READ = "This was read before proposed values were shown. Refresh from Google Ads to see them."


def _waiting_budget_card(b, currency, change=None):
    """Round 438 (item 1b round D part 1): a new account budget whose own
    status is PENDING. Google leaves its approved values empty, so the card
    shows what it proposes. It is never the plan and is never paced."""
    p = b.get("proposed") if isinstance(b.get("proposed"), dict) else {}
    rows = ""
    limit = None
    if p.get("unlimited"):
        limit = "No spending limit"
    elif p.get("amount") not in (None, "") and _finite_amount(p.get("amount")):
        limit = _limit(p.get("amount"), currency)
        if limit in ("Not read", "Not calculated"):
            limit = None
    if limit:
        rows += f"<div><dt>Spending limit</dt><dd data-google-budget-proposed-limit>{_e(limit)}</dd></div>"
    start = p.get("start_date") or None
    end = "No end date" if p.get("open_end") else (p.get("end_date") or None)
    dates = (f"{start} to {end}" if start and end else f"From {start}" if start
             else ("No end date" if end == "No end date" else f"Ends {end}") if end else None)
    if dates:
        rows += f"<div><dt>Dates</dt><dd data-google-budget-proposed-dates>{_e(dates)}</dd></div>"
    body = (f"<dl class='budget-readout'>{rows}</dl>" if rows
            else f"<p class='budget-note' data-google-budget-proposed-unread>"
                 f"{_e(WAITING_UNREAD if 'proposed' in b else WAITING_OLD_READ)}</p>")
    return (f"<article class='budget-campaign' data-google-budget-waiting><p><strong>{_e(b.get('name') or 'Account budget')}</strong></p>"
            f"<p class='budget-note'>{_e(WAITING_LINE)}</p>{body}{_change_link(change, b)}</article>")


# Round 444 (R438-4): the words for a new account budget waiting for approval.
CANCEL_NEW_LINK = "Cancel this account budget waiting for approval"
CANCEL_NEW_NOTE = ("This new account budget is waiting for approval in Google Ads. Cancel it here if it should not "
                   "start; nothing else on the account changes.")
CANCEL_NEW_BUTTON = "Preview cancelling this account budget"


def _budget_started(target, offer) -> bool:
    """Round 458 (T436-1): the change page says started, offers ending and
    keeps the start exactly as account_budget_change decides it, so a budget
    starting later today is offered removing, as its preview will say."""
    try:
        import account_budget_change as abc
    except ImportError:  # pragma: no cover - package layout
        from portal import account_budget_change as abc
    return abc.started(target, offer or {})


def _abc_module():
    try:
        import account_budget_change as abc
    except ImportError:  # pragma: no cover - package layout
        from portal import account_budget_change as abc
    return abc


def _budget_ended(target, offer) -> bool:
    """Round 465 (R464-2, R464-3): has the budget ended earlier today, as
    account_budget_change.ended() reads it."""
    try:
        return bool(_abc_module().ended(target, offer or {}))
    except Exception:  # noqa: BLE001 - never a reason to fail the page
        return False


def _ended_waiting() -> str:
    return _abc_module().ENDED_WAITING


# Round 465 (R464-3): today's card for a budget Google Ads ended earlier today.
ENDED_TODAY = "Ended in Google Ads today at {time}. Nothing serves under it now."


def _ended_today_time(b, view) -> str:
    """Round 467: the clock time, in the account timezone, at which budget b
    ended earlier today, or "". The page's view carries the time now (aware)
    and the account timezone; ended() wants the account's own clock time.
    Review R465-3: the time shown is the instant ended() used (the later
    reading), read back on the account clock, so an end written inside the
    spring hour that does not happen shows the time it took effect."""
    try:
        import datetime as _dt
        now, tz = view.get("now"), str(view.get("timezone") or "")
        if not isinstance(b, dict) or not isinstance(now, _dt.datetime) or now.tzinfo is None or not tz:
            return ""
        zone = _abc_module().abp.zone_of(tz)   # round 468 (R459-3): the one reader
        if zone is None:
            return ""
        local = now.astimezone(zone).replace(tzinfo=None, microsecond=0)
        abc = _abc_module()
        if not abc.ended(b, {"now": local, "timezone": tz}):
            return ""
        at = abc._end_at(b)  # noqa: SLF001 - the same reading ended() used
        if at is None:
            return ""
        utc = _dt.timezone.utc
        took = max(at.replace(tzinfo=zone, fold=f).astimezone(utc) for f in (0, 1)).astimezone(zone)
        if took.date() != local.date():   # review R465-1: "today" only when it is
            return ""
        return took.strftime("%H:%M")
    except Exception:  # noqa: BLE001 - never a reason to fail the page
        return ""


def _ended_today_note(b, view):
    """The ended line for today's card, or "" (round 465)."""
    time = _ended_today_time(b, view)
    if not time:
        return ""
    return (f"<p class='budget-note' data-google-budget-ended>"
            f"{_e(ENDED_TODAY.format(time=time))}</p>")


# Round 467 (R465-4): the account plan banner, when the Google Ads budget it
# names ended earlier today.
PLAN_ENDED = "This account budget ended in Google Ads today at {time}, so nothing serves under it now."


def _plan_ended_note(plan, view) -> str:
    """The banner's ended line, or "". Read only; the budget is matched by
    its id among the budgets covering today in the same kept read."""
    try:
        if not isinstance(view, dict) or not isinstance(plan, dict):
            return ""
        want = str((plan.get("google") or {}).get("budget_id") or "")
        if not want:
            return ""
        hits = [b for b in view.get("active") or [] if isinstance(b, dict) and str(b.get("id") or "") == want]
        if len(hits) != 1:
            return ""
        time = _ended_today_time(hits[0], view)
        return (f"<p class='budget-notice' data-budget-from-google-ended>{_e(PLAN_ENDED.format(time=time))}</p>"
                if time else "")
    except Exception:  # noqa: BLE001 - never a reason to fail the page
        return ""


def _new_waiting(budget) -> bool:
    """A new account budget waiting for approval (its own status PENDING)."""
    return isinstance(budget, dict) and budget.get("status") == "PENDING"


def _change_link(change, budget):
    """Round 435: "Change this account budget" for an owner or admin, on a
    budget the change form takes; otherwise nothing (the change page and the
    differs dialog say why)."""
    if not isinstance(change, dict) or not change.get("url"):
        return ""
    url = _url(change["url"], budget=str(budget.get("id") or ""))
    if str(budget.get("resource_name") or "") in (change.get("cancel") or []):   # round 436
        # Round 444 (R438-4): a new budget waiting is cancelled whole.
        words = CANCEL_NEW_LINK if _new_waiting(budget) else "Cancel the change waiting for approval"
        return (f"<p class='budget-note'><a href='{_e(url)}' data-account-budget-cancel-link data-turbo='false'>"
                f"{_e(words)}</a></p>")
    if str(budget.get("resource_name") or "") not in (change.get("budgets") or []):
        return ""
    return (f"<p class='budget-note'><a href='{_e(url)}' data-account-budget-change-link data-turbo='false'>"
            "Change this account budget</a></p>")


ONLY_OWNER_ADMIN = "Only an owner or admin can create an account budget."
ONLY_OWNER_ADMIN_CHANGE = "Only an owner or admin can change an account budget."
NO_LIMIT = "No spending limit"
NO_LIMIT_NOTE = "With no spending limit, Google Ads does not stop the account at an amount. A set limit is safer."


# Round 431: the preview's line when this client's send is on.
SEND_NOTE = ("<p class='budget-note' data-account-budget-sends>Confirm sends this account budget to Google Ads. "
             "Google Ads may take time to approve it.</p>")


def _account_budget_create_section(view):
    """Round 379 (item 1b, round A): "Create an account budget", under the
    account budget section. A plain form; no script. `view` keys: allowed
    (owner or admin), fenced, offer (account_budget_proposal.offer), switch,
    switch_url, preview_url, confirm_url, form, errors, proposal, digest,
    dry_run (the operation JSON text), sent (round 431: {kind, words, link}).
    Every value is escaped."""
    if not isinstance(view, dict):
        return ""
    head = ("<section class='budget-section' data-google-account-budget-create><div class='budget-section-heading' id='account-budget-create'>"
            "<h2>Create an account budget</h2></div>")
    if not view.get("allowed"):
        return head + f"<p class='budget-note'>{_e(ONLY_OWNER_ADMIN)}</p></section>"
    if view.get("fenced"):
        return (head + "<p class='budget-note'>This client reads only some campaigns of this account, so an account "
                "budget is not created here.</p></section>")
    offer = view.get("offer") or {}
    out = head
    if view.get("dry_run") is not None:
        out += ("<p class='budget-notice' role='status' data-account-budget-dry-run>Dry run. Nothing was sent to Google Ads.</p>"
                f"<pre style='white-space:pre-wrap;overflow-wrap:anywhere'>{_e(view.get('dry_run'))}</pre>")
    sent = view.get("sent") if isinstance(view.get("sent"), dict) else None
    if sent:
        # Round 431: what the send did, in plain words. After a send or a
        # lost answer the form is not shown again on this answer.
        kind = str(sent.get("kind") or "")
        role = "status" if kind == "sent" else "alert"
        out += (f"<p class='budget-notice' role='{role}' data-account-budget-sent='{_e(kind)}' "
                f"style='overflow-wrap:anywhere'>{_e(sent.get('words'))}</p>"
                + (f"<p class='budget-note'><a href='{_e(sent.get('link'))}'>I checked the account</a></p>" if sent.get("link") else ""))
        if kind in ("sent", "unknown"):
            return out + "</section>"
    errors = [str(x) for x in view.get("errors") or []]
    if errors:
        out += ("<div class='budget-errors' role='alert' data-account-budget-errors><h2>Review these first</h2><ul>"
                + "".join(f"<li>{_e(x)}</li>" for x in errors) + "</ul></div>")
    switch = bool(view.get("switch"))
    out += (f"<form method='post' action='{_e(view.get('switch_url'))}' data-account-budget-switch data-turbo='false'>"
            f"<label class='budget-currency-confirm'><input type='checkbox' name='on' value='1'{' checked' if switch else ''}> "
            "Billed monthly by invoice</label> <button class='budget-secondary' type='submit'>Save</button>"
            "<p class='budget-note'>Set by a person. Google Ads does not say how an account pays.</p></form>")
    if offer.get("state") != "ready":
        out += f"<p class='budget-note' data-account-budget-state='{_e(offer.get('state'))}'>{_e(offer.get('words'))}</p>"
        if offer.get("state") == "sent_unknown" and view.get("lost_url"):
            out += f"<p class='budget-note'><a href='{_e(view.get('lost_url'))}'>I checked the account</a></p>"
        if offer.get("state") in ("sent", "sent_unknown") and view.get("clear_url"):
            # Round 431: the way out when Google Ads refused or removed it.
            out += (f"<form method='post' action='{_e(view.get('clear_url'))}' data-account-budget-sent-clear data-turbo='false'>"
                    "<label class='budget-currency-confirm'><input type='checkbox' name='checked' value='1' required> "
                    "I checked Google Ads: the account budget sent from here is not waiting there</label> "
                    "<button class='budget-secondary' type='submit'>Prepare a new one</button></form>")
        return out + "</section>"
    proposal = view.get("proposal")
    currency, tz = str(offer.get("currency") or ""), str(offer.get("timezone") or "")
    form = view.get("form") or {}
    if isinstance(proposal, dict) and view.get("dry_run") is None:
        start = (f"Now (today is {proposal.get('start_day')})" if proposal.get("start") == "NOW" else str(proposal.get("start")))
        end = "No end date" if proposal.get("end") == "FOREVER" else str(proposal.get("end"))
        rows = (f"<div><dt>Name</dt><dd>{_e(proposal.get('name'))}</dd></div>"
                f"<div><dt>Spending limit</dt><dd>{_e(NO_LIMIT if proposal.get('limit') == 'INFINITE' else _money(proposal.get('limit'), currency))}</dd></div>"
                f"<div><dt>Dates</dt><dd>{_e(start)} to {_e(end)}</dd></div>"
                f"<div><dt>Timezone</dt><dd>{_e(tz)}</dd></div>"
                f"<div><dt>Purchase order number</dt><dd>{_e(proposal.get('po'))}</dd></div>"
                f"<div><dt>Billing setup</dt><dd>{_e(proposal.get('billing_setup_id'))}</dd></div>")
        if form.get("limit_kind") == "none":   # T409-5: a typed amount is not used, so it is not carried
            form = dict(form, limit="")
        hidden = "".join(f"<input type='hidden' name='{_e(k)}' value='{_e(form.get(k, ''))}'>"
                         for k in ("name", "po", "limit_kind", "limit", "start_kind", "start_date", "end_kind", "end_date"))
        hidden += (f"<input type='hidden' name='run_id' value='{_e(proposal.get('run_id'))}'>"
                   f"<input type='hidden' name='digest' value='{_e(view.get('digest'))}'>")
        return out + (f"<article class='budget-campaign' data-account-budget-preview><p><strong>Preview</strong></p>"
                      f"<dl class='budget-readout'>{rows}</dl></article>"
                      f"<form method='post' action='{_e(view.get('confirm_url'))}' data-account-budget-confirm data-turbo='false'>{hidden}"
                      "<h3>Create this account budget in Google Ads?</h3>"
                      "<label class='budget-currency-confirm'><input type='checkbox' name='confirm' value='1' required> Yes, create it</label>"
                      + (SEND_NOTE if offer.get("send") else "<p class='budget-note'>For now this makes a dry run: nothing is sent to Google Ads.</p>") +
                      "<button class='budget-primary' type='submit'>Confirm</button></form></section>")
    start_kind = form.get("start_kind") or "now"
    end_kind = form.get("end_kind") or "forever"
    limit_kind = form.get("limit_kind") or "set"
    fields = (
        _field("ab_name", "Name", form.get("name", ""), errors={}, required=True, attrs=" maxlength='200' autocomplete='off'").replace("name='ab_name'", "name='name'")
        # Round 409 (T409-1): the choice first, then the amount it needs.
        + "<fieldset class='budget-field' data-account-budget-limit-kind><legend>Spending limit</legend>"
        f"<label><input type='radio' name='limit_kind' value='set'{' checked' if limit_kind != 'none' else ''}> A set limit</label>"
        f"<label><input type='radio' name='limit_kind' value='none'{' checked' if limit_kind == 'none' else ''}> {_e(NO_LIMIT)}</label>"
        f"<p class='budget-note'>{_e(NO_LIMIT_NOTE)}</p></fieldset>"
        + _field("ab_limit", f"Amount ({currency})", form.get("limit", ""), errors={},
                 attrs=" inputmode='decimal' autocomplete='off'",
                 help_text="For a set limit. Leave it empty when you choose No spending limit.").replace("name='ab_limit'", "name='limit'")
        + _field("ab_po", "Purchase order number", form.get("po", ""), errors={}, required=True,
                 attrs=" maxlength='200' autocomplete='off'", help_text="Google Ads prints it on the monthly invoice.").replace("name='ab_po'", "name='po'"))
    dates = (
        "<fieldset class='budget-field'><legend>Start</legend>"
        f"<label><input type='radio' name='start_kind' value='now'{' checked' if start_kind == 'now' else ''}> Now</label>"
        f"<label><input type='radio' name='start_kind' value='date'{' checked' if start_kind == 'date' else ''}> On a date</label>"
        f"<input type='date' name='start_date' value='{_e(form.get('start_date', ''))}' aria-label='Start date'></fieldset>"
        "<fieldset class='budget-field'><legend>End</legend>"
        f"<label><input type='radio' name='end_kind' value='forever'{' checked' if end_kind == 'forever' else ''}> No end date</label>"
        f"<label><input type='radio' name='end_kind' value='date'{' checked' if end_kind == 'date' else ''}> On a date</label>"
        f"<input type='date' name='end_date' value='{_e(form.get('end_date', ''))}' aria-label='End date'></fieldset>")
    return out + (f"<p class='budget-note'>{_e(offer.get('words'))}</p>"
                  f"<form method='post' action='{_e(view.get('preview_url'))}' data-account-budget-form data-turbo='false'>"
                  f"<div class='budget-field-grid'>{fields}{dates}</div>"
                  f"<p class='budget-note'>Dates are in the account timezone, {_e(tz)}, where today is {_e(offer.get('today'))}.</p>"
                  "<button class='budget-secondary' type='submit'>Preview</button></form></section>")


CHANGE_SEND_NOTE = ("<p class='budget-note' data-account-budget-sends>Confirm sends this change to Google Ads. "
                    "Google Ads may take time to approve it.</p>")


STOP_SEND_NOTE = "<p class='budget-note' data-account-budget-sends>Confirm sends this to Google Ads.</p>"


def _change_value(kind, value, currency):
    if value == "INFINITE":
        return NO_LIMIT
    if value == "FOREVER":
        return "No end date"
    return _money(value, currency) if kind == "money" else str(value or "")


def _account_budget_change_section(view):
    """Round 435 (item 1b round C): "Change an account budget". A plain
    form; no script. `view` keys: allowed, fenced, offer
    (account_budget_change.offer), form, errors, proposal (the change),
    digest, dry_run, sent, choose, from_plan, page_url, preview_url,
    confirm_url. Every value is escaped."""
    if not isinstance(view, dict):
        return ""
    head = ("<section class='budget-section' data-google-account-budget-change><div class='budget-section-heading' "
            "id='account-budget-change'><h2>Change an account budget</h2></div>")
    if view.get("broken"):   # T435-6
        return head + "<p class='budget-note'>The change could not be prepared just now. Try again shortly.</p></section>"
    if not view.get("allowed"):
        return head + f"<p class='budget-note'>{_e(ONLY_OWNER_ADMIN_CHANGE)}</p></section>"
    if view.get("fenced"):
        return (head + "<p class='budget-note'>This client reads only some campaigns of this account, so its account "
                "budget is not changed here.</p></section>")
    offer = view.get("offer") or {}
    currency, tz = str(offer.get("currency") or ""), str(offer.get("timezone") or "")
    out = head
    if view.get("dry_run") is not None:
        out += ("<p class='budget-notice' role='status' data-account-budget-dry-run>Dry run. Nothing was sent to Google Ads.</p>"
                f"<pre style='white-space:pre-wrap;overflow-wrap:anywhere'>{_e(view.get('dry_run'))}</pre>")
    sent = view.get("sent") if isinstance(view.get("sent"), dict) else None
    if sent:
        kind = str(sent.get("kind") or "")
        role = "status" if kind == "sent" else "alert"
        out += (f"<p class='budget-notice' role='{role}' data-account-budget-sent='{_e(kind)}' "
                f"style='overflow-wrap:anywhere'>{_e(sent.get('words'))}</p>"
                + (f"<p class='budget-note'><a href='{_e(sent.get('link'))}'>I checked the account</a></p>" if sent.get("link") else ""))
        if kind in ("sent", "unknown"):
            return out + "</section>"
    errors = [str(x) for x in view.get("errors") or []]
    if errors:
        out += ("<div class='budget-errors' role='alert' data-account-budget-errors><h2>Review these first</h2><ul>"
                + "".join(f"<li>{_e(x)}</li>" for x in errors) + "</ul></div>")
    if offer.get("state") != "ready":
        out += f"<p class='budget-note' data-account-budget-state='{_e(offer.get('state'))}'>{_e(offer.get('words'))}</p>"
        if offer.get("state") == "sent_unknown" and view.get("lost_url"):
            out += f"<p class='budget-note'><a href='{_e(view.get('lost_url'))}'>I checked the account</a></p>"
        if offer.get("state") in ("sent", "sent_unknown") and view.get("clear_url"):
            # T435-5: the way out when Google Ads refused or removed the change.
            out += (f"<form method='post' action='{_e(view.get('clear_url'))}' data-account-budget-sent-clear data-turbo='false'>"
                    "<label class='budget-currency-confirm'><input type='checkbox' name='checked' value='1' required> "
                    "I checked Google Ads: the account budget send from here is not waiting there</label> "
                    "<button class='budget-secondary' type='submit'>Prepare a new one</button></form>")
        return out + "</section>"
    targets = [b for b in offer.get("targets") or [] if isinstance(b, dict)]
    targets += [b for b in offer.get("cancellable") or [] if isinstance(b, dict) and b not in targets]   # round 436
    stop = view.get("stop")
    if isinstance(stop, dict) and view.get("dry_run") is None:
        hidden = (f"<input type='hidden' name='budget' value='{_e(stop.get('budget'))}'>"
                  f"<input type='hidden' name='action' value='{_e('cancel' if stop.get('action') == 'cancel' else 'end')}'>"
                  f"<input type='hidden' name='run_id' value='{_e(stop.get('run_id'))}'>"
                  f"<input type='hidden' name='digest' value='{_e(view.get('digest'))}'>")
        new = stop.get("action") == "cancel" and bool(stop.get("new_budget"))   # round 444, review R444-2
        title = {"end": "End this account budget in Google Ads?", "remove": "Remove this account budget in Google Ads?",
                 "cancel": ("Cancel this account budget waiting for approval in Google Ads?" if new
                            else "Cancel the waiting change in Google Ads?")}.get(stop.get("action"), "")
        tick = {"end": "Yes, end it", "remove": "Yes, remove it",
                "cancel": "Yes, cancel it" if new else "Yes, cancel the change"}.get(stop.get("action"), "")
        cur = stop.get("current") or {}
        ending = stop.get("action") in ("end", "remove")
        facts = (f"<dl class='budget-readout'><div><dt>Account</dt><dd>{_e(stop.get('account_id'))}</dd></div>"
                 f"<div><dt>Spending limit</dt><dd>{_e(_change_value('money', cur.get('amount'), currency))}</dd></div>"
                 f"<div><dt>Dates</dt><dd>{_e(cur.get('start'))} to {_e(_change_value('', cur.get('end'), currency))}</dd></div>"
                 f"<div><dt>Already spent</dt><dd>{_e(_money(cur.get('served') or '0', currency))}</dd></div></dl>")
        typed = ("<label class='budget-field'><span>Type the account budget's name to confirm: "
                 f"{_e(stop.get('confirm_text'))}</span><input type='text' name='confirm_name' required autocomplete='off' "
                 "maxlength='200'></label>") if ending else ""
        warn = (f"<p class='budget-notice' role='alert' data-account-budget-stop-warning>{_e(stop.get('words'))}</p>" if ending
                else f"<p class='budget-note'>{_e(stop.get('words'))}</p>")
        # Round 439 (R439-3): a nameless budget is headed by what is typed.
        heading = stop.get("confirm_text") if ending and stop.get("confirm_text") else stop.get("budget_name")
        return out + (f"<article class='budget-campaign' data-account-budget-stop-preview><p><strong>Preview: "
                      f"{_e(heading)}</strong></p>{warn}{facts}</article>"
                      f"<form method='post' action='{_e(view.get('stop_confirm_url'))}' data-account-budget-stop-confirm data-turbo='false'>{hidden}"
                      f"<h3>{_e(title)}</h3>{typed}"
                      f"<label class='budget-currency-confirm'><input type='checkbox' name='confirm' value='1' required> {_e(tick)}</label>"
                      + (STOP_SEND_NOTE if offer.get("send") else "<p class='budget-note'>For now this makes a dry run: nothing is sent to Google Ads.</p>") +
                      "<button class='budget-primary' type='submit'>Confirm</button></form></section>")
    if view.get("choose"):
        items = "".join(
            f"<li><a href='{_e(_url(view.get('page_url') or '', budget=str(b.get('id') or '')))}' data-turbo='false'>"
            f"{_e(b.get('name') or 'Account budget')}</a>, {_e(b.get('start_date'))} to "
            f"{_e('No end date' if b.get('open_end') else b.get('end_date'))}</li>" for b in targets)
        return out + f"<p class='budget-note'>Choose the account budget to change.</p><ul data-account-budget-choose>{items}</ul></section>"
    form = view.get("form") or {}
    plan_flag = "<input type='hidden' name='from_plan' value='1'>" if view.get("from_plan") else ""
    proposal = view.get("proposal")
    if isinstance(proposal, dict) and view.get("dry_run") is None:
        cur = proposal.get("current") or {}
        def row(label, now, new, kind=""):
            changed = new is not None and new != now
            after = _change_value(kind, new if changed else now, currency)
            mark = " class='budget-differs-changed'" if changed else ""
            return (f"<tr{mark}><th scope='row'>{_e(label)}</th><td>{_e(_change_value(kind, now, currency))}</td>"
                    f"<td>{_e(after)}</td></tr>")
        table = ("<table class='budget-differs-table' data-account-budget-change-table><thead><tr><th scope='col'></th>"
                 "<th scope='col'>Now in Google Ads</th><th scope='col'>After the change</th></tr></thead><tbody>"
                 + row("Spending limit", cur.get("amount"), proposal.get("limit"), "money")
                 + row("Start", cur.get("start"), proposal.get("start"))
                 + row("End", cur.get("end"), proposal.get("end"))
                 + row("Purchase order number", cur.get("po"), proposal.get("po"))
                 + "</tbody></table>")
        note = (f"<p class='budget-notice' role='status' data-account-budget-start-note>{_e(proposal.get('start_note'))}</p>"
                if proposal.get("start_note") else "")
        served = (f"<p class='budget-note'>Already spent under this budget: {_e(_money(cur.get('served') or '0', currency))}. "
                  "Google Ads counts it against the new limit.</p>")
        if form.get("limit_kind") == "none":
            form = dict(form, limit="")
        from_fields = ("budget", "po", "limit_kind", "limit", "start_kind", "start_date", "end_kind", "end_date")
        hidden = "".join(f"<input type='hidden' name='{_e(k)}' value='{_e(form.get(k, ''))}'>" for k in from_fields)
        hidden += (f"<input type='hidden' name='run_id' value='{_e(proposal.get('run_id'))}'>"
                   f"<input type='hidden' name='digest' value='{_e(view.get('digest'))}'>") + plan_flag
        return out + (f"<article class='budget-campaign' data-account-budget-change-preview><p><strong>Preview: "
                      f"{_e(proposal.get('budget_name'))}</strong></p>{table}{note}{served}"
                      f"<p class='budget-note'>Dates are in the account timezone, {_e(tz)}.</p></article>"
                      f"<form method='post' action='{_e(view.get('confirm_url'))}' data-account-budget-change-confirm data-turbo='false'>{hidden}"
                      "<h3>Change this account budget in Google Ads?</h3>"
                      "<label class='budget-currency-confirm'><input type='checkbox' name='confirm' value='1' required> Yes, change it</label>"
                      + (CHANGE_SEND_NOTE if offer.get("send") else "<p class='budget-note'>For now this makes a dry run: nothing is sent to Google Ads.</p>") +
                      "<button class='budget-primary' type='submit'>Confirm</button></form></section>")
    target = next((b for b in targets if str(b.get("resource_name") or "") == str(form.get("budget") or "")), None)
    if target is None:
        return out + "<p class='budget-note'>Open this page from an account budget on the Budgets page.</p></section>"
    limit_kind = form.get("limit_kind") or "set"
    start_kind = form.get("start_kind") or "keep"
    end_kind = form.get("end_kind") or "date"
    started = _budget_started(target, offer)   # round 458 (T436-1)
    lead = ("<p class='budget-note' data-account-budget-from-plan>Filled from your saved plan. The purchase order number "
            "is the budget's own; change it if the new amount has its own order.</p>" if view.get("from_plan") else "")
    fields = (
        f"<input type='hidden' name='budget' value='{_e(form.get('budget', ''))}'>"
        "<fieldset class='budget-field' data-account-budget-limit-kind><legend>Spending limit</legend>"
        f"<label><input type='radio' name='limit_kind' value='set'{' checked' if limit_kind != 'none' else ''}> A set limit</label>"
        f"<label><input type='radio' name='limit_kind' value='none'{' checked' if limit_kind == 'none' else ''}> {_e(NO_LIMIT)}</label>"
        f"<p class='budget-note'>{_e(NO_LIMIT_NOTE)}</p></fieldset>"
        + _field("abc_limit", f"Amount ({currency})", form.get("limit", ""), errors={},
                 attrs=" inputmode='decimal' autocomplete='off'",
                 help_text="The full limit for the whole budget. Google Ads counts what was already spent against it.").replace("name='abc_limit'", "name='limit'")
        + _field("abc_po", "Purchase order number", form.get("po", ""), errors={}, required=True,
                 attrs=" maxlength='200' autocomplete='off'", help_text="A change keeps a purchase order number.").replace("name='abc_po'", "name='po'"))
    start_note = (f"Started {_e(target.get('start_date'))}. Google Ads cannot move a start that has passed."
                  if started else f"Starts {_e(target.get('start_date'))}.")
    dates = (
        "<fieldset class='budget-field'><legend>Start</legend>"
        f"<label><input type='radio' name='start_kind' value='keep'{' checked' if start_kind != 'date' else ''}> Keep the current start</label>"
        f"<label><input type='radio' name='start_kind' value='date'{' checked' if start_kind == 'date' else ''}> On a date</label>"
        f"<input type='date' name='start_date' value='{_e(form.get('start_date', ''))}' aria-label='Start date'>"
        f"<p class='budget-note'>{start_note}</p></fieldset>"
        "<fieldset class='budget-field'><legend>End</legend>"
        f"<label><input type='radio' name='end_kind' value='forever'{' checked' if end_kind == 'forever' else ''}> No end date</label>"
        f"<label><input type='radio' name='end_kind' value='date'{' checked' if end_kind != 'forever' else ''}> On a date</label>"
        f"<input type='date' name='end_date' value='{_e(form.get('end_date', ''))}' aria-label='End date'></fieldset>")
    rn = _e(target.get("resource_name"))
    if isinstance(target.get("pending"), dict) and target["pending"]:
        # Round 436: a change waits; the way forward is to cancel it.
        new = _new_waiting(target)   # round 444: a new budget waiting
        note = (_e(CANCEL_NEW_NOTE) if new else
                _e(_ended_waiting()) if _budget_ended(target, offer) else   # round 465 (R464-2)
                "A change to this account budget is already waiting for "
                "approval in Google Ads. It can be changed again once Google Ads approves or refuses it, or "
                "once the waiting change is cancelled.")
        button = _e(CANCEL_NEW_BUTTON) if new else "Preview cancelling the waiting change"
        return out + (f"<p class='budget-note'><strong>{_e(target.get('name') or 'Account budget')}</strong></p>"
                      f"<p class='budget-notice' role='status'>{note}</p>"
                      f"<form method='post' action='{_e(view.get('stop_preview_url'))}' data-account-budget-cancel-form data-turbo='false'>"
                      f"<input type='hidden' name='budget' value='{rn}'><input type='hidden' name='action' value='cancel'>"
                      f"<button class='budget-secondary' type='submit'>{button}</button></form></section>")
    end_label = "Preview ending this account budget" if started else "Preview removing this account budget"
    end_form = ("<h3>End the account budget</h3>"
                f"<form method='post' action='{_e(view.get('stop_preview_url'))}' data-account-budget-end-form data-turbo='false'>"
                f"<input type='hidden' name='budget' value='{rn}'><input type='hidden' name='action' value='end'>"
                f"<button class='budget-secondary' type='submit'>{_e(end_label)}</button></form>") if view.get("stop_preview_url") else ""
    pending = ""
    return out + (f"<p class='budget-note'><strong>{_e(target.get('name') or 'Account budget')}</strong></p>{pending}{lead}"
                  f"<form method='post' action='{_e(view.get('preview_url'))}' data-account-budget-change-form data-turbo='false'>{plan_flag}"
                  f"<div class='budget-field-grid'>{fields}{dates}</div>"
                  f"<p class='budget-note'>Dates are in the account timezone, {_e(tz)}, where today is {_e(offer.get('today'))}.</p>"
                  "<button class='budget-secondary' type='submit'>Preview</button></form>" + end_form + "</section>")


def _url(base, **changes):
    parsed = urlsplit(base)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update(changes)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _error(errors, key):
    value = errors.get(key, "")
    return str(value) if not isinstance(value, (tuple, list)) else " ".join(str(v) for v in value)


def _field(name, label, value, *, key=None, errors=None, kind="text", required=False, readonly=False, help_text="", choices=None, attrs=""):
    key = key or name
    errors = errors or {}
    error = _error(errors, key)
    ident = "budget-" + name
    attributes = f" id='{_e(ident)}' name='{_e(name)}' aria-describedby='{_e(ident)}-error" + (f" {_e(ident)}-help" if help_text else "") + "'"
    attributes += (" required" if required else "") + (" readonly" if readonly else "") + (" aria-invalid='true'" if error else "") + attrs
    if choices is not None:
        control = f"<select{attributes}>" + "".join(f"<option value='{_e(k)}'{' selected' if str(k) == str(value) else ''}>{_e(v)}</option>" for k, v in choices) + "</select>"
    else:
        control = f"<input type='{kind}' value='{_e(value)}'{attributes}>"
    return (f"<label class='budget-field' for='{_e(ident)}'><span>{_e(label)}</span>{control}"
            + (f"<small id='{_e(ident)}-help'>{_e(help_text)}</small>" if help_text else "")
            + f"<span class='budget-field-error' id='{_e(ident)}-error' data-budget-error='{_e(key)}'>{_e(error)}</span></label>")


def render_budget_workspace(plan, base_url, *, editable=False, campaigns=(), errors=None, saved=False,
                            action_url=None, account_currency="", draft_url="", platform_state=None,
                            follow_ups=None, slug=None, suggest=None, google_budget=None, google_create=None,
                            differs=None, send_plan=None):
    """Render a dated account plan and known campaign allocation form.

    Decimal strings enter and leave the UI. Root routes authorize all reads/saves
    and call budgets.validate_plan before persistence. Native POST is the fallback;
    JavaScript adds a planning preview and review dialog, never platform writes.

    Round 132 (L17): each allocated campaign row shows its follow up: the last
    budget change applied through the approval, read back and measured (never
    lift), and the button that opens the drawer. follow_ups is {campaign id:
    {"line", "opener"}}; when it is not given the installed reader is asked.

    Round 139: `suggest` is a budget step picked on the audit's Budgets page
    ({campaign_id, name, amount, start, end}): that campaign's allocation is
    filled in per day for those dates, said at the top, and saved only when
    the person saves the plan.

    Round 377: `google_budget` is the kept Google Ads account budget read
    (google_account_budget.summary, plus `now`), shown read only above the
    envelope for every viewer. None shows nothing.

    Round 406: `differs` is budgets.differs_choice(plan) plus "url" (the
    signed "Use Google Ads" action), given only to an owner or admin. It adds
    the dialog that shows both sides and the two choices; everyone else keeps
    the differs notice alone.

    Round 408: `send_plan` is {"url"} (the button "Send to Google Ads as an
    account budget", which opens the create form filled from the saved plan)
    or {"words"} (one line saying why it is not offered). Owner and admin
    only; None shows nothing. Never prompted: the person presses it.
    """
    plan = plan or {}
    errors = errors or {}
    account = plan.get("account") or {}
    currency = str(plan.get("currency") or account_currency or "")
    timezone = str(plan.get("timezone") or "")
    platform = plan.get("platform", "meta")
    label = {"meta": "Meta Ads", "gads": "Google Ads", "msads": "Microsoft Ads"}.get(platform, str(platform))
    revision = str(plan.get("revision", 0))
    saved_plan = plan.get("kind") == "local_plan" and str(plan.get("revision", 0)) != "0"
    totals = plan.get("totals") or {}
    allocations = plan.get("allocations") or []
    allocation_by_id = {str(a.get("campaign_id")): a for a in allocations}
    known = []
    for row in campaigns or ():
        cid = str(row.get("id") or row.get("campaign_id") or "")
        if cid and not any(r["id"] == cid for r in known):
            known.append({"id": cid, "name": row.get("name") or row.get("campaign_name") or cid, "known": True})
    for row in allocations:
        cid = str(row.get("campaign_id") or "")
        if cid and not any(r["id"] == cid for r in known):
            known.append({"id": cid, "name": row.get("name") or cid, "known": False})
    warnings = plan.get("warnings") or []
    warning_html = "".join(f"<p class='budget-notice'>{_e(w)}</p>" for w in warnings)
    notices = ("<p class='budget-notice' role='status'>Budget plan saved in September.</p>" if saved else "") + warning_html
    suggest = suggest if editable and isinstance(suggest, dict) and suggest.get("campaign_id") else None
    if suggest:
        notices += (f"<p class='budget-notice' role='status' data-budget-suggest>Filled in from the budget boost: "
                    f"{_e(suggest.get('name'))} at {_e(currency)} {_e(suggest.get('amount'))} a day from "
                    f"{_e(suggest.get('start'))} to {_e(suggest.get('end'))}. "
                    + ("This plan's dates have ended, so the boost runs to the end of the month it starts in; set "
                       "the account plan's dates to cover it. " if suggest.get("rolled") else "")
                    + "Review it with the account envelope and "
                    + ("save the plan; it is saved in this workspace only, and nothing changes in Microsoft Ads.</p>"
                       if platform == "msads" else
                       "save the plan; nothing changes in Google Ads until the platform change is prepared and applied, "
                       "with its confirmation.</p>"))
    # Round 405 (item 1 round B): when the Google Ads account budget is the
    # account plan, it is said above the envelope, and the form keeps the
    # saved plan's own values so a save never writes Google's number over it
    # without the person typing it.
    from_google = plan.get("account_source") == "google_ads"
    form_account = (plan.get("saved_account") or {}) if from_google and plan.get("kind") == "local_plan" else account
    if from_google:
        gmeta = plan.get("google") or {}
        read = ""
        if gmeta.get("read_at"):
            try:
                import ads_pages as _pages
            except ImportError:
                from portal import ads_pages as _pages
            import datetime as _dt
            read = f" From Google Ads, read {_pages.ago(gmeta.get('read_at'), _dt.datetime.now(_dt.timezone.utc))}."
        notices += (f"<p class='budget-notice' role='status' data-budget-from-google>The account plan is the Google Ads "
                    f"account budget: {_e(_money(account.get('amount'), currency))}, {_e(account.get('start', ''))} to "
                    f"{_e(account.get('end', ''))}.{_e(read)}</p>" + _plan_ended_note(plan, google_budget)   # round 467
                    + _refresh_button(google_budget))
        if plan.get("differs"):
            sa = plan.get("saved_account") or {}
            notices += (f"<p class='budget-notice' data-budget-differs>Your saved plan ({_e(_money(sa.get('amount'), currency))}, "
                        f"{_e(sa.get('envelope_start') or sa.get('start', ''))} to {_e(sa.get('envelope_end') or sa.get('end', ''))}) "
                        "differs from Google Ads. It is kept, and Google Ads is used while this budget covers today.</p>")
            if differs and differs.get("url"):
                notices += ("<p class='budget-differs-actions'><button type='button' class='budget-secondary' "
                            "data-budget-differs-open>Choose which one to keep</button></p>")
        if gmeta.get("failed"):
            notices += "<p class='budget-notice'>The latest read failed. This is the last read.</p>"
    error_items = "".join(f"<li>{_e(value)}</li>" for value in errors.values())
    error_summary = (f"<div class='budget-errors' tabindex='-1' role='alert'><h2>Review the highlighted fields</h2><ul>{error_items}</ul></div>" if errors else "")
    header = (f"<div class='budget-workspace' data-budget-workspace data-budget-platform='{_e(platform)}' data-budget-kind='{_e(plan.get('kind','empty'))}' data-budget-currency-scales='{_e(json.dumps(CURRENCIES))}' data-budget-editable='{str(bool(editable)).lower()}'>"
              f"<a class='budget-back' href='{_e('/c/'+base_url.split('/c/',1)[-1].split('/',1)[0].split('?',1)[0]+'?tab='+str(platform))}'>← {_e(label)} results</a>"
              f"<div class='budget-heading'><div><p class='budget-eyebrow'>September / Media planning</p><h1>{_e(label)} budget workspace</h1>"
              "<p class='budget-lede'>Set the account envelope, allocate it across campaigns and review the plan before saving.</p></div>"
              f"<span class='budget-mode'>{'Agency planning' if editable else ('Saved plan · read only' if saved_plan else 'Not saved · read only')}</span></div>"
              f"<nav class='budget-platforms' aria-label='Budget platform'><a href='{_e(_url(base_url,platform='meta'))}'{' aria-current=page' if platform == 'meta' else ''}>Meta Ads</a>"
              f"<a href='{_e(_url(base_url,platform='gads'))}'{' aria-current=page' if platform == 'gads' else ''}>Google Ads</a>"
              f"<a href='{_e(_url(base_url,platform='msads'))}'{' aria-current=page' if platform == 'msads' else ''}>Microsoft Ads</a></nav>{notices}{error_summary}")
    if editable:
        account_fields = (
            _field("account_amount", "Account budget", form_account.get("amount", ""), key="account.amount", errors=errors, required=True,
                   attrs=" inputmode='decimal' autocomplete='off' data-budget-account-amount", help_text="Total planned media allocation for these dates.") +
            _field("currency", "Currency", currency, errors=errors, required=True, readonly=bool(account_currency) and currency == account_currency,
                   choices=None if account_currency else [("", "Choose currency"), *[(c, c) for c in CURRENCIES]],
                   help_text=("Matches the connected ad account." if currency == account_currency else f"Account reports in {account_currency}. Review every amount before changing the currency; no conversion is applied.") if account_currency else "Choose the account's actual currency; no conversion is applied.") +
            _field("account_start", "Start date", form_account.get("start", ""), key="account.start", errors=errors, kind="date", required=True) +
            _field("account_end", "End date", form_account.get("end", ""), key="account.end", errors=errors, kind="date", required=True) +
            _field("timezone", "Account timezone", timezone, errors=errors, required=True, help_text="Use the account’s timezone. Changing it requires reviewing every date."))
        if not account_currency:
            account_fields += ("<label class='budget-currency-confirm budget-field-wide'><input type='checkbox' name='currency_confirmed' value='1' "
                               + ("checked " if plan.get("currency_confirmed") or plan.get("currency_source") == "operator_confirmed" else "")
                               + "required> I confirmed this matches the ad account currency.</label>")
        account_content = f"<div class='budget-field-grid'>{account_fields}</div>"
    else:
        account_content = (f"<dl class='budget-readout'><div><dt>Account budget</dt><dd>{_e(_money(account.get('amount'),currency))}</dd></div>"
                           f"<div><dt>Currency</dt><dd>{_e(currency or 'Not configured')}</dd></div><div><dt>Dates</dt><dd>{_e(account.get('start','—'))} to {_e(account.get('end','—'))}</dd></div>"
                           f"<div><dt>Account timezone</dt><dd>{_e(timezone or 'Not configured')}</dd></div></dl>")
    account_section = ("<section class='budget-section'><div class='budget-section-heading'><h2><span class='budget-step'>01</span>Account envelope</h2></div>"
                       + account_content + "<p class='budget-note'>This is a September plan. Actual spend is read separately from the ad platform.</p></section>")
    cards = ""
    follow = _follow_ups(follow_ups, base_url, slug, platform, [r["id"] for r in known if r["id"] in allocation_by_id])
    for index, row in enumerate(known):
        cid, name = row["id"], str(row["name"])
        a = allocation_by_id.get(cid) or {}
        if suggest and cid == str(suggest["campaign_id"]):
            a = dict(a, campaign_id=cid, mode="daily", amount=suggest.get("amount"), start=suggest.get("start"),
                     end=suggest.get("end"))
        selected = bool(a)
        if not editable and not selected:
            continue
        prefix = f"allocation_{index}"
        mode = a.get("mode") or "period"
        missing = "Previously saved · not in current campaign read" if not row["known"] else f"Campaign {cid}"
        if editable:
            select = (f"<label class='budget-campaign-pick'><input type='checkbox' name='{prefix}_enabled' value='1' data-budget-enable{' checked' if selected else ''}>"
                      f"<span>{_e(name)}<small>{_e(missing)}</small></span></label>"
                      f"<input type='hidden' name='allocation_ids' value='{_e(cid)}'><input type='hidden' name='{prefix}_name' value='{_e(name)}'>")
            fields = (_field(prefix + "_mode", "Allocation type", mode, key=f"allocations.{index}.mode", errors=errors,
                             choices=[("period", "Total for period"), ("daily", "Per day")], attrs=" data-budget-mode") +
                      _field(prefix + "_amount", "Amount", a.get("amount", ""), key=f"allocations.{index}.amount", errors=errors,
                             attrs=" inputmode='decimal' autocomplete='off' data-budget-allocation-amount", help_text="Blank removes this allocation."))
            # Round 433: campaign dates are optional. A row with no dates of its
            # own (saved as "dates": "account", or not yet allocated) shows its
            # date fields blank and uses the account plan's dates.
            # Round 441 (T433-6): a posted row with both dates blank (after a
            # refused save) keeps the hint too.
            own_dates = bool(a) and a.get("dates") != "account" and bool(a.get("start") or a.get("end"))
            row_start = (a.get("start") or "") if own_dates else ""
            row_end = (a.get("end") or "") if own_dates else ""
            hint = "" if own_dates else FOLLOWS_ACCOUNT_HINT
            dates = (_field(prefix + "_start", "Campaign start", row_start, key=f"allocations.{index}.start", errors=errors, kind="date", attrs=" data-budget-campaign-start", help_text=hint) +
                     _field(prefix + "_end", "Campaign end", row_end, key=f"allocations.{index}.end", errors=errors, kind="date", attrs=" data-budget-campaign-end", help_text=hint))
            fields += (f"<details class='budget-campaign-dates'><summary>Campaign dates</summary><div class='budget-field-grid'>{dates}</div>"
                       "<p class='budget-campaign-date-note'>Optional. Leave both dates blank to use the account plan's dates.</p></details>")
            # Round 433 review T433-3: a saved row whose own dates sit outside
            # the account plan's dates says so on its card.
            if selected and _budgets.outside_account(a, plan):
                fields += f"<p class='budget-note' data-budget-outside-dates>{_e(_budgets.OUTSIDE_DATES)}.</p>"
            id_error = _error(errors, f"allocations.{index}.campaign_id")
            body = f"<span class='budget-field-error' data-budget-error='allocations.{index}.campaign_id'>{_e(id_error)}</span><div class='budget-campaign-fields'>{fields}</div>"
        else:
            select = f"<div class='budget-campaign-pick'><span>{_e(name)}<small>{_e(missing)}</small></span></div>"
            body = (f"<dl class='budget-readout' style='margin-top:16px'><div><dt>{'Per day' if mode == 'daily' else 'Period allocation'}</dt><dd>{_e(_money(a.get('amount'),currency))}</dd></div>"
                    f"<div><dt>Dates</dt><dd>{_e(a.get('start','—'))} to {_e(a.get('end','—'))}"
                    + (f" <small data-budget-follows-account>{_e(FOLLOWS_ACCOUNT_HINT)}</small>" if a.get("dates") == "account" else "")
                    + "</dd></div></dl>")
        fu = follow.get(cid) or follow.get(f"{platform}:{cid}") or {}
        follow_html = ""
        if selected and (fu.get("line") or fu.get("opener")):
            follow_html = (f"<div class='budget-follow' data-budget-follow><p class='budget-note'>{_e(fu.get('line') or '')}</p>"
                           f"{fu.get('opener') or ''}</div>")
        cards += (f"<article class='budget-campaign' data-budget-campaign data-budget-index='{index}' data-budget-selected='{str(selected).lower()}' data-budget-search='{_e(name.casefold()+' '+cid)}'>"
                  f"<div class='budget-campaign-header'>{select}<output class='budget-campaign-total' data-budget-campaign-total>"
                  f"{_e(_money(a.get('total',a.get('amount')) if mode == 'period' else a.get('total'),currency)) if selected else 'Not allocated'}<span>Planning estimate</span></output></div>{body}{follow_html}</article>")
    search = ("<div class='budget-search'><label>Find a campaign<input type='search' data-budget-search-input placeholder='Search campaign name or ID' autocomplete='off'></label>"
              f"<output data-budget-search-count>{len(known)} campaigns</output></div>") if editable and known else ""
    campaign_section = ("<section class='budget-section'><div class='budget-section-heading'><h2><span class='budget-step'>02</span>Campaign allocations</h2></div>"
                        "<p class='budget-note' style='margin:-8px 0 18px'>A daily amount is multiplied by the selected calendar days. A period amount is allocated once.</p>"
                        + search + (f"<div class='budget-campaign-list'>{cards}</div>" if cards else "<p class='budget-empty'>No campaign allocations are available. Campaigns must be returned by the connected account before they can be added to this plan.</p>") + "</section>")
    aside_unallocated = totals.get("unallocated")
    if editable and from_google and plan.get("kind") == "local_plan":
        try:   # round 405: the form's own envelope less what is allocated, as budgets.js computes it
            aside_unallocated = str(Decimal(str(form_account.get("amount"))) - Decimal(str(totals.get("allocated"))))
        except (InvalidOperation, ValueError, TypeError):
            pass
    summary = ("<aside class='budget-summary' data-budget-summary aria-label='Budget planning preview'><p class='budget-preview-label'>Planning preview</p><h2>Account allocation</h2>"
               f"<p class='budget-account-total' data-budget-account-total>{_e(_money((form_account if editable else account).get('amount'),currency))}</p>"
               f"<p class='budget-period' data-budget-period>{_e((form_account if editable else account).get('start','—'))} to {_e((form_account if editable else account).get('end','—'))}</p>"
               "<div class='budget-allocation-track' aria-hidden='true'><span data-budget-progress></span></div><dl>"
               f"<div><dt>Allocated</dt><dd data-budget-allocated>{_e(_money(totals.get('allocated'),currency))}</dd></div>"
               f"<div><dt>Campaigns</dt><dd data-budget-selected-count>{len(allocations)}</dd></div>"
               f"<div class='budget-remaining'><dt data-budget-remaining-label>{'Overallocated' if _negative(aside_unallocated) else 'Unallocated'}</dt><dd data-budget-unallocated>{_e(_money(aside_unallocated,currency))}</dd></div></dl>"
               "<p class='budget-preview-message' data-budget-preview-message>Review allocations before saving. This preview is not actual spend.</p>"
               "<p class='budget-summary-foot'>Daily allocations estimate amount × calendar days. Saving updates the September plan; applying a change to an ad platform is a separate action.</p></aside>")
    savebar = ("<div class='budget-savebar'><p data-budget-save-note>Review the dates, currency and allocation before saving.</p>"
               "<button class='budget-primary' type='submit' name='intent' value='save' data-budget-submit>Save budget plan</button></div>") if editable else ""
    state = platform_state or {}
    state_name = state.get("status") or ("local_plan" if saved_plan else "empty")
    if state_name == "local_plan" and not saved_plan:
        state_name = "empty"
    state_label = {"empty": "No saved plan", "local_plan": "Saved plan", "draft": "Review prepared", "pending": "Pending platform change", "pending_review": "Pending platform change", "prepared": "Review prepared", "preview": "Review prepared", "review_prepared": "Review prepared", "applied": "Applied to platform", "failed": "Platform change failed"}.get(state_name, str(state_name).replace("_", " "))
    state_detail = state.get("detail") or "Saving a plan does not change a campaign budget in the ad account."
    change_section = ("<section class='budget-section budget-platform-state'><div class='budget-section-heading'><h2><span class='budget-step'>03</span>Platform change</h2>"
                      f"<span class='budget-mode'>{_e(state_label)}</span></div><p class='budget-note'>{_e(state_detail)}</p>"
                      + (f"<form method='post' action='{_e(draft_url)}' class='budget-platform-change-form' data-turbo='false'><input type='hidden' name='revision' value='{_e(revision)}'>"
                         "<button type='submit' class='budget-secondary' style='margin-top:16px'>Prepare platform change</button>"
                         "<p class='budget-note'>Prepares a change preview from the saved plan. Nothing is applied or queued in the ad account by this action.</p></form>" if editable and draft_url and saved_plan else "")
                      + _send_plan_block(send_plan if saved_plan and platform == "gads" else None) + "</section>")
    form_open = (f"<form method='post' action='{_e(action_url or base_url)}' class='budget-editor' data-budget-form>"
                 f"<input type='hidden' name='revision' value='{_e(revision)}'>") if editable else "<div class='budget-readonly'>"
    form_close = "</form>" if editable else "</div>"
    # Keep the preview inside the same form for simple no-JS semantics. The
    # platform-change POST is a separate, non-nested form over the saved revision.
    layout = form_open + "<div class='budget-layout'><div>" + account_section + campaign_section + savebar + "</div>" + summary + "</div>" + form_close + change_section
    dialog = ("<dialog class='budget-review' data-budget-review aria-labelledby='budget-review-title'><p class='budget-eyebrow'>Review / September plan</p>"
              "<h2 id='budget-review-title'>Ready to save this plan?</h2><dl><dt>Account budget</dt><dd data-budget-review-account></dd>"
              "<dt>Dates</dt><dd data-budget-review-period></dd><dt>Campaign allocation</dt><dd data-budget-review-allocated></dd><dt data-budget-review-remaining-label>Unallocated</dt><dd data-budget-review-remaining></dd></dl>"
              "<p class='budget-note'>This saves the plan in September. It does not update budgets or publish campaigns in an ad platform.</p>"
              "<div class='budget-review-actions'><button class='budget-secondary' type='button' data-budget-review-cancel>Keep editing</button>"
              "<button class='budget-primary' type='button' data-budget-review-confirm>Save plan</button></div></dialog>") if editable else ""
    dialog += _differs_dialog(differs if from_google and plan.get("differs") else None)
    # Review T432-5: one refresh button; the notice above carries it when the plan is Google's.
    section_view = (dict(google_budget, refresh_url="") if from_google and isinstance(google_budget, dict)
                    else google_budget)
    return header + _account_budget_section(section_view) + _account_budget_create_section(google_create) + layout + dialog + "<div class='budget-live' role='status' aria-live='polite'></div></div>"


ONLY_OWNER_ADMIN_CHOOSE = "Only an owner or admin can choose which budget to keep."
DIFFERS_LATER = "Nothing changes now. The page keeps saying the two differ until one is chosen."
# Round 435: "Use September Reporting" opens the change form filled from the plan.
DIFFERS_SR_NOTE = ("Opens a change to the Google Ads account budget, filled from your saved plan. You see a preview "
                   "first. Until Google Ads approves the change, the page shows it as waiting.")


def _differs_dialog(choice):
    """Round 406: the dialog when the saved plan and the Google Ads account
    budget differ. It is rendered open, so it shows without JavaScript too;
    budgets.js turns it into a modal. "Decide later" is a dialog form, so it
    closes without JavaScript and sends nothing."""
    if not choice or not choice.get("url"):
        return ""
    cur = str(choice.get("currency") or "")
    saved, google = choice.get("saved") or {}, choice.get("google") or {}

    def row(label, key, money=False):
        a, b = saved.get(key, ""), google.get(key, "")
        if money:
            a, b = _money(a, cur), _money(b, cur)
        same = (_same_amount(saved.get(key), google.get(key)) if money
                else str(saved.get(key, "")) == str(google.get(key, "")))
        mark = "" if same else " class='budget-differs-changed'"
        return f"<tr{mark}><th scope='row'>{_e(label)}</th><td>{_e(a)}</td><td>{_e(b)}</td></tr>"

    # Round 433 (decisions Oct 18 section 4): there is no fit check. Use
    # Google Ads always works and campaign allocations stay as saved; Google
    # Ads stops the campaigns when the account budget runs out.
    use_google = (f"<form method='post' action='{_e(choice['url'])}' class='budget-differs-choice' data-turbo='false'>"
                  f"<input type='hidden' name='revision' value='{_e(choice.get('revision'))}'>"
                  f"<input type='hidden' name='choice' value='{_e(choice.get('digest'))}'>"
                  "<button type='submit' class='budget-primary' data-budget-use-google>Use Google Ads</button>"
                  f"<p class='budget-note'>Your saved plan takes {_e(_money(google.get('amount'), cur))}, "
                  f"{_e(google.get('start', ''))} to {_e(google.get('end', ''))}. Campaign allocations stay as saved; "
                  "Google Ads stops the campaigns when the account budget runs out. "
                  "Nothing is sent to Google Ads.</p></form>")
    if choice.get("sr_url"):
        use_sr = ("<div class='budget-differs-choice'>"
                  f"<a class='budget-secondary' href='{_e(choice['sr_url'])}' data-turbo='false' style='display:inline-block' "
                  "data-budget-use-september>Use September Reporting</a>"
                  f"<p class='budget-note'>{_e(DIFFERS_SR_NOTE)}</p></div>")
    else:
        use_sr = ("<div class='budget-differs-choice'><button type='button' class='budget-secondary' disabled "
                  "data-budget-use-september>Use September Reporting</button>"
                  f"<p class='budget-note' data-budget-use-september-why>{_e(choice.get('sr_words') or '')}</p></div>")
    return ("<dialog class='budget-review budget-differs' data-budget-differs-dialog open aria-labelledby='budget-differs-title'>"
            "<p class='budget-eyebrow'>Account budget</p>"
            "<h2 id='budget-differs-title'>Your plan and Google Ads differ</h2>"
            "<p class='budget-note'>Choose one. Its amount and dates are applied to the other side, so both are the same.</p>"
            "<table class='budget-differs-table'><thead><tr><th scope='col'></th><th scope='col'>Your saved plan</th>"
            "<th scope='col'>Google Ads</th></tr></thead><tbody>"
            + row("Amount", "amount", True) + row("Start", "start") + row("End", "end") +
            "</tbody></table>" + use_google + use_sr +
            "<form method='dialog' class='budget-review-actions'><button type='submit' class='budget-secondary' "
            f"data-budget-differs-later autofocus>Decide later</button></form><p class='budget-note'>{_e(DIFFERS_LATER)}</p></dialog>")


# Decisions Oct 18 section 4: the limit is the plan's full amount; Google
# counts spend against it, so there is no note about lowering it.
SEND_PLAN_NOTE = ("Opens the account budget form below, filled from this saved plan. The limit is the plan's full "
                  "amount. Add the purchase order number, then preview. Saving a plan never sends anything to Google Ads.")


def _send_plan_block(view):
    """Round 408: "Send to Google Ads as an account budget" on a saved plan."""
    if not isinstance(view, dict):
        return ""
    if view.get("url"):
        return ("<div class='budget-send-plan' data-budget-send-plan>"
                f"<a class='budget-secondary' href='{_e(view['url'])}' data-turbo='false' style='display:inline-block;margin-top:16px'>"
                "Send to Google Ads as an account budget</a>"
                f"<p class='budget-note'>{_e(SEND_PLAN_NOTE)}</p></div>")
    if view.get("words"):
        return f"<p class='budget-note' data-budget-send-plan-off>{_e(view['words'])}</p>"
    return ""
