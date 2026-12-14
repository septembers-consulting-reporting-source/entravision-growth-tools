"""Render a package JSON into the forecast PDF.

    python3 render.py data/ford_dealers_la.json out/forecast.pdf [--logo path/to/logo.png]
"""
import argparse, base64, datetime, html, json, math, os, re
try:
    from .forecast import plan, clicks_at, market_bid as _market_bid, MIN_BUDGET
    from .negatives import group
    from . import push as _push
    from . import zipmap as _zipmap
except ImportError:  # run as a script: python3 render.py ...
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from forecast import plan, clicks_at, market_bid as _market_bid, MIN_BUDGET
    from negatives import group
    import push as _push
    import zipmap as _zipmap

HERE = os.path.dirname(os.path.abspath(__file__))
FONTS = os.path.join(HERE, "fonts")

PURPLE = "#7E1F8E"
DEEP = "#3F0D4A"
TINT = "#F5ECF7"
INK = "#1D1622"
MUTED = "#6B6170"
LINE = "#E4DCE7"
GREEN = "#2E7D5B"
AMBER = "#B7791F"
RED = "#B23A48"
ZONE_COLOR = {"efficient": GREEN, "competitive": AMBER, "diminishing": RED}
ZONE_LABEL = {"efficient": "Efficient", "competitive": "Competitive", "diminishing": "Diminishing returns"}


def esc(s):
    return html.escape(str(s))


def money(v, dec=0):
    return f"${float(v):,.{dec}f}"


def num(v, step=10):
    # Round 743: a figure under 100 rounds to the nearest 1, so a small market does
    # not print "0 clicks" or a range of "30 to 30".
    if step == 10 and abs(v) < 100:
        step = 1
    return f"{int(step * round(v / step)):,}"


def _domain(url):
    return re.sub(r"^https?://(www\.)?", "", url).strip("/")


def kw_text(p):
    return re.sub(r'[\[\]"]', "", p)


def match_type(p):
    return "Exact" if p.startswith("[") else ("Phrase" if p.startswith('"') else "Broad")


def font_faces():
    faces = [("Inter Tight", 400, "normal", "inter-tight-latin-400-normal.woff2"),
             ("Inter Tight", 500, "normal", "inter-tight-latin-500-normal.woff2"),
             ("Inter Tight", 600, "normal", "inter-tight-latin-600-normal.woff2"),
             ("Inter Tight", 700, "normal", "inter-tight-latin-700-normal.woff2"),
             ("JetBrains Mono", 400, "normal", "jetbrains-mono-latin-400-normal.woff2"),
             ("JetBrains Mono", 500, "normal", "jetbrains-mono-latin-500-normal.woff2")]
    out = []
    for fam, w, st, f in faces:
        with open(os.path.join(FONTS, f), "rb") as fh:
            data = base64.b64encode(fh.read()).decode()
        out.append(f"@font-face{{font-family:'{fam}';font-weight:{w};font-style:{st};"
                   f"src:url(data:font/woff2;base64,{data}) format('woff2');}}")
    return "\n".join(out)


LOGO_MAX_BYTES = 2 * 1024 * 1024
_LOGO_TYPES = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"))


def read_logo(logo_path):
    """(mime, bytes) for a local PNG or JPEG of at most 2 MB; ValueError otherwise."""
    with open(logo_path, "rb") as fh:
        data = fh.read(LOGO_MAX_BYTES + 1)
    if len(data) > LOGO_MAX_BYTES:
        raise ValueError("the logo is larger than 2 MB")
    for magic, mime in _LOGO_TYPES:
        if data.startswith(magic):
            return mime, data
    raise ValueError("the logo must be a PNG or JPEG file")


def wordmark(logo):
    if logo:
        mime, data = logo
        return f'<img class="logo" src="data:{mime};base64,{base64.b64encode(data).decode()}" alt="Local Marketing Solutions">'
    return '<div class="wordmark"><span>Local Marketing</span><span>Solutions</span></div>'


# ---------- charts ----------

MAX_TICKS = 10   # at most this many steps per axis, so the chart stays small whatever the values


def nice_step(span, ticks=MAX_TICKS):
    """The smallest 1, 2, 2.5 or 5 x 10^n step that covers `span` in at most `ticks` steps.

    Why: the axes used fixed steps ($5K, 1,000 clicks), so a huge tier or click
    count drew millions of tick marks and exhausted memory (review R319-S1)."""
    span = float(span)
    if not math.isfinite(span) or span <= 0:
        return 1
    raw = span / ticks
    mag = 10 ** math.floor(math.log10(raw))
    for k in (1, 2, 2.5, 5, 10):
        if k * mag >= raw:
            step = k * mag
            return int(step) if float(step).is_integer() else step
    return 10 * mag


def _money_tick(b):
    if b == 0:
        return "$0"
    if b >= 1_000_000:
        return f"${b / 1_000_000:g}M"
    if b >= 1000:
        return f"${b / 1000:g}K"
    return f"${b:g}"


def _count_tick(c):
    if c >= 1_000_000:
        return f"{c / 1_000_000:g}M"
    return f"{int(c):,}" if float(c).is_integer() else f"{c:,.1f}"


def _ticks(top, step):
    n = int(round(top / step))
    return [step * i for i in range(n + 1)]


def curve_svg(f, pkg, w=560, h=400):
    m = f["model"]
    eff, comp = f["efficient_limit"]["budget"], f["competitive_limit"]["budget"]
    xmax = max(comp * 1.3, max(pkg["tiers"]) * 2)
    # Round 859 (question 26): a limit with no budget above the floor draws no band of its own.
    if f["efficient_limit"].get("none_above_floor"):
        eff = 0
    if f["competitive_limit"].get("none_above_floor"):
        eff = comp = 0
    xstep = nice_step(xmax)
    xmax = math.ceil(xmax / xstep) * xstep
    ymax = clicks_at(m, xmax) * m["high_ratio"] * 1.08
    ystep = nice_step(ymax)
    ymax = math.ceil(ymax / ystep) * ystep
    L, R, T, B = 56, 14, 14, 40
    pw, ph = w - L - R, h - T - B
    X = lambda b: L + pw * b / xmax
    Y = lambda c: T + ph * (1 - c / ymax)
    parts = []
    # zones (round 717: none drawn from a default market rate, see no_zones)
    for x0, x1, z in ([] if no_zones(pkg) else [(0, eff, "efficient"), (eff, comp, "competitive"), (comp, xmax, "diminishing")]):
        if x1 <= x0:   # round 859: a zone with no budget above the floor gets no band and no label
            continue
        parts.append(f'<rect x="{X(x0):.1f}" y="{T}" width="{X(x1)-X(x0):.1f}" height="{ph}" fill="{ZONE_COLOR[z]}" opacity="0.07"/>')
        parts.append(f'<text x="{(X(x0)+X(x1))/2:.1f}" y="{T+14}" text-anchor="middle" class="zl" fill="{ZONE_COLOR[z]}">{ZONE_LABEL[z]}</text>')
    # grid
    for c in _ticks(ymax, ystep):
        parts.append(f'<line x1="{L}" x2="{L+pw}" y1="{Y(c):.1f}" y2="{Y(c):.1f}" stroke="{LINE}" stroke-width="1"/>')
        parts.append(f'<text x="{L-8}" y="{Y(c)+4:.1f}" text-anchor="end" class="ax">{_count_tick(c)}</text>')
    for b in _ticks(xmax, xstep):
        parts.append(f'<text x="{X(b):.1f}" y="{T+ph+18}" text-anchor="middle" class="ax">{_money_tick(b)}</text>')
    # band
    pts = [i * xmax / 120 for i in range(1, 121)]
    up = " ".join(f"{X(b):.1f},{Y(clicks_at(m, b)*m['high_ratio']):.1f}" for b in pts)
    dn = " ".join(f"{X(b):.1f},{Y(clicks_at(m, b)*m['low_ratio']):.1f}" for b in reversed(pts))
    parts.append(f'<polygon points="{X(0):.1f},{Y(0):.1f} {up} {dn}" fill="{PURPLE}" opacity="0.14"/>')
    line = " ".join(f"{X(b):.1f},{Y(clicks_at(m, b)):.1f}" for b in [0] + pts)
    parts.append(f'<polyline points="{line}" fill="none" stroke="{PURPLE}" stroke-width="2.5"/>')
    # observed Google points inside view
    for p in pkg["forecast_points"]:
        if p["budget"] <= xmax:
            parts.append(f'<circle cx="{X(p["budget"]):.1f}" cy="{Y(p["clicks"]):.1f}" r="3.2" fill="#fff" stroke="{DEEP}" stroke-width="1.4"/>')
    # tiers
    for i, t in enumerate(f["tiers"]):
        x, y = X(t["budget"]), Y(t["clicks"])
        parts.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{y:.1f}" y2="{T+ph}" stroke="{DEEP}" stroke-dasharray="3 3" stroke-width="1"/>')
        parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="8.5" fill="{DEEP if is_rec(t, pkg) else PURPLE}" stroke="#fff" stroke-width="2"/>')
        parts.append(f'<text x="{x:.1f}" y="{y+3.4:.1f}" text-anchor="middle" class="pn">{i+1}</text>')
    parts.append(f'<text x="{L+pw/2}" y="{h-4}" text-anchor="middle" class="axt">Monthly budget</text>')
    parts.append(f'<text transform="translate(14,{T+ph/2}) rotate(-90)" text-anchor="middle" class="axt">Clicks per month</text>')
    return f'<svg viewBox="0 0 {w} {h}" width="100%" class="chart">{"".join(parts)}</svg>'


