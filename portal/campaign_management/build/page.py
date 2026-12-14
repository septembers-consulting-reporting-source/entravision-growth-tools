"""Round 842 (campaign management survey, round 9 part 2b; the owner's decision of Nov 15, Q1): the body of
a build's review page, `/c/<slug>/manage/builds/<build_id>`. The host owns the route, the sign in and the
page frame (survey 4.4: the package owns bodies, the host owns the frame).

    review_body(record, client_name="", people=True) -> html
    missing_body(message) -> html
    builds_list(rows, slug, people=True) -> html   (round 843: the Builds card on Manage)

Round 843 (decision Q1, and review note R842-S1): `people=False` (the client's own sign in) shows "your
agency" in place of the email addresses of who drafted and who approved a build.

Read only: no form, no button, nothing that sends. Approving and sending come in round 10. Every stored
field is escaped (build_sets rule R840-S3), and a tagged address is shown as text, never as a link. The
style is a small scoped sheet in the body itself, so the page loads nothing more. Pure, standard library
only.
"""
from html import escape
from urllib.parse import quote

STATE_LABEL = {"drafted": "Drafted, waiting for review", "refused": "Refused"}
COUNT_LABELS = (("campaigns", "Campaigns"), ("ad_groups", "Ad groups"), ("keywords", "Keywords"), ("ads", "Ads"),
                ("negatives", "Negatives"), ("shared_lists", "Shared lists"), ("operations", "Changes"))
KIND_LABEL = {"campaign": "Campaign", "assets": "Assets"}

CSS = (
    ".cmb{max-width:880px}"
    ".cmb h1{font-size:22px;margin:0 0 4px}"
    ".cmb .cmb-sub{color:var(--muted,#5f6b7a);margin:0 0 12px;overflow-wrap:anywhere}"
    ".cmb .cmb-pill{display:inline-block;padding:2px 10px;border-radius:999px;font-size:13px;font-weight:600;"
    "background:#e8f1fb;color:#1d4f8f}"
    ".cmb .cmb-pill.refused{background:#fdecea;color:#9b1c1c}"
    ".cmb .cmb-note{border-left:3px solid #1d4f8f;padding:8px 12px;background:#f5f8fc;margin:12px 0}"
    ".cmb section{margin:18px 0}"
    ".cmb h2{font-size:16px;margin:0 0 8px}"
    ".cmb ul{margin:0;padding-left:20px}"
    ".cmb li{margin:4px 0;overflow-wrap:anywhere}"
    ".cmb .blk{color:#9b1c1c}"
    ".cmb .cmb-counts{display:grid;grid-template-columns:repeat(auto-fill,minmax(110px,1fr));gap:8px}"
    ".cmb .cmb-count{border:1px solid #dde3ea;border-radius:8px;padding:8px}"
    ".cmb .cmb-count b{display:block;font-size:18px}"
    ".cmb .cmb-count span{font-size:12px;color:var(--muted,#5f6b7a)}"
    ".cmb .cmb-draft{border:1px solid #dde3ea;border-radius:8px;padding:10px;margin:0 0 8px;overflow-wrap:anywhere}"
    ".cmb .cmb-muted{color:var(--muted,#5f6b7a);font-size:13px}"
    ".cmb .cmb-nw{white-space:nowrap}"
)


def _account(cid):
    d = "".join(c for c in str(cid or "") if c.isdigit())
    return f"{d[:3]}-{d[3:6]}-{d[6:]}" if len(d) == 10 else ""


def _number(n):
    return f"{n:,}" if isinstance(n, int) and not isinstance(n, bool) else "0"


def _checks(checks):
    if not checks:
        return "<p class='cmb-muted'>No check found anything.</p>"
    rows = []
    for f in sorted(checks, key=lambda f: f.get("level") != "block"):   # blocks first, as stored or not
        block = f.get("level") == "block"
        where = f" ({escape(str(f.get('where') or ''))})" if f.get("where") else ""
        rows.append(f"<li class='{'blk' if block else 'wrn'}'><b>{'Blocks' if block else 'Note'}:</b> "
                    f"{escape(str(f.get('message') or ''))}{where} <span class='cmb-muted'>"
                    f"{escape(str(f.get('code') or ''))}</span></li>")
    return "<ul>" + "".join(rows) + "</ul>"


def _drafts(drafts):
    if not drafts:
        return "<p class='cmb-muted'>Nothing was drafted.</p>"
    out = []
    for d in drafts:
        checked = ("Google checked it." if d.get("validated") is True else
                   f"Google has not checked it: {escape(str(d.get('why_not') or 'not asked yet'))}.")
        deps = d.get("depends_on") or []
        after = f" Waits for {escape(', '.join(str(x) for x in deps))}." if deps else ""
        out.append(f"<div class='cmb-draft'><b>{escape(str(d.get('draft_id') or ''))}: "
                   f"{escape(KIND_LABEL.get(d.get('kind'), str(d.get('kind') or '')))}</b>"
                   f"<div>{escape(str(d.get('summary') or ''))}</div>"
                   f"<div class='cmb-muted'>{_number(d.get('operations'))} changes. {checked}{after}</div></div>")
    return "".join(out)


