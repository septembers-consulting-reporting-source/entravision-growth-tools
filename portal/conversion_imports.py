"""Send CRM outcomes back to Google Ads and Meta (round 120).

Jefe, Sep 25 2026: "that depends on what the client decides, they can send
back multiple things ... the client would upload booked calls as one, and
another which is closed deals. Also we need to help them by providing
suggestions and ensure that they don't make mistakes ... something should
appear that says warning don't do this because of ... this probably needs
two warning. Don't be strict and limit it needs to be completely custom."
And for sending: "it should just be a pop up if you approve ... then it
sends. Very simple."

So an import is the client's own definition: a name in their words, what
makes a person count (a CRM status they reach, the client's own confirmed
outcome, the observed signup, a paid order), an optional value, and where it
goes (a Google Ads conversion action of type Import from clicks, a Meta
dataset and event name, or both). Nothing about it is fixed by us; the
warnings say what would go wrong and why, and a change to a live import that
would muddle what the platforms already learned takes two confirmations.

Pure: no Flask, no store, no network. conversion_routes.py owns those.

Platform facts this follows (research, Sep 25 2026,
out/r120/research/conversions.md):
  Google  Data Manager events:ingest (UploadClickConversions refuses new
          adopters since June 15 2026). Fast fail: one bad event fails the
          request, so everything is checked here first. transactionId is the
          dedupe and adjustment key; there are no retractions. Clicks must be
          at least 6 hours old and at most 90 days (63 with user data) before
          the conversion, and the conversion after the click. User data only
          when the account accepted the customer data terms and has enhanced
          conversions on. 2,000 events per request.
  Meta    Conversions API /{dataset}/events. action_source system_generated
          and custom_data.event_source crm for CRM stages. event_time at most
          7 days old, and one stale event rejects the whole batch. Server to
          server repeats are NOT dropped by Meta, so our own ledger is the
          dedupe. 1,000 events per request. Purchase needs value and currency.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
import secrets
from collections import Counter

try:
    import customer_match as CM
except ImportError:  # repo layout
    from portal import customer_match as CM
try:
    import meta_params
except ImportError:  # repo layout
    from portal import meta_params

TRIGGERS = ("status", "confirmed", "signup", "order")
VALUE_KINDS = ("none", "fixed", "field", "order")
GOOGLE_MAX = 2000
META_MAX = 1000
GOOGLE_CLICK_DAYS = 90
GOOGLE_CLICK_DAYS_WITH_USER_DATA = 63
GOOGLE_MIN_CLICK_AGE = dt.timedelta(hours=6)
META_MAX_AGE = dt.timedelta(days=7) - dt.timedelta(hours=1)  # an hour of margin: one stale event fails the batch
LEDGER_DAYS = 100

META_STANDARD = ("Lead", "CompleteRegistration", "Contact", "Schedule", "SubmitApplication",
                 "StartTrial", "Subscribe", "Purchase")
META_EVENT_RE = re.compile(r"[A-Za-z][A-Za-z0-9 _]{0,49}")
GOOGLE_CATEGORIES = (
    ("QUALIFIED_LEAD", "Qualified lead"), ("BOOK_APPOINTMENT", "Booked appointment"),
    ("CONVERTED_LEAD", "Converted lead"), ("PURCHASE", "Purchase"), ("IMPORTED_LEAD", "Imported lead"),
    ("SUBMIT_LEAD_FORM", "Submitted lead form"), ("REQUEST_QUOTE", "Requested quote"),
    ("SIGNUP", "Sign up"), ("SUBSCRIBE_PAID", "Paid subscription"), ("OTHER", "Other"))

# Suggestions, never rules: the starting points a person can take or change.
TEMPLATES = {
    "booked_call": {
        "label": "Booked call", "name": "Booked call", "trigger": "status", "value": "none",
        "google_category": "BOOK_APPOINTMENT", "meta_event": "Schedule",
        "why": "Where a seller closes on a call, the booked call is the first moment the lead is real. "
               "Sent as Schedule on Meta, Book appointment on Google."},
    "qualified_lead": {
        "label": "Qualified lead", "name": "Qualified lead", "trigger": "status", "value": "none",
        "google_category": "QUALIFIED_LEAD", "meta_event": "QualifiedLead",
        "why": "The lead passed your own qualification. A custom Meta name keeps it apart from the "
               "site's Lead, so nothing is counted twice."},
    "closed_deal": {
        "label": "Closed deal", "name": "Closed deal", "trigger": "status", "value": "field",
        "google_category": "CONVERTED_LEAD", "meta_event": "Purchase",
        "why": "The outcome the business is paid for. With the deal value, bidding can aim at the "
               "deals worth the most. Meta needs a value and currency for Purchase."},
    "purchase": {
        "label": "Paid order", "name": "Paid order", "trigger": "order", "value": "order",
        "google_category": "PURCHASE", "meta_event": "Purchase",
        "why": "Every paid order with its own value, for stores whose orders arrive in the CRM."},
}


class ImportRefused(ValueError):
    """A reason a person can act on."""


def _now(now=None) -> dt.datetime:
    return now if isinstance(now, dt.datetime) else dt.datetime.now(dt.timezone.utc)


def parse_time(v) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    return t.astimezone(dt.timezone.utc) if t.tzinfo and t.utcoffset() is not None else None


def new_id() -> str:
    return "imp_" + secrets.token_hex(5)


def _digits(v) -> str:
    return re.sub(r"[^0-9]", "", str(v or ""))


# ------------------------------------------------------------------ the model

def clean(raw: dict, *, known_statuses=None, currency_default: str = "USD") -> dict:
    """An import as it is stored, from a form. Raises ImportRefused."""
    name = re.sub(r"\s+", " ", str(raw.get("name") or "")).strip()
    if not 1 <= len(name) <= 80:
        raise ImportRefused("Name this import in the client's words, for example Booked call.")
    kind = str(raw.get("trigger") or "").strip()
    if kind not in TRIGGERS:
        raise ImportRefused("Choose what makes a person count.")
    trigger = {"kind": kind}
    if kind == "status":
        statuses = [str(s).strip() for s in (raw.get("statuses") or []) if str(s).strip()]
        statuses = sorted(dict.fromkeys(s[:60] for s in statuses))
        if not statuses:
            raise ImportRefused("Pick the CRM status or statuses that mean this stage.")
        if known_statuses is not None:
            unknown = [s for s in statuses if s not in set(known_statuses)]
            if unknown and len(unknown) == len(statuses):
                raise ImportRefused("None of those statuses appear in this client's CRM yet.")
        trigger["statuses"] = statuses
    vkind = str(raw.get("value") or "none").strip()
    if vkind not in VALUE_KINDS:
        raise ImportRefused("Choose how the value is set.")
    if vkind == "order" and kind != "order":
        raise ImportRefused("The order's own value only exists when the trigger is a paid order.")
    currency = str(raw.get("currency") or currency_default or "USD").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ImportRefused("Currency is a three letter code such as USD.")
    value = {"kind": vkind}
    if vkind == "fixed":
        try:
            amount = round(float(str(raw.get("amount") or "").replace(",", "")), 2)
        except ValueError:
            raise ImportRefused("Enter the fixed value as a number.") from None
        if not 0 < amount < 10_000_000:
            raise ImportRefused("A fixed value is more than zero.")
        value.update(amount=amount, currency=currency)
    elif vkind == "field":
        field = str(raw.get("value_field") or "").strip()
        if not field or len(field) > 120:
            raise ImportRefused("Name the CRM field that holds the value.")
        value.update(field=field, currency=currency)
    elif vkind == "order":
        value.update(currency=currency)
    google = None
    gid = _digits(raw.get("google_action_id"))
    if gid:
        google = {"action_id": gid, "action_name": str(raw.get("google_action_name") or "").strip()[:120],
                  "customer_id": _digits(raw.get("google_customer_id")),
                  "login_id": _digits(raw.get("google_login_id"))}
        if not google["customer_id"]:
            raise ImportRefused("The Google Ads account for this action is unknown. Reconnect Google Ads first.")
    meta = None
    dataset = _digits(raw.get("meta_dataset_id"))
    event = re.sub(r"\s+", " ", str(raw.get("meta_event") or "")).strip()
    if dataset:
        if not dataset or not 5 <= len(dataset) <= 20:
            raise ImportRefused("Choose the Meta dataset (the pixel) this event goes to.")
        if not META_EVENT_RE.fullmatch(event):
            raise ImportRefused("A Meta event name is up to 50 letters, numbers and spaces, starting with a letter.")
        meta = {"dataset_id": dataset, "event": event}
    msads = _clean_msads(raw)
    if not google and not meta and not msads:
        # Review R291-T5 (round 292): the refusal names Microsoft Ads too.
        raise ImportRefused("Send it somewhere: a Google Ads conversion action, a Meta event, a Microsoft Ads "
                            "goal, or more than one.")
    status = str(raw.get("status") or "live").strip()
    return {"name": name, "trigger": trigger, "value": value, "google": google, "meta": meta, "msads": msads,
            "status": "paused" if status == "paused" else "live"}


# Round 291 (docket M2 slice 10, part 2a): the Microsoft Ads destination.
# Stored, warned about and previewed; nothing sends it (part 2b adds the
# reviewed send). The goal's exact name is Microsoft's ConversionName, so it
# is kept as Microsoft spells it (trimmed at the ends only); the window is
# the goal's own ConversionWindowInMinutes from the read, never typed.
_ASCII_DIGITS = re.compile(r"[0-9]{1,20}")
_INVISIBLE = ("Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp")


def _visible(text: str) -> bool:
    import unicodedata
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in _INVISIBLE or (cat == "Zs" and ch != " "):
            return False
    return True


def _clean_msads(raw: dict):
    gid = str(raw.get("msads_goal_id") or "").strip()
    gname = str(raw.get("msads_goal_name") or "").strip()
    wraw = raw.get("msads_window_minutes")
    if not gid and not gname:
        return None
    if not _ASCII_DIGITS.fullmatch(gid) or int(gid) == 0:
        raise ImportRefused("Choose the Microsoft Ads offline conversion goal from the list.")
    if not 1 <= len(gname) <= MSADS_NAME_MAX or not _visible(gname):
        raise ImportRefused("The Microsoft Ads goal needs its exact name, up to 100 characters, with no hidden "
                            "characters. Read the goals again and choose it from the list.")
    window = None
    if wraw is not None and not (isinstance(wraw, str) and not wraw.strip()):
        w = str(wraw).strip()
        if isinstance(wraw, bool) or not _ASCII_DIGITS.fullmatch(w) or \
                not MSADS_WINDOW_RANGE[0] <= int(w) <= MSADS_WINDOW_RANGE[1]:
            raise ImportRefused("The goal's conversion window is a whole number of minutes from 1 to 129600.")
        window = int(w)
    return {"goal_name": gname, "goal_id": str(int(gid)), "window_minutes": window}


def describe_trigger(trigger: dict, status_names=None) -> str:
    kind = (trigger or {}).get("kind")
    if kind == "status":
        names = status_names or {}
        shown = ", ".join(str(names.get(s, s)) for s in trigger.get("statuses") or [])
        return f"A person first reaches {shown} in the CRM"
    return {"confirmed": "The client's own records confirm the person",
            "signup": "A person submits the signup form (seen by our tag)",
            "order": "An order is paid"}.get(kind, "Not set")


def describe_value(value: dict) -> str:
    kind = (value or {}).get("kind")
    cur = (value or {}).get("currency") or ""
    if kind == "fixed":
        return f"{value.get('amount'):,.2f} {cur} each"
    if kind == "field":
        return f"From the CRM field {value.get('field')} ({cur})"
    if kind == "order":
        return f"The order's own value ({cur})"
    return "No value"


def changes(old: dict | None, new: dict) -> list:
    """What a save changes that the platforms would notice."""
    if not old:
        return []
    out = []
    if (old.get("trigger") or {}) != (new.get("trigger") or {}):
        out.append("trigger")
    og, ng = old.get("google") or {}, new.get("google") or {}
    if og.get("action_id") != ng.get("action_id") or og.get("customer_id") != ng.get("customer_id"):
        out.append("google")
    om, nm = old.get("meta") or {}, new.get("meta") or {}
    if om.get("dataset_id") != nm.get("dataset_id") or om.get("event") != nm.get("event"):
        out.append("meta")
    os_, ns_ = old.get("msads") or {}, new.get("msads") or {}
    if os_.get("goal_id") != ns_.get("goal_id") or os_.get("goal_name") != ns_.get("goal_name"):
        out.append("msads")
    if (old.get("value") or {}) != (new.get("value") or {}):
        out.append("value")
    return out


def _w(level, code, title, why, fix=""):
    return {"level": level, "code": code, "title": title, "why": why, "fix": fix}


def warnings(new: dict, *, old: dict | None = None, others=(), actions=None, sent_before: bool = False,
             volume: int | None = None, now=None, msads_goals=None) -> list:
    """What would go wrong, and why. Levels: block (it would fail, so it is
    not saved), confirm (it would work and do damage, so it takes two
    confirmations), note (worth knowing). Never a rule about what the client
    may count: that is theirs."""
    now = _now(now)
    out = []
    live_before = bool(old) and old.get("status") == "live" and sent_before
    moved = changes(old, new)
    name = new.get("name") or "this import"
    others = [o for o in others if o.get("id") != (old or {}).get("id")]
    # -- switching a live import (Jefe's example): two warnings.
    if live_before and "trigger" in moved:
        out.append(_w("confirm", "switch_trigger_live", f"{name} is live and this changes what counts",
                      "Google and Meta have already learned from every conversion sent under this name. Changing "
                      "what makes a person count mixes two meanings into one action, and bidding trusts the mix "
                      "for weeks: the numbers before and after the change stop being comparable.",
                      "Make a new import for the new definition and pause this one, so each keeps one meaning."))
    if live_before and ("google" in moved or "meta" in moved or "msads" in moved):
        out.append(_w("confirm", "switch_destination_live", f"{name} is live and this moves where it goes",
                      "Conversions already sent stay where they landed. Moving this import splits one stage "
                      "across two destinations, so each one looks like it lost part of its volume, and anything "
                      "bidding on the old one loses its signal at once.",
                      "Pause this import and make a new one for the new destination instead."))
    # -- two imports, one stage, or one destination
    for o in others:
        same_trigger = (o.get("trigger") or {}) == (new.get("trigger") or {})
        if same_trigger:
            out.append(_w("confirm", "same_trigger", f"{o.get('name')} already sends this stage",
                          f"{o.get('name')} counts exactly the same people at the same moment. Two imports on "
                          "one stage send every person twice under two names, which reads as twice the results.",
                          f"Change which statuses count, or pause {o.get('name')}."))
        elif new["trigger"].get("kind") == "status" and (o.get("trigger") or {}).get("kind") == "status":
            overlap = set(new["trigger"].get("statuses") or ()) & set(o["trigger"].get("statuses") or ())
            if overlap and old and (old.get("trigger") or {}) != (new.get("trigger") or {}):
                out.append(_w("confirm", "swapped_stage", f"This takes a status {o.get('name')} already counts",
                              f"{', '.join(sorted(overlap))} already makes a person count for {o.get('name')}. "
                              "If the two imports were switched by accident, people start arriving under the "
                              "wrong name and both actions lose their meaning.",
                              "Check each import still names its own statuses before saving."))
        og, ng = o.get("google") or {}, new.get("google") or {}
        if ng.get("action_id") and og.get("action_id") == ng.get("action_id"):
            out.append(_w("confirm", "same_google_action", f"{o.get('name')} already sends to this Google action",
                          "Two stages on one conversion action are counted as one thing, so a person who books "
                          "and then buys counts twice and the action stops meaning either stage.",
                          "Give each stage its own conversion action."))
        om, nm = o.get("meta") or {}, new.get("meta") or {}
        if nm.get("event") and om.get("dataset_id") == nm.get("dataset_id") and om.get("event") == nm.get("event"):
            out.append(_w("confirm", "same_meta_event", f"{o.get('name')} already sends {nm.get('event')} to this dataset",
                          "Meta does not drop a repeat sent from a server, so one person reaching both stages "
                          "counts twice under the same event.", "Use a different event name for each stage."))
        ms_key = msads_destination(new)
        if ms_key and ms_key in destination_ids(o):
            out.append(_w("confirm", "same_msads_goal", f"{o.get('name')} already sends to this Microsoft Ads goal",
                          "Two stages on one goal are counted as one thing, so a person who books and then buys "
                          "counts twice and the goal stops meaning either stage.",
                          "Give each stage its own offline conversion goal in Microsoft Advertising."))
    # -- the Google action itself
    g = new.get("google") or {}
    if g.get("action_id") and actions is not None:
        act = next((a for a in actions if str(a.get("id")) == g["action_id"]), None)
        if act is None:
            out.append(_w("block", "google_action_missing", "That conversion action is not in the account",
                          "Google refuses conversions for an action it cannot find, and it refuses the whole "
                          "request with them.", "Choose an action from the list, or create one here."))
        else:
            if str(act.get("type") or "") != "UPLOAD_CLICKS":
                out.append(_w("block", "google_action_type", f"{act.get('name')} is not an import action",
                              f"Its type is {act.get('type') or 'unknown'}. Google only accepts sent conversions on "
                              "an action whose source is Import from clicks, and refuses the whole request otherwise.",
                              "Choose an Import from clicks action, or create one here."))
            if str(act.get("status") or "") not in ("ENABLED", ""):
                out.append(_w("block", "google_action_disabled", f"{act.get('name')} is not enabled",
                              "A removed or hidden action records nothing.", "Choose an enabled action."))
            if act.get("primary_for_goal") and (act.get("created_here_at") and
                                                (now - (parse_time(act["created_here_at"]) or now)).days < 21):
                out.append(_w("note", "primary_new_action", "A new action is set to primary",
                              "Google advises keeping a new import action secondary for its first two to three weeks, "
                              "so bidding does not chase a signal that has not filled in yet.",
                              "Set it to secondary in Google Ads, then primary once it has a few weeks of data."))
            prim = [o for o in others if (o.get("google") or {}).get("action_id")]
            if act.get("primary_for_goal"):
                for o in prim:
                    oa = next((a for a in actions if str(a.get("id")) == o["google"]["action_id"]), None)
                    if oa and oa.get("primary_for_goal") and oa.get("category") == act.get("category"):
                        out.append(_w("note", "both_primary", f"{o.get('name')} is primary for the same goal",
                                      "When both stages are primary for one goal, a person who reaches both counts "
                                      "twice in bidding.", "Keep the deeper stage primary and the earlier one secondary."))
    # -- the Microsoft Ads goal (round 291): only facts from the read; an
    # unread goal list (None) says nothing rather than guess.
    out += _msads_goal_warnings(new, msads_goals)
    # -- the Meta event
    m = new.get("meta") or {}
    if m.get("event") == "Purchase" and (new.get("value") or {}).get("kind") == "none":
        out.append(_w("block", "meta_purchase_value", "Meta needs a value for Purchase",
                      "Meta refuses Purchase events without a value and a currency.",
                      "Set a value, or use another event name such as ClosedDeal."))
    if m.get("event") == "Lead":
        out.append(_w("note", "meta_lead_twice", "The site may already send Lead",
                      "If the site's pixel fires Lead on the form, a Lead from the CRM counts the same person twice.",
                      "Use a name for the CRM stage, such as QualifiedLead."))
    if m.get("event") and m["event"] not in META_STANDARD:
        out.append(_w("note", "meta_custom_event", f"{m['event']} is a custom event",
                      "Meta records a custom event and reports on it, but to optimize a campaign for it Meta needs "
                      "a custom conversion made from it in Events Manager.",
                      "Create the custom conversion in Events Manager once the first events arrive."))
    if m.get("event") and new["trigger"].get("kind") in ("confirmed", "order", "status"):
        out.append(_w("note", "meta_seven_days", "Meta only takes the last 7 days",
                      "Meta refuses an event more than 7 days old. A stage reached today is sent; one reached "
                      "eight days ago never is. Send at least weekly so nothing ages out.", ""))
    # -- value
    v = new.get("value") or {}
    if v.get("kind") == "none" and new["trigger"].get("kind") == "order":
        out.append(_w("note", "order_without_value", "Orders sent without their value",
                      "Bidding can only aim at the most valuable orders when each carries its value.",
                      "Choose The order's own value."))
    if volume is not None and 0 <= volume < 15:
        out.append(_w("note", "low_volume", f"About {volume} a month so far",
                      "Fewer than about 15 a month is too few for bidding to learn from. It still makes the "
                      "reports true, and it adds up.", ""))
    order = {"block": 0, "confirm": 1, "note": 2}
    return sorted(out, key=lambda w: order[w["level"]])


MSADS_GOAL_TOO_NEW = 5615


def msads_destination(imp: dict) -> str:
    """`msads:<goal id>` for an import that sends to a Microsoft Ads goal,
    else "". The identity of that one destination: two imports with the same
    one send the same people into one goal."""
    gid = str(((imp or {}).get("msads") or {}).get("goal_id") or "").strip()
    return f"msads:{gid}" if _ASCII_DIGITS.fullmatch(gid) and int(gid) else ""


MSADS_OFFLINE_TYPES = ("OfflineConversion", "OfflineConversionGoal")


def _msads_goal_warnings(new: dict, goals) -> list:
    ms = new.get("msads") or {}
    if not ms.get("goal_id") or goals is None:
        return []
    goal = next((g for g in goals if isinstance(g, dict) and str(g.get("Id") or "").strip() == ms["goal_id"]), None)
    if goal is None:
        return [_w("block", "msads_goal_missing", "That goal is not in the Microsoft Ads account",
                   "Microsoft refuses a conversion whose goal it cannot find.",
                   "Choose an offline conversion goal from the list.")]
    out = []
    label = str(goal.get("Name") or ms.get("goal_name") or "That goal")
    kind = goal.get("Type")
    # Round 291 (lead, R285-T1's rule): the live read's spelling of the type
    # is not yet seen, so both "OfflineConversion" and "OfflineConversionGoal" count.
    if kind is not None and str(kind) not in MSADS_OFFLINE_TYPES:
        out.append(_w("block", "msads_goal_type", f"{label} is not an offline conversion goal",
                      "Microsoft only accepts sent conversions on an offline conversion goal, and refuses them "
                      "otherwise.",
                      "Choose an offline conversion goal, or create one in Microsoft Advertising."))
    # Review R291-T2: a deleted goal takes nothing, whatever the form offered.
    if str(goal.get("Status") or "") == "Deleted":
        out.append(_w("block", "msads_goal_deleted", f"{label} is deleted in Microsoft Ads",
                      "Microsoft refuses a conversion sent to a deleted goal.",
                      "Choose an offline conversion goal that is still in the account."))
    scope = goal.get("Scope")
    if scope is not None and str(scope) == "Customer":
        out.append(_w("confirm", "msads_goal_shared", f"{label} is shared from the manager account",
                      "A goal shared from the manager account counts for every account under it, so conversions sent "
                      "here show up in the other accounts' reports and bidding too.",
                      "Make an offline conversion goal in this account itself and send to that one."))
    codes = goal.get("codes")
    if isinstance(codes, (list, tuple, set)) and MSADS_GOAL_TOO_NEW in {c for c in codes if not isinstance(c, bool)}:
        out.append(_w("note", "msads_goal_too_new", f"Microsoft says {label} is under two hours old",
                      "Microsoft takes conversions for a new offline goal only two hours after it is made. Anything "
                      "sent before then is refused.", "Wait two hours after making the goal before the first send."))
    return out


def confirm_token(ws: list) -> str:
    """Binds a confirmation to the exact warnings a person saw: if the
    warnings change between the page and the save, they are shown again."""
    codes = sorted(w["code"] for w in ws if w["level"] == "confirm")
    return hashlib.sha256("|".join(codes).encode()).hexdigest()[:16] if codes else ""


# ------------------------------------------------------------------ eligibility

def key_for(slug: str, import_id: str, lead_id: str, order_id: str = "") -> str:
    """The transactionId and event_id: stable per import and person (or
    order), no personal data in it, the same for Google and Meta."""
    raw = "|".join((slug, import_id, str(lead_id or ""), str(order_id or "")))
    return "sr-" + hashlib.sha256(raw.encode()).hexdigest()[:24]


def _clicks(event: dict, kinds) -> list:
    out = []
    for col in ("signup_touch", "last_touch", "first_touch"):
        t = event.get(col) or {}
        if not isinstance(t, dict) or t.get("click_kind") not in kinds:
            continue
        cid = str(t.get("click_id") or "").strip()
        at = parse_time(t.get("at"))
        if cid and at and re.fullmatch(r"[A-Za-z0-9._~%-]{1,2048}", cid):
            out.append((at, t.get("click_kind"), cid))
    out += landing_clicks(event, kinds)
    # Newest first; at the same moment a gclid before a gbraid before a
    # wbraid (review R662-T1), then the id, so the pick never depends on how
    # two ids happen to sort.
    return sorted(set(out), key=lambda c: (c[0], _KIND_RANK.get(c[1], 0), c[2]), reverse=True)


_KIND_RANK = {"gclid": 3, "gbraid": 2, "wbraid": 1}


def landing_clicks(event: dict, kinds) -> list:
    """The clicks of the kinds asked for that the last touch's landing
    carried beside its kept click, as (time, kind, id). Shared by the sends
    (_clicks) and the CSV export (crm_ui._eligible_click, round 712).

    Round 662 (circles audit Oct 31, rank 3): a touch keeps ONE click
    (fbclid first), so a landing with fbclid and gclid kept only fbclid.
    Every id that landing carried is in last_click_ids (round 525). The
    collector moves last_touch on every marketing touch but last_click_ids
    only on a touch with a click (review R662-B1, R662-S1), so the ids are
    the last touch's own only when its kept click is among them; then each
    counts as its own click at the last touch's time. Otherwise they belong
    to an older touch whose time we do not have, and none is used. Anything
    that is not a struct (an old row, NULL, a malformed value) gives none."""
    ids = event.get("last_click_ids")
    lt = event.get("last_touch") or {}
    if not isinstance(ids, dict) or not isinstance(lt, dict):
        return []
    at = parse_time(lt.get("at"))
    kept = lt.get("click_kind")
    kept_id = str(lt.get("click_id") or "").strip()   # review R712-N2: blank is no click
    own = at and isinstance(kept, str) and kept and kept_id \
        and str(ids.get(kept) or "").strip() == kept_id
    out = []
    if own:
        for kind in kinds:
            cid = str(ids.get(kind) or "").strip()
            if cid and re.fullmatch(r"[A-Za-z0-9._~%-]{1,2048}", cid):
                out.append((at, kind, cid))
    return out


# Round 662: Meta's browser cookies as the tag stored them (collector/app.py
# _fb_cookie: fb.<subdomain index>.<ms or s>.<value>). The tag drops a
# declined visitor's; a person whose consent is now False sends neither.
# Each cookie carries its own creation time, and _fbp is the browser's
# lasting id, so they are used even when they came with an earlier touch
# than the last one (that touch was earlier still than the stage).
_FB_COOKIE = re.compile(r"^fb\.[0-9]\.[0-9]{10,13}\.[A-Za-z0-9_-]{1,220}(\.[A-Za-z0-9_-]{1,16})?$")


def _meta_cookies(event: dict, consent) -> dict:
    ids = event.get("last_click_ids")
    if consent is False or not isinstance(ids, dict):
        return {}
    out = {}
    for k in ("fbp", "fbc"):
        v = str(ids.get(k) or "").strip()
        if v and len(v) <= 255 and _FB_COOKIE.match(v):
            out[k] = v
    return out


def _value_of(event: dict, value: dict):
    kind = (value or {}).get("kind")
    if kind == "fixed":
        return value.get("amount"), value.get("currency")
    if kind == "order":
        minor = event.get("value_minor")
        cur = event.get("currency") or value.get("currency")
        if minor is None:
            return None, cur
        return round(int(minor) / 100, 2), cur
    if kind == "field":
        raw = (event.get("fields") or {}).get(value.get("field"))
        try:
            amount = round(float(str(raw).replace(",", "").replace("$", "").strip()), 2)
        except (TypeError, ValueError):
            return None, value.get("currency")
        return (amount if math.isfinite(amount) and amount > 0 else None), value.get("currency")
    return None, None


def _meta_user(event: dict, consent) -> dict:
    out = {}
    if consent is True:
        email = str(event.get("email") or "").strip().lower()
        if email and CM.EMAIL_RE.fullmatch(email):
            out["em"] = [hashlib.sha256(email.encode()).hexdigest()]
        phone = CM.normalize_phone(event.get("phone"))
        if phone:
            out["ph"] = [hashlib.sha256(phone.lstrip("+").encode()).hexdigest()]
    return out


def eligibility(slug: str, imp: dict, events, *, now=None, sent_google=(), sent_meta=(), held_meta=(),
                google_user_data: bool = False, per_key: dict | None = None) -> dict:
    """Who can be sent now, per platform, and why everyone else cannot.
    Every exclusion is counted; nothing downstream reports a number this did
    not produce. held_meta (round 123): sent to Meta, which never answered;
    held back, because Meta keeps a repeat and would count it twice.

    Round 124 (Codex's full circle build, L27): with `per_key` (a dict),
    each business action's own state per destination is written into it,
    {key: {"at": stage time, "google": state, "meta": state}}, where state is
    "sent", "held", "ready" or the reason it cannot go. Keys only: opaque
    hashes, never a person's details or a click id."""
    now = _now(now)
    marks = per_key if per_key is not None else {}

    def mark(key, stage, platform, state):
        if per_key is None:
            return
        row = marks.setdefault(key, {"at": stage.isoformat() if stage else "", "google": None, "meta": None})
        row[platform] = state
    sent_google, sent_meta, held_meta = set(sent_google), set(sent_meta), set(held_meta)
    g_ready, m_ready = [], []
    g_skip, m_skip = Counter(), Counter()
    seen = set()
    for e in events or []:
        lead = str(e.get("lead_id") or "")
        order = str(e.get("order_id") or "") if imp["trigger"]["kind"] == "order" else ""
        stage = parse_time(e.get("stage_at"))
        if not lead or not stage:
            g_skip["unreadable_record"] += 1
            m_skip["unreadable_record"] += 1
            continue
        key = key_for(slug, imp["id"], lead, order)
        if key in seen:
            continue
        seen.add(key)
        if per_key is not None and imp["trigger"]["kind"] == "signup":
            # Round 137 (L27, browser lane): whether our tag saw this same
            # signup in the browser. Only a signup is the same action the tag
            # observes; a later stage is a different action.
            browser = ("declined_consent" if e.get("consent") is False else
                       "observed" if (e.get("signup_event_id") or e.get("signup_observed_at")) else "not_observed")
            marks.setdefault(key, {"at": stage.isoformat(), "google": None, "meta": None})["browser"] = browser
        if stage > now:
            g_skip["stage_in_future"] += 1
            m_skip["stage_in_future"] += 1
            continue
        consent = e.get("consent")
        if consent is False:
            g_skip["declined_consent"] += 1
            m_skip["declined_consent"] += 1
            for plat in ("google", "meta"):
                if imp.get(plat):
                    mark(key, stage, plat, "declined_consent")
            continue
        amount, currency = _value_of(e, imp.get("value") or {})
        if (imp.get("value") or {}).get("kind") in ("field", "order") and amount is None:
            g_skip["no_value"] += 1
            m_skip["no_value"] += 1
            for plat in ("google", "meta"):
                if imp.get(plat):
                    mark(key, stage, plat, "no_value")
            continue
        if imp.get("google"):
            if key in sent_google:
                g_skip["already_sent"] += 1
                mark(key, stage, "google", "sent")
            else:
                user = []
                if consent is True and google_user_data:
                    user = [i for i in CM.identifiers_for({"email": e.get("email"), "phone": e.get("phone")})
                            if "emailAddress" in i or "phoneNumber" in i]
                pick, why = None, ""
                for at, kind, cid in _clicks(e, ("gclid", "gbraid", "wbraid")):
                    if at > stage:
                        why = why or "click_after_stage"
                        continue
                    if stage - at > dt.timedelta(days=GOOGLE_CLICK_DAYS):
                        why = why or "click_too_old"
                        continue
                    if now - at < GOOGLE_MIN_CLICK_AGE:
                        why = "click_too_recent"
                        continue
                    pick = (at, kind, cid)
                    break
                if pick and user and stage - pick[0] > dt.timedelta(days=GOOGLE_CLICK_DAYS_WITH_USER_DATA):
                    # Google keeps a click with user data for 63 days, not 90:
                    # an older click goes alone rather than not at all.
                    user = []
                if why == "click_too_recent" and not pick:
                    user = []  # wait for the click rather than send without it
                if pick or user:
                    g_ready.append({"key": key, "lead_id": lead, "stage_at": stage.isoformat(),
                                    "click": {"kind": pick[1], "id": pick[2]} if pick else None,
                                    "user": user, "consent": consent, "value": amount, "currency": currency})
                    mark(key, stage, "google", "ready")
                else:
                    g_skip[why or "no_google_click"] += 1
                    mark(key, stage, "google", why or "no_google_click")
        if imp.get("meta"):
            if key in sent_meta:
                m_skip["already_sent"] += 1
                mark(key, stage, "meta", "sent")
            elif key in held_meta:
                m_skip["outcome_unknown"] += 1
                mark(key, stage, "meta", "held")
            elif now - stage > META_MAX_AGE:
                m_skip["older_than_7_days"] += 1
                # For the same action evidence (per_key): an action Meta could
                # have taken when it happened, and never got, is a delivery
                # that expired; one with nothing to match on never was one.
                if per_key is not None:
                    lt_at = parse_time((e.get("last_touch") or {}).get("at")) \
                        if isinstance(e.get("last_touch"), dict) else None
                    had = _meta_user(e, consent) or next((1 for at, _k, _c in _clicks(e, ("fbclid",)) if at <= stage),
                                                         None) or (lt_at and lt_at <= stage
                                                                   and _meta_cookies(e, consent))   # round 662
                    mark(key, stage, "meta", "expired" if had else "older_than_7_days")
            elif imp["meta"].get("event") == "Purchase" and amount is None:
                m_skip["purchase_needs_value"] += 1
                mark(key, stage, "meta", "purchase_needs_value")
            else:
                user = _meta_user(e, consent)
                # Round 348: Meta's parameter builder, with the click's own time.
                # The newest click before the stage that Meta can read; a newer
                # unreadable one never hides an older good one.
                fb = [(at, cid) for at, _k, cid in _clicks(e, ("fbclid",)) if at <= stage]
                fbc = next((v for v in (meta_params.fbc_from_click(cid, at) for at, cid in fb) if v), None)
                # Round 662: the browser's own _fbp, and its _fbc when no click
                # built one, from the last touch (only when it came before the stage).
                lt_at = parse_time((e.get("last_touch") or {}).get("at")) if isinstance(e.get("last_touch"), dict) else None
                cookies = _meta_cookies(e, consent) if lt_at and lt_at <= stage else {}
                fbc = fbc or cookies.get("fbc")
                if fbc:
                    user["fbc"] = fbc
                if cookies.get("fbp"):
                    user["fbp"] = cookies["fbp"]
                if not user:
                    why_m = ("meta_click_unreadable" if fb else "no_consent_and_no_meta_click") if consent is not True \
                        else "no_meta_match_key"
                    m_skip[why_m] += 1
                    mark(key, stage, "meta", why_m)
                else:
                    m_ready.append({"key": key, "lead_id": lead, "stage_at": stage.isoformat(), "user": user,
                                    "value": amount, "currency": currency})
                    mark(key, stage, "meta", "ready")
    return {"google": {"ready": g_ready, "skipped": dict(g_skip)} if imp.get("google") else None,
            "meta": {"ready": m_ready, "skipped": dict(m_skip)} if imp.get("meta") else None,
            "considered": len(seen)}


REASONS = {
    "unreadable_record": "The record has no person or no stage time",
    "stage_in_future": "The stage time is in the future",
    "declined_consent": "The person declined consent, so nothing about them is sent",
    "no_value": "No value could be read for them",
    "already_sent": "Already sent",
    "outcome_unknown": "Sent before, but Meta gave no clear answer, so they are held back rather than risk counting them twice",
    "no_google_click": "No Google ad click on record, and no consented email or phone to match on",
    "click_after_stage": "The only Google click came after the stage",
    "click_too_old": "The Google click is older than Google accepts",
    "click_too_recent": "The Google click is under 6 hours old; it becomes sendable later",
    "older_than_7_days": "Reached more than 7 days ago; Meta refuses anything older",
    "purchase_needs_value": "Purchase on Meta needs a value",
    "no_consent_and_no_meta_click": "No consent record for contact details, and no Meta ad click",
    "meta_click_unreadable": "No consent record for contact details, and the Meta ad click id is not one Meta can read",
    "no_meta_match_key": "No email, phone or Meta click to match on",
    # Round 288 (dormant): Microsoft.
    "ms_no_click": "No Microsoft ad click on record",
    "ms_click_after_stage": "The only Microsoft click came at or after the stage",
    "ms_click_outside_window": "The Microsoft click is older than the goal's conversion window",
    "ms_older_than_90_days": "Reached 89 or more days ago; Microsoft refuses anything over 90 days old",
    "ms_same_click_and_second": "Another conversion on the same Microsoft click in the same second; Microsoft keeps only one",
}


# ------------------------------------------------------------------ payloads

def google_body(items: list, imp: dict, *, validate_only: bool = False) -> dict:
    g = imp["google"]
    dest = {"reference": "d0",
            "operatingAccount": {"accountType": "GOOGLE_ADS", "accountId": g["customer_id"]},
            "productDestinationId": g["action_id"]}
    if g.get("login_id") and g["login_id"] != g["customer_id"]:
        dest["loginAccount"] = {"accountType": "GOOGLE_ADS", "accountId": g["login_id"]}
    events, any_user = [], False
    for it in items[:GOOGLE_MAX]:
        ev = {"destinationReferences": ["d0"], "eventTimestamp": it["stage_at"], "eventSource": "WEB",
              "transactionId": it["key"]}
        if it.get("click"):
            ev["adIdentifiers"] = {it["click"]["kind"]: it["click"]["id"]}
        if it.get("user"):
            ev["userData"] = {"userIdentifiers": it["user"]}
            any_user = True
        if it.get("consent") is True:
            ev["consent"] = {"adUserData": "CONSENT_GRANTED"}
        if it.get("value") is not None:
            ev["conversionValue"] = float(it["value"])
            ev["currency"] = it.get("currency") or "USD"
        events.append(ev)
    body = {"destinations": [dest], "events": events, "validateOnly": bool(validate_only)}
    if any_user:
        body["encoding"] = "HEX"
    return body


def meta_body(items: list, imp: dict, *, source_name: str = "Entravision growth tools", test_code: str = "") -> dict:
    data = []
    for it in items[:META_MAX]:
        stage = parse_time(it["stage_at"])
        ev = {"event_name": imp["meta"]["event"], "event_time": int(stage.timestamp()),
              "action_source": "system_generated", "event_id": it["key"], "user_data": dict(it["user"]),
              "custom_data": {"event_source": "crm", "lead_event_source": source_name[:100]}}
        if it.get("value") is not None:
            ev["custom_data"].update(value=float(it["value"]), currency=it.get("currency") or "USD")
        data.append(ev)
    body = {"data": data}
    if test_code:
        body["test_event_code"] = str(test_code)[:40]
    return body


def bad_event_indexes(error_body) -> list:
    """Data Manager fails fast; its BadRequest names each bad event as
    events[i]. Those are dropped and the rest resent once."""
    out = set()
    try:
        for d in ((error_body or {}).get("error") or {}).get("details") or []:
            for fv in d.get("fieldViolations") or []:
                m = re.match(r"events\[(\d+)\]", str(fv.get("field") or ""))
                if m:
                    out.add(int(m.group(1)))
    except AttributeError:
        return []
    return sorted(out)


def error_text(error_body, status=None) -> str:
    """The platform's own words, never a payload (the payload is people)."""
    try:
        err = (error_body or {}).get("error") or {}
        msg = str(err.get("message") or err.get("status") or "")[:300]
        reasons = []
        for d in err.get("details") or []:
            if d.get("reason"):
                reasons.append(str(d["reason"]))
            for fv in d.get("fieldViolations") or []:
                if fv.get("reason"):
                    reasons.append(str(fv["reason"]))
        tail = f" ({', '.join(sorted(set(reasons))[:4])})" if reasons else ""
        return (msg + tail).strip() or (f"HTTP {status}" if status else "No reason was given")
    except AttributeError:
        return f"HTTP {status}" if status else "No reason was given"


# ------------------------------------------------------------------ Microsoft (round 288, dormant)
# Docket M2 slice 10, part 1: the Microsoft Ads offline conversion payload,
# pure and dormant (nothing sends it yet; part 2 adds the reviewed send).
# Microsoft's rules (ApplyOfflineConversions and OfflineConversion, read Oct
# 12 2026, learn.microsoft.com campaign-management-service, bingads-13):
#   POST .../CampaignManagement/v13/OfflineConversions/Apply, at most 1,000
#   per call; ConversionName must match an existing offline goal's name;
#   ConversionTime is UTC, within the last 90 days, after the click and
#   inside the goal's ConversionWindowInMinutes (default 43200, 1 to
#   129600); the same click id and ConversionTime is kept once, so the time
#   sent for a person never changes between sends (the stage time is fixed);
#   PartialErrors name each failed item by its zero based Index; 5612 is
#   Microsoft's own failure and may be retried. A goal takes uploads two
#   hours after it is created (5615). Hashed email and phone are left out:
#   Microsoft does not say how either is normalized before hashing.
MSADS_MAX = 1000
MSADS_DAYS = 90
# Review R288-T2: a day of margin, so a person ready today is still inside
# Microsoft's 90 days when the send happens.
MSADS_DAYS_SAFE = 89
MSADS_WINDOW_DEFAULT = 43200
MSADS_WINDOW_RANGE = (1, 129600)
MSADS_RETRYABLE = {5612}
MSADS_NAME_MAX = 100


def msads_window(imp: dict) -> dt.timedelta:
    """The goal's conversion window as the import records it, else
    Microsoft's default; a value outside Microsoft's range is the default."""
    raw = ((imp or {}).get("msads") or {}).get("window_minutes")
    try:
        if isinstance(raw, bool):   # review R288-T4: True is not a minute
            raise TypeError
        m = int(raw)
    except (TypeError, ValueError):
        m = MSADS_WINDOW_DEFAULT
    if not MSADS_WINDOW_RANGE[0] <= m <= MSADS_WINDOW_RANGE[1]:
        m = MSADS_WINDOW_DEFAULT
    return dt.timedelta(minutes=m)


def msads_eligibility(slug: str, imp: dict, events, *, now=None, sent_msads=()) -> dict:
    """Who can be sent to Microsoft now and why everyone else cannot, the
    way eligibility() does it for Google and Meta: every exclusion counted.
    Only a Microsoft click (msclkid) matches; the stage time is the
    ConversionTime."""
    now = _now(now)
    if not (imp or {}).get("msads"):
        return {"ready": [], "skipped": {}, "considered": 0}
    window = msads_window(imp)
    sent = set(sent_msads)
    ready, skip, seen, pairs = [], Counter(), set(), set()
    for e in events or []:
        lead = str(e.get("lead_id") or "")
        order = str(e.get("order_id") or "") if imp["trigger"]["kind"] == "order" else ""
        stage = parse_time(e.get("stage_at"))
        if not lead or not stage:
            skip["unreadable_record"] += 1
            continue
        key = key_for(slug, imp["id"], lead, order)
        if key in seen:
            continue
        seen.add(key)
        if stage > now:
            skip["stage_in_future"] += 1
            continue
        if e.get("consent") is False:
            skip["declined_consent"] += 1
            continue
        amount, currency = _value_of(e, imp.get("value") or {})
        if (imp.get("value") or {}).get("kind") in ("field", "order") and amount is None:
            skip["no_value"] += 1
            continue
        if key in sent:
            skip["already_sent"] += 1
            continue
        if now - stage > dt.timedelta(days=MSADS_DAYS_SAFE):
            skip["ms_older_than_90_days"] += 1
            continue
        pick, why = None, ""
        for at, _kind, cid in _clicks(e, ("msclkid",)):
            # Review R288-T3: the time sent is in whole seconds, so the click
            # must be at least a second before the stage.
            if stage - at < dt.timedelta(seconds=1):
                why = why or "ms_click_after_stage"
                continue
            if stage - at > window:
                why = why or "ms_click_outside_window"
                continue
            pick = (at, cid)
            break
        if not pick:
            skip[why or "ms_no_click"] += 1
            continue
        # Review R288-T3: Microsoft keeps one conversion per click id and
        # second; a second one would read as sent and never count.
        pair = (pick[1], stage.replace(microsecond=0))
        if pair in pairs:
            skip["ms_same_click_and_second"] += 1
            continue
        pairs.add(pair)
        ready.append({"key": key, "lead_id": lead, "stage_at": stage.isoformat(), "click_id": pick[1],
                      "value": amount, "currency": currency})
    return {"ready": ready, "skipped": dict(skip), "considered": len(seen)}


def _ms_time(v) -> str:
    t = parse_time(v)
    if t is None:
        raise ImportRefused("a conversion time could not be read")
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def msads_body(items: list, imp: dict) -> dict:
    """The ApplyOfflineConversions body for at most MSADS_MAX ready items.
    Only Microsoft's own fields; never a person's details."""
    name = str(((imp or {}).get("msads") or {}).get("goal_name") or "").strip()
    if not name or len(name) > MSADS_NAME_MAX:
        raise ImportRefused("the Microsoft offline goal needs its exact name, at most 100 characters")
    if len(items or []) > MSADS_MAX:
        raise ImportRefused(f"Microsoft takes at most {MSADS_MAX} conversions per call")
    out = []
    for it in items or []:
        cid = str(it.get("click_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9._~%-]{1,2048}", cid):
            raise ImportRefused("a Microsoft click id is not readable")
        c = {"ConversionName": name, "ConversionTime": _ms_time(it.get("stage_at")), "MicrosoftClickId": cid}
        if it.get("value") is not None and it.get("currency"):
            # Review R288-S2: a value goes only with its own currency; with
            # none, both are left out and Microsoft uses the goal's revenue.
            cur = str(it.get("currency")).strip().upper()
            if not re.fullmatch(r"[A-Z]{3}", cur):
                raise ImportRefused("a currency is not a three letter code")
            c["ConversionValue"] = float(it["value"])
            c["ConversionCurrencyCode"] = cur
        out.append(c)
    return {"OfflineConversions": out}


def msads_partial_errors(answer, sent: int) -> dict:
    """{index: {"code", "name", "retry"}} from Microsoft's PartialErrors, by
    Index (not by their order); {} only when Microsoft answered with
    PartialErrors empty or null. Anything else (no PartialErrors, an
    operation error, an index outside what was sent, repeated or not a
    whole number) is unreadable (None), so nothing is marked sent on a
    guess (review R288-S1, R288-T1)."""
    if not isinstance(answer, dict) or "PartialErrors" not in answer \
            or answer.get("OperationErrors") or answer.get("Errors"):
        return None
    errs = answer["PartialErrors"]
    if errs is None:
        return {}
    if not isinstance(errs, list):
        return None
    out = {}
    for e in errs:
        if not isinstance(e, dict):
            return None
        raw = e.get("Index")
        if isinstance(raw, bool) or not (isinstance(raw, int) or (isinstance(raw, str) and raw.isdigit())):
            return None
        i = int(raw)
        if not 0 <= i < sent or i in out:
            return None
        try:
            code = int(e.get("Code"))
        except (TypeError, ValueError):
            code = None
        out[i] = {"code": code, "name": str(e.get("ErrorCode") or "")[:80], "retry": code in MSADS_RETRYABLE}
    return out


# Round 292 (docket M2 slice 10, part 2b): the reviewed send. How one
# Microsoft answer, or its absence, settles a batch. Pure.
MSADS_HOLD = dt.timedelta(hours=2)
MSADS_APPLY_PATH = "/OfflineConversions/Apply"


def msads_settle(answer, batch: list) -> dict | None:
    """What one ApplyOfflineConversions answer means for the batch sent, by
    msads_partial_errors: {"sent": [items], "refused": [(item, name)],
    "retry": [(item, name)] (5612, Microsoft's own failure), "too_new": bool
    (5615)}.
    None when the answer cannot be read: then nobody in it is marked sent."""
    errs = msads_partial_errors(answer, len(batch or []))
    if errs is None:
        return None
    out = {"sent": [], "refused": [], "retry": [], "too_new": False}
    for k, it in enumerate(batch):
        e = errs.get(k)
        if e is None:
            out["sent"].append(it)
        elif e["code"] == MSADS_GOAL_TOO_NEW:
            out["too_new"] = True
            out["refused"].append((it, e["name"] or "5615"))
        elif e["retry"]:
            out["retry"].append((it, e["name"] or str(e["code"])))
        else:
            out["refused"].append((it, e["name"] or (str(e["code"]) if e["code"] is not None else "refused")))
    return out


def msads_failure(exc) -> str:
    """"refused" when a failed call certainly changed nothing (Microsoft
    refused it with a 4xx other than 408, a sign in or rate refusal, or it
    never left), else "unknown": the call may have reached Microsoft (a
    timeout, a broken connection, a 5xx or 408, an answer that is not JSON).
    A lost answer is never resent automatically."""
    if isinstance(exc, ImportRefused):
        return "refused"
    kind = getattr(exc, "kind", None)   # set only on msads_api.MsadsError
    status = getattr(exc, "status", None)
    if kind in ("auth", "setup", "rate"):
        # a sign in, setup or rate refusal, or out of time before it left
        return "refused"
    if kind is not None and isinstance(status, int) and not isinstance(status, bool) \
            and 400 <= status < 500 and status != 408:
        return "refused"
    return "unknown"


def msads_hold_until(last_send: dict | None, now=None):
    """The time a 5615 on the import's last Microsoft send holds it until,
    while that is still ahead, else None."""
    ms = (last_send or {}).get("msads") or {}
    until = parse_time(ms.get("hold_until"))
    if until is None or MSADS_GOAL_TOO_NEW not in (ms.get("codes") or []):
        return None
    return until if until > _now(now) else None


def msads_goal_facts(imp: dict, last_send: dict | None, now=None) -> dict:
    """The goal as warnings() reads it, with the codes Microsoft gave on the
    last send while their hold lasts (review R291-T3)."""
    ms = (imp or {}).get("msads") or {}
    return {"Id": str(ms.get("goal_id") or ""), "Name": ms.get("goal_name"),
            "codes": [MSADS_GOAL_TOO_NEW] if msads_hold_until(last_send, now) else []}


# ------------------------------------------------------------------ the ledger

def ledger_ids(import_id: str, platform: str, stage_times) -> list:
    """One ledger document per import, platform and month of the stage, so a
    busy client never outgrows a document."""
    months = sorted({t.strftime("%Y%m") for t in stage_times if t})
    return [f"{import_id}__{platform}__{m}" for m in months]


def ledger_months(now=None, days: int = LEDGER_DAYS) -> list:
    now = _now(now)
    out, d = set(), now - dt.timedelta(days=days)
    while d <= now + dt.timedelta(days=1):
        out.add(d.strftime("%Y%m"))
        d += dt.timedelta(days=27)
    out.add(now.strftime("%Y%m"))
    return sorted(out)


def summary_line(send: dict) -> str:
    """One line for the change log and the charts."""
    parts = []
    g, m, ms = send.get("google") or {}, send.get("meta") or {}, send.get("msads") or {}
    if g.get("sent"):
        parts.append(f"{g['sent']} to Google Ads")
    if m.get("sent"):
        parts.append(f"{m['sent']} to Meta")
    if ms.get("sent"):
        parts.append(f"{ms['sent']} to Microsoft Ads")
    return f"Sent {send.get('import_name') or 'conversions'}: " + (" and ".join(parts) if parts else "nothing")


def unsettled_line(send: dict) -> str:
    """Round 123: what a send could not settle, in words, or ""."""
    g, m = send.get("google") or {}, send.get("meta") or {}
    parts = []
    if g.get("unknown"):
        parts.append(f"Google did not answer for {int(g['unknown']):,}; they go again with the next send, "
                     "and Google drops a repeat")
    if m.get("unknown"):
        parts.append(f"Meta gave no clear answer for {int(m['unknown']):,}; they are held back so nothing is "
                     "counted twice")
    ms = send.get("msads") or {}
    if ms.get("unknown"):
        parts.append(f"Microsoft gave no clear answer for {int(ms['unknown']):,}; they are held back and never "
                     "sent again on their own, so nothing is counted twice")
    if ms.get("unread"):
        parts.append(f"Microsoft's answer for {int(ms['unread']):,} could not be read, so none of them is marked "
                     "sent; they stay ready for the next send")
    if ms.get("hold_until"):
        parts.append(f"Microsoft says the goal is under two hours old, so Microsoft sends wait until "
                     f"{str(ms['hold_until'])[11:16]} UTC")
    n = int(g.get("not_tried") or 0) + int(m.get("not_tried") or 0) + int(ms.get("not_tried") or 0)
    if n:
        parts.append(f"{n:,} were not tried and stay ready for the next send")
    return (". ".join(parts) + ".") if parts else ""


def dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True, default=str)


# Round 137 (L52): an approval belongs to the destination it approved.
# Sending into a conversion action changes what every campaign bidding on it
# counts, so a person approves one import's destinations (the Google action
# in its account, the Meta dataset and event), its trigger and its value.
# Changing any of those makes the approval stale: it no longer approves what
# the import would send. A manual send stays available either way (it is a
# person's own act, with its own confirmation); a recurring send needs a
# saved policy made on the current approval, and stops when that goes stale.
POLICY_MODES = ("manual", "recurring")
MSADS_KEY_VERSION = "msads3"
RECURRING_EVERY = dt.timedelta(hours=20)  # at most once a day from the Brain's pass


def msads_account(row) -> str:
    """Round 295 (review R292-S3): the client's Microsoft Ads account id in
    the plain form msads_change.account_of gives, or "". Every caller that
    builds or checks an approval key passes this, so they all agree."""
    try:
        import msads_change as MC
    except ImportError:  # repo layout
        from portal import msads_change as MC
    return MC.account_of(row or {})


def destination_key(imp: dict, account: str = "") -> str:
    """The approval key: one per import, binding every destination, the
    trigger and the value. Round 291: an import with a Microsoft Ads goal
    gets `msads:<goal id>:<hash>`, the hash covering the Microsoft goal (id
    and the exact name sent) too, so the approval still goes stale when the
    trigger, the value or any destination changes. An import without one
    keeps exactly the key it had (the shape is unchanged for it).

    Round 295 (review R292-S3): `account` is the client's Microsoft Ads
    account (msads_account(row)); it is in the Microsoft part only, so an
    approval made for another account is stale and nothing is sent. The
    version moved to msads3: an msads2 approval is stale. Google and Meta
    keys ignore `account` and are unchanged byte for byte."""
    g, m = imp.get("google") or {}, imp.get("meta") or {}
    shape = {"google": {"customer_id": _digits(g.get("customer_id")), "action_id": str(g.get("action_id") or "")}
             if imp.get("google") else None,
             "meta": {"dataset_id": str(m.get("dataset_id") or ""), "event": str(m.get("event") or "")}
             if imp.get("meta") else None,
             "trigger": imp.get("trigger") or {}, "value": imp.get("value") or {}}
    ms = msads_destination(imp)
    if not ms:
        return hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()[:24]
    # Round 292 (review R291-S1): the Microsoft part is versioned. An approval
    # made in round 291, when nothing could be sent to Microsoft, carries
    # `msads:` and is stale now; a send needs a fresh approval (`msads2:`).
    # Review R291-T1: the goal's window is in the key, since it decides who
    # is eligible; a window read differently later makes the approval stale.
    shape["msads"] = {"goal_id": ms.split(":", 1)[1], "goal_name": str((imp.get("msads") or {}).get("goal_name") or ""),
                      "window_minutes": int(msads_window(imp).total_seconds() // 60),
                      "account_id": _digits(account)}
    return f"{MSADS_KEY_VERSION}:{ms.split(':', 1)[1]}:" + \
        hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()[:24]


def destination_ids(imp: dict) -> list:
    """Round 291: each destination of an import on its own, for telling two
    imports on one destination apart: `google:<customer>:<action>`,
    `meta:<dataset>:<event>`, `msads:<goal id>`."""
    g, m = imp.get("google") or {}, imp.get("meta") or {}
    out = []
    if g.get("action_id"):
        out.append(f"google:{_digits(g.get('customer_id'))}:{g['action_id']}")
    if m.get("dataset_id") and m.get("event"):
        out.append(f"meta:{m['dataset_id']}:{m['event']}")
    ms = msads_destination(imp)
    if ms:
        out.append(ms)
    return out


def msads_counts(slug: str, imp: dict, events, *, now=None, sent_msads=()) -> dict | None:
    """Round 291: the preview's Microsoft counts, {"ready": n, "skipped":
    {reason: n}}, or None for an import without a Microsoft goal. Counts
    only: no click id or person leaves this function."""
    if not (imp or {}).get("msads"):
        return None
    got = msads_eligibility(slug, imp, events, now=now, sent_msads=sent_msads)
    return {"ready": len(got["ready"]), "skipped": dict(got["skipped"]), "considered": got["considered"]}


def approval_state(imp: dict, account: str = "") -> str:
    """"approved" (the approval matches what would be sent), "stale" (it
    approved a different destination, trigger or value) or "none"."""
    a = imp.get("approval") or {}
    if not a.get("key"):
        return "none"
    return "approved" if a["key"] == destination_key(imp, account) else "stale"


def policy_state(imp: dict, account: str = "") -> str:
    """"recurring" only while the saved recurring policy was made on the
    approval now in force; "stale" when the destination changed under it;
    otherwise "manual"."""
    p = imp.get("send_policy") or {}
    if p.get("mode") != "recurring":
        return "manual"
    if approval_state(imp, account) != "approved" or p.get("key") != destination_key(imp, account):
        return "stale"
    return "recurring"


def after_edit(old: dict | None, record: dict, account: str = "") -> tuple:
    """(approval, send_policy, notes) to keep on a saved import. A change of
    destination, trigger or value drops the approval and returns the policy
    to manual, and says so in the history."""
    if not old:
        return None, {"mode": "manual"}, []
    approval, policy = old.get("approval"), old.get("send_policy") or {"mode": "manual"}
    if destination_key(old, account) == destination_key(record, account):
        return approval, policy, []
    notes = []
    if approval:
        notes.append("approval_cleared")
    if policy.get("mode") == "recurring":
        notes.append("recurring_stopped")
    return None, {"mode": "manual"}, notes


def recurring_due(imp: dict, now: dt.datetime, account: str = "") -> bool:
    if imp.get("status") != "live" or policy_state(imp, account) != "recurring":
        return False
    last = parse_time((imp.get("send_policy") or {}).get("last_at"))
    return last is None or now - last >= RECURRING_EVERY


def setup_guidance(imp: dict, last_send: dict | None, now=None, account: str = "") -> list:
    """What the setup page says next, from the approval, the policy and the
    destinations' latest answer (the return path)."""
    out = []
    state = approval_state(imp, account)
    if state == "stale":
        out.append("The destination, trigger or value changed after it was approved. Approve it again before a "
                   "recurring send can resume; a manual send is still available.")
    elif state == "none":
        out.append("Not approved yet. A manual send works; a recurring send needs an approval first.")
    if policy_state(imp, account) == "stale":
        out.append("The recurring send stopped because what it approved changed.")
    if imp.get("msads") and policy_state(imp, account) == "recurring":
        # Round 292: the Brain's daily pass never sends to Microsoft.
        out.append("The daily send covers Google Ads and Meta only. Microsoft Ads is sent only when someone presses "
                   "Send.")
    for plat in ("google", "meta"):
        b = (last_send or {}).get(plat) or {}
        if b.get("error"):
            out.append(f"{'Google Ads' if plat == 'google' else 'Meta'} refused the last send: "
                       f"{str(b['error'])[:160]}. Fix the destination, then approve it again.")
    # Round 292 (review R291-T3): a 5615 on the last Microsoft send is shown
    # through the goal warning (msads_goal_too_new), while its hold lasts.
    if imp.get("msads") and msads_hold_until(last_send, now):
        for w in _msads_goal_warnings(imp, [msads_goal_facts(imp, last_send, now)]):
            if w["code"] == "msads_goal_too_new":
                out.append(f"{w['title']}. {w['why']} {w['fix']}".strip())
    elif ((last_send or {}).get("msads") or {}).get("error"):
        out.append(f"Microsoft Ads refused part of the last send: {str(last_send['msads']['error'])[:160]}.")
    return out


def mark_recurring_attempt(ref, sent_import, now, attempts=2, account=""):
    """Record scheduling progress without restoring a stale import or policy.

    A concurrent edit wins. The update-time precondition also protects the
    interval between reading the current document and updating its timestamp.

    Round 138 (amending Codex's R137-C01): an edit that lands between the read
    and the update (a rename, say) fails the precondition; the document is
    read again and, only if its policy and destination still match what was
    sent, the timestamp is written on that newer version. Without it the send
    went out with no last_at, and the next pass would send again. Only the
    timestamp is ever written; a stale whole document never is.
    """
    from google.cloud import firestore
    from google.api_core.exceptions import FailedPrecondition, NotFound
    for _ in range(max(1, int(attempts))):
        snap = ref.get()
        if not snap.exists:
            return False
        current = snap.to_dict() or {}
        if (current.get("send_policy") != sent_import.get("send_policy")
                or destination_key(current, account) != destination_key(sent_import, account)
                or policy_state(current, account) != "recurring"):
            return False
        try:
            ref.update({"send_policy.last_at": now.isoformat(timespec="seconds")},
                       option=firestore.LastUpdateOption(snap.update_time))
            return True
        except NotFound:
            return False
        except FailedPrecondition:
            continue
    return False