DASH = "stroke-dasharray='2 4'"


def geo_svg(geo, w=260, h=200):
    r = 74
    radius = geo.get("radius_mi")
    center = geo.get("center")
    if radius is None or not center:
        n = len(geo.get("location_ids") or [])
        label = f"{n:,} location{'' if n == 1 else 's'}" if n else "Locations"   # review R644-N9
        return (f'<svg viewBox="0 0 {w} {h}" width="100%" class="geo">'
                f'<circle cx="{w/2}" cy="{h/2-6}" r="{r}" fill="{PURPLE}" opacity="0.08"/>'
                f'<text x="{w/2}" y="{h/2}" text-anchor="middle" class="tl">{esc(label)}</text></svg>')
    radius = float(radius)
    lat, lng = float(center[0]), float(center[1])
    cx, cy = w / 2, h / 2 - 6
    rings = "".join(f'<circle cx="{cx}" cy="{cy}" r="{r*k}" fill="none" stroke="{PURPLE}" stroke-opacity="{0.18 if k<1 else 0.6}" stroke-width="{1 if k<1 else 2}" {"" if k==1 else DASH}/>' for k in (0.33, 0.66, 1))
    return (f'<svg viewBox="0 0 {w} {h}" width="100%" class="geo">'
            f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{PURPLE}" opacity="0.08"/>{rings}'
            f'<circle cx="{cx}" cy="{cy}" r="5" fill="{DEEP}"/>'
            f'<line x1="{cx}" y1="{cy}" x2="{cx+r}" y2="{cy}" stroke="{DEEP}" stroke-width="1"/>'
            f'<text x="{cx+r/2}" y="{cy-6}" text-anchor="middle" class="tl">{radius:g} mi</text>'
            f'<text x="{cx}" y="{h-4}" text-anchor="middle" class="ax">Center {lat:.4f}, {lng:.4f}</text></svg>')


# ---------- page builders ----------

def header(pkg, est_id, title, sub=None):
    e = pkg["estimate"]
    return (f'<header><div><div class="eyebrow">Search engine marketing plan</div><h1>{esc(title)}</h1>'
            f'<div class="meta">{esc(e.get("prepared_for") or e.get("name", ""))} · Estimate {esc(est_id)}{(" · " + esc(sub)) if sub else ""}</div></div>'
            f'{wordmark(pkg.get("_render_logo"))}</header>')


# Round 626 (decisions Oct 29 item 7): the printable estimate says where the
# clicks came from. "google" is Keyword Planner run for this estimate (or the
# package's own runs, as in the Ford fixture); "pasted" is points the rep
# entered; "sample" is the sample package's runs used for another category.
BASIS_FOOTER = {
    "google": "Forecast built on Google Ads Keyword Planner data.",
    "pasted": "Forecast built on forecast points entered for this estimate.",
    "sample": "Forecast built on sample Keyword Planner runs, not this category's own.",
}


LANGUAGE_TARGET_ONLY = " (language target only; the keywords and ads are in English)"


def translated(pkg):
    """Round 792: True when the package was built from the library's set in another language
    (estimate["copy_language"] names a language other than English)."""
    copy = str(((pkg or {}).get("estimate") or {}).get(_push.COPY_LANGUAGE_KEY) or "").strip().casefold()
    return bool(copy) and copy not in ("english", "en")


COPY_BUILT = " (keywords and ads in {language}; the forecast was worked out on the English keywords)"


def language_text(pkg):
    """Round 756 (the owner's decision Nov 10 2026, item 5): the language as the
    print shows it. When the estimate targets another language with the English
    keywords and ads (push.english_copy_target), the print says so beside it."""
    est = pkg.get("estimate") or {}
    lang = esc(est.get("language", ""))
    if _push.english_copy_target(pkg):
        return lang + LANGUAGE_TARGET_ONLY
    if translated(pkg):   # round 792: built from the library's other language set
        return lang + esc(COPY_BUILT.format(language=str(est.get(_push.COPY_LANGUAGE_KEY)).strip()))
    return lang


def basis(pkg):
    """Where the forecast points came from: "google", "pasted" or "sample"."""
    if str((pkg or {}).get("forecast_points_source") or "").startswith("Google"):
        return "google"
    kind = (pkg or {}).get("forecast_points_kind")
    return kind if kind in ("pasted", "sample") else "google"


def volumes_read(pkg):
    """True when keyword volumes were read for this estimate (never print a zero for volumes not read)."""
    # Round 992: Google answered with no rows at all (keyword_volumes_empty): read, and not available.
    return bool((pkg or {}).get("keyword_volumes")) or (pkg or {}).get("keyword_volumes_empty") is True


def volumes_usable(pkg):
    """Round 992 (decisions Nov 29 item 3): True when at least one keyword has monthly searches
    above 0. Volumes read with no searches print as not available, never as 0."""
    vols = (pkg or {}).get("keyword_volumes")
    return isinstance(vols, dict) and any(
        isinstance(v, dict) and isinstance(v.get("monthly_searches"), (int, float))
        and not isinstance(v.get("monthly_searches"), bool) and v["monthly_searches"] > 0 for v in vols.values())


def volumes_area(pkg):
    """Round 992 (decisions Nov 29 item 2): the county the searches and bids were read for, when
    Google gave none for the area's ZIP codes ("" when they are the area's own)."""
    a = (pkg or {}).get("keyword_volumes_area")
    return a.strip()[:200] if isinstance(a, str) and volumes_usable(pkg) else ""


def market_is_default(pkg):
    """True when the market rate is the package default, not Google's bid (no keyword with both a bid and searches; review R626-B2)."""
    return _market_bid((pkg or {}).get("keyword_volumes") or {}) is None


def no_zones(pkg):
    """Round 717 (the owner's decision of Nov 8, item 2.2): with the default market rate,
    budget zones, the limits, the cost of the next click and the recommended plan all
    rest on a made up bid, so the printable estimate leaves them out and says why."""
    return market_is_default(pkg)


def is_rec(t, pkg):
    """Round 717: a plan is printed as recommended only when the market rate is Google's."""
    return bool(t.get("recommended")) and not no_zones(pkg)


def no_zones_why(pkg):
    if volumes_read(pkg) and not volumes_usable(pkg):   # round 992
        return "Google gave no monthly searches for this area"
    return ("no keyword had both a top of page bid and searches" if volumes_read(pkg) else
            "keyword volumes were not read for these keywords")


def footer(page, total, expires, pkg=None):
    return (f'<footer><span>{BASIS_FOOTER[basis(pkg)]} Estimates, not guarantees.</span>'
            f'<span>Valid through {expires}</span><span>{page} / {total}</span></footer>')


def cons_note(f, pkg=None):
    if f["mode"] == "regular":
        return ""
    c = f["conservative"]
    src = "Google's forecast" if basis(pkg) == "google" else "the forecast points"   # review R626-B1
    return (f'<div class="full"><b>Conservative view.</b> Uses {src} as the top of the range and one third of it as the floor. '
            f'Most clicks available: {num(c["cap_low"])} to {num(c["cap_high"])} clicks at about {money(c["cap"])} per month.</div>')


def plan_numbers(t, mode):
    c = t["conservative"]
    if mode == "conservative":
        return (f'<div class="clicks sm">{num(c["low"])}<span class="to">to</span>{num(c["high"])}</div>'
                f'<div class="clabel">estimated click range per month</div>')
    out = (f'<div class="clicks">{num(t["clicks"])}</div><div class="clabel">expected clicks per month</div>'
           f'<div class="range">{num(t["clicks_low"])} to {num(t["clicks_high"])} <span>likely range</span></div>')
    if mode == "both":
        out += f'<div class="cons"><span>Conservative</span><b>{num(c["low"])} to {num(c["high"])}</b></div>'
    return out


