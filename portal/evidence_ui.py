"""The evidence behind a number, as one panel (round 125).

Jefe rejected the paper receipt look (the cream paper, the torn edge, the
barcode, the tilted VERIFIED stamp): "Replace it everywhere". Codex's round
124 review proposed this panel; this is our version of it, in the product's
own voice. What the old paper proved stays, and nothing new is claimed:

  * the result, its window and the calculation that produced it, with the
    unrounded inputs one click away
  * the source and when it was last synced and checked for freshness, as
    facts, never as a stamp: a fresh table says nothing about which days
    were read (Codex's round 124 review, F03)
  * collection as its own status, from the collection receipts (coverage.py):
    every day collected, days missing, partly collected, or not verified. A
    missing record is never read as zero, and never shown as a pass
  * the agency's follow up, when there is one and the viewer may open it
  * the full record the reference number is the digest of, unshortened,
    and a saved view that keeps what was true when it was saved beside a
    link to the same calculation now

Pure: a record in, escaped HTML out. Nothing here recomputes a number,
changes a collection status or claims an outcome. The routes and the stored
records keep their old names (/c/<slug>/receipt, clients/<slug>/receipts),
so every link already sent still opens.
"""
from __future__ import annotations

import html
import json
import urllib.parse

UNAVAILABLE = "Not recorded"

# The collection status in words: (label, tone, what it means).
STATUS = {
    "complete": ("Every day collected", "good",
                 "Every day in this window was read by a recorded collection. That says the data was collected; "
                 "it does not say how the result was attributed."),
    "incomplete": ("Days missing", "warn",
                   "Some days in this window were never collected, so the number above can be short. Look at the "
                   "missing days before deciding anything on it."),
    "partial": ("Partly collected", "warn",
                "Every day was read, but some only by a flagged or empty read, so the window is not claimed "
                "complete."),
    "unknown": ("Collection not verified", "neutral",
                "The collection records cannot confirm every day in this window yet. A day without a record is "
                "never counted as zero."),
}
INPUT_LABEL = {"spend": "Spend", "results": "Results", "link_clicks": "Link clicks",
               "impressions": "Impressions", "crm_count": "CRM count"}
NOT_CHECKED = ("Collection not verified", "neutral",
               "Collection was not checked for this view, so nothing is claimed about which days were read.")


