"""Round 501 (H11.3): the campaign journey screen on the GA4 Landing pages area.

Shows only with cj=1 on the URL (area=pages); without it nothing here runs
and the Landing pages area renders byte for byte as before. The numbers come
from portal/campaign_journey.py (round 500); this module only draws them.

  * a campaign picker: a plain GET form of checkboxes (cjc, repeated), so it
    works without JavaScript;
  * a treemap of landing pages as inline SVG: the squarified layout is
    computed here, tile area by sessions, fill by conversion rate on one blue
    ramp with a legend; every tile is a link with an aria label;
  * a drill panel for one page (cjp): events, time per view and per user,
    and next pages, with every note the builders return.

All page and campaign strings are escaped with html.escape.
"""
from __future__ import annotations

import html
import urllib.parse

PREVIEW_ARG, PREVIEW_VALUE = "cj", "1"
CAMP_ARG, PAGE_ARG = "cjc", "cjp"
MAX_TILES = 40
NEXT_NOTE = "Next pages come from referrers, not full session paths."
# Two layouts, one shown by width (CSS below): wide for desktop, tall for phones.
WIDE, TALL = (1000.0, 520.0), (400.0, 560.0)
# One hue (blue), light to dark. A tile with no rate is neutral grey.
RAMP_LO, RAMP_HI, NO_RATE = (0xE3, 0xEE, 0xFB), (0x0B, 0x3D, 0x91), "#d9dadc"


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


def is_on(args) -> bool:
    return (args.get(PREVIEW_ARG) or "") == PREVIEW_VALUE


def picked_from(args) -> list[str]:
    """The cjc values, trimmed and capped, in the order given."""
    get = getattr(args, "getlist", None)
    raw = get(CAMP_ARG) if get else ([args.get(CAMP_ARG)] if args.get(CAMP_ARG) else [])
    out = []
    for v in raw or []:
        v = str(v or "").strip()[:200]
        if v and v not in out:
            out.append(v)
    return out[:50]


def page_from(args) -> str:
    return str(args.get(PAGE_ARG) or "").strip()[:500]


# ------------------------------------------------------------------ layout

def _worst(row, side):
    s = sum(row)
    if s <= 0 or side <= 0:
        return float("inf")
    return max(max(side * side * r / (s * s), (s * s) / (side * side * r)) for r in row)


def squarify(values, x, y, w, h) -> list[tuple]:
    """Squarified treemap (Bruls, Huizing, van Wijk). values: positive
    numbers, largest first is best. Returns (x, y, w, h) per value in the
    same order; areas are proportional to the values and every rect lies
    inside the box."""
    vals = [float(v) for v in values]
    total = sum(vals)
    if not vals or total <= 0 or w <= 0 or h <= 0:
        return [(x, y, 0.0, 0.0) for _ in vals]
    scaled = [v * w * h / total for v in vals]
    rects: list = []
    i = 0
    while i < len(scaled):
        side = min(w, h)
        row = [scaled[i]]
        j = i + 1
        while j < len(scaled) and _worst(row + [scaled[j]], side) <= _worst(row, side):
            row.append(scaled[j])
            j += 1
        s = sum(row)
        if w >= h:  # lay the row as a column on the left
            cw = s / h if h else 0.0
            cy = y
            for r in row:
                rh = r / cw if cw else 0.0
                rects.append((x, cy, cw, rh))
                cy += rh
            x, w = x + cw, max(0.0, w - cw)
        else:  # lay the row along the top
            rh = s / w if w else 0.0
            cx = x
            for r in row:
                rw = r / rh if rh else 0.0
                rects.append((cx, y, rw, rh))
                cx += rw
            y, h = y + rh, max(0.0, h - rh)
        i = j
    return rects


# ------------------------------------------------------------------ color

def ramp(rate, top) -> str:
    """The fill for a rate on the one hue ramp: 0 is the lightest, `top`
    (the legend's top) the darkest. None is grey (no rate)."""
    if rate is None:
        return NO_RATE
    t = 0.0 if not top or top <= 0 else max(0.0, min(1.0, float(rate) / float(top)))
    c = [round(lo + (hi - lo) * t) for lo, hi in zip(RAMP_LO, RAMP_HI)]
    return "#%02x%02x%02x" % tuple(c)


def ink(fill: str) -> str:
    """Dark or white text, whichever reads on the fill."""
    r, g, b = (int(fill[i:i + 2], 16) for i in (1, 3, 5))
    return "#0f1a2b" if (0.299 * r + 0.587 * g + 0.114 * b) > 150 else "#ffffff"