def page_summary(pkg, f, est_id, expires):
    c, g = pkg["category"], pkg["geo"]
    cards = []
    zless = no_zones(pkg)
    for i, t in enumerate(f["tiers"]):
        rec = '<div class="badge">Recommended</div>' if is_rec(t, pkg) else ""
        zone_rows = "" if zless else (
            f"<dt>Cost of the next click</dt><dd>{money(t['marginal_cpc'],2)}</dd>"
            f"<dt>Budget zone</dt><dd><b style=\"color:{ZONE_COLOR[t['zone']]}\">{ZONE_LABEL[t['zone']]}</b></dd>")
        cards.append(f'''
        <div class="plan {'rec' if is_rec(t, pkg) else ''}">
          {rec}
          <div class="pname">Plan {i+1}</div>
          <div class="budget">{money(t['budget'])}<span>/ month</span></div>
          {plan_numbers(t, f["mode"])}
          <dl>
            <dt>Average cost per click</dt><dd>{money(t['cpc'],2)}</dd>
            {zone_rows}
          </dl>
        </div>''')
    vols = pkg.get("keyword_volumes", {})
    searches = sum(v.get("monthly_searches") or 0 for v in vols.values())
    head = max(vols.items(), key=lambda kv: kv[1].get("monthly_searches") or 0)[0] if vols else ""
    read = volumes_read(pkg)
    usable = volumes_usable(pkg)   # round 992: volumes with no searches are not available, never 0
    where = volumes_area(pkg)      # round 992: the county, when Google gave nothing for the ZIP codes
    stats = [(f"{searches:,}" if read and usable else "Not available" if read else "Not read",
              ("monthly searches: not available for this area" if not usable else
               "monthly searches for the English keywords in the area" if translated(pkg) else
               f"monthly searches for these keywords in {where}" if where else
               "monthly searches for these keywords in the area") if read
              else "monthly searches: keyword volumes were not read for this estimate"),
             (("Not read", "market rate: Google's top of page bid was not read") if zless and not volumes_read(pkg) else
              ("Not available", "market rate: not available for this area") if zless and not usable else
              ("Not available", "market rate: no keyword had both a top of page bid and searches") if zless else
              (money(f["market_bid"], 2), f"market rate for a top of page click in {where}" if where else
               "market rate for a top of page click")),
             (f"{len(all_negatives(pkg))}", "irrelevant searches blocked from day one"),
             (pkg.get("forecast_month", "Next 30 days"), "forecast month")]
    band = "".join(f'<div><b>{esc(a)}</b><span>{esc(b)}</span></div>' for a, b in stats)
    return f'''
    <section class="page">
      {header(pkg, est_id, "Your plans" if zless or not any(is_rec(t, pkg) for t in f["tiers"]) else "Recommended plans")}
      <div class="grid2">
        <aside class="side">
          {category_block(c)}
          <div class="facts">
            <div><b>{len(c["positives"])}</b><span>keywords</span></div>
            <div><b>{len(all_negatives(pkg))}</b><span>negatives</span></div>
            <div><b>{len(c["rsa"]["headlines"])}</b><span>headlines</span></div>
          </div>
          <h3>Target geography</h3>
          {area_map(pkg) or geo_svg(g)}
          <div class="small">{esc(g.get("label", ""))}</div>{zip_line(g)}{area_lines(g)}
          <h3>Network</h3>
          <div class="small">{esc(pkg["estimate"].get("network", "Google Search"))} · {language_text(pkg)}</div>
        </aside>
        <div>
          <div class="plans">{"".join(cards)}</div>
          <div class="callout">
            {zone_callout(pkg, f)}
            {cons_note(f, pkg)}
          </div>
          <div class="band">{band}</div>{area_figures(pkg)}
        </div>
      </div>
      {footer(pkg.get('_page_no', 1), pkg.get('_render_total', 5), expires, pkg)}
    </section>'''


def page_curve(pkg, f, est_id, expires):
    rows = []
    for i, t in enumerate(f["tiers"]):
        cells = "".join(f'<td>{num(l["leads"],1)}<small>{money(l["cpl"])} each</small></td>' for l in t["leads"])
        rows.append(f'<tr class="{"rec" if is_rec(t, pkg) else ""}"><th>Plan {i+1}<small>{money(t["budget"])}</small></th>{cells}</tr>')
    heads = "".join(f'<th>{int(r*100)}% of clicks</th>' for r in pkg["lead_rates"])
    # Round 743: the sentences compare the smallest plan with the largest by budget,
    # whatever order the tiers were typed in, and are left out when there is one budget.
    order = sorted(range(len(f["tiers"])), key=lambda i: float(f["tiers"][i]["budget"]))
    n1, n2 = order[0] + 1, order[-1] + 1
    t1, t2 = f["tiers"][order[0]], f["tiers"][order[-1]]
    spread = float(t2["budget"]) > float(t1["budget"])
    lift_budget = t2["budget"] / t1["budget"]
    lift_clicks = t2["clicks"] / t1["clicks"] if t1["clicks"] else 0
    lift_line = (f'<li>Going from Plan {n1} to Plan {n2} is {round(lift_budget, 1):g}x the budget for {lift_clicks:.1f}x the clicks.</li>'
                 if spread else "")
    next_line = ("" if no_zones(pkg) or not spread else
                 f'<li>The cost of the next click rises from {money(t1["marginal_cpc"],2)} at Plan {n1} to '
                 f'{money(t2["marginal_cpc"],2)} at Plan {n2}.</li>')
    return f'''
    <section class="page">
      {header(pkg, est_id, "How budget turns into clicks")}
      <div class="grid2 wide">
        <div class="card">
          {curve_svg(f, pkg)}
          <div class="legend"><span><i class="ln"></i>Expected</span><span><i class="bd"></i>Likely range</span><span><i class="dt"></i>Google forecast runs</span><span><i class="pl"></i>Your plans</span></div>
        </div>
        <div>
          <h3>What the curve says</h3>
          <ul class="bul">
            <li>Search demand in a market is finite. Each extra dollar buys a little less than the one before.</li>
            {lift_line}
            {next_line}
            <li>The shaded band is built from repeated Google forecast runs, so the range reflects real forecast variance, not a fixed haircut.</li>
          </ul>
          <h3>Leads at your conversion rate</h3>
          <table class="leads"><thead><tr><th></th>{heads}</tr></thead><tbody>{"".join(rows)}</tbody></table>
          <div class="small note">Scenarios, not forecasts. A lead is a call or form from an ad click; the rate depends on your site, products and offers.</div>
        </div>
      </div>
      {footer(pkg.get('_page_no', 2), pkg.get('_render_total', 5), expires, pkg)}
    </section>'''


def overlap_text(blocked):
    n = len({x[0] for x in blocked})
    if not n:
        return "No exclusion blocks any of the keywords above."
    return f"{n} exclusion{'' if n == 1 else 's'} overlap{'s' if n == 1 else ''} a keyword and need{'s' if n == 1 else ''} review."


def all_negatives(pkg):
    """The category's exclusions plus the ones added for this estimate (round 323, review R323-1)."""
    return list(pkg["category"]["negatives"]) + list(pkg.get("estimate_negatives") or [])


CATS_LISTED = 5


def category_block(c):
    """The summary's category box: one category, or round 633's several (one ad group each)."""
    groups = [g for g in c.get("groups") if isinstance(g, dict)] if isinstance(c.get("groups"), list) else []
    if len(groups) > 1:
        # Review R633-2: at most CATS_LISTED names, so the side box never pushes the page past its footer.
        names = "".join(f'<li>{esc(g.get("name", ""))}</li>' for g in groups[:CATS_LISTED])
        more = len(groups) - CATS_LISTED
        if more > 0:
            names += f'<li class="mut">and {more} more, each on its own pages</li>'
        return (f'<h3>Search categories <span class="mut">· {len(groups)}, one ad group each</span></h3>'
                f'<ul class="cats">{names}</ul>')
    return (f'<h3>Search category</h3><div class="path">{" › ".join(esc(p) for p in (c.get("path") or [])[:-1])}</div>'
            f'<div class="cat">{esc(c.get("name", ""))}</div>')


def group_views(pkg):
    """Round 633 (several categories, the printable estimate): one package view per
    ad group, for its keywords page and its ads page. Round 634: the groups and
    their edits come from push.ad_groups, the same function the send builds from,
    so the printout shows exactly what is sent (a removed keyword leaves every ad
    group; added keywords and ad copy edits belong to the first; a keyword in two
    categories runs once, in the first; dropped negatives stay out of every group;
    a repeated category name gets " (2)"). One category gives [pkg]."""
    c = pkg["category"]
    groups = c.get("groups") if isinstance(c.get("groups"), list) else []
    groups = [g for g in groups if isinstance(g, dict)]   # review R633-4: never an error page
    if len(groups) < 2:
        return [pkg]
    try:
        views = _push.ad_groups(dict(pkg, category=dict(c, groups=groups)))
    except (ValueError, TypeError):   # the host refuses to print these (print_blocked); never an error page
        return [pkg]
    return [dict(pkg, category=v, custom_keywords=pkg.get("custom_keywords") if i == 0 else [],
                 category_matches=pkg.get("category_matches") if i == 0 else [],
                 _group=(i + 1, len(views))) for i, v in enumerate(views)]


def _group_sub(pkg, name):
    """The header's sub line: the ad group for round 633's several categories."""
    gi = pkg.get("_group")
    return f"Ad group {gi[0]} of {gi[1]}: {name}" if gi else name


