"""Microsoft Ads conversion goals and their counting (round 290, docket M2
slice 7 part 2, risk R3).

Round 285 built the change (src/write/msads_manage goal_count_type, dormant).
This puts it on a page, as Jefe chose on Oct 12 2026: the account's
conversion goals table, with Manage's own review step (round 241's dialog,
static/msads-manage-write.js, through /c/<slug>/studio/manage-change with
platform "msads"). The page exists only while Microsoft changes are on for
the client and the person may change ad accounts (msads_change.controls_on;
today that is the test account 151829094 alone). Off, the route answers 404
and Manage shows no link.

The goals are read from Microsoft when the frame shows (GetConversionGoalsByIds,
msads_api.conversion_goals), never on Manage's first paint and never by a
scheduled pass. The route reads; this module is pure: row shaping and the
markup. Every value from Microsoft is escaped here.

A goal gets a counting button only when the change would be prepared:
the account's own goal (Scope Account, a goal shared from the manager
account also counts for other accounts), not one Microsoft set up itself,
a goal type that has counting (an app install goal has none), not deleted,
and a counting the read shows as All or Unique. msads_change.prepare checks
scope, the auto flag, the type, the deleted state and the counting again
from its own read (review R290-T1, closed in round 295: prepare reads the
goal's Status and refuses a deleted goal before any send). The page only
avoids offering a change that would be refused.
"""
from __future__ import annotations

import re
from html import escape as _esc
from urllib.parse import urlencode

FRAME = "msg-read"
SHOW = 500   # goals on the page; an account has far fewer

_DIGITS = re.compile(r"[0-9]{1,20}\Z")

# Microsoft's goal types, both spellings (round 285 R285-T1: the live read's
# form is not yet seen), in plain words.
TYPE_WORDS = {"url": "Destination URL", "urlgoal": "Destination URL",
              "duration": "Duration", "durationgoal": "Duration",
              "pagesviewedpervisit": "Pages viewed per visit", "pagesviewedpervisitgoal": "Pages viewed per visit",
              "event": "Event", "eventgoal": "Event",
              "appinstall": "App install", "appinstallgoal": "App install",
              "offlineconversion": "Offline conversion", "offlineconversiongoal": "Offline conversion",
              "instoretransaction": "In store transaction", "instoretransactiongoal": "In store transaction"}
# The counting words are Google's (round 285, msads_change._shown).
COUNT_WORDS = {"All": "Every conversion", "Unique": "One per click"}

INTRO = ("Each conversion goal in this Microsoft Ads account and how it counts. A change is reviewed first; "
         "nothing is sent until you apply it.")
READING = "Reading the conversion goals from Microsoft."
FAILED = "The conversion goals could not be read from Microsoft"
EMPTY = "Microsoft shows no conversion goals in this account."


def e(v) -> str:
    return _esc(str(v if v is not None else ""), quote=True)


def url(base: str, **q) -> str:
    q = {k: v for k, v in q.items() if v not in (None, "")}
    return base + ("?" + urlencode(q) if q else "")


def _count(v) -> str:
    s = str(v or "").strip().lower()
    return "All" if s == "all" else "Unique" if s == "unique" else ""


def _countable(kind: str) -> bool:
    try:
        import msads_land as L
    except ImportError:  # pragma: no cover - package layout
        from portal import msads_land as L
    return kind in L.GOAL_TYPES_COUNTABLE


