"""One date control for every reporting window in the product (round 146).

Jefe, Oct 3 2026: "we need to make some things universal for example date
selection the way that is set up in the google ads, meta, crm section needs
to be how it set up across the board ... as we continue to build its
imperative that this is done".

Before this round the product drew seven different date controls: the
reporting tabs' panel (this one), a row of pills on the dashboards, a select
on the CRM's People list, a select of Google's named ranges on Manage, a
select of three ranges on the classic Manage, two loose date boxes on Meta
Manage, and the Meta creative grid's own 7d to 90d pills. The reference is the
reporting tabs' control (round 10, round 60, round 127): one compact button
naming the period and its dates, a panel of presets, a range of your own, and
the comparison inside the same panel. This module draws it for every page the
server renders; static/date-control.js draws the identical markup for the
pages drawn in the browser (Manage, Meta Manage), and tests/test_round146.py
fails when a page draws date presets or reporting date boxes of its own.

The windows are one calculation too: `preset_window` is what "Last 7 days" or
"This month" means on the reporting tabs, the dashboards, Manage and Meta
Manage alike (finished days, through yesterday, because the platforms lag a
day). The CRM is the one live source; its own windows include today and its
caption says so.

Pure: no Flask, no store.
"""
from __future__ import annotations

import datetime as dt
import html

try:
    import panels as _panels  # round 152a: the one Close on every panel
except ImportError:
    from portal import panels as _panels

# The presets, in the order the panel lists them, on every page.
PRESETS = (("yesterday", "Yesterday"), ("7", "Last 7 days"), ("14", "Last 14 days"),
           ("28", "Last 28 days"), ("30", "Last 30 days"), ("90", "Last 90 days"),
           ("this_month", "This month"), ("last_month", "Last month"))
DAYS = (7, 14, 28, 30, 60, 90)
# Words for every id a page may offer: the presets, a live source's Today and
# All time, and the Meta creative grid's Last 60 days.
LABELS = dict(PRESETS, today="Today", all="All time", custom="Custom range", **{"60": "Last 60 days"})
THROUGH_YESTERDAY = "through yesterday &middot; in the account's timezone"
# A caption's first clause says how a preset counts its days. A range of your
# own is exactly the days chosen, so its caption keeps only where the days
# are counted ("Custom range" over "through yesterday" read as a promise the
# range did not make).
_PRESET_CLAUSES = ("through yesterday &middot; ", "includes today &middot; ")
COMPARE = (("prev", "Compare to prior period"), ("off", "No comparison"))


def preset_window(rng, today: dt.date):
    """(start, end) for a preset, in finished days through yesterday, or None
    for anything that is not one. "This month" on the first of a month is the
    month just finished, because it has no finished day of its own yet. "Last
    month" is always the calendar month before today's (round 146b, Codex: it
    was the month before yesterday's, so on the first it skipped a month and
    disagreed with Google's LAST_MONTH and the CRM)."""
    rng = str(rng or "")
    end = today - dt.timedelta(days=1)
    if rng == "yesterday":
        return end, end
    if rng == "this_month":
        return end.replace(day=1), end
    if rng == "last_month":
        last = today.replace(day=1) - dt.timedelta(days=1)
        return last.replace(day=1), last
    if rng.isdigit() and int(rng) in DAYS:
        return end - dt.timedelta(days=int(rng) - 1), end
    return None


def prior_window(start: dt.date, end: dt.date):
    """The same number of days immediately before."""
    n = (end - start).days + 1
    p_end = start - dt.timedelta(days=1)
    return p_end - dt.timedelta(days=n - 1), p_end


def custom_window(start, end, today: dt.date, *, max_days: int = 366):
    """A range of its own: real dates, from no later than to, ending no later
    than yesterday (a later end is brought back to yesterday), at most
    `max_days` long. None when it is not one."""
    try:
        a = start if isinstance(start, dt.date) else dt.date.fromisoformat(str(start or ""))
        b = end if isinstance(end, dt.date) else dt.date.fromisoformat(str(end or ""))
    except ValueError:
        return None
    b = min(b, today - dt.timedelta(days=1))
    if b < a or (b - a).days >= max_days:
        return None
    return a, b


def _day(d: dt.date) -> str:
    return f"{d.strftime('%b')} {d.day}"


def span(start: dt.date, end: dt.date) -> str:
    """The dates as the control's button states them, already escaped."""
    if start == end:
        return f"{_day(end)}, {end.year}"
    if start.year != end.year:
        return f"{_day(start)}, {start.year} &ndash; {_day(end)}, {end.year}"
    return f"{_day(start)} &ndash; {_day(end)}, {end.year}"


def compare_links(href_for, modes=("prev", "off")) -> dict:
    return {m: href_for(m) for m in modes}