def page_keywords(pkg, f, est_id, expires):
    c = pkg["category"]
    vol = pkg.get("keyword_volumes", {})
    added = {str(p).lower() for p in (pkg.get("custom_keywords") or [])}
    items = []
    for p in c["positives"]:
        k = kw_text(p)
        v = vol.get(k, {})
        items.append((v.get("monthly_searches") or 0, k, match_type(p), v, str(p).lower() in added))
    items.sort(key=lambda r: -r[0])
    rows = []
    read = volumes_read(pkg)
    other = translated(pkg)   # round 792 (review B2): Keyword Planner read the English keywords, not these
    usable = volumes_usable(pkg)   # round 992
    for s, k, mt, v, is_added in items:
        if (not read or other) and not is_added:   # round 626: volumes never read are "not read", never "low volume"
            bid = sv = "<span class='mut'>not read</span>"
        elif not usable and not is_added:   # round 992: an answer with no searches is not available, never 0
            bid = sv = "<span class='mut'>not available</span>"
        elif is_added:   # review R323-5: added for this estimate, so Keyword Planner did not forecast it
            bid = "<span class='mut'>added, not in the forecast</span>"
            sv = "<span class='mut'>added</span>"
        else:
            bid = f'{money(v["bid_low"],2)} to {money(v.get("bid_high") or v["bid_low"],2)}' if v.get("bid_low") else "<span class='mut'>low volume</span>"
            sv = f"{s:,}" if s else "<span class='mut'>n/a</span>"
        rows.append(f'<tr><td>{esc(k)}</td><td><span class="mt {mt.lower()}">{mt}</span></td><td class="r">{sv}</td><td class="r">{bid}</td></tr>')
    half = math.ceil(len(rows) / 2)
    tbl = lambda rs: f'<table class="kw"><thead><tr><th>Keyword</th><th>Match</th><th class="r">Monthly searches</th><th class="r">Top of page bid</th></tr></thead><tbody>{"".join(rs)}</tbody></table>'
    negs = all_negatives(pkg)
    themes = group(negs)
    mx = max((t["count"] for t in themes), default=1) or 1
    neg = "".join(
        f'<div class="nt"><div class="nh"><b>{esc(t["theme"])}</b><span>{t["count"]}</span></div>'
        f'<div class="nbar"><i style="width:{100*t["count"]/mx:.0f}%"></i></div>'
        f'<div class="nx">{esc(t["why"])}{(": " + esc(", ".join(t["examples"][:6]))) if t["examples"] else ""}</div></div>' for t in themes)
    # Review R323-1: the same overlap rule as the push preview, by each
    # exclusion's own match type (bare is exact), so the two never disagree.
    blocked = _push.negative_hits([_push.parse_keyword(p)[0] for p in c["positives"]],
                                  [_push.parse_negative(n) for n in negs])
    return f'''
    <section class="page">
      {header(pkg, est_id, "Keywords and exclusions", _group_sub(pkg, c["name"]))}
      <div class="grid3">
        <div class="span2">
          <h3>Keywords we bid on <span class="mut">· {"searches were read for the English keywords, not these" if other and volumes_read(pkg) else "searches are not available for this area" if volumes_read(pkg) and not volumes_usable(pkg) else ("searches and bids are Google's monthly average for " + esc(volumes_area(pkg))) if volumes_area(pkg) else "searches are Google's monthly average for the target area" if volumes_read(pkg) else "searches were not read for this estimate"}</span></h3>
          <div class="two">{tbl(rows[:half])}{tbl(rows[half:])}</div>
        </div>
        <div>
          <h3>Searches we exclude <span class="mut">· {len(negs)} negatives</span></h3>
          {neg}
          <div class="ok">{overlap_text(blocked)}</div>
        </div>
      </div>
      {footer(pkg.get('_page_no', 3), pkg.get('_render_total', 5), expires, pkg)}
    </section>'''


def ad_mock(h, d, url):
    dom = re.sub(r"^https?://(www\.)?", "", url).strip("/") or "yourwebsite.com"
    return (f'<div class="ad"><div class="sp">Sponsored</div><div class="ad-url"><i></i><span>{esc(dom)}</span></div>'
            f'<div class="ad-h">{esc(" | ".join(h))}</div><div class="ad-d">{esc(" ".join(d))}</div></div>')


def page_ads(pkg, f, est_id, expires):
    c = pkg["category"]
    H, D = _push._first_rsa(c.get("rsa"))
    url = pkg["estimate"].get("url") or ""
    pick = lambda xs, idx: [xs[i % len(xs)] for i in idx] if xs else []
    mocks = ad_mock(pick(H, (0, 1, 2)), pick(D, (0, 1)), url)
    if len(H) > 3 or len(D) > 2:
        mocks += ad_mock(pick(H, (2, 5, 11)), pick(D, (2, 3)), url)
    hl = "".join(f'<li><span>{esc(x)}</span><em class="{"bad" if len(x)>30 else ""}">{len(x)}/30</em></li>' for x in H)
    dl = "".join(f'<li><span>{esc(x)}</span><em class="{"bad" if len(x)>90 else ""}">{len(x)}/90</em></li>' for x in D)
    matches = pkg.get("category_matches", [])
    mrows = "".join(
        f'<tr class="{"sel" if m["id"]==c["id"] else ""}"><td>{esc(m["path"].split(" > ")[-1])}<small>{esc(" › ".join(m["path"].split(" > ")[:-1]))}</small></td>'
        f'<td class="r"><div class="sim"><i style="width:{(m["sim"]-0.7)/0.3*100:.0f}%"></i></div>{m["sim"]:.2f}</td>'
        f'<td class="r">{"Selected" if m["id"]==c["id"] else ("Available" if m["selectable"] else "Parent only")}</td></tr>' for m in matches[:5])
    # Round 606 (owner's decision, Oct 28 2026): the category match table only
    # when there are suggestions to list. A category picked directly (or no
    # website) leaves it out, so the ads and copy use the space; the page title
    # follows.
    site = _domain(url)
    match_html = (f'<h3 style="margin-top:14px">Category match for {esc(site)}</h3>'
                  '<table class="match"><thead><tr><th>Category</th><th class="r">Similarity</th><th class="r">Status</th></tr></thead>'
                  f'<tbody>{mrows}</tbody></table>') if mrows and site else ""
    title = "Your ads and category match" if match_html else "Your ads"
    return f'''
    <section class="page">
      {header(pkg, est_id, title, _group_sub(pkg, c["name"]) if pkg.get("_group") else None)}
      <div class="grid2 wide">
        <div>
          <h3>How your ads can appear</h3>
          {mocks}
          <div class="small note">Google mixes the headlines and descriptions below and learns which combinations perform best. Previews use a placeholder web address.</div>
          {match_html}
        </div>
        <div>
          <h3>Headlines <span class="mut">· {len(H)}</span></h3><ol class="assets">{hl}</ol>
          <h3>Descriptions <span class="mut">· {len(D)}</span></h3><ol class="assets">{dl}</ol>
        </div>
      </div>
      {footer(pkg.get('_page_no', 4), pkg.get('_render_total', 5), expires, pkg)}
    </section>'''


def keywords_source(pkg):
    """Where the keywords came from; round 323 adds the rep's own keywords."""
    c = pkg["category"]
    custom = len(pkg.get("custom_keywords") or [])
    from_cat = len(c["positives"]) - custom
    extra = len(pkg.get("estimate_negatives") or [])
    groups = [g for g in (c.get("groups") or []) if isinstance(g, dict)] if isinstance(c.get("groups"), list) else []
    if len(groups) > 1:   # round 633: several categories, one ad group each
        # Review R633-1: the count, not every name, so the page keeps its disclaimer.
        text = (f"The {from_cat} keywords and {len(c['negatives'])} exclusions come straight from the {len(groups)} "
                f"categories listed on page 1, one ad group each, forecast together")
        dropped = len(pkg.get("negatives_dropped") or [])
        if dropped:
            text += (f"; {dropped} exclusion{'' if dropped == 1 else 's'} that would block another category's keyword "
                     f"{'was' if dropped == 1 else 'were'} left out")
    else:
        text = (f"The {from_cat} keywords and {len(c['negatives'])} exclusions come straight from the "
                f"{esc(c['name'])} category")
    if custom:
        text += f", plus {custom} keyword{'' if custom == 1 else 's'} added for this estimate"
    if extra:
        text += f" and {extra} exclusion{'' if extra == 1 else 's'} added for this estimate"
    text += ", the same set the campaign launches with."
    removed = list((pkg.get("estimate_edits") or {}).get("keywords_removed") or [])
    if removed:   # round 391 review B2: say plainly the clicks were forecast with them
        n = len(removed)
        text += (f" {n} keyword{' was' if n == 1 else 's were'} removed for this estimate ({esc(', '.join(removed[:12]))}"
                 f"{', and more' if n > 12 else ''}); the forecast clicks were worked out with "
                 f"{'it' if n == 1 else 'them'} included, so they come from the earlier keyword set until the forecast is run again.")
    return text


DATA_SOURCE = {"google": "Google Ads Keyword Planner forecast",
               "pasted": "Forecast points entered for this estimate",
               "sample": "Sample Keyword Planner runs (another category)"}


def method_title(pkg):
    return {"google": "Google forecast", "pasted": "Entered forecast points", "sample": "Sample forecast"}[basis(pkg)]


def method_text(pkg, m, pts):
    """Round 626: step 2 says plainly which runs the clicks came from."""
    g = pkg["geo"]
    b = basis(pkg)
    if b == "pasted":
        return (f"The clicks come from forecast points entered for this estimate: {m['n']} runs across {pts} per month. "
                "They were not read from Google Ads Keyword Planner by this tool.")
    if b == "sample":
        return (f"The clicks come from sample Keyword Planner runs for {esc(pkg.get('forecast_points_sample') or 'the sample category')}, "
                f"not for this category: {m['n']} runs across {pts} per month. Run Keyword Planner for this category "
                "before relying on them.")
    which = "the category's" if pkg.get("custom_keywords") or (pkg.get("estimate_edits") or {}).get("keywords_removed") else "those"
    return (f"Google Ads Keyword Planner forecast {which} keywords for {esc(g.get('forecast_proxy') or g.get('label', ''))} "
            f"on Google Search with Maximize clicks bidding, at {m['n']} runs across {pts} per month.")


def forecast_geo(pkg):
    g = pkg["geo"]
    b = basis(pkg)
    if b == "pasted":
        return "As entered for this estimate"
    where = esc(g.get("forecast_proxy") or g.get("label", ""))
    return f"{where} ({'where the sample runs were made' if b == 'sample' else 'closest Google forecast area'})"