def e(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def safe_href(value) -> str:
    """A link the panel may render: a path inside the product, or an
    ordinary web address. Anything else (javascript:, data:, a protocol
    relative //host) is dropped."""
    value = str(value or "")
    parts = urllib.parse.urlsplit(value)
    if parts.scheme in ("http", "https") and parts.netloc:
        return value
    if not parts.scheme and not parts.netloc and value.startswith("/") and not value.startswith("//"):
        return value
    return ""


def _ranges(ranges) -> str:
    return "; ".join(str(a) if a == b else f"{a} to {b}" for a, b in (tuple(x) for x in ranges or []))


def _facts(items) -> str:
    return ("<dl class='ev-facts'>"
            + "".join(f"<div><dt>{e(k)}</dt><dd>{e(v)}</dd></div>" for k, v in items)
            + "</dl>")


PARTIAL_UNPROVEN = ("Partly collected", "warn",
                    "Some days had only a flagged or empty read, and other days cannot be checked yet. The records "
                    "do not show that every day in this window was read.")


def _read_unproven(collection: dict) -> bool:
    """A partial window whose other days are not all proven read (Codex's
    round 125 review, R125-03). Records saved before round 126 carry no
    read_complete, so their own ranges decide."""
    if collection.get("read_complete") is False:
        return True
    if collection.get("read_complete") is True:
        return False
    if any(collection.get(k) for k in ("missing", "unverified", "unknown_before", "unknown_after")):
        return True
    return any(str((r or {}).get("state") or "") in ("unknown", "incomplete") or (r or {}).get("unverified")
               or (r or {}).get("unknown_before") or (r or {}).get("unknown_after")
               for r in (collection.get("reports") or {}).values())


def status_of(collection) -> tuple:
    if collection is None:
        return NOT_CHECKED
    state = str((collection or {}).get("state") or "unknown")
    if state == "partial" and _read_unproven(collection):
        return PARTIAL_UNPROVEN
    return STATUS.get(state, STATUS["unknown"])


def render(record: dict, reference: str, *, client_name: str = "", label: str = "", collection=None,
           calculated_at: str = "", saved_at: str = "", current_href: str = "", repair_href: str = "",
           note: str = "", note_title: str = "Source note", comparison=None, heading: str = "h1",
           follow_note: str = "") -> str:
    """The panel. `record` is the canonical record (dashboard.receipt_record);
    `collection` its window's collection state (coverage.window_state), None
    when it was not checked, in which case the record's own copy is used if
    it has one. `saved_at` makes it the saved view. `comparison` is a list of
    (label, value) shown beside the result (Meta's own figure next to a CRM
    count). Every string is escaped."""
    rec = record or {}
    if collection is None:
        collection = rec.get("completeness")
    status, tone, meaning = status_of(collection)
    col = collection or {}
    window = [str(x) for x in (rec.get("window") or [])]
    dates = " to ".join(window) if window else UNAVAILABLE
    title = label or str(rec.get("metric") or "Result").replace("_", " ").capitalize()
    h = heading if heading in ("h1", "h2") else "h1"
    sub = h.replace("1", "2") if h == "h1" else "h3"
    value = rec.get("value")
    value = UNAVAILABLE if value in (None, "") else value
    moment = (f"Saved {saved_at[:16].replace('T', ' ')}" if saved_at else
              f"Calculated {calculated_at}" if calculated_at else "Calculated when this page opened")
    compare = "".join(f"<div class='ev-compare'><span>{e(k)}</span><b>{e(v)}</b></div>"
                      for k, v in (comparison or []))
    now_link = (f"<a class='ev-action' href='{e(current_href)}'>See it calculated now</a>"
                if safe_href(current_href) else "")
    facts = [("Client", client_name or rec.get("slug") or UNAVAILABLE), ("Reporting window", dates),
             ("Campaign", rec.get("scope") or "All campaigns"),
             ("Result definition", rec.get("lens_label") or UNAVAILABLE)]
    # The inputs exactly as computed, unrounded. The CRM count is an input
    # only of a CRM view; every other missing input says so in words.
    operands = [(k, v) for k, v in (rec.get("operands") or {}).items()
                if not (k == "crm_count" and not rec.get("crm"))]
    inputs = (_facts([(INPUT_LABEL.get(str(k), str(k).replace("_", " ").capitalize()),
                       UNAVAILABLE if v is None else v) for k, v in operands])
              if operands else "<p class='ev-help'>No inputs were recorded.</p>")
    source = _facts([("Source", rec.get("source") or UNAVAILABLE),
                     ("Last sync recorded", rec.get("synced_at") or UNAVAILABLE),
                     ("Last freshness check", rec.get("verified_at") or UNAVAILABLE)])
    detail = []
    if col.get("missing"):
        detail.append(("Days not collected", _ranges(col["missing"])))
    if col.get("partial"):
        detail.append(("Flagged or empty reads", _ranges(col["partial"])))
    if col.get("unverified"):
        detail.append(("Written under no account", _ranges(col["unverified"])))
    if col.get("unknown_before"):
        detail.append(("Before receipts began", f"Days before {col['unknown_before']} cannot be verified"))
    if col.get("unknown_after"):
        detail.append(("Not read yet", f"Days from {col['unknown_after']} have not been read yet"))
    follow = (f"<a class='ev-action' href='{e(repair_href)}'>Open the follow up</a>"
              if safe_href(repair_href) else "")
    provenance = ("Saved as it was shown on that day. A later sync or import changes what the same calculation "
                  "returns; that is a new view with its own reference, and this one stays as it was."
                  if saved_at else
                  "Calculated from the tables when this page opened, by the same query the dashboard runs. A later "
                  "sync or import can change it.")
    record_json = json.dumps(rec, indent=2, sort_keys=True, default=str, ensure_ascii=False)
    return (
        f"<section class='ev-panel' aria-label='Evidence for this number' data-ref='{e(reference)}'>"
        f"<div class='ev-head'><div><p class='ev-kicker'>Evidence</p>"
        f"<{h} class='ev-title'>{e(title)}</{h}>"
        f"<p class='ev-sub'>{e(client_name or rec.get('slug') or '')} &middot; {e(dates)}</p></div>"
        f"<span class='ev-status ev-{tone}'>{e(status)}</span></div>"
        f"<div class='ev-result'><div><p class='ev-caption'>Reported value</p>"
        f"<p class='ev-value'>{e(value)}</p><p class='ev-caption'>{e(moment)}</p></div>"
        + (f"<div class='ev-side'>{compare}{now_link}</div>" if compare or now_link else "")
        + "</div>"
        f"<div class='ev-grid'><section class='ev-block'><{sub}>How it is calculated</{sub}>"
        f"<p class='ev-formula'>{e(rec.get('formula') or UNAVAILABLE)}</p>{_facts(facts)}"
        f"<details class='ev-more'><summary>Calculation inputs</summary>{inputs}</details></section>"
        f"<section class='ev-block'><{sub}>Source and freshness</{sub}>{source}"
        "<p class='ev-help'>Freshness says when the tables were last checked. Data quality, below, says which days "
        "were actually read. They are separate on purpose.</p></section></div>"
        f"<section class='ev-quality ev-{tone}'><div><{sub}>Data quality</{sub}><p>{e(meaning)}</p>"
        + (_facts(detail) if detail else "")
        + (f"<p class='ev-help'>{e(follow_note)}</p>" if follow_note else "")
        + f"</div>{follow}</section>"
        + (f"<section class='ev-block ev-note'><{sub}>{e(note_title)}</{sub}><p>{e(note)}</p></section>" if note else "")
        + f"<div class='ev-foot'><p>{e(provenance)}</p><span>Reference {e(reference)}</span></div>"
        f"<details class='ev-more ev-record'><summary>Technical record</summary><pre>{e(record_json)}</pre></details>"
        "<div class='ev-export'><button type='button' class='btn' onclick='window.print()'>Save as PDF</button></div>"
        "</section>")