def legend_top(rows) -> float:
    """The top of the legend: the largest rate, rounded up to a tidy step,
    at least 1%."""
    rates = [r["rate"] for r in rows if r.get("rate") is not None]
    hi = max(rates) if rates else 0.0
    for step in (0.01, 0.02, 0.05, 0.1, 0.2, 0.25, 0.5, 1.0, 2.0, 5.0):
        if hi <= step:
            return step
    return float(int(hi) + 1)


def pct(v) -> str:
    if v is None:
        return "no rate"
    p = v * 100
    return f"{p:.1f}%" if p < 10 else f"{p:.0f}%"


def num(v) -> str:
    return f"{float(v or 0):,.0f}"


def secs(v) -> str:
    if v is None:
        return "not read"
    s = int(round(float(v)))
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


# ------------------------------------------------------------------ pieces

def _href(ctx, campaigns, page="") -> str:
    q = "".join(f"&{CAMP_ARG}={urllib.parse.quote(c, safe='')}" for c in campaigns)
    if page:
        q += f"&{PAGE_ARG}={urllib.parse.quote(page, safe='')}"
    return ctx.get("href", "") + q + ("#cj-drill" if page else "#cj")


def picker(camps, picked, ctx) -> str:
    head = "<h3>Campaigns</h3>"
    if camps is None:
        return head + "<p class='muted'>The campaign list could not be read just now.</p>"
    if not camps:
        return head + "<p class='muted'>No campaigns brought landing sessions in this window.</p>"
    on = set(picked)
    boxes = "".join(
        f"<label class='cj-pick'><input type='checkbox' name='{CAMP_ARG}' value='{esc(c['name'])}'"
        f"{' checked' if c['name'] in on else ''}> <span>{esc(c['name'])}</span> "
        f"<small class='muted'>{num(c.get('sessions'))} sessions</small></label>"
        for c in camps)
    say = ("All campaigns are included. Pick some to narrow the map." if not picked else
           f"{len(picked)} of {len(camps)} campaigns picked.")
    return (head + f"<form method='get' action='{esc(ctx.get('action', ''))}' class='cj-form'>"
            + (ctx.get("hidden") or "")
            + f"<input type='hidden' name='{PREVIEW_ARG}' value='{PREVIEW_VALUE}'>"
            + f"<fieldset><legend class='small'>{esc(say)}</legend><div class='cj-picks'>{boxes}</div></fieldset>"
            + "<p><button type='submit'>Show pages</button> "
            + f"<a class='small' href='{esc(_href(ctx, []))}'>Clear picks</a></p></form>")


def _svg(rows, top, picked, ctx, size, cls) -> str:
    W, H = size
    rects = squarify([r["sessions"] for r in rows], 0.0, 0.0, W, H)
    tiles = []
    for r, (x, y, w, h) in zip(rows, rects):
        fill = ramp(r.get("rate"), top)
        label = (f"{r['page']}, {num(r['sessions'])} sessions, conversion rate "
                 f"{pct(r.get('rate'))}{' (a floor)' if r.get('rate_floor') else ''}")
        txt = ""
        if w >= 60 and h >= 34:
            chars = max(3, int((w - 10) / 7.2))
            name = r["page"] if len(r["page"]) <= chars else r["page"][:chars - 1] + "…"
            txt = (f"<text x='{x + 6:.1f}' y='{y + 18:.1f}' fill='{ink(fill)}' font-size='13'>{esc(name)}</text>"
                   f"<text x='{x + 6:.1f}' y='{y + 33:.1f}' fill='{ink(fill)}' font-size='11'>"
                   f"{num(r['sessions'])} &middot; {esc(pct(r.get('rate')))}</text>")
        cur = " class='on'" if r["page"] == ctx.get("page") else ""
        tiles.append(f"<a href='{esc(_href(ctx, picked, r['page']))}' tabindex='0'{cur} aria-label='{esc(label)}'>"
                     f"<title>{esc(label)}</title>"
                     f"<rect x='{x:.1f}' y='{y:.1f}' width='{w:.1f}' height='{h:.1f}' fill='{fill}'/>{txt}</a>")
    return (f"<svg class='cj-map {cls}' viewBox='0 0 {W:.0f} {H:.0f}' role='group' "
            f"aria-label='Landing pages, sized by sessions, colored by conversion rate'>{''.join(tiles)}</svg>")