def zone_callout(pkg, f):
    """The two limits under the plans, or (round 717) why they are not shown."""
    if no_zones(pkg):
        return (f'<div style="grid-column:span 2"><b>Budget zones are not shown.</b> They compare the cost of the next click with Google\'s '
                f'top of page bid, and {no_zones_why(pkg)}, so there is no market rate to compare with.</div>')
    eff, comp = f["efficient_limit"], f["competitive_limit"]
    return eff_callout(f) + comp_callout(f)


def floor_text():
    """Round 859: the floor of the budget search, as printed."""
    return money(MIN_BUDGET)


def eff_callout(f):
    """The efficient limit, or (round 859, question 26) that there is none above the floor."""
    eff = f["efficient_limit"]
    if eff.get("none_above_floor"):
        return (f'<div><b>No efficient budget above {floor_text()}/mo.</b> Even at {floor_text()} the next click costs '
                f'more than the going top of page bid in this market ({money(f["market_bid"],2)}), so no plan is '
                f'marked as recommended.</div>')
    return (f'<div><b>Efficient up to {money(eff["budget"])}/mo.</b> Below this, each extra click costs no more than '
            f'the going top of page bid in this market ({money(f["market_bid"],2)}).</div>')


def comp_callout(f):
    """The competitive limit, or (round 859) that there is none above the floor."""
    comp = f["competitive_limit"]
    if comp.get("none_above_floor"):
        return (f'<div><b>No competitive budget above {floor_text()}/mo.</b> Even at {floor_text()} the next click '
                f'costs more than twice the market rate.</div>')
    return (f'<div><b>Competitive up to {money(comp["budget"])}/mo.</b> Past this, extra spend buys clicks at more '
            f'than twice the market rate.</div>')


def zones_step(pkg, f):
    """Method step 4. Round 717: with the default market rate, it says the zones are left out."""
    if no_zones(pkg):
        return (f"Not shown for this estimate: {no_zones_why(pkg)}, so Google's top of page bid is not known. "
                "Without it there is no market rate to judge the next click against, so no plan is marked as "
                "recommended either.")
    return f"{market_text(pkg, f)} Efficient means the next click costs at most that; competitive means at most twice that."


def market_text(pkg, f):
    if not market_is_default(pkg):
        return f"The market rate is Google's top of page bid for these keywords, weighted by search volume: {money(f['market_bid'],2)}."
    why = "no keyword had both a top of page bid and searches" if volumes_read(pkg) else \
        "keyword volumes were not read for these keywords"
    return f"The market rate is a default of {money(f['market_bid'],2)}, used because {why}. It is not Google's bid."


def page_method(pkg, f, est_id, expires):
    m = f["model"]
    g = pkg["geo"]
    pts = ", ".join(money(b) for b in m["budgets_tested"])
    curve = "clicks = a × budget^k" if m["curve"] == "power" else "clicks = a × ln(1 + budget ÷ b)"
    negl = negatives_lines(pkg)   # round 701: the page tightens a little to make room for it
    return f'''
    <section class="page">
      {header(pkg, est_id, "How this forecast was built")}
      <div class="grid3 method{" tight" if negl else ""}">
        <div><div class="step">1</div><h3>Keywords</h3><p>{keywords_source(pkg)}</p></div>
        <div><div class="step">2</div><h3>{method_title(pkg)}</h3><p>{method_text(pkg, m, pts)}</p></div>
        <div><div class="step">3</div><h3>Curve and range</h3><p>A diminishing returns curve ({curve}) is fitted through every run. The likely range covers the 10th to 90th percentile of how far {"Google's own runs" if basis(pkg) == "google" else "the runs"} landed from the curve: {m["low_ratio"]*100:.0f}% to {m["high_ratio"]*100:.0f}% of expected.</p></div>
        <div><div class="step">4</div><h3>Budget zones</h3><p>{zones_step(pkg, f)}</p></div>
        <div><div class="step">5</div><h3>Leads</h3><p>Lead counts multiply expected clicks by the rates shown. They are planning scenarios; your actual rate depends on your site, products and offers.</p></div>
        <div><div class="step">6</div><h3>What can move it</h3><p>Seasonality, new model launches, competitor budgets and changes to Google's auction. We refresh the forecast before launch and review delivery against it every month.</p></div>
      </div>
      <h3 style="margin-top:{12 if negl else 20}px">Forecast inputs</h3>
      <table class="inputs"><tbody>
        <tr><th>Data source</th><td>{DATA_SOURCE[basis(pkg)]}</td><th>Forecast period</th><td>{esc(pkg.get("forecast_period",""))}</td></tr>
        <tr><th>Proposed geography</th><td>{esc(g.get("label", ""))}</td><th>Forecast geography</th><td>{forecast_geo(pkg)}</td></tr>
        <tr><th>Network and language</th><td>{esc(pkg["estimate"].get("network", "Google Search"))}, {language_text(pkg)}</td><th>Bidding</th><td>Maximize clicks</td></tr>
        <tr><th>Forecast runs</th><td>{m["n"]} across {len(m["budgets_tested"])} budgets</td><th>Curve fit</th><td>{m["curve"].title()} curve, R² {"n/a" if m["r2"] is None else format(m["r2"], ".2f")}</td></tr>
      </tbody></table>
      {negl}
      <div class="disclaimer">This is an estimate, not a guarantee of performance. Actual clicks may be higher or lower than shown. Forecast period {esc(pkg.get("forecast_period","next 30 days"))}. Valid through {expires}.</div>
      {footer(pkg.get('_page_no', 5), pkg.get('_render_total', 5), expires, pkg)}
    </section>'''


