"""The Performance tab's new pieces for the search sisters (round 198).

Jefe, Oct 9 2026 (claude/september-reporting-performance-redesign-2026-10-09.md,
round 1): a verdict line at the top, tiles whose color follows the metric and
never the platform, a funnel in place of "The path to results", and a truth
check that shows on Google and Microsoft alike.

Pure functions over numbers the report has already read. Nothing here reads
the warehouse, so nothing here can slow the first paint. Every sentence says
only what the numbers say; a cause is never invented.
"""
from __future__ import annotations

import html
import math

e = html.escape

# One color role per metric, on every platform. The values live in
# static/base.css as --m-* tokens (light and dark); this is the map from a
# metric to its token, so markup never carries a hex value.
METRIC_ROLE = {
    "spend": "spend",
    "conversions": "conv",
    "cpa": "cpa",
    "clicks": "clicks",
    "ctr": "clicks",
    "impressions": "imp",
    "value": "value",
    "roas": "value",
}
# Round 210 (Jefe, Oct 9): each funnel step takes its own metric's color,
# the same as its tile and chart line (impressions orange, clicks coral,
# conversions magenta). This replaces round 198's violet to amber gradient,
# which painted impressions in spend's violet. The three hues sit next to
# each other in the palette, so the funnel still reads as a gradient.
FUNNEL_ROLES = ("imp", "clicks", "conv")


