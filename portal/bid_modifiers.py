"""Campaign bid modifiers, on the Optimization tab.

Round 38 (Jefe: "campaign bid modifers needs to be on the campaign
optimization tab", pointing at docs/targeting/bid-modifiers,
targeting-settings and criteria).

A bid modifier is a multiplier on a CampaignCriterion: `bid_modifier`,
range 0.1 to 10.0, where 1.0 is no change and, for a device, 0 opts the
device out entirely (criteria.proto: "The modifier must be in the range:
0.1 - 10.0. ... Use 0 to opt out of a Device type."). At the campaign
level the criteria that carry one are device and ad schedule.

This module is pure: it reads the shapes Google returns and builds the
mutate operations, and it never sends. The route guards, audits and
sends, the same boundary as every other write in this product.

Two honest limits stated on the page rather than hidden:

* Round 997 (connectors review O9, Google's "About bid adjustments"
  table): what a device modifier does depends on the bidding strategy.
  Manual CPC, Enhanced CPC and Maximize clicks (TARGET_SPEND) use it as a
  bid adjustment. Target CPA treats it as an adjustment to the CPA target
  for that device. Target ROAS, Maximize conversions, Maximize conversion
  value and Target impression share honor only -100% (off); any other
  number is recorded but does not drive bidding. Before round 997 Maximize
  clicks was told as ignoring device adjustments, and no campaign was told
  that off still holds.
* A device modifier of 0 removes the device. The other modifiers cannot
  remove anything; their floor is 0.1.

Round 997 (connectors review O1): the form carries the value it showed
for each device (seen_<DEVICE>). Only a device whose box differs from what
it showed is sent, and a send stops when the fresh read of an edited
device no longer matches what the page showed, so a teammate's change made
in Google Ads after the page was read is never undone silently.
"""

DEVICES = ("MOBILE", "DESKTOP", "TABLET")     # the three a campaign bids across
DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
MINUTES = {0: "ZERO", 15: "FIFTEEN", 30: "THIRTY", 45: "FORTY_FIVE"}
MIN_MODIFIER, MAX_MODIFIER = 0.1, 10.0
# Round 997 (O9): Google's table. Target CPA treats a device modifier as a
# target adjustment; these four honor only -100% (off).
TARGET_ADJUST_STRATEGIES = ("TARGET_CPA",)
OPT_OUT_ONLY_STRATEGIES = ("MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE",
                           "TARGET_ROAS", "TARGET_IMPRESSION_SHARE")
# Strategies where Google sets device bids itself. Maximize clicks
# (TARGET_SPEND) is not one: it uses device bid adjustments (round 997).
AUTOMATED_STRATEGIES = TARGET_ADJUST_STRATEGIES + OPT_OUT_ONLY_STRATEGIES

OPT_OUT_NOTE = ("This campaign uses an automated bidding strategy, so Google sets device bids itself. "
                "Off (0, which is -100%) is honored and removes the device; any other modifier is recorded "
                "but does not drive bidding.")
TARGET_NOTE = ("This campaign uses Target CPA, so a device modifier adjusts the CPA target for that device "
               "rather than the bid. Off (0) removes the device.")
# The reach follow up's line (loop_setup), same facts in its voice.
FOLLOW_UP_OPT_OUT = ("This campaign uses automated bidding, so Google sets device bids itself; only a device "
                     "modifier of off (-100%) is honored.")
FOLLOW_UP_TARGET = ("This campaign uses Target CPA, so a device modifier adjusts the CPA target for that device "
                    "rather than the bid.")

STALE_FORM = ("Nothing was changed. This form is from an older page. Reload the Optimization tab, "
              "then apply again.")


class BidModifierError(RuntimeError):
    """A named refusal, in the voice of the tab."""


# Round 779 (audit PORTAL13-1, the half round 759 left): Google's check
# (validateOnly) can fail three ways, and only one of them is Google saying
# no. The wording never says "Google refused" for a failure Google did not
# answer (the rule written on the send itself).
CHECK_NOT_ANSWERED = "Google did not answer the check, so nothing was sent. Try again in a minute."
CHECK_NOT_SIGNED_IN = "September could not sign in to Google Ads to check the change, so nothing was sent."
CHECK_NOT_DONE = "The check could not be completed, so nothing was sent. Try again in a minute."
# What the sign in raises (src/auth.py) and what Secret Manager raises when
# the stored connection cannot be read. Matched by name: this module stays pure.
SIGN_IN_ERRORS = ("GoogleSignInFailed", "UnresolvedIdentityError")