def rows(goals) -> list[dict]:
    """The live read's goals as rows: id, name, type (words), scope, status,
    count ("All", "Unique" or "" when unread) and why_not ("" when the
    counting may be changed here). Goals without a usable id are left out.
    Sorted by name, then id."""
    out = []
    for g in goals or []:
        if not isinstance(g, dict):
            continue
        gid = str(g.get("Id") if g.get("Id") is not None else "").strip()
        if not (gid.isascii() and _DIGITS.match(gid) and gid.strip("0")):
            continue
        gid = str(int(gid))
        kind = str(g.get("Type") or "").strip()
        scope = str(g.get("Scope") or "").strip()
        status = str(g.get("Status") or "").strip()
        auto = g.get("IsAutoGoal")
        count = _count(g.get("CountType"))
        if status.lower() == "deleted":
            why = "Deleted in Microsoft Ads."
        elif scope.lower() != "account":
            why = "Shared from the manager account, so its counting is changed in Microsoft Advertising."
        elif auto is True or str(auto).strip().lower() == "true":
            why = "Set up by Microsoft on its own, so its counting is not changed here."
        elif not _countable(kind):
            why = "This kind of goal has no counting to change."
        elif not count:
            why = "Microsoft did not show its counting, so it is not changed here."
        else:
            why = ""
        out.append({"id": gid, "name": str(g.get("Name") or "").strip() or f"Goal {gid}",
                    "type": TYPE_WORDS.get(kind.lower(), kind or "Unknown"), "scope": scope,
                    "status": status or "Unknown", "count": count, "why_not": why})
    out.sort(key=lambda r: (r["name"].lower(), int(r["id"])))
    return out


def _button(r: dict) -> str:
    try:
        import msads_manage as MM
    except ImportError:  # pragma: no cover - package layout
        from portal import msads_manage as MM
    to = "Unique" if r["count"] == "All" else "All"
    label = "Count one per click" if to == "Unique" else "Count every conversion"
    title = f"{r['name']}: count {'one per click' if to == 'Unique' else 'every conversion'}"
    return MM._wbtn(label, "goal_count_type", title, id=r["id"], count=to)   # noqa: SLF001


def table(goals: list[dict], *, write: bool) -> str:
    """The goals table. write: the person may change counting (the route
    already checked controls_on and the "ads" capability)."""
    if not goals:
        return note(EMPTY)
    shown = goals[:SHOW]
    head = ("<tr><th scope='col'>Goal</th><th scope='col'>Type</th><th scope='col'>Status</th>"
            "<th scope='col'>Counting</th>" + ("<th scope='col'>Change</th>" if write else "") + "</tr>")
    body = ""
    for r in shown:
        change = ""
        if write:
            change = (f"<td>{_button(r)}</td>" if not r["why_not"]
                      else f"<td class='muted'>{e(r['why_not'])}</td>")
        body += (f"<tr><th scope='row'>{e(r['name'])}<br><span class='muted'>{e(r['id'])}</span></th>"
                 f"<td>{e(r['type'])}</td><td>{e(r['status'])}</td>"
                 f"<td>{e(COUNT_WORDS.get(r['count'], 'Not shown'))}</td>{change}</tr>")
    more = (f"<p class='muted'>Showing {len(shown):,} of {len(goals):,} goals.</p>"
            if len(goals) > len(shown) else "")
    return (f"<div class='ax-msgoal-wrap'><table class='ax-msgoal'><thead>{head}</thead><tbody>{body}</tbody>"
            f"</table></div>{more}")


def note(text: str) -> str:
    return f"<p class='muted' role='status'>{e(text)}</p>"


def failed(message: str, retry: str) -> str:
    return (f"<p class='ax-note bad' role='status'>{e(FAILED)}: {e(str(message)[:300])}. "
            f"<a href='{e(retry)}' data-turbo-frame='{FRAME}'>Try again</a></p>")


def framed(inner: str) -> str:
    return f"<turbo-frame id='{FRAME}'>{inner}</turbo-frame>"


def page(base: str, key: str = "") -> str:
    """The page body: a lazy frame. Nothing is read from Microsoft until the
    frame shows."""
    src = url(base + "/read", k=key)
    return ("<section class='card ax-section'><h2>Conversion goals</h2>"
            f"<p class='muted'>{e(INTRO)}</p>"
            f"<turbo-frame id='{FRAME}' src='{e(src)}' loading='lazy'>"
            f"<p class='muted' role='status'>{e(READING)}</p></turbo-frame></section>")


CSS = ("<style>.ax-msgoal-wrap{overflow-x:auto;max-width:100%}"
       ".ax-msgoal{border-collapse:collapse;font-size:.9rem;min-width:36rem;width:100%}"
       ".ax-msgoal th,.ax-msgoal td{text-align:left;padding:.4rem .5rem;border-bottom:1px solid var(--border);"
       "vertical-align:top}.ax-msgoal td{overflow-wrap:break-word;max-width:20rem}</style>")