def _f(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _pct(now, before):
    now, before = _f(now), _f(before)
    if now is None or not before:
        return None
    return (now - before) / before * 100


def _n(v: float) -> str:
    return f"{v:,.2f}".rstrip("0").rstrip(".") if v and v != int(v) else f"{v:,.0f}"


def real_values(camps: list, conv_of) -> bool:
    """Whether the conversion values are real money rather than a lead
    account's placeholder. A placeholder is one fixed whole number per
    conversion everywhere (Google's default value of 1, or a value someone
    typed once for every lead). Real values differ between campaigns or are
    not whole numbers. No value at all is not real."""
    ratios = []
    for r in camps or []:
        val, conv = _f(r.get("val")) or 0.0, _f(conv_of(r)) or 0.0
        if val > 0 and conv > 0:
            ratios.append(val / conv)
    if not ratios:
        return False
    first = ratios[0]
    same = all(abs(x - first) <= max(0.005 * first, 1e-9) for x in ratios)
    whole = abs(first - round(first)) < 1e-6
    return not (same and whole)


def verdict(*, conv_label: str, conv: float, prev_conv: float | None, spend: float | None,
            prev_spend: float | None, money, camps: list, conv_of, cpa_label: str = "cost per conversion",
            diag: dict | None = None) -> str:
    """One or two plain sentences: what happened, and where. Built only from
    numbers on the page. `spend` is None when the accounts mix currencies
    (money is never added across them, so the sentence leaves it out).
    `diag` is diagnose.decompose()'s answer; its lead factor is named only
    when the split is complete, and never as a cause."""
    label = e(conv_label)   # review r198 B1: a chosen action arrives from the URL
    lw = label.lower() if conv_label == "Conversions" else label
    parts = []
    cp = _pct(conv, prev_conv)
    sp = _pct(spend, prev_spend) if spend is not None else None
    if cp is not None:
        if abs(cp) < 0.5:
            head = f"{label} held level"
        else:
            head = f"{label} {'up' if cp > 0 else 'down'} {abs(cp):.0f}%"
        if sp is not None:
            if abs(sp) < 0.5:
                head += " on level spend"
            else:
                head += f" on {abs(sp):.0f}% {'more' if sp > 0 else 'less'} spend"
        parts.append(head + ".")
    else:
        if spend is not None and spend > 0:
            parts.append(f"{_n(conv)} {lw} on {money(spend)} of spend in this window.")
        else:
            parts.append(f"{_n(conv)} {lw} in this window.")
    # Where they came from: the campaign with the most of them, by its share.
    rows = [(str(r.get("name") or "Unnamed campaign"), _f(conv_of(r)) or 0.0) for r in camps or []]
    rows = [x for x in rows if x[1] > 0]
    where = ""
    if conv > 0 and rows:
        top, n = max(rows, key=lambda x: x[1])
        share = n / conv * 100
        if len(rows) == 1 or share >= 99.5:
            where = f"All of them came from {e(top)}"
        elif share >= 70:
            where = f"Almost all came from {e(top)} ({share:.0f}%)"
        elif share >= 50:
            where = f"Most came from {e(top)} ({share:.0f}%)"
        else:
            where = f"{e(top)} brought the most ({share:.0f}%)"
    cpa_now = (spend / conv) if (spend is not None and conv) else None
    cpa_was = (prev_spend / prev_conv) if (prev_spend and prev_conv and spend is not None) else None
    cost = ""
    if cpa_now is not None and cpa_was is not None:
        cpp = _pct(cpa_now, cpa_was)
        if cpp is not None and abs(cpp) >= 0.5:
            cost = (f"{cpa_label} {'rose' if cpp > 0 else 'fell'} from {money(cpa_was)} to {money(cpa_now)}")
        else:
            cost = f"{cpa_label} held at {money(cpa_now)}"
    second = "; ".join(x for x in (where, cost) if x)
    if second:
        parts.append(second[0].upper() + second[1:] + ".")
    if diag and diag.get("state") == "complete" and cost and "held" not in cost:
        lead = next((p for p in diag.get("parts") or [] if p.get("factor") == diag.get("lead")), None)
        if lead and abs(float(lead.get("change_pct") or 0)) >= 5:
            c = float(lead["change_pct"])
            verb = ("improved" if c > 0 else "fell") if lead["factor"] in ("ctr", "cvr", "qual") else \
                   ("rose" if c > 0 else "fell")
            parts.append(f"The biggest mover in that cost was {e(lead['label'])}, which {verb} {abs(c):.0f}%.")
    return " ".join(parts)


def tile(role: str, label: str, value: str, sub: str = "", *, small: bool = False, chip: str = "") -> str:
    """A tile in its metric's color: a soft tint and a thin accent line. The
    number stays in the text color so it reads; the change chip keeps its own
    green or red."""
    return (f"<div class='tile pv-tile{' pv-small' if small else ''}' data-metric='{e(role)}'>"
            f"<div class='t-label'>{label}</div><div class='t-value'>{value}</div>"
            + (f"<div class='t-chips'>{chip}</div>" if chip else "")
            + (f"<div class='t-sub muted'>{sub}</div>" if sub else "") + "</div>")


def target_chip(cpa: float | None, target: float | None, money) -> str:
    """'vs target $X': green when at or under the target, red when over."""
    t = _f(target)
    if cpa is None or not t or t <= 0:
        return ""
    good = cpa <= t
    return (f"<span class='d {'up' if good else 'down'} pv-target'>"
            f"{'&#10003;' if good else '&#9650;'} vs target {money(t)}</span>")


def funnel(*, imp: float, clk: float, conv: float, conv_label: str, prev: dict | None,
           crm_total: float | None = None, crm_label: str = "confirmed results", note: str = "",
           clk_label: str = "Clicks", mid: dict | None = None, conv_words: str = "of clicks converted") -> str:
    """Impressions to clicks to conversions (to customers when a CRM is
    connected). Each step shows its count, the rate from the step above and
    how that rate moved against the prior period: what the tiles do not.

    Round 332 (Meta 1c): `clk_label`, `mid` and `conv_words` let Meta draw
    its own four stages (impressions, link clicks, landing page views,
    results). `mid` is {"label", "value", "words", "role"} for a stage
    between the clicks and the results; its prior value is prev["mid"]. Left
    out, the funnel is exactly the three steps Google and Microsoft draw."""
    prev = prev or {}
    p_imp, p_clk, p_conv = (_f(prev.get(k)) or 0.0 for k in ("imp", "clk", "conv"))
    steps = [("Impressions", imp, None, None, "")]
    steps.append((clk_label, clk, (clk / imp) if imp else None, (p_clk / p_imp) if p_imp else None,
                  "click rate"))
    roles = FUNNEL_ROLES
    before, p_before = clk, p_clk
    if mid:
        m_val, p_mid = _f(mid.get("value")) or 0.0, _f(prev.get("mid")) or 0.0
        steps.append((str(mid.get("label") or ""), m_val, (m_val / clk) if clk else None,
                      (p_mid / p_clk) if p_clk else None, str(mid.get("words") or "")))
        roles = (FUNNEL_ROLES[0], FUNNEL_ROLES[1], str(mid.get("role") or FUNNEL_ROLES[1]), FUNNEL_ROLES[2])
        before, p_before = m_val, p_mid
    steps.append((conv_label, conv, (conv / before) if before else None, (p_conv / p_before) if p_before else None,
                  conv_words))
    out = []
    for i, (lbl, val, rate, prate, words) in enumerate(steps):
        role = roles[min(i, len(roles) - 1)]
        rate_txt = ""
        if rate is not None:
            rate_txt = f"{rate * 100:.1f}% {words}" if rate * 100 >= 0.1 else f"{rate * 100:.2f}% {words}"
        move = ""
        if rate is not None and prate:
            ch = (rate - prate) / prate * 100
            if abs(ch) < 0.5:
                move = "<span class='d flat'>&#9644; rate level vs prior period</span>"
            else:
                good = ch > 0
                move = (f"<span class='d {'up' if good else 'down'}'>{'&#9650;' if ch > 0 else '&#9660;'} "
                        f"rate {abs(ch):.0f}% {'up' if ch > 0 else 'down'} vs prior period</span>")
        width = 100 - i * 14
        out.append(f"<li class='pv-step' data-step='{i}' data-role='{role}'>"
                   f"<div class='pv-bar' style='width:{width}%'><span class='pv-step-l'>{e(lbl)}</span>"
                   f"<b class='pv-step-v'>{_n(val)}</b></div>"
                   f"<div class='pv-rate'>{e(rate_txt)}{(' ' + move) if move else ''}</div></li>")
    # Review r198 S1: the CRM's count is not split by platform, so it is not
    # a step of this platform's funnel and no rate is drawn from it.
    crm = ""
    if crm_total is not None:
        crm = (f"<p class='pv-crm' data-pv-crm>Your CRM confirmed <b>{_n(crm_total)}</b> {e(crm_label)} across all "
               "channels in this window. It is not split by platform, so no rate is drawn from it.</p>")
    return ("<div class='card pv-funnel' data-pv-funnel><h2>From impression to result</h2>"
            f"<ol class='pv-steps'>{''.join(out)}</ol>{crm}"
            + (f"<p class='scope'>{note}</p>" if note else "") + "</div>")


def truth_gap(platform_n: float, other_n: float | None, brand: str, other: str) -> str:
    """The gap as a percent and one sentence on what it means."""
    if other_n is None or not platform_n:
        return ""
    gap = (platform_n - other_n) / platform_n * 100
    if abs(gap) < 0.5:
        return (f"<p class='pv-gap'><b>{e(brand)} and {e(other)} agree</b> for this window.</p>")
    more = gap > 0
    meaning = (f"{e(brand)} credits itself with results {e(other)} does not see, usually a longer attribution "
               "window, view based credit or conversions counted more than once."
               if more else
               f"{e(other)} sees more than {e(brand)} claims, usually conversions the platform could not link "
               "back to a click, or a broader count on the other side.")
    return (f"<p class='pv-gap'><b>{e(other)} counts {abs(gap):.0f}% {'fewer' if more else 'more'} than "
            f"{e(brand)}.</b> {meaning}</p>")


def truth_empty(*, brand: str, platform_label: str, platform_n: float, pairs: str) -> str:
    """The truth check when there is nothing to set the platform's count
    against: the block still shows on every search platform, and says what
    would fill it. Never a zero for a source with no rows."""
    return (f"<div class='card gx-truth pv-truth-empty' data-truth-empty>"
            f"<h2>Results: {e(brand)} vs GA4</h2><div class='tiles'>"
            f"<div class='tile' data-truth-slot='pixel'><div class='t-label'>{e(brand)} "
            f"{e(platform_label.lower())}</div><div class='t-value'>{platform_n:,.0f}</div>"
            f"<div class='muted' style='font-size:.75rem'>the platform's own attribution window and settings</div></div>"
            f"<div class='tile' data-truth-slot='ga4'><div class='t-label'>GA4 key events</div>"
            f"<div class='t-value'>Absent</div><div class='muted' style='font-size:.75rem'>no GA4 sessions on "
            f"{e(pairs)} in this window: absent, not zero</div></div></div>"
            f"<p class='foot'>There is nothing to check the {e(brand)} count against yet. GA4 sees these clicks "
            f"when they arrive tagged as {e(pairs)}, and a connected CRM adds the results the business confirmed."
            f"</p></div>")


# Round 198b (redesign round 2): the campaign table and where the money went.

_STATUS = {"enabled": "enabled", "active": "enabled", "paused": "paused", "removed": "removed",
           "deleted": "removed", "ended": "removed", "budgetpaused": "paused", "suspended": "paused"}


def status_key(raw: str) -> str:
    """The platform's own status word, read as enabled, paused or removed for
    the filter and the chip's color. The chip keeps the platform's word."""
    k = "".join(ch for ch in str(raw or "").lower() if ch.isalpha())
    if k in _STATUS:
        return _STATUS[k]
    # Microsoft's compound words (BudgetAndManualPaused and the like).
    for part, key in (("paused", "paused"), ("removed", "removed"), ("deleted", "removed"),
                      ("enabled", "enabled"), ("active", "enabled")):
        if part in k:
            return key
    return "other"


def status_words(raw: str) -> str:
    """The platform's status word in sentence case: ENABLED reads Enabled,
    BudgetPaused reads Budget paused."""
    t = str(raw or "Unknown").strip().replace("_", " ")
    if t.isupper():
        return t.capitalize()
    import re as _re
    t = _re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t)
    return t[:1].upper() + t[1:].lower()


