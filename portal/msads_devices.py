"""Manage campaign for Microsoft Ads: one campaign's device bid adjustments
(round 286, docket M2 slice 8, part 0), read only and on demand.

Slice 8 will let Manage change a campaign's device bid adjustments
(UpdateCampaignCriterions). Microsoft's DeviceCriterion page leaves three
things open: the Type a read returns for the inner criterion, the
multiplier's unit and range, and whether a campaign with none must get all
three devices added first. So this part only reads: a campaign's detail
gets a lazy frame that reads its Device criterions and shows each device's
adjustment as Microsoft gives it, plus exactly what Microsoft returned, so
one open on the test account settles the shape before any write is built.

Pure: no Flask, no store, no Microsoft. The route (ads_routes) reads.
Every value from Microsoft is escaped here.
"""
from __future__ import annotations

import html
import urllib.parse

e = html.escape

DEVICES = ("Computers", "Smartphones", "Tablets")   # Microsoft's DeviceName values
FAILED = "Microsoft did not answer for this campaign's device adjustments, so they are not shown"
UNIT = "Adjustments are shown as Microsoft gives them."   # review R287-T4, the same wording rule
NONE = ("This campaign has no device adjustments, so Microsoft bids the same on computers, smartphones and "
        "tablets.")

_RAW = (("Criterion id", "id"), ("Device", "device"), ("Operating system", "os"), ("Outer type", "outer_type"),
        ("Criterion type", "type"), ("Bid type", "bid_type"), ("Multiplier", "multiplier"), ("Status", "status"))


def frame_id(campaign_id: str) -> str:
    return f"msdev-{campaign_id}"


def url(base: str, campaign_id: str, key: str | None) -> str:
    q = {"campaignId": campaign_id}
    if key:
        q["k"] = key
    return f"{base}/devices?" + urllib.parse.urlencode(q)


def lazy(base: str, campaign_id: str, key: str | None) -> str:
    """The detail's placeholder: Turbo reads it only once it shows, so the
    detail itself never waits on this read."""
    src = e(url(base, campaign_id, key), quote=True)
    return (f"<h4>Device bid adjustments</h4><turbo-frame id='{e(frame_id(campaign_id), quote=True)}' "
            f"src='{src}' loading='lazy'><p class='muted' role='status'>Reading device adjustments from "
            "Microsoft.</p></turbo-frame>")


def _num(v) -> str:
    if v is None or v == "":
        return ""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)[:40]
    if f != f:
        return ""
    return f"{f:g}"


def shape(rows: list[dict]) -> list[dict]:
    """The read's rows in device order (Computers, Smartphones, Tablets),
    anything else after, as Microsoft gave it."""
    out = [dict(r) for r in rows or [] if isinstance(r, dict)]
    order = {d.lower(): i for i, d in enumerate(DEVICES)}
    out.sort(key=lambda r: (order.get(str(r.get("device") or "").lower(), len(DEVICES)), str(r.get("id") or "")))
    return out


def body(rows: list[dict]) -> str:
    rows = shape(rows)
    if not rows:
        return (f"<p class='muted'>{e(NONE)}</p>"
                "<p class='muted'>This only reads; nothing here changes the account.</p>")
    pairs = []
    # Review R286-T2: only criterions in force are summed up; a paused or
    # deleted one stays in the table of what Microsoft returned.
    for r in [r for r in rows if str(r.get("status") or "").lower() in ("active", "")]:
        name = str(r.get("device") or "") or "A device Microsoft did not name"
        m = _num(r.get("multiplier"))
        val = m if m else "No adjustment given"
        if r.get("negative"):
            val = "Excluded"
        pairs.append((name, val))
    if not pairs:
        pairs.append(("Devices", "None in force"))
    dl = "<dl class='ax-msdl'>" + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in pairs) + "</dl>"
    head = "".join(f"<th scope='col'>{e(label)}</th>" for label, _ in _RAW)
    trs = "".join("<tr>" + "".join(f"<td>{e(_num(r.get(k)) if k == 'multiplier' else str(r.get(k) or ''))}</td>"
                                   for _, k in _RAW) + "</tr>" for r in rows)
    return (CSS + dl + f"<p class='muted'>{e(UNIT)}</p>"
            "<details class='ax-msdev-raw'><summary>What Microsoft returned</summary>"
            "<div class='ax-mshist-wrap'><table class='ax-mshist'>"
            f"<thead><tr>{head}</tr></thead><tbody>{trs}</tbody></table></div></details>"
            "<p class='muted'>This only reads; nothing here changes the account.</p>")


def failed(message: str, retry: str) -> str:
    return (f"<p class='ax-note bad' role='status'>{e(FAILED)}: {e(str(message)[:300])}. "
            f"<a href='{e(retry, quote=True)}'>Try again</a></p>")


def note(text: str) -> str:
    return f"<p class='muted' role='status'>{e(text)}</p>"


def framed(campaign_id: str, inner: str) -> str:
    return f"<turbo-frame id='{e(frame_id(campaign_id), quote=True)}'>{inner}</turbo-frame>"


CSS = ("<style>.ax-msdev-raw{margin:.4rem 0}.ax-msdev-raw summary{cursor:pointer}"
       ".ax-mshist-wrap{overflow-x:auto;max-width:100%}"
       ".ax-mshist{border-collapse:collapse;font-size:.85rem}"
       ".ax-mshist th,.ax-mshist td{text-align:left;padding:.35rem .5rem;border-bottom:1px solid var(--border);"
       "vertical-align:top;white-space:nowrap}</style>")