def check_failed_sentence(exc, cause) -> str:
    """The sentence for a failed validateOnly check. `cause(exc)` gives
    Google's own words for a refusal. Google answered and refused: an HTTP
    4xx other than 408 and 499 (manage.UNANSWERED), or a 200 that reported
    a partial failure. Not answered: a timeout, a broken connection, a 5xx,
    408 or 499. September's sign in: the token refresh or the stored
    connection failed before the request left. Anything else: neutral words."""
    code = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(code, int):
        if 400 <= code < 500 and code not in (408, 499):
            return "Google's check refused the change, so nothing was sent: " + str(cause(exc) or "").strip()[:300]
        return CHECK_NOT_ANSWERED
    if str(exc) == "Google reported a partial failure.":
        return "Google's check refused the change, so nothing was sent: " + str(exc)
    try:
        import requests
        if isinstance(exc, requests.HTTPError):
            # An HTTP error with no status kept on it: still an answer.
            return "Google's check refused the change, so nothing was sent: " + str(cause(exc) or "").strip()[:300]
        if isinstance(exc, requests.RequestException):
            return CHECK_NOT_ANSWERED
    except ImportError:  # pragma: no cover - requests ships with the portal
        pass
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return CHECK_NOT_ANSWERED
    # Review R779: only a failed sign in is told as one; anything else that
    # cannot be classified gets neutral words, never "refused".
    if type(exc).__name__ in SIGN_IN_ERRORS or type(exc).__module__.startswith("google.api_core"):
        return CHECK_NOT_SIGNED_IN
    return CHECK_NOT_DONE


def check_modifier(value, *, allow_zero=False):
    """A modifier is 0.1 to 10.0, or 0 only where opting out is allowed."""
    try:
        m = float(value)
    except (TypeError, ValueError):
        raise BidModifierError("A bid modifier is a number.")
    if allow_zero and m == 0:
        return 0.0
    if not MIN_MODIFIER <= m <= MAX_MODIFIER:
        raise BidModifierError(
            f"A bid modifier must be {MIN_MODIFIER} to {MAX_MODIFIER}"
            + (", or 0 to remove a device." if allow_zero else "."))
    return round(m, 4)


# --------------------------------------------------------------- reading

def read_device_modifiers(rows) -> list:
    """Shape device bid modifier criteria from a GAQL read.

    A row is {campaignCriterion:{criterionId, device:{type}, bidModifier},
    ...}. A device with no row has no modifier set, which is 1.0 in effect,
    and the panel shows that rather than inventing a row."""
    out = {}
    for row in rows or ():
        crit = row.get("campaignCriterion") or {}
        device = (crit.get("device") or {}).get("type")
        if device in DEVICES:
            out[device] = {"criterionId": str(crit.get("criterionId") or ""),
                           "bidModifier": crit.get("bidModifier")}
    return [{"device": d,
             "criterionId": out.get(d, {}).get("criterionId", ""),
             "bidModifier": out.get(d, {}).get("bidModifier")}
            for d in DEVICES]


def is_automated(strategy) -> bool:
    return str(strategy or "").upper().strip() in AUTOMATED_STRATEGIES


def strategy_note(strategy) -> str:
    """Round 997 (O9): what a device modifier does under this strategy, or
    "" where it is a plain bid adjustment."""
    s = str(strategy or "").upper().strip()
    if s in OPT_OUT_ONLY_STRATEGIES:
        return OPT_OUT_NOTE
    if s in TARGET_ADJUST_STRATEGIES:
        return TARGET_NOTE
    return ""


def follow_up_note(strategy) -> str:
    """Round 997 (O9): the reach follow up's line for this strategy."""
    s = str(strategy or "").upper().strip()
    if s in OPT_OUT_ONLY_STRATEGIES:
        return FOLLOW_UP_OPT_OUT
    if s in TARGET_ADJUST_STRATEGIES:
        return FOLLOW_UP_TARGET
    return ""


def seen_text(modifier) -> str:
    """The value the form shows for a device, and so the value it carries as
    seen_<DEVICE>: "" for not set, else the number as read."""
    return "" if modifier is None else str(modifier)


def _same(a, b) -> bool:
    """Two modifier values are the same: both blank or not set, or both
    numbers within 1e-6. Anything unreadable equals only itself."""
    a = "" if a is None else str(a).strip()
    b = "" if b is None else str(b).strip()
    if a == "" or b == "":
        return a == b
    try:
        fa, fb = float(a), float(b)
    except (TypeError, ValueError):
        return a == b
    if fa != fa or fb != fb:   # NaN never matches
        return False
    return abs(fa - fb) < 1e-6