def lost_share(lost, elig):
    """Impression share lost over the window, from the day weighted sums the
    campaign read returns; None when the platform did not report it."""
    lost, elig = _f(lost), _f(elig)
    if lost is None or not elig or elig <= 0:
        return None
    return max(0.0, min(1.0, lost / elig))


def efficiency(cost: float, conv: float, tot_cost: float, tot_conv: float):
    """(share of spend, share of results, flagged). Flagged when a campaign
    takes at least 10% of the spend and at least one and a half times its
    share of the results (a campaign with 90% of the spend for 50% of the
    conversions stands out)."""
    if not tot_cost or tot_cost <= 0:
        return None
    ss = cost / tot_cost
    cs = (conv / tot_conv) if tot_conv else 0.0
    # Review r199: with no results in the window there is nothing to set the
    # spend against, so nothing is flagged.
    flagged = bool(tot_conv) and ss >= 0.10 and (cs == 0 or ss >= 1.5 * cs)
    return ss, cs, flagged


def campaign_row(*, name: str, status: str, channel: str, tid: str, cells: str, cost: float, conv: float,
                 tot_cost: float, tot_conv: float, per: str, target: float | None, lost_b, lost_r, cid: str = "",
                 lost: bool = True, chip: bool = True) -> str:
    """One campaign row. `name` and `channel` arrive escaped; `status` is raw.
    Round 332: `lost=False` leaves out the impression share cell, a search
    measure Meta does not have (Google and Microsoft keep it); `chip=False`
    leaves out the status chip when the read carries no status."""
    key = status_key(status)
    chip_html = f"<span class='pv-status' data-st='{key}'>{e(status_words(status))}</span>"
    lead = f"{chip_html} · {channel}" if chip else channel
    cpa = (cost / conv) if conv else None
    t = _f(target)
    if cpa is not None and t and t > 0:
        good = cpa <= t
        per_cell = (f"<td><span class='pv-vs {'up' if good else 'down'}' title='Target {t:,.2f}'>{per}</span></td>")
    else:
        per_cell = f"<td>{per}</td>"
    eff = efficiency(cost, conv, tot_cost, tot_conv)
    if eff is None:
        eff_cell = "<td class='muted'>Not shown</td>"
    else:
        ss, cs, flagged = eff
        eff_cell = (f"<td class='pv-eff{' pv-eff-flag' if flagged else ''}'"
                    f"{' data-pv-flag' if flagged else ''}>"
                    f"<span class='pv-eff-bars' aria-hidden='true'><i style='width:{ss * 100:.0f}%' data-k='s'></i>"
                    f"<i style='width:{cs * 100:.0f}%' data-k='c'></i></span>"
                    f"<span class='pv-eff-t'>{ss * 100:.0f}% of spend, {cs * 100:.0f}% of results</span></td>")
    parts = []
    for v, word in ((lost_b, "budget"), (lost_r, "rank")):
        if v is not None:
            parts.append(f"{v * 100:.0f}% {word}")
    lost_cell = (f"<td>{', '.join(parts)}</td>" if parts else "<td class='muted'>Not reported</td>") if lost else ""
    cid_attr = f" data-cid='{e(str(cid), quote=True)}'" if cid else ""   # round 201: the follow up chip's anchor
    return (f"<tr data-status='{key}'{cid_attr}><td><button type='button' class='text-btn gx-campaign-name' "
            f"data-gx-inspect='{tid}' data-gx-title='{name}'>{name}</button>"
            f"<span class='muted'> {lead}</span></td>"
            f"{cells}{per_cell}{eff_cell}{lost_cell}</tr>")


