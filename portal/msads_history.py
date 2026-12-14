"""Microsoft Ads change history (round 284, docket M2 slice 6), read only.

Google's Manage has a Change history tab (round 83, change_history.py).
This is Microsoft's: the account's SearchCampaignChangeHistoryReport, read
on demand when a person opens the page, never on another page's first
paint and never by a scheduled pass.

A Microsoft report is built asynchronously: submit, then poll. The route
submits once, polls inside the interactive budget, and when Microsoft is
still building it keeps the request id (never submits again) and says so
with a Check again link. A built history is kept ten minutes.

This module is pure: windows, row shaping and the markup. The route
(ads_routes) reads. Every value from Microsoft is escaped here.
"""
from __future__ import annotations

import datetime as dt
import re
from html import escape as _esc
from urllib.parse import urlencode

DAYS = (7, 30, 90)            # Microsoft keeps about three months of change history
DEFAULT_DAYS = 7
SHOW = 200                    # rows on the page, newest first; a panel, not an export
FRAME = "msh-read"
KEEP_ROWS = 600.0             # seconds a built history is kept
KEEP_PENDING = 900.0          # seconds a request id Microsoft is still building is kept
POLL_WAITS = (1.0, 2.0, 3.0)  # seconds between polls inside one open
LOW_TIME = 6.0                # seconds of the budget a download and parse needs

PENDING = ("Microsoft is still building this history. It usually takes under a minute. Nothing is "
           "submitted again; check again to see it.")
FAILED = "The change history could not be read from Microsoft"
EMPTY = "Microsoft shows no changes in this window."
LAG = "Microsoft says a change can take about an hour to show here."

_COLS = (("When", "when"), ("Changed by", "by"), ("Tool", "tool"), ("What", "item"), ("Field", "field"),
         ("Change", "how"), ("Before", "old"), ("After", "new"), ("Campaign", "campaign"), ("Ad group", "ad_group"))
_STAMP = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp][Mm])?$")


def e(v) -> str:
    return _esc(str(v if v is not None else ""), quote=True)


def clean_days(raw) -> int:
    """The window in days: one of DAYS, else the default (never a 400 for
    an odd link)."""
    try:
        d = int(str(raw or "").strip())
    except ValueError:
        return DEFAULT_DAYS
    return d if d in DAYS else DEFAULT_DAYS


def window(days: int, today: dt.date) -> tuple[dt.date, dt.date]:
    """[today - days + 1, today], in the account's calendar."""
    return today - dt.timedelta(days=days - 1), today


def _sort_key(raw: str):
    """Microsoft's DateTime as a sortable tuple. ISO ("2026-10-11 14:03:00",
    "2026-10-11T14:03:00") and US ("10/11/2026 2:03:00 PM") both sort; a
    stamp neither reads sorts last, never raises."""
    s = str(raw or "").strip()
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "").replace("T", " "))
        return (1, t.isoformat())
    except ValueError:
        pass
    m = _STAMP.match(s)
    if m:
        mo, d, y, h, mi, sec, ap = m.groups()
        h = int(h)
        if ap:
            h = h % 12 + (12 if ap.lower() == "pm" else 0)
        try:
            return (1, dt.datetime(int(y), int(mo), int(d), h, int(mi), int(sec or 0)).isoformat())
        except ValueError:
            pass
    return (0, s)


def shape(rows: list[dict]) -> list[dict]:
    """Report rows (raw strings by column name) as page rows, newest first."""
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        g = lambda k: str(r.get(k) or "").strip()  # noqa: E731
        out.append({"when": g("DateTime"), "by": g("ChangedBy"), "tool": g("Tool"), "item": g("ItemChanged"),
                    "field": g("AttributeChanged"), "how": g("HowChanged"), "old": g("OldValue"),
                    "new": g("NewValue"), "campaign": g("CampaignName"), "ad_group": g("AdGroupName"),
                    "campaign_id": "".join(ch for ch in g("CampaignId") if ch.isdigit()),
                    "_k": _sort_key(r.get("DateTime"))})
    out.sort(key=lambda x: x["_k"], reverse=True)
    for x in out:
        x.pop("_k", None)
    return out