def edited_devices(form, fresh_devices):
    """Round 997 (O1): the devices a person changed, checked against a fresh read.

    `form` is a mapping with device_<D> (the box) and seen_<D> (what the page
    showed), and seen_v "1" marking a form that carries seen values. Returns
    (wanted, drifted): wanted is {device: typed value} for the devices whose
    box differs from what the page showed; drifted lists devices left as
    shown whose live value has since changed (they are not sent). A form
    without seen_v raises STALE_FORM. An edited device whose fresh value is
    not what the page showed raises, naming it, and nothing is sent."""
    get = form.get
    if str(get("seen_v") or "").strip() != "1":
        raise BidModifierError(STALE_FORM)
    fresh = {d.get("device"): d.get("bidModifier") for d in fresh_devices or ()}
    wanted, drifted, moved = {}, [], []
    for d in DEVICES:
        raw = str(get("device_" + d) or "").strip()
        seen = str(get("seen_" + d) or "").strip()
        now = fresh.get(d)
        if raw == "" or _same(raw, seen):
            if not _same(now, seen):
                drifted.append(d)
            continue
        if not _same(now, seen):
            if not _same(raw, now):     # already what was typed: nothing to send
                moved.append(d)
            continue
        wanted[d] = raw
    if moved:
        parts = [f"{d.title()} is now {_now(fresh.get(d))}" for d in moved]
        raise BidModifierError(
            "Nothing was changed. The device modifiers changed in Google Ads after this page was read ("
            + "; ".join(parts) + "). Reload the page to see the current values, then apply again.")
    return wanted, drifted


def _now(modifier) -> str:
    """A live value in a sentence about a change: "not set" rather than the
    panel's "not set (no change)"."""
    return "not set" if modifier is None else _pct(modifier)


def drift_sentence(drifted, fresh_devices) -> str:
    """The note added to a send when devices left as shown had changed live."""
    if not drifted:
        return ""
    fresh = {d.get("device"): d.get("bidModifier") for d in fresh_devices or ()}
    parts = [f"{d.title()} ({_now(fresh.get(d))})" for d in drifted]
    return (" Changed in Google Ads since this page was read and left as it is: " + ", ".join(parts) + ".")


# --------------------------------------------------------------- writing

def _rn(customer_id, campaign_id, criterion_id):
    return f"customers/{customer_id}/campaignCriteria/{campaign_id}~{criterion_id}"


def device_operations(customer_id, campaign_id, current, wanted) -> list:
    """Operations to move device modifiers from `current` to `wanted`.

    `wanted` is {device: modifier}. A device absent from `wanted` is left
    alone. A modifier equal to what is already set produces no operation,
    so applying twice is a no-op. A device criterion is created when none
    exists and updated when one does; the resource name carries the
    criterion id, so an update never has to guess."""
    have = {d["device"]: d for d in current}
    ops = []
    for device, value in (wanted or {}).items():
        if device not in DEVICES:
            raise BidModifierError(f"Unknown device {device!r}.")
        modifier = check_modifier(value, allow_zero=True)
        existing = have.get(device) or {}
        was = existing.get("bidModifier")
        if was is not None and abs(float(was) - modifier) < 1e-9:
            continue
        crit_id = existing.get("criterionId")
        if crit_id:
            ops.append({"campaignCriterionOperation": {
                "update": {"resourceName": _rn(customer_id, campaign_id, crit_id),
                           "bidModifier": modifier},
                "updateMask": "bid_modifier"}})
        else:
            ops.append({"campaignCriterionOperation": {"create": {
                "campaign": f"customers/{customer_id}/campaigns/{campaign_id}",
                "device": {"type": device},
                "bidModifier": modifier}}})
    return ops


def ad_schedule_operation(customer_id, campaign_id, schedule) -> dict:
    """One ad schedule bid modifier criterion.

    schedule is {day, startHour, startMinute, endHour, endMinute, modifier}.
    Hours are 0-23 for start and 0-24 for end (24 = end of day), minutes are
    one of 0/15/30/45, and end must be after start. Google rejects
    overlapping schedules; that is Google's check, and its message reaches
    the tab if two overlap."""
    day = str(schedule.get("day") or "").upper()
    if day not in DAYS:
        raise BidModifierError("An ad schedule needs a day of the week.")
    try:
        sh, eh = int(schedule.get("startHour")), int(schedule.get("endHour"))
    except (TypeError, ValueError):
        raise BidModifierError("An ad schedule needs a start and end hour.")
    if not 0 <= sh <= 23:
        raise BidModifierError("Start hour is 0 to 23.")
    if not 0 <= eh <= 24:
        raise BidModifierError("End hour is 0 to 24.")
    sm, em = int(schedule.get("startMinute", 0)), int(schedule.get("endMinute", 0))
    if sm not in MINUTES or em not in MINUTES:
        raise BidModifierError("Minutes must be 0, 15, 30 or 45.")
    if (eh, em) <= (sh, sm):
        raise BidModifierError("An ad schedule must end after it starts.")
    modifier = check_modifier(schedule.get("modifier"))
    return {"campaignCriterionOperation": {"create": {
        "campaign": f"customers/{customer_id}/campaigns/{campaign_id}",
        "bidModifier": modifier,
        "adSchedule": {"dayOfWeek": day, "startHour": sh,
                       "startMinute": MINUTES[sm], "endHour": eh,
                       "endMinute": MINUTES[em]}}}}


