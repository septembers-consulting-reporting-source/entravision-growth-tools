"""Manage campaign for Microsoft Ads: one campaign's live detail (round 231,
M2c), read only and on demand.

The Manage page (msads_manage.py) paints from the warehouse alone. Each
campaign row carries a link inside its own Turbo frame; opening it asks the
portal for this detail (GET /c/<slug>/ads/msads/manage/detail), which reads
Microsoft live inside one interactive budget (ads_routes.py) and answers
with this fragment: the campaign's budget and its type, its bidding scheme
with its targets, and its negative keywords (its own, the lists attached to
it and the account's own lists, which apply to every campaign).

Money is the account's currency units as Microsoft answers them, never
micros (src/msads_api.campaigns says why). A part that could not be read is
said, never shown as none.

Pure: no Flask, no store, no Microsoft. The route reads.
"""
from __future__ import annotations

import html
import re
import urllib.parse

e = html.escape

ID = re.compile(r"^[0-9]{1,20}\Z")   # review R276-2: ASCII digits, no trailing newline

FAILED = "Microsoft did not answer, so this campaign's live settings are not shown"
NEG_FAILED = "Microsoft did not answer for the negative keywords, so they are not shown"

# Microsoft's bidding scheme names, short or in full, in plain words.
SCHEMES = {
    "ManualCpc": "Manual CPC", "EnhancedCpc": "Enhanced CPC", "MaxClicks": "Maximize clicks",
    "MaxConversions": "Maximize conversions", "MaxConversionValue": "Maximize conversion value",
    "TargetCpa": "Target CPA", "TargetRoas": "Target ROAS", "TargetImpressionShare": "Target impression share",
    "ManualCpm": "Manual CPM", "ManualCpv": "Manual CPV", "Commission": "Commission", "PercentCpc": "Percent CPC",
    "InheritFromParent": "Set by the campaign",
}
BUDGET_TYPES = {"DailyBudgetStandard": "Daily, spread through the day",
                "DailyBudgetAccelerated": "Daily, spent as fast as possible"}


def frame_id(campaign_id: str) -> str:
    return f"msd-{campaign_id}"


def detail_url(base: str, campaign_id: str, key: str | None) -> str:
    q = {"campaignId": campaign_id}
    if key:
        q["k"] = key
    return f"{base}/detail?" + urllib.parse.urlencode(q)


def opener(base: str, campaign_id: str, key: str | None) -> str:
    """The row's link: inside its own frame, so Turbo loads the answer there
    and the page never waits on Microsoft. Without Turbo it opens as a page."""
    if not ID.match(str(campaign_id or "")):
        return ""
    href = e(detail_url(base, campaign_id, key), quote=True)
    return (f"<turbo-frame id='{e(frame_id(campaign_id), quote=True)}' class='ax-msdetail'>"
            f"<a class='muted' href='{href}' data-turbo-prefetch='false' rel='nofollow'>"
            "Budget, bidding and negatives</a></turbo-frame>")


def _scheme_key(v) -> str:
    s = str(v or "").strip()
    return s[:-len("BiddingScheme")] if s.endswith("BiddingScheme") else s


def scheme_label(v) -> str:
    k = _scheme_key(v)
    if not k:
        return "Not given by Microsoft"
    return SCHEMES.get(k) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", k).capitalize()


def budget_type_label(v) -> str:
    s = str(v or "").strip()
    if not s:
        return "Not given by Microsoft"
    return BUDGET_TYPES.get(s) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s).capitalize()


def amount(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    if f != f:
        return ""
    return f"{f:,.2f}"


def summarize(camp: dict, lists: dict | None = None, names: dict | None = None, attached=None,
              own=None, account_lists=None) -> dict:
    """The fragment's facts from the live reads. `lists` {list id: count or
    None}, `names` {list id: name}, `attached` [list id] or None (Microsoft
    did not retrieve it), `own` int or None, `account_lists` [list id] or
    None. Counts that cannot all be read make the total None, never a guess."""
    names = names or {}
    lists = lists or {}

    def rows(ids):
        if ids is None:
            return None
        return [{"id": i, "name": names.get(i) or f"List {i}", "count": lists.get(i)} for i in ids]
    camp_lists, acct_lists = rows(attached), rows(account_lists)
    total = own
    seen = {}
    for got in (camp_lists, acct_lists):
        if got is None or total is None or any(r["count"] is None for r in got):
            total = None
            break
        for r in got:
            seen[r["id"]] = r["count"]   # review R231-T4: a list attached twice counts once
    if total is not None:
        total += sum(seen.values())
    return {"campaign": {"id": str(camp.get("id") or ""), "name": str(camp.get("name") or ""),
                         "daily_budget": camp.get("daily_budget"), "budget_type": camp.get("budget_type") or "",
                         "shared": bool(camp.get("budget_id")), "scheme": camp.get("bidding_scheme") or "",
                         "target_cpa": camp.get("target_cpa"), "target_roas": camp.get("target_roas"),
                         "max_cpc": camp.get("max_cpc")},
            "own": own, "lists": camp_lists, "account_lists": acct_lists, "total": total}


def _dl(pairs) -> str:
    return "<dl class='ax-msdl'>" + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in pairs) + "</dl>"


