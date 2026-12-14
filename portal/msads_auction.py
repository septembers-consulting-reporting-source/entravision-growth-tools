"""Manage campaign for Microsoft Ads: one campaign's auction insights
(round 287, docket M2 slice 9), read only and on demand.

Google's auction insights reach the portal only as a CSV a person exports
and uploads (optimization_jobs.auction_import). Microsoft answers them
directly (Ad Insight GetAuctionInsightData), so a campaign's detail gets a
lazy frame that reads the last 30 full days: each competing display domain
with its impression share, overlap, position above, top of page, absolute
top of page and outranking share.

Microsoft's page calls these rates percentages but does not say whether a
value is 0 to 1 or 0 to 100, so they are shown as Microsoft gives them
until a live read on the test account settles it.

Pure: no Flask, no store, no Microsoft. The route (ads_routes) reads.
Every value from Microsoft is escaped here.
"""
from __future__ import annotations

import datetime as dt
import html
import urllib.parse

e = html.escape

DAYS = 30
SHOW = 50
FAILED = "Microsoft did not answer for this campaign's auction insights, so they are not shown"
EMPTY = ("Microsoft has no auction insights for this campaign in the last 30 days. It makes none for a new "
         "campaign or one with too few impressions.")
UNIT = "Rates are shown as Microsoft gives them."

_COLS = (("Display domain", "domain"), ("Impression share", "ImpressionShare"), ("Overlap rate", "OverlapRate"),
         ("Position above rate", "AboveRate"), ("Top of page rate", "TopOfPageRate"),
         ("Absolute top of page rate", "AbsoluteTopOfPageRate"), ("Outranking share", "OutrankingShare"))


def frame_id(campaign_id: str) -> str:
    return f"msauc-{campaign_id}"


def url(base: str, campaign_id: str, key: str | None) -> str:
    q = {"campaignId": campaign_id}
    if key:
        q["k"] = key
    return f"{base}/auction?" + urllib.parse.urlencode(q)


def window(today: dt.date) -> tuple[dt.date, dt.date]:
    """The last DAYS full days, ending yesterday in the account's calendar."""
    end = today - dt.timedelta(days=1)
    return end - dt.timedelta(days=DAYS - 1), end


def lazy(base: str, campaign_id: str, key: str | None) -> str:
    src = e(url(base, campaign_id, key), quote=True)
    return (f"<h4>Auction insights, last {DAYS} days</h4><turbo-frame id='{e(frame_id(campaign_id), quote=True)}' "
            f"src='{src}' loading='lazy'><p class='muted' role='status'>Reading auction insights from "
            "Microsoft.</p></turbo-frame>")


def _num(v) -> str:
    if v is None:
        return ""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    if f != f:
        return ""
    return f"{f:,.2f}"


def body(got: dict, start: dt.date | None = None, end: dt.date | None = None) -> str:
    rows = [r for r in (got or {}).get("rows") or [] if isinstance(r, dict)]
    span = (f" From {start:%b} {start.day} to {end:%b} {end.day}, {end.year}." if start and end else "")
    if not rows:
        return f"<p class='muted'>{e(EMPTY)}{e(span)}</p>"
    shown = rows[:SHOW]
    more = (f" The {SHOW} with the most impression share of {len(rows):,} are shown." if len(rows) > SHOW else "")
    head = "".join(f"<th scope='col'>{e(label)}</th>" for label, _ in _COLS)
    trs = []
    for r in shown:
        cells = [f"<td>{e(str(r.get('domain') or '') or 'Not named by Microsoft')}</td>"]
        for _, k in _COLS[1:]:
            v = _num(r.get(k))
            cells.append(f"<td class='num'>{e(v)}</td>" if v else "<td class='muted'>none</td>")
        trs.append("<tr>" + "".join(cells) + "</tr>")
    return (CSS + f"<p class='muted'>{e(UNIT)}{e(span)}{e(more)}</p>"
            "<div class='ax-msauc-wrap'><table class='ax-msauc'>"
            f"<thead><tr>{head}</tr></thead><tbody>{''.join(trs)}</tbody></table></div>")


def failed(message: str, retry: str) -> str:
    return (f"<p class='ax-note bad' role='status'>{e(FAILED)}: {e(str(message)[:300])}. "
            f"<a href='{e(retry, quote=True)}'>Try again</a></p>")


def note(text: str) -> str:
    return f"<p class='muted' role='status'>{e(text)}</p>"


def framed(campaign_id: str, inner: str) -> str:
    return f"<turbo-frame id='{e(frame_id(campaign_id), quote=True)}'>{inner}</turbo-frame>"


CSS = ("<style>.ax-msauc-wrap{overflow-x:auto;max-width:100%}"
       ".ax-msauc{border-collapse:collapse;font-size:.85rem}"
       ".ax-msauc th,.ax-msauc td{text-align:left;padding:.35rem .5rem;border-bottom:1px solid var(--border);"
       "vertical-align:top;white-space:nowrap}"
       ".ax-msauc td.num{text-align:right;font-variant-numeric:tabular-nums}</style>")