CSS = f"""
@page {{ size: 11in 8.5in; margin: 0; }}
.side ul.cats {{ margin: 4px 0 12px; padding-left: 16px; font-size: 12px; line-height: 1.45; }}
* {{ box-sizing: border-box; }}
body {{ margin:0; font-family:'Inter Tight', sans-serif; color:{INK}; font-size:10.5pt; -webkit-print-color-adjust:exact; print-color-adjust:exact; }}
.page {{ width:11in; height:8.5in; padding:0.45in 0.55in 0.4in; position:relative; page-break-after:always; overflow:hidden; }}
.page:last-child {{ page-break-after:auto; }}
.page::before {{ content:""; position:absolute; left:0; top:0; bottom:0; width:0.14in; background:linear-gradient({PURPLE},{DEEP}); }}
header {{ display:flex; justify-content:space-between; align-items:flex-start; border-bottom:1px solid {LINE}; padding-bottom:12px; margin-bottom:18px; }}
.eyebrow {{ font-family:'JetBrains Mono'; font-size:8pt; letter-spacing:.12em; text-transform:uppercase; color:{PURPLE}; }}
h1 {{ font-size:24pt; font-weight:700; margin:2px 0 4px; letter-spacing:-.01em; }}
.meta {{ color:{MUTED}; font-size:9.5pt; }}
.wordmark {{ display:flex; flex-direction:column; align-items:flex-end; color:{PURPLE}; font-weight:700; font-size:15pt; line-height:1.05; border-right:3px solid {PURPLE}; padding-right:10px; }}
.logo {{ height:46px; }}
h3 {{ font-size:10.5pt; font-weight:700; margin:0 0 8px; color:{DEEP}; }}
.mut {{ color:{MUTED}; font-weight:400; }}
.small {{ font-size:8.5pt; color:{MUTED}; }}
.note {{ margin-top:6px; }}
.grid2 {{ display:grid; grid-template-columns:2.3in 1fr; gap:26px; }}
.grid2.wide {{ grid-template-columns:1.25fr 1fr; }}
.grid3 {{ display:grid; grid-template-columns:1fr 1fr 1fr; gap:22px; }}
.span2 {{ grid-column:span 2; }}
.side h3 {{ margin-top:14px; }}
.side h3:first-child {{ margin-top:0; }}
.path {{ font-size:8.5pt; color:{MUTED}; }}
.cat {{ font-size:13pt; font-weight:700; margin:2px 0 10px; }}
.facts {{ display:flex; gap:8px; }}
.facts div {{ flex:1; background:{TINT}; border-radius:8px; padding:8px; text-align:center; }}
.facts b {{ display:block; font-size:15pt; color:{PURPLE}; }}
.facts span {{ font-size:7.5pt; color:{MUTED}; text-transform:uppercase; letter-spacing:.06em; }}
.zmap svg {{ display:block; width:100%; height:auto; max-height:200px; }}   /* round 654 */
.zmap {{ --map-text:{DEEP}; }}
.geo .tl, .chart .tl {{ font-family:'JetBrains Mono'; font-size:9px; fill:{DEEP}; font-weight:500; }}
.geo .ax, .chart .ax {{ font-family:'JetBrains Mono'; font-size:9px; fill:{MUTED}; }}
.chart .pn {{ font-size:9.5px; font-weight:700; fill:#fff; }}
.chart .axt {{ font-size:10px; fill:{MUTED}; }}
.chart .zl {{ font-size:9px; font-weight:600; letter-spacing:.04em; }}
.plans {{ display:grid; grid-template-columns:repeat(3,1fr); gap:14px; }}
.plan {{ border:1px solid {LINE}; border-radius:12px; padding:16px 16px 12px; position:relative; background:#fff; }}
.plan.rec {{ border:2px solid {PURPLE}; box-shadow:0 6px 18px rgba(126,31,142,.14); }}
.badge {{ position:absolute; top:-10px; right:14px; background:{PURPLE}; color:#fff; font-size:7.5pt; font-weight:600; letter-spacing:.08em; text-transform:uppercase; padding:3px 9px; border-radius:20px; }}
.pname {{ font-family:'JetBrains Mono'; font-size:8pt; color:{PURPLE}; letter-spacing:.1em; text-transform:uppercase; }}
.budget {{ font-size:20pt; font-weight:700; margin:2px 0 12px; }}
.budget span {{ font-size:9pt; font-weight:500; color:{MUTED}; margin-left:4px; }}
.clicks {{ font-size:30pt; font-weight:700; color:{DEEP}; line-height:1; font-variant-numeric:tabular-nums; }}
.clabel {{ font-size:8.5pt; color:{MUTED}; margin-top:2px; }}
.range {{ margin:8px 0 10px; font-size:9pt; font-weight:600; color:{INK}; }} .range span {{ font-weight:400; color:{MUTED}; }}
.rbar {{ height:6px; border-radius:3px; background:linear-gradient(90deg,{TINT},{PURPLE}55,{TINT}); margin-bottom:4px; }}
dl {{ display:grid; grid-template-columns:1fr auto; gap:5px 8px; margin:0; border-top:1px solid {LINE}; padding-top:9px; font-size:8.8pt; }}
dt {{ color:{MUTED}; }} dd {{ margin:0; text-align:right; font-weight:600; font-variant-numeric:tabular-nums; }}
.cons {{ display:flex; justify-content:space-between; font-size:8.6pt; background:{TINT}; border-radius:6px; padding:5px 8px; margin:0 0 10px; }} .cons span {{ color:{MUTED}; }}
.clicks.sm {{ font-size:19pt; white-space:nowrap; }}
.clicks .to {{ font-size:12pt; font-weight:500; color:{MUTED}; margin:0 6px; }}
.callout .full {{ grid-column:span 2; border-top:1px solid {LINE}; padding-top:8px; }}
.callout {{ margin-top:16px; background:{TINT}; border-radius:10px; padding:12px 16px; display:grid; grid-template-columns:1fr 1fr; gap:16px; font-size:9pt; line-height:1.4; }}
.card {{ border:1px solid {LINE}; border-radius:12px; padding:14px; }}
.legend {{ display:flex; gap:16px; font-size:8.5pt; color:{MUTED}; margin-top:6px; }}
.legend i {{ display:inline-block; width:14px; height:8px; margin-right:5px; vertical-align:middle; border-radius:2px; }}
.legend .ln {{ height:3px; background:{PURPLE}; }} .legend .bd {{ background:{PURPLE}33; }}
.legend .dt {{ width:8px; height:8px; border:1.4px solid {DEEP}; border-radius:50%; }} .legend .pl {{ width:9px; height:9px; background:{PURPLE}; border-radius:50%; }}
.bul {{ margin:0 0 16px; padding-left:16px; line-height:1.45; font-size:9.5pt; }} .bul li {{ margin-bottom:5px; }}
table {{ border-collapse:collapse; width:100%; }}
.leads th, .leads td {{ padding:7px 8px; border-bottom:1px solid {LINE}; text-align:right; font-size:9pt; }}
.leads thead th {{ font-size:8pt; color:{MUTED}; font-weight:600; }}
.leads tbody th {{ text-align:left; }} .leads small, .match small {{ display:block; color:{MUTED}; font-weight:400; font-size:7.8pt; }}
.leads td {{ font-weight:700; font-size:11pt; font-variant-numeric:tabular-nums; }}
.leads tr.rec {{ background:{TINT}; }}
.two {{ display:grid; grid-template-columns:1fr 1fr; gap:14px; }}
.kw td.r {{ white-space:nowrap; }}
.kw th, .kw td {{ padding:5px 5px; border-bottom:1px solid {LINE}; font-size:8.6pt; text-align:left; }}
.kw thead th {{ font-size:7.6pt; color:{MUTED}; font-weight:600; }}
.r {{ text-align:right !important; font-variant-numeric:tabular-nums; }}
.mt {{ font-family:'JetBrains Mono'; font-size:7.3pt; padding:1px 5px; border-radius:4px; }}
.mt.phrase {{ background:{TINT}; color:{PURPLE}; }} .mt.exact {{ background:{DEEP}; color:#fff; }}
.nt {{ margin-bottom:9px; }} .nh {{ display:flex; justify-content:space-between; font-size:9pt; }}
.nh span {{ font-family:'JetBrains Mono'; color:{PURPLE}; }}
.nbar {{ height:5px; background:{TINT}; border-radius:3px; margin:3px 0; }} .nbar i {{ display:block; height:100%; background:{PURPLE}; border-radius:3px; }}
.nx {{ font-size:7.8pt; color:{MUTED}; line-height:1.3; }}
.ok {{ margin-top:10px; font-size:8.5pt; color:{GREEN}; font-weight:600; }}
.notes {{ max-height:5.9in; overflow:hidden; }}
.notes p {{ font-size:10pt; line-height:1.45; margin:0 0 6px; max-width:9in; overflow-wrap:anywhere; }}
.locs {{ margin-top:14px; }}
.cities {{ columns:5; column-gap:18px; font-size:8pt; line-height:1.35; padding-left:14px; margin:6px 0 0; }}
.cities li {{ white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.arealines {{ margin:4px 0 0; padding-left:14px; }}
.figs {{ margin-top:12px; padding:8px 12px; border:1px solid {LINE}; border-radius:10px; line-height:1.45; }}
.figs .prow {{ white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.negl {{ margin-top:10px; padding:6px 12px; border:1px solid {LINE}; border-radius:10px; line-height:1.35; font-size:8pt;
  display:grid; grid-template-columns:1fr 1fr; column-gap:18px; }}
.negl .ngh {{ grid-column:1 / -1; }}
.negl .nrow {{ white-space:nowrap; overflow:hidden; text-overflow:ellipsis; min-width:0; }}
.negl.one {{ grid-template-columns:1fr; }}
.negl + .disclaimer {{ margin-top:8px; padding-top:6px; }}
.arealist {{ columns:2; column-gap:24px; font-size:9pt; line-height:1.45; padding-left:16px; margin:6px 0 10px; }}
.ad {{ border:1px solid {LINE}; border-radius:12px; padding:10px 14px; margin-bottom:8px; font-family:Arial, sans-serif; }}
.sp {{ font-weight:700; font-size:9pt; }} .ad-url {{ font-size:9pt; color:#202124; display:flex; align-items:center; gap:6px; margin:2px 0 3px; }}
.ad-url i {{ width:16px; height:16px; border-radius:50%; background:{TINT}; border:1px solid {LINE}; }}
.ad-h {{ color:#1a0dab; font-size:12pt; line-height:1.25; }} .ad-d {{ color:#4d5156; font-size:9.3pt; line-height:1.4; margin-top:3px; }}
.assets {{ margin:0 0 12px; padding-left:20px; font-size:8.8pt; }}
.assets li {{ padding:3px 0; border-bottom:1px solid {LINE}; }}
.assets li span {{ display:inline-block; width:calc(100% - 46px); vertical-align:top; }}
.assets em {{ font-style:normal; font-family:'JetBrains Mono'; font-size:7.5pt; color:{MUTED}; float:right; }}
.assets em.bad {{ color:{RED}; }}
.match th, .match td {{ padding:5px 6px; border-bottom:1px solid {LINE}; font-size:8.6pt; text-align:left; }}
.match thead th {{ font-size:7.6pt; color:{MUTED}; }} .match tr.sel {{ background:{TINT}; font-weight:600; }}
.sim {{ display:inline-block; width:50px; height:5px; background:{TINT}; border-radius:3px; margin-right:6px; vertical-align:middle; }}
.sim i {{ display:block; height:100%; background:{PURPLE}; border-radius:3px; }}
.method > div {{ border:1px solid {LINE}; border-radius:12px; padding:14px 16px; }}
.method p {{ margin:0; font-size:9.3pt; line-height:1.45; color:{INK}; }}
.method.tight {{ gap:14px 22px; }}
.method.tight > div {{ padding:10px 14px; }}
.method.tight p {{ line-height:1.36; }}
.method.tight .step {{ margin-bottom:4px; }}
.step {{ width:24px; height:24px; border-radius:50%; background:{PURPLE}; color:#fff; font-weight:700; font-size:10pt; display:flex; align-items:center; justify-content:center; margin-bottom:8px; }}
.inputs th, .inputs td {{ padding:7px 10px; border-bottom:1px solid {LINE}; font-size:9pt; text-align:left; }}
.inputs th {{ color:{MUTED}; font-weight:600; width:16%; }}
.band {{ margin-top:14px; display:grid; grid-template-columns:repeat(4,1fr); gap:12px; }}
.band div {{ border:1px solid {LINE}; border-radius:10px; padding:12px 14px; }}
.band b {{ display:block; font-size:17pt; color:{DEEP}; font-variant-numeric:tabular-nums; }}
.band span {{ font-size:8.3pt; color:{MUTED}; line-height:1.3; display:block; margin-top:2px; }}
.disclaimer {{ margin-top:18px; font-size:8.5pt; color:{MUTED}; border-top:1px solid {LINE}; padding-top:10px; }}
footer {{ position:absolute; left:0.55in; right:0.55in; bottom:0.22in; display:flex; justify-content:space-between; font-size:7.6pt; color:{MUTED}; }}
"""