def in_scope(rows: list[dict], scope) -> tuple[list[dict], int]:
    """Review R284-S1: a client that reads only some campaigns of a shared
    account sees only their rows. A row naming no campaign (an account
    level change) is left out for such a client too, and counted, so the
    page can say so. A client reading the whole account sees every row."""
    keep = {str(s) for s in scope or [] if str(s)}
    if not keep:
        return list(rows or []), 0
    out = [r for r in rows or [] if r.get("campaign_id") in keep]
    return out, len(rows or []) - len(out)


def url(base: str, **q) -> str:
    q = {k: v for k, v in q.items() if v not in (None, "")}
    return base + ("?" + urlencode(q) if q else "")


def _cell(v: str) -> str:
    v = v if v not in ("", "--") else ""
    if len(v) > 300:
        v = v[:300] + "…"
    return f"<td>{e(v)}</td>" if v else "<td class='muted'>none</td>"


def table(rows: list[dict], days: int, total: int | None = None, hidden: int = 0) -> str:
    """The history: a note on the window and the lag, then the newest SHOW
    rows. The table scrolls sideways inside its own box on a phone.
    `total` is how many there were (rows may be only the newest SHOW);
    `hidden` how many were left out as outside this client's campaigns."""
    total = len(rows) if total is None else total
    other = (f" {hidden:,} change{'s' if hidden != 1 else ''} outside this client's campaigns "
             f"{'are' if hidden != 1 else 'is'} not shown.") if hidden else ""
    if not rows:
        return f"<p class='muted' role='status'>{e(EMPTY)}{e(other)} {e(LAG)}</p>"
    shown = rows[:SHOW]
    note = (f"The newest {SHOW:,} of {total:,} changes in the last {days} days." if total > SHOW
            else f"{total:,} change{'s' if total != 1 else ''} in the last {days} days.") + other
    head = "".join(f"<th scope='col'>{e(label)}</th>" for label, _ in _COLS)
    body = "".join("<tr>" + "".join(_cell(r[k]) for _, k in _COLS) + "</tr>" for r in shown)
    return (f"<p class='muted'>{e(note)} {e(LAG)} Times are as Microsoft gives them, in the account's time "
            "zone when it is known.</p>"
            f"<div class='ax-mshist-wrap'><table class='ax-mshist'><thead><tr>{head}</tr></thead>"
            f"<tbody>{body}</tbody></table></div>")


def note(text: str) -> str:
    return f"<p class='muted' role='status'>{e(text)}</p>"


def pending(again: str) -> str:
    return (f"<p class='muted' role='status'>{e(PENDING)} "
            f"<a href='{e(again)}' data-turbo-frame='{FRAME}'>Check again</a></p>")


def failed(message: str, retry: str) -> str:
    return (f"<p class='ax-note bad' role='status'>{e(FAILED)}: {e(str(message)[:300])}. "
            f"<a href='{e(retry)}' data-turbo-frame='{FRAME}'>Try again</a></p>")


def framed(inner: str) -> str:
    return f"<turbo-frame id='{FRAME}'>{inner}</turbo-frame>"


def page(base: str, days: int, key: str = "") -> str:
    """The page body: the window links and a lazy frame. Nothing is read
    from Microsoft until the frame shows."""
    links = []
    for d in DAYS:
        on = d == days
        links.append(f"<a class='ax-sev{' on' if on else ''}' href='{e(url(base, days=d, k=key))}'"
                     + (" aria-current='page'" if on else "") + f">Last {d} days</a>")
    src = url(base + "/read", days=days, k=key)
    return ("<section class='card ax-section'><h2>Change history</h2>"
            "<p class='muted'>Who changed what in this Microsoft Ads account, read from Microsoft when you "
            "open this page.</p>"
            f"<nav class='ax-sevtabs' aria-label='Window'>{''.join(links)}</nav>"
            f"<turbo-frame id='{FRAME}' src='{e(src)}' loading='lazy'>"
            "<p class='muted' role='status'>Reading the change history from Microsoft.</p></turbo-frame>"
            "</section>")


CSS = ("<style>.ax-mshist-wrap{overflow-x:auto;max-width:100%}"
       ".ax-mshist{border-collapse:collapse;font-size:.85rem;min-width:56rem}"
       ".ax-mshist th,.ax-mshist td{text-align:left;padding:.35rem .5rem;border-bottom:1px solid var(--border);"
       "vertical-align:top}"
       ".ax-mshist td{overflow-wrap:break-word;max-width:18rem}"
       ".ax-mshist td:nth-child(-n+3),.ax-mshist td:nth-child(6){white-space:nowrap}</style>")