def legend(top, has_none) -> str:
    stops = [0, 0.25, 0.5, 0.75, 1.0]
    sw = "".join(f"<span class='cj-sw' style='background:{ramp(top * s, top)}'></span>" for s in stops)
    return (f"<div class='cj-legend small' aria-label='Color legend'><span>Conversion rate</span> "
            f"<span>0%</span>{sw}<span>{esc(pct(top))} or more</span>"
            + (f" <span class='cj-sw' style='background:{NO_RATE}'></span><span>no rate</span>" if has_none else "")
            + "</div>")


def treemap(tm, picked, ctx) -> str:
    head = "<h3>Landing pages</h3>"
    if tm is None:
        return head + "<p class='muted'>The landing pages could not be read just now.</p>"
    rows = [r for r in (tm.get("rows") or []) if (r.get("sessions") or 0) > 0]
    notes = "".join(f"<li>{esc(n)}</li>" for n in tm.get("notes") or [])
    notes = f"<ul class='cj-notes small muted'>{notes}</ul>" if notes else ""
    if not rows:
        return (head + "<p class='muted'>No landing pages had sessions for these campaigns in this window.</p>"
                + notes)
    shown, rest = rows[:MAX_TILES], rows[MAX_TILES:]
    top = legend_top(shown)
    more = ""
    if rest:
        more = (f"<p class='small muted'>{len(rest)} more pages with {num(sum(r['sessions'] for r in rest))} "
                f"sessions are not drawn; the map shows the {MAX_TILES} with the most sessions.</p>")
    zero = tm.get("zero_session_pages") or []
    if zero:
        more += f"<p class='small muted'>{len(zero)} pages had no sessions and are not drawn.</p>"
    lst = "".join(f"<tr><td class='cj-page'><a href='{esc(_href(ctx, picked, r['page']))}'>{esc(r['page'])}</a></td>"
                  f"<td class='num'>{num(r['sessions'])}</td><td class='num'>{esc(pct(r.get('rate')))}</td></tr>"
                  for r in shown)
    return (head + f"<p class='small muted'>{num(tm.get('total_sessions'))} landing sessions. "
            "Tile size is sessions; color is conversion rate. Pick a tile to see the page.</p>"
            + _svg(shown, top, picked, ctx, WIDE, "cj-wide") + _svg(shown, top, picked, ctx, TALL, "cj-tall")
            + legend(top, any(r.get("rate") is None for r in shown)) + more + notes
            + "<details class='cj-list'><summary>Pages as a table</summary><div class='cj-scroll'>"
            "<table><thead><tr><th>Page</th><th class='num'>Sessions</th><th class='num'>Conversion rate</th>"
            f"</tr></thead><tbody>{lst}</tbody></table></div></details>")


def _notes(notes) -> str:
    items = "".join(f"<li>{esc(n)}</li>" for n in notes or [])
    return f"<ul class='cj-notes small muted'>{items}</ul>" if items else ""