# --------------------------------------------------------------- the panel

def _pct(modifier):
    """A modifier as the adjustment Google Ads shows: 1.15 -> +15%, 0 -> off."""
    if modifier is None:
        return "not set (no change)"
    m = float(modifier)
    if m == 0:
        return "off"
    delta = round((m - 1) * 100)
    return ("+" if delta >= 0 else "") + f"{delta}%"


def render_panel(campaigns, *, slug, csrf, base_href, notice="", error="", origin="", origin_campaign=""):
    """The bid modifier panel for the Optimization tab.

    `campaigns` is a list of
    {id, name, biddingStrategyType, devices:[from read_device_modifiers]}.
    Everything shown is read; the form proposes a change that the route
    guards and audits before sending.

    Round 514: `origin` (a checked follow up pointer, as JSON) and
    `origin_campaign` put a hidden origin field in that one campaign's form
    and open it, so a change made from a reach follow up files under it."""
    from html import escape as esc
    out = ["<div class='card gxbm'><h2>Campaign bid modifiers</h2>"
           "<p class='muted'>Device adjustments per campaign, and an ad "
           "schedule adjustment. A modifier multiplies the bid: 1.0 is no "
           "change, +15% is 1.15, and a device set to off is removed. Set "
           "live in Google Ads, on this account.</p>"]
    if error:
        out.append(f"<p class='crm-banner bad'>{esc(error)}</p>")
    if notice:
        out.append(f"<p class='crm-banner good'>{esc(notice)}</p>")
    if campaigns is None:
        out.append("<p class='muted'><span class='warn'>&#9679;</span> The "
                   "campaigns and their modifiers could not be read just now. "
                   "That is this page, not the account.</p></div>")
        return "".join(out)
    if not campaigns:
        out.append("<p class='muted'>No enabled Search or Performance Max "
                   "campaigns to adjust. This was read, not assumed.</p></div>")
        return "".join(out)
    for c in campaigns:
        mine = bool(origin) and str(c.get("id")) == str(origin_campaign)
        out.append(f"<details class='gxbm-camp'{' open' if mine else ''}><summary><b>{esc(c['name'])}</b> "
                   f"<span class='muted'>&middot; {esc(str(c.get('biddingStrategyType') or '').replace('_', ' ').lower())}</span></summary>")
        note = strategy_note(c.get("biddingStrategyType"))
        if note:
            out.append(f"<p class='muted'><span class='warn'>&#9679;</span> {esc(note)}</p>")
        out.append(f"<form method='post' action='{esc(base_href)}'>"
                   f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
                   f"<input type='hidden' name='campaign_id' value='{esc(str(c['id']))}'>"
                   f"<input type='hidden' name='action' value='devices'>"
                   f"<input type='hidden' name='seen_v' value='1'>"
                   + (f"<input type='hidden' name='origin' value='{esc(origin, quote=True)}'>" if mine else "")
                   + f"<div class='gxbm-grid'>")
        for d in c.get("devices", []):
            shown = esc(seen_text(d['bidModifier']), quote=True)
            out.append(f"<label>{esc(d['device'].title())}"
                       f"<input name='device_{esc(d['device'])}' type='text' "
                       f"inputmode='decimal' placeholder='1.0' "
                       f"value='{shown}'>"
                       f"<input type='hidden' name='seen_{esc(d['device'])}' value='{shown}'>"
                       f"<small class='muted'>now { _pct(d['bidModifier']) }</small></label>")
        out.append("</div><p class='muted'>Only the devices you change are sent. "
                   "Leave a device blank to leave it unchanged. 0 removes the device.</p>"
                   "<button class='btn' name='go' value='1'>Apply device modifiers</button>"
                   "</form></details>")
    out.append("</div>")
    return "".join(out)


CSS = """
<style>
.gxbm-camp { border:1px solid var(--line); border-radius:10px; padding:12px 16px; margin:10px 0; }
.gxbm-camp summary { cursor:pointer; }
.gxbm-grid { display:grid; grid-template-columns:repeat(3,1fr); gap:14px; margin:14px 0; }
.gxbm-grid label { display:grid; gap:5px; font-size:13px; }
.gxbm-grid input { padding:8px 10px; border:1px solid var(--line); border-radius:8px; background:var(--panel); color:var(--text); }
@media (max-width:600px){ .gxbm-grid { grid-template-columns:1fr; } }
</style>
"""