MAX_NOTES = 1500
MAX_NOTE_LINES = 22       # printed rows that fit on one landscape page at the notes size
ROW_EM = 44               # usable width of one printed notes row, in em, with a margin
NOTE_ROW_CHARS = 80       # the same row in average characters, for the screen's message
MAX_LISTED_CITIES = 120   # five columns of 24 one line names on one landscape page


def _em(ch):
    """Rough width of a character in em at the notes face, on the wide side."""
    if ch in "MWmw@%":
        return 0.95
    if ch.isupper() or ch.isdigit():
        return 0.72
    if ch in "iljtf.,:;'|!() ":
        return 0.32
    if ch == "\u2e3a":
        return 2.0
    if ch == "\u2e3b":
        return 3.0
    if ch == "\ufdfd":
        return 4.0
    return 0.6 if ord(ch) < 0x80 else 1.0   # review R324-1: anything outside ASCII counts full width


def note_rows(line):
    """Printed rows one line of notes takes (review R324-1: a long line wraps, and
    wide letters wrap sooner). A row holds about 55 em at the notes size; 44 is used."""
    return max(1, math.ceil(sum(_em(c) for c in line) / ROW_EM))


def print_options(pkg):
    o = pkg.get("print_options") or {}
    kept, rows = [], 0
    for x in str(o.get("notes") or "")[:MAX_NOTES].strip().splitlines():
        if not x.strip():
            continue
        rows += note_rows(x)
        if rows > MAX_NOTE_LINES:
            break
        kept.append(x)
    return {"notes": "\n".join(kept), "all_locations": bool(o.get("all_locations"))}


def _wants_notes(pkg):
    return bool(print_options(pkg)["notes"])


def _zip_area(geo):
    zr = (geo or {}).get("zip_radius")
    return zr if isinstance(zr, dict) and isinstance(zr.get("zips"), list) else None


def zip_line(geo):
    """Round 571: the ZIP radius area under the drawing: the count, the method
    and the address the lookup matched, so the reader sees which place it is."""
    zr = _zip_area(geo)
    if not zr:
        return ""
    n = len(zr["zips"])
    method = {"boundary": "any part inside", "centroid": "center inside"}.get(zr.get("method"), "")
    where = f' · {esc(zr["matched_address"])}' if zr.get("matched_address") else ""
    return (f'<div class="small">{n:,} ZIP code{"" if n == 1 else "s"}'
            f'{(" (" + method + ")") if method else ""}{where}</div>')


def _area_of(geo):
    """Round 644: the lines of an area built from places and ZIP lists (area.package_geo), or None."""
    a = (geo or {}).get("area")
    lines = a.get("lines") if isinstance(a, dict) else None
    return a if isinstance(lines, list) and lines and all(isinstance(x, dict) for x in lines) else None


AREA_LINES_SHOWN = 4   # round 650: 8 overflowed page 1's side column into the footer


def _line_text(x):
    n = x.get("count") if isinstance(x.get("count"), int) and not isinstance(x.get("count"), bool) else 0
    what = "" if x.get("kind") == "place" else f' · {n:,} ZIP code{"" if n == 1 else "s"}'
    pend = len(x.get("pending") or [])
    return f'{esc(x.get("label", ""))}{what}{f" · {pend:,} waiting for Google ids" if pend else ""}'


MAP_W, MAP_H = 260, 200   # round 654: the slot geo_svg used, so page 1 keeps its height


def area_map(pkg):
    """Round 654 (the owner's decision Oct 29 item 11: the ZIP boundary map "on
    screen and in the printable estimate"): the area's real ZIP outlines in page
    1's drawing slot, from pkg["area_map"] as the host read it for this print
    ({drawing, label} or {error}). "" when there is none, so the schematic
    drawing stays; when the map could not be read, the schematic and one plain
    line. zipmap.svg refuses anything that is not a number or a ZIP code."""
    m = pkg.get("area_map") if isinstance(pkg, dict) else None
    if not isinstance(m, dict):
        return ""
    if m.get("error"):
        return geo_svg(pkg.get("geo") or {}) + f'<div class="small mut">{esc(str(m["error"]))}</div>'
    d = m.get("drawing")
    # Review R654-3: a size that is not a plain number in the slot (a bool, a string, NaN) keeps the schematic.
    if not isinstance(d, dict) or _zipmap._num(d.get("height"), 1, MAP_H + 1) is None \
            or _zipmap._num(d.get("width"), 1, MAP_W + 1) is None:
        return ""
    try:
        pic = _zipmap.svg(d, label=str(m.get("label") or "Map of the area"))
    except _zipmap.MapError:
        return ""
    note = f'<div class="small mut">{esc(str(m["note"]))}</div>' if m.get("note") else ""
    return f'<div class="zmap">{pic}</div>{note}'


def area_figures(pkg):
    """Round 650 (the owner's decision Oct 29 item 11: the Census figures "on screen and
    in the printable estimate"): the area's figures in one strip under the band on
    page 1, from pkg["area_figures"] as the host read them for this print
    ({items: [[label, text]], notices, source} or {error}), with their source;
    nothing when the host read none. The strip sits in the main column, which has
    room under the band, so the side column keeps its height."""
    fig = pkg.get("area_figures") if isinstance(pkg, dict) else None
    if not isinstance(fig, dict):
        return ""
    if fig.get("error"):
        return f'<div class="figs small"><b>Area figures</b> · <span class="mut">{esc(str(fig["error"]))}</span></div>'
    items = [x for x in fig.get("items") or [] if isinstance(x, (list, tuple)) and len(x) == 2]
    places = [p for p in fig.get("places") or [] if isinstance(p, dict)] if isinstance(fig.get("places"), list) else []
    if not items and not places:
        return ""
    rows = " · ".join(f'{esc(str(a))} <b>{esc(str(b))}</b>' for a, b in items)
    note = " ".join(esc(str(n)) for n in (fig.get("notices") or [])[:2] if isinstance(n, str))
    src = f'Source: {esc(str(fig["source"]))}.' if fig.get("source") else ""
    more = len(places) - PLACE_ROWS
    more = (f'{more} more place line{"" if more == 1 else "s"} on the screen.'
            if more > 0 else "")
    tail = " ".join(x for x in (more, note, src) if x)
    head = (f'<b>Area figures</b> · {"ZIP codes combined · " if places else ""}{rows}' if items
            else "<b>Area figures</b> · <span class=\"mut\">each place line on its own row</span>")
    return (f'<div class="figs small">{head}{place_rows(places)}'
            + (f'<div class="mut">{tail}</div>' if tail else "") + "</div>")


PLACE_ROWS = 3          # round 701: place rows page 1 has room for; the rest are counted
PLACE_LABEL_MAX = 48


def place_rows(places):
    """Round 701 (the owner's decision Nov 6 2026, question 22: "Census figures: yes.
    Each place line gets its own row."): one row per place line under the ZIP
    total, never added to it, each with its own figures or why it has none. At
    most PLACE_ROWS rows (area_figures counts the rest in its source line), so a
    long area never runs into the footer (checked in Chromium at print size)."""
    out = []
    for p in places[:PLACE_ROWS]:
        label = str(p.get("label") or "Place")
        label = label if len(label) <= PLACE_LABEL_MAX else label[:PLACE_LABEL_MAX - 1].rstrip() + "…"
        items = [x for x in p.get("items") or [] if isinstance(x, (list, tuple)) and len(x) == 2]
        body = (" · ".join(f'{esc(str(a))} <b>{esc(str(b))}</b>' for a, b in items) if items
                else f'<span class="mut">{esc(str(p.get("note") or "No figures."))}</span>')
        out.append(f'<div class="prow">{esc(label)} · {body}</div>')
    return "".join(out)   # more than PLACE_ROWS: area_figures counts the rest in its last line


NEG_LINES = 4           # round 701: category lines the method page has room for (two columns); the rest are counted
NEG_SHOWN = 3           # negatives named on each line
NEG_TEXT_MAX = 24       # characters of one negative, then an ellipsis
NEG_NAME_MAX = 28       # characters of a category name


def _clip(text, n):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def negatives_by_category(pkg):
    """Round 701 (the owner's decision Nov 6 2026, question 20: "negatives line on
    the printable estimate: yes. One line per category saying which negatives
    apply."): [(category name, negatives, left out)] in the estimate's order. A
    category's negatives are the ones it is sent with as its own campaign (push.
    build_campaigns): its own stored negatives plus the ones added for this
    estimate. `left out` counts those the one campaign view (push.ad_groups, as
    printed elsewhere) leaves out because they would block another category's
    keyword. One category gives one line with every negative the estimate sends.
    Only what the estimate carries; nothing is made up."""
    extra = [n for n in pkg.get("estimate_negatives") or [] if isinstance(n, str)]
    c = pkg.get("category") or {}
    groups = [g for g in c.get("groups") if isinstance(g, dict)] if isinstance(c.get("groups"), list) else []
    if len(groups) < 2:
        return [(str(c.get("name") or "Category"), list(dict.fromkeys(all_negatives(pkg))), 0)]
    try:
        views = _push.ad_groups(dict(pkg, category=dict(c, groups=groups)))
    except (ValueError, TypeError):
        return []
    out = []
    for g, v in zip(groups, views):
        own = [n for n in g.get("negatives") or [] if isinstance(n, str)]
        kept = [n for n in v.get("negatives") or [] if isinstance(n, str)]
        out.append((str(v.get("name") or g.get("name") or "Category"), list(dict.fromkeys(own + extra)),
                    max(0, len(own) - len(kept))))
    return out