def _preview(preview):
    p = preview if isinstance(preview, dict) else {}
    counts = p.get("counts") if isinstance(p.get("counts"), dict) else {}
    tiles = "".join(f"<div class='cmb-count'><b>{_number(counts.get(k))}</b><span>{label}</span></div>"
                    for k, label in COUNT_LABELS if k in counts)
    lines = "".join(f"<li>{escape(str(x))}</li>" for x in (p.get("lines") or []))
    tagged = "".join(f"<li>{escape(str(t.get('ad') or ''))}: {escape(str(t.get('url') or ''))} "
                     f"<span class='cmb-muted'>tracking from {escape(str(t.get('tracking_from') or ''))}</span></li>"
                     for t in (p.get("tagged_urls") or []) if isinstance(t, dict))
    out = (f"<div class='cmb-counts'>{tiles}</div>" if tiles else "")
    out += f"<ul>{lines}</ul>" if lines else ""
    out += f"<h2>Tagged addresses</h2><ul>{tagged}</ul>" if tagged else ""
    return out or "<p class='cmb-muted'>Nothing to preview.</p>"


AGENCY = "your agency"


def _source(rec, people=True):
    s = rec.get("source") if isinstance(rec.get("source"), dict) else {}
    bits = []
    if s.get("estimate_id"):
        v = f", version {int(s['version'])}" if isinstance(s.get("version"), int) else ""
        bits.append(f"From estimate {escape(str(s['estimate_id']))}{v}")
    if s.get("approved_by"):
        on = f" on {escape(str(s.get('approved_at') or '')[:10])}" if s.get("approved_at") else ""
        bits.append(f"approved by {escape(str(s['approved_by'])) if people else AGENCY}{on}")
    who = escape(str(rec.get('created_by') or '')) if people else AGENCY
    drafted = (f"Drafted by {who} at "
               f"{escape(str(rec.get('created_at') or '').replace('T', ' ').replace('Z', ' UTC'))}")
    return ". ".join(x for x in (", ".join(bits), drafted) if x) + "."


def review_body(rec, client_name="", people=True):
    """The review page's body for a stored build set (build_sets.get's answer)."""
    state = rec.get("state")
    acct = _account(rec.get("customer_id"))
    who = escape(str(client_name or rec.get("client_slug") or ""))
    sub = who + (f", Google Ads account <span class='cmb-nw'>{acct}</span>" if acct else "")
    note = ("Nothing has been sent. Everything in this build is created paused when it is sent, and sending "
            "from this page comes in a later step." if state == "drafted" else
            "This build was refused, so it cannot be sent. Fix what blocks it and draft it again.")
    return (
        f"<style>{CSS}</style><div class='cmb'>"
        f"<h1>Build review <span class='cmb-pill{' refused' if state == 'refused' else ''}'>"
        f"{escape(STATE_LABEL.get(state, str(state or '')))}</span></h1>"
        f"<p class='cmb-sub'>{sub}</p>"
        f"<p class='cmb-muted'>{_source(rec, people)} Build {escape(str(rec.get('build_id') or ''))}.</p>"
        f"<div class='cmb-note'>{note}</div>"
        f"<section><h2>Checks</h2>{_checks(rec.get('checks') or [])}</section>"
        f"<section><h2>What would be built</h2>{_drafts(rec.get('drafts') or [])}</section>"
        f"<section><h2>Preview</h2>{_preview(rec.get('preview'))}</section>"
        "</div>")


def missing_body(message):
    """A short card when the build cannot be shown (unreadable, or the store did not answer)."""
    return (f"<style>{CSS}</style><div class='cmb'><h1>Build review</h1>"
            f"<div class='cmb-note'>{escape(str(message or ''))}</div></div>")


def _when(at):
    return escape(str(at or "").replace("T", " ").replace("Z", " UTC"))


def builds_list(rows, slug, people=True):
    """The Builds card on the client's Manage page (decision Q1): the newest build sets, each linked to
    its review page. `rows` are build_sets.recent's summary rows."""
    head = "<div class='card cmb-list'><h2>Builds</h2>"
    if not rows:
        return (f"<style>{LIST_CSS}</style>{head}<p class='muted'>No build yet. A build shows here when an "
                "approved estimate is drafted into this client's account.</p></div>")
    items = []
    for r in rows:
        bid = str(r.get("build_id") or "")
        href = f"/c/{quote(str(slug), safe='')}/manage/builds/{quote(bid, safe='')}"
        state = r.get("state")
        n = r.get("campaigns") if isinstance(r.get("campaigns"), int) else 0
        est = (f", estimate {escape(str(r['estimate_id']))}" if r.get("estimate_id") else "")
        by = escape(str(r.get("created_by") or "")) if people else AGENCY
        blocks = r.get("blocks") if isinstance(r.get("blocks"), int) else 0
        why = f", {blocks} blocking check{'' if blocks == 1 else 's'}" if blocks else ""
        items.append(f"<li><a href='{escape(href, quote=True)}' data-turbo-frame='_top'>"
                     f"{f'{n} campaign' + ('' if n == 1 else 's') if n else 'Build'}{est}</a> "
                     f"<span class='cmb-pill{' refused' if state == 'refused' else ''}'>"
                     f"{escape(STATE_LABEL.get(state, str(state or '')))}</span>"
                     f"<div class='cmb-muted'>Drafted by {by} at {_when(r.get('created_at'))}{why}</div></li>")
    return f"<style>{LIST_CSS}</style>{head}<ul class='cmb-rows'>{''.join(items)}</ul></div>"


LIST_CSS = (".cmb-list .cmb-rows{list-style:none;margin:0;padding:0;display:grid;gap:10px}"
            ".cmb-list .cmb-rows li{overflow-wrap:anywhere}"
            ".cmb-list .cmb-pill{display:inline-block;padding:1px 8px;border-radius:999px;font-size:12px;"
            "font-weight:600;background:#e8f1fb;color:#1d4f8f}"
            ".cmb-list .cmb-pill.refused{background:#fdecea;color:#9b1c1c}"
            ".cmb-list .cmb-muted{color:var(--muted,#5f6b7a);font-size:13px}")