def _list_items(got, button=None) -> str:
    """The lists, one line each. `button` (round 283) gives a list's own
    "Add to this list" markup, or "" when it offers none."""
    if got is None:
        return "<p class='muted'>Microsoft did not say which lists are attached.</p>"
    if not got:
        return "<p class='muted'>None.</p>"
    out = []
    for r in got:
        b = button(r) if button and ID.match(str(r.get("id") or "")) else ""
        out.append(f"<li>{e(r['name'])}: " + (f"{r['count']:,} keywords" if r["count"] is not None
                                               else "count not given") + (f" {b}" if b else "") + "</li>")
    return "<ul>" + "".join(out) + "</ul>"


def body(d: dict, neg_error: str = "", add: str = "", list_button=None, devices: str = "", auction: str = "") -> str:
    """The detail. `add` (round 275b) is the page's own "Add a negative"
    button markup, given only when Microsoft changes are on for this client
    and person and the detail sits in the Manage page's frame.
    `list_button(row)` (round 283) is each list's "Add to this list", given
    under the same rule. `devices` (round 286) is the device adjustments'
    lazy frame (msads_devices.lazy), read only once it shows; `auction`
    (round 287) the auction insights' lazy frame (msads_auction.lazy)."""
    c = d["campaign"]
    budget = amount(c["daily_budget"])
    pairs = [("Budget", (budget + " a day" if budget else "Not given by Microsoft")
              + (", a shared budget" if c["shared"] else "")),
             ("Budget type", budget_type_label(c["budget_type"])),
             ("Bidding", scheme_label(c["scheme"]))]
    if c.get("target_cpa") is not None:
        pairs.append(("Target CPA", amount(c["target_cpa"])))
    if c.get("target_roas") is not None:
        # Review R231-T1: shown as Microsoft gives it, with no percent sign,
        # until a live read proves whether it is a ratio or a percent.
        pairs.append(("Target ROAS", f"{c['target_roas']:g}"))
    if c.get("max_cpc") is not None:
        pairs.append(("Maximum CPC", amount(c["max_cpc"])))
    out = ("<div class='ax-msdetail-body'><h4>Budget and bidding</h4>" + _dl(pairs)
           + "<p class='muted'>Amounts are in the account's currency, read live from Microsoft just now.</p>")
    out += devices + auction
    out += "<h4>Negative keywords</h4>"
    if neg_error:
        out += f"<p class='ax-note bad' role='status'>{e(NEG_FAILED)} ({e(neg_error)}).</p>"
    else:
        own = d.get("own")
        out += _dl([("This campaign's own", f"{own:,}" if own is not None else "Not given by Microsoft"),
                    ("In all", f"{d['total']:,}" if d.get("total") is not None else "Not known: a count is missing")])
        out += "<p>Lists attached to this campaign</p>" + _list_items(d.get("lists"), list_button)
        out += ("<p>The account's own lists, which apply to every campaign</p>"
                + _list_items(d.get("account_lists"), list_button))
    if add:
        return (out + f"<div class='ax-msw-row'>{add}</div><p class='muted'>A negative added here is reviewed "
                "first; nothing is sent until you apply it. A negative added to a list applies to every campaign "
                "using that list.</p></div>")
    return out + "<p class='muted'>This only reads; nothing here changes the account.</p></div>"


def failed(message: str, retry: str) -> str:
    """One sentence, Microsoft's own words escaped, and a retry link."""
    return (f"<p class='ax-note bad' role='status'>{e(FAILED)}: {e(message[:300])}. "
            f"<a href='{e(retry, quote=True)}'>Try again</a></p>")


def note(text: str) -> str:
    return f"<p class='muted' role='status'>{e(text)}</p>"


def framed(campaign_id: str, inner: str) -> str:
    return f"<turbo-frame id='{e(frame_id(campaign_id), quote=True)}' class='ax-msdetail'>{inner}</turbo-frame>"