def negatives_lines(pkg):
    """Round 701: the negatives line for each category on the method page, under the
    forecast inputs (page 1 has no room left under the area figures):
    "Ford Dealers · Negatives: free, jobs, used (12 more)". Capped at NEG_SHOWN
    negatives a line and NEG_LINES lines, so a long list never breaks the page."""
    rows = negatives_by_category(pkg)
    if not rows:
        return ""
    lines = []
    for name, negs, left in rows[:NEG_LINES]:
        if negs:
            shown = ", ".join(esc(_clip(n, NEG_TEXT_MAX)) for n in negs[:NEG_SHOWN])
            more = len(negs) - NEG_SHOWN
            text = f'Negatives: {shown}{f" ({more:,} more)" if more > 0 else ""}'
        else:
            text = "No negatives"
        if left:
            text += f'<span class="mut">; {left:,} left out when sent as one campaign</span>'
        lines.append(f'<div class="nrow"><b>{esc(_clip(name, NEG_NAME_MAX))}</b> · {text}</div>')
    more = len(rows) - NEG_LINES
    tail = (f' <span class="mut">· the first {NEG_LINES} of {len(rows)}; each keywords page lists its own</span>' if more > 0 else
            ' <span class="mut">· each category is sent with these when it runs as its own campaign</span>' if len(rows) > 1 else "")
    return (f'<div class="negl small{"" if len(rows) > 1 else " one"}"><div class="ngh"><b>Negatives by category</b>{tail}</div>'
            f'{"".join(lines)}</div>')



def area_lines(geo):
    """Round 644 (the owner's decision Oct 29 item 8: "the printable estimate lists the
    area by line"): the area's lines under the drawing, the first AREA_LINES_SHOWN of
    them, and the ZIP codes still waiting for a Google id, so nothing reads as sent
    that is not."""
    a = _area_of(geo)
    if not a:
        return ""
    lines = a["lines"]
    items = "".join(f"<li>{_line_text(x)}</li>" for x in lines[:AREA_LINES_SHOWN])
    more = len(lines) - AREA_LINES_SHOWN
    pend = len(a.get("pending_postal_codes") or [])
    return (f'<ul class="small arealines">{items}</ul>'
            + (f'<div class="small mut">and {more:,} more line{"" if more == 1 else "s"}</div>' if more > 0 else "")
            + (f'<div class="small">{pend:,} ZIP code{"" if pend == 1 else "s"} not in Google\'s geo targets list yet; '
               f'{"it is" if pend == 1 else "they are"} not targeted until {"it has" if pend == 1 else "they have"} a Google id.</div>'
               if pend else ""))


def _wants_locations(pkg):
    g = pkg.get("geo") or {}
    return print_options(pkg)["all_locations"] and bool(g.get("cities") or (_zip_area(g) or {}).get("zips") or _area_of(g))


def extra_wanted(pkg):
    """Round 324: extra pages for notes and for every city (review R324-1: each on its own page)."""
    return _wants_notes(pkg) or _wants_locations(pkg)


def _miles(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if math.isfinite(x) else 0.0


def page_notes(pkg, f, est_id, expires):
    paras = "".join(f"<p>{esc(x)}</p>" for x in print_options(pkg)["notes"].splitlines())
    total = pkg.get("_render_total", 6)
    return f'''
    <section class="page">
      {header(pkg, est_id, "Notes")}
      <div class="notes">{paras}</div>
      {footer(pkg.get('_page_no', 6), total, expires, pkg)}
    </section>'''


def page_zips(pkg, f, est_id, expires):
    """Round 571: every ZIP code of a ZIP radius area, nearest first (at most MAX_LISTED_CITIES)."""
    g = pkg.get("geo") or {}
    zips = _zip_area(g)["zips"]
    shown = zips[:MAX_LISTED_CITIES]
    more = len(zips) - len(shown)
    items = "".join(f'<li><span class="mut">{_miles(z.get("distance_mi")):.1f} mi</span> {esc(z.get("zip", ""))}'
                    f'{(" " + esc(z["county"])) if z.get("county") else ""}</li>' for z in shown)
    tail = f'<p class="mut">and {more:,} more</p>' if more > 0 else ""
    total = pkg.get("_render_total", 6)
    return f'''
    <section class="page">
      {header(pkg, est_id, "Locations")}
      <div class="locs"><h3>{len(zips):,} ZIP codes <span class="mut">· {esc(g.get("label", ""))}, nearest first</span></h3>
      <ul class="cities">{items}</ul>{tail}</div>
      {footer(total, total, expires, pkg)}
    </section>'''


def page_area_lines(pkg, f, est_id, expires):
    """Round 644: every line of an area built from places and ZIP lists, and the
    ZIP codes still waiting for a Google id (at most MAX_LISTED_CITIES of them)."""
    g = pkg.get("geo") or {}
    a = _area_of(g)
    items = "".join(f"<li>{_line_text(x)}</li>" for x in a["lines"])
    pend = [z for z in a.get("pending_postal_codes") or [] if isinstance(z, str)]
    shown = pend[:MAX_LISTED_CITIES]
    more = len(pend) - len(shown)
    waiting = (f'<h3>{len(pend):,} ZIP code{"" if len(pend) == 1 else "s"} waiting for Google ids '
               '<span class="mut">· not targeted until each has one</span></h3>'
               f'<ul class="cities">{"".join(f"<li>{esc(z)}</li>" for z in shown)}</ul>'
               + (f'<p class="mut">and {more:,} more</p>' if more > 0 else "")) if pend else ""
    n = len(g.get("location_ids") or [])
    total = pkg.get("_render_total", 6)
    return f'''
    <section class="page">
      {header(pkg, est_id, "Locations")}
      <div class="locs"><h3>{len(a["lines"]):,} area line{"" if len(a["lines"]) == 1 else "s"} <span class="mut">· {n:,} Google location{"" if n == 1 else "s"}</span></h3>
      <ul class="arealist">{items}</ul>{waiting}</div>
      {footer(total, total, expires, pkg)}
    </section>'''


def page_locations(pkg, f, est_id, expires):
    if _zip_area(pkg.get("geo")):
        return page_zips(pkg, f, est_id, expires)
    if _area_of(pkg.get("geo")):
        return page_area_lines(pkg, f, est_id, expires)
    cities = (pkg.get("geo") or {}).get("cities") or []
    shown = cities[:MAX_LISTED_CITIES]
    more = len(cities) - len(shown)
    items = "".join(f'<li><span class="mut">{_miles(c.get("miles")):.1f} mi</span> {esc(c.get("name", ""))}</li>' for c in shown)
    tail = f'<p class="mut">and {more:,} more</p>' if more > 0 else ""
    total = pkg.get("_render_total", 6)
    return f'''
    <section class="page">
      {header(pkg, est_id, "Locations")}
      <div class="locs"><h3>{len(cities):,} Google city locations <span class="mut">· {esc((pkg.get("geo") or {}).get("label", ""))}, nearest first</span></h3>
      <ul class="cities">{items}</ul>{tail}</div>
      {footer(total, total, expires, pkg)}
    </section>'''


def build(pkg, logo=None):
    """(html, forecast). `logo` is a local PNG or JPEG path (2 MB at most) or None for the text wordmark."""
    pkg = dict(pkg, _render_logo=read_logo(logo) if logo else None)
    f = plan(pkg)
    e = pkg["estimate"]
    d = datetime.date.fromisoformat(e["date"])
    expires = (d + datetime.timedelta(days=e.get("expires_days", 90))).strftime("%B %-d, %Y")
    est_id = e.get("id") or f'LMS-{d.strftime("%y%m%d")}-{pkg["category"]["id"]}'
    views = group_views(pkg)   # round 633: one keywords page and one ads page per ad group
    pages = [(page_summary, pkg), (page_curve, pkg)]
    pages += [(fn, v) for v in views for fn in (page_keywords, page_ads)]
    pages.append((page_method, pkg))
    if _wants_notes(pkg):
        pages.append((page_notes, pkg))
    if _wants_locations(pkg):
        pages.append((page_locations, pkg))
    total = len(pages)
    body = "".join(fn(dict(v, _render_total=total, _page_no=n), f, est_id, expires) for n, (fn, v) in enumerate(pages, 1))
    pkg["_render_total"] = total
    return f'<!doctype html><html><head><meta charset="utf-8"><style>{font_faces()}{CSS}</style></head><body>{body}</body></html>', f


def to_pdf(html_text, out_pdf):
    from playwright.sync_api import sync_playwright
    html_path = os.path.splitext(out_pdf)[0] + ".html"
    open(html_path, "w").write(html_text)
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.goto("file://" + os.path.abspath(html_path))
        pg.wait_for_timeout(400)
        pg.pdf(path=out_pdf, width="11in", height="8.5in", print_background=True)
        b.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("package")
    ap.add_argument("out")
    ap.add_argument("--logo")
    ARGS = ap.parse_args()
    pkg = json.load(open(ARGS.package))
    h, f = build(pkg, logo=ARGS.logo)
    to_pdf(h, ARGS.out)
    print("wrote", ARGS.out)