def money_went(terms: list, *, money, target: float | None, avg_cpa: float | None, link: str = "",
               link_label: str = "", mixed: bool = False, why_mixed: str = "", words: dict | None = None) -> str:
    """Search terms split into what is working and what is leaking.

    Working: converting at or below the target (or the account average when
    no target is set). Leaking: spend with no conversion, or a cost per
    conversion at least twice the bar. Everything else stays out of both
    lists rather than being forced into one. Each list keeps five rows.

    Round 335 (Meta 2, slice 2): `words` puts the card in another
    platform's terms. Its keys: "lead" (the sentence under the title),
    "one" and "many" (the result word, "lead" and "leads"), and "bar" (how
    the bar is named, for example "the $25.00 goal"). A row may then carry
    "sub" (a muted line, the campaign an ad set sits in) and "href" with
    "link_label" (its own link on a leaking row). Without `words` every
    byte is the search terms card Google Ads and Microsoft Ads draw."""
    bar = _f(target) if _f(target) and _f(target) > 0 else _f(avg_cpa)
    bar_word = "your target" if (_f(target) and _f(target) > 0) else "the account average"
    working, leaking = [], []
    for t in terms or []:
        cost, conv, clk = _f(t.get("cost")) or 0.0, _f(t.get("conv")) or 0.0, _f(t.get("clk")) or 0.0
        term = str(t.get("term") or "")
        if not term:
            continue
        if conv > 0:
            each = cost / conv
            if bar and each <= bar:
                working.append((term, cost, conv, clk, each, id(t)))
            elif bar and each >= 2 * bar:
                leaking.append((term, cost, conv, clk, each, id(t)))
        elif cost > 0:
            leaking.append((term, cost, conv, clk, None, id(t)))
    working.sort(key=lambda x: -x[2])
    leaking.sort(key=lambda x: -x[1])

    w = words or {}
    one, many = str(w.get("one") or "conversion"), str(w.get("many") or "conversions")
    extra = {}   # round 335: a row's own muted line and link, by its place in `terms`
    for t in terms or []:
        if words and str(t.get("term") or ""):
            extra[id(t)] = (str(t.get("sub") or ""), str(t.get("href") or ""), str(t.get("link_label") or ""))

    def rows(items, leak):
        out = ""
        for term, cost, conv, clk, each, *rest in items[:5]:
            if mixed:
                said = (f"{_n(conv)} {e(one if conv == 1 else many)}" if conv else f"no {e(one)}")
            elif leak and not conv:
                said = f"{money(cost)} spent, no {e(one)}"
            else:
                said = f"{money(cost)} for {_n(conv)} ({money(each)} each)"
            sub, href, label = extra.get(rest[0], ("", "", "")) if rest else ("", "", "")
            if href and leak:
                act = f" <a class='pv-fix' href='{e(href, quote=True)}'>{e(label or link_label)}</a>"
            else:
                act = (f" <a class='pv-fix' href='{e(link, quote=True)}'>{e(link_label)}</a>" if (leak and link) else "")
            subl = (f"<span class='pv-said' data-pv-sub style='overflow-wrap:anywhere'>{e(sub)}</span>"
                    if sub else "")
            out += (f"<li><span class='pv-term'>{e(term)}</span>{subl}<span class='pv-said'>{said}</span>{act}</li>")
        return out or "<li class='muted'>None in this window.</li>"
    if not any(str(t.get("term") or "") for t in terms or []):
        return ""
    if words:
        # Round 335: the bar in the platform's own words.
        _bar = (str(w.get("bar") or "") if (_f(target) and _f(target) > 0) else "the account average")
        if mixed:
            # Review R335: across currencies there is no bar, so only spend with no result leaks.
            head = e(f"Leaking means spend with no {one}; across currencies there is no cost per {one} to "
                     "set against a bar.")
        else:
            head = (e(f"Working means a cost per {one} at or below {_bar}")
                    + (f" ({money(bar)})" if bar and _bar == "the account average" else "")
                    + e(f"; leaking means spend with no {one} or a cost per {one} at least twice that."))
        lead = e(str(w.get("lead") or "")) + " "
    else:
        head = (e(f"Working means converting at or below {bar_word}")
                + (f" ({money(bar)})" if bar and not mixed else "")
                + e("; leaking means spend with no conversion or a cost per conversion at least twice that."))
        lead = "What people actually typed. "
    return ("<div class='card pv-money' data-pv-money><h2>Where the money went</h2>"
            "<p class='muted'>" + lead + head + (f" {e(why_mixed)}" if why_mixed else "")
            + "</p><div class='pv-money-grid'>"
            f"<div data-pv-working><h3>Working</h3><ul>{rows(working, False)}</ul></div>"
            f"<div data-pv-leaking><h3>Leaking</h3><ul>{rows(leaking, True)}</ul></div></div></div>")