def drill(d, picked, ctx) -> str:
    if not d:
        return ""
    page = d.get("page") or ""
    out = (f"<section id='cj-drill' class='cj-drill' aria-label='Page detail'>"
           f"<h3>Page <code>{esc(page)}</code></h3>"
           f"<p class='small'><a href='{esc(_href(ctx, picked))}'>Close the page detail</a></p>")
    # Events.
    ev = d.get("events") or {}
    out += "<h4>Events" + (" <span class='cj-floor'>floor</span>" if ev.get("floor") else "") + "</h4>"
    if not ev.get("available", True) or not ev:
        out += "<p class='muted'>The events on this page could not be read just now.</p>"
    elif ev.get("collected") and ev.get("events"):
        body = "".join(f"<tr><td>{esc(e['event'])}</td><td class='num'>{num(e['count'])}</td>"
                       f"<td class='num'>{num(e['key_events'])}</td></tr>" for e in ev["events"])
        out += ("<div class='cj-scroll'><table><thead><tr><th>Event</th><th class='num'>Count</th>"
                f"<th class='num'>Key events</th></tr></thead><tbody>{body}</tbody></table></div>")
    elif ev.get("collected"):
        out += "<p class='muted'>No events were recorded on this page for these campaigns in this window.</p>"
    out += _notes(ev.get("notes") if ev.get("available", True) else [])
    # Engagement.
    en = d.get("engagement") or {}
    out += "<h4>Time on the page</h4>"
    if not en or not en.get("available", True):
        out += "<p class='muted'>Time on this page could not be read just now.</p>"
    elif not en.get("collected"):
        out += _notes(en.get("notes"))
    else:
        floor = en.get("per_user_s") is not None and not en.get("per_user_exact")
        out += ("<dl class='cj-times'>"
                f"<div><dt>Time per view</dt><dd>{esc(secs(en.get('per_view_s')))}</dd></div>"
                f"<div><dt>Time per user</dt><dd>{esc(secs(en.get('per_user_s')))}"
                + (" <span class='cj-floor'>floor</span>" if floor else "") + "</dd></div></dl>"
                + _notes(en.get("notes")))
    # Next pages.
    nx = d.get("next") or {}
    out += f"<h4>Next pages</h4><p class='small cj-next-note'>{esc(NEXT_NOTE)}</p>"
    if not nx or not nx.get("available", True):
        out += "<p class='muted'>The next pages could not be read just now.</p>"
    else:
        items = nx.get("next") or []
        if items:
            out += ("<ol class='cj-next'>" + "".join(
                f"<li><a href='{esc(_href(ctx, picked, n['page']))}'>{esc(n['page'])}</a> "
                f"<small class='muted'>{num(n['views'])} views</small></li>" for n in items) + "</ol>")
        else:
            out += "<p class='muted'>No next page reached 5 views from this page.</p>"
        extra = []
        if nx.get("more_views"):
            extra.append(f"{num(nx['more_views'])} more views went to pages beyond the top {len(items)}.")
        if nx.get("small_views"):
            extra.append(f"{num(nx['small_views'])} views went to pages with fewer than 5 views each "
                         "and are not listed.")
        out += _notes(extra + [n for n in nx.get("notes") or [] if not n.startswith("Next pages come from")])
    return out + "</section>"


CSS = """<style>
.cj{min-width:0}
.cj-picks{display:flex;flex-wrap:wrap;gap:4px 14px;max-height:220px;overflow:auto}
.cj-pick{display:inline-flex;gap:6px;align-items:baseline;min-width:0;overflow-wrap:anywhere}
.cj fieldset{border:0;padding:0;margin:0;min-width:0}
.cj-map{display:block;width:100%;height:auto;margin:8px 0}
.cj-map rect{stroke:#fff;stroke-width:1.5}
.cj-map a:focus{outline:none}
.cj-map a:focus rect,.cj-map a:hover rect,.cj-map a.on rect{stroke:#111;stroke-width:3}
.cj-tall{display:none}
@media (max-width:600px){.cj-wide{display:none}.cj-tall{display:block}}
.cj-legend{display:flex;flex-wrap:wrap;align-items:center;gap:4px 6px}
.cj-sw{display:inline-block;width:22px;height:12px;border:1px solid #c9ccd1}
.cj-scroll{overflow-x:auto;max-width:100%}
.cj-scroll table{border-collapse:collapse;min-width:100%}
.cj-scroll td,.cj-scroll th{padding:4px 8px;text-align:left;white-space:nowrap}
.cj-scroll .num{text-align:right}
.cj-page a{overflow-wrap:anywhere}
.cj-drill{border-top:1px solid #dfe2e6;margin-top:12px;padding-top:8px}
.cj-drill h3 code{overflow-wrap:anywhere;white-space:normal}
.cj-floor{font-size:11px;border:1px solid #965B13;color:#965B13;border-radius:8px;padding:0 6px}
.cj-times{display:flex;flex-wrap:wrap;gap:8px 28px;margin:0}
.cj-times dd{margin:0;font-size:20px}
.cj-next{padding-left:20px}.cj-next a{overflow-wrap:anywhere}
.cj-notes{padding-left:18px}
</style>"""


def render(camps, tm, drill_d, ctx, picked=None) -> str:
    """The whole screen. camps: read_campaigns' list (or None); tm:
    read_treemap's dict (or None); drill_d: read_page_drill's dict or None;
    ctx: action, hidden (the form's hidden inputs, already safe), href (the
    link base for this area with cj=1), page (the drilled page)."""
    picked = list(picked if picked is not None else ((tm or {}).get("campaigns") or []))
    return (CSS + "<div class='card cj' id='cj'><h2>Campaign journey <small class='muted'>preview</small></h2>"
            + picker(camps, picked, ctx) + treemap(tm, picked, ctx) + drill(drill_d, picked, ctx) + "</div>")