def _compare(compare, preserve: str) -> str:
    if not compare:
        return ""
    esc = html.escape
    mode = compare.get("mode") or "prev"
    links = compare.get("links") or {}
    rows = "".join(
        f"<a class='dp-row{' active' if mode == cid else ''}' href='{esc(links.get(cid, '#'), quote=True)}'{preserve}>"
        f"{label}</a>" for cid, label in COMPARE)
    return f"<div class='dp-compare'><div class='dp-title'>Compare</div>{rows}</div>"


def _custom(custom, start: dt.date, end: dt.date, note: str) -> str:
    if not custom:
        return ""
    esc = html.escape
    hidden = "".join(f"<input type='hidden' name='{esc(str(k), quote=True)}' value='{esc(str(v), quote=True)}'>"
                     for k, v in custom.get("hidden") or () if v not in (None, ""))
    lo = f" min='{custom['min']}'" if custom.get("min") else ""
    hi = f" max='{custom['max']}'" if custom.get("max") else ""
    f_name, t_name = custom.get("from") or "from", custom.get("to") or "to"
    a = start.isoformat() if start is not None else ""
    b = end.isoformat() if end is not None else ""
    return (
        "<div class='dp-custom'><div class='dp-title'>Custom range</div>"
        f"<form method='get' action='{esc(custom.get('action') or '', quote=True)}'>{hidden}"
        f"<input type='date' name='{esc(f_name, quote=True)}' value='{a}'{lo}{hi} "
        "aria-label='From date' onclick='try{this.showPicker()}catch(e){}'>"
        f"<input type='date' name='{esc(t_name, quote=True)}' value='{b}'{lo}{hi} "
        "aria-label='To date' onclick='try{this.showPicker()}catch(e){}'>"
        "<button class='rangego' type='submit'>Apply</button></form>"
        f"{note}</div>")


def caption(sub: str, active: str) -> str:
    """The caption beside the button for this choice."""
    if active == "custom":
        for clause in _PRESET_CLAUSES:
            if sub.startswith(clause):
                return sub[len(clause):]
    return sub


def render(*, active: str, start, end, presets, href, custom=None, compare=None,
           sub: str = THROUGH_YESTERDAY, note: str = "", scope: str = "", preserve: bool = False,
           qp: tuple = ()) -> str:
    """The control.

    active   the preset in force, "custom" for a range of its own
    presets  [(id, label)] in the panel's order (PRESETS, plus a live source's
             Today or All time); a page passes its own ids, never its own words
    href     href(id) -> this page with that preset and every other state kept
    custom   {"action", "hidden": [(name, value)], "from", "to", "min", "max"}
             for the range of its own, or None where a page has none
    compare  {"mode": "prev"|"off", "links": {"prev": href, "off": href}} or None
    start, end  the dates in force (None for All time, which has none)
    sub      the caption beside the button (what the dates are counted in)
    scope    a word naming what the dates apply to, when a page has a second
             window under its main one (the Meta creative grid)
    preserve preset and compare links keep the reader's scroll position
             (date-control.js), for a control in the middle of a page
    qp       (preset, from, to): the address parameters a control inside a
             section frame changes on the page around it (the Meta creative
             grid's crwin, crs and cre), keeping the reader's place
    """
    esc = html.escape
    labels = dict(presets)
    name = "Custom range" if active == "custom" else labels.get(active) or LABELS.get(active, "Custom range")
    keep = " data-dc-preserve" if preserve else ""
    rows = "".join(
        f"<a class='dp-row{' active' if rid == active else ''}' href='{esc(href(rid), quote=True)}'{keep}"
        + (f" data-dc-id='{esc(rid, quote=True)}'" if qp else "") + f">{esc(text)}</a>" for rid, text in presets)
    dates = "" if start is None or end is None else span(start, end)
    scope_html = f"<span class='dc-scope'>{esc(scope)}</span>" if scope else ""
    scope_attr = f" data-dc-scope='{esc(scope, quote=True)}'" if scope else ""
    if qp:
        scope_attr += f" data-dc-qp='{esc(','.join(qp), quote=True)}'"
    return (
        f"<div class='rangebar' data-date-control{scope_attr}>"
        "<details class='datectl' data-panel>"
        f"<summary>{scope_html}<span class='dc-name'>{esc(name)}</span>"
        f"<span class='dc-span'>{dates}</span>"
        "<span class='dc-caret'>&#9662;</span></summary>"
        "<div class='datepanel'>"
        f"<div class='dp-presets'>{rows}</div>"
        f"{_custom(custom, start, end, note)}"
        f"{_compare(compare, keep)}{_panels.CLOSE}</div></details>"
        + (f"<span class='dc-sub'>{caption(sub, active)}</span>" if sub else "")
        + "</div>")
