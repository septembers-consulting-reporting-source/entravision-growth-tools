"""The product graph (round 112).

Jefe: "for ecommerce it should know what products are specifically being sold
and how that ties into your ads, and other funnels, including organic, direct
etc".

Two reads, joined on the product:

  ga4_items      what each product does on the site (views, add to cart,
                 purchases, revenue) by the channel that brought the session
                 (paid search, paid social, organic, direct, email, referral)
  gads_products  what the ads spent and returned on each product (Google
                 Shopping and Performance Max, by the feed's item id)

What it says, per product, and only when the numbers establish it:

  organic hero      sells well with no product ad behind it
  ad dependent      most of its revenue arrives through paid channels
  over pushed       takes a bigger share of ad spend than of revenue
  under advertised  takes a bigger share of revenue than of ad spend, at a
                    better return than the account
  leaky page        people view it and rarely add it to the cart
  checkout drop     added to the cart and rarely bought
  spend, no sales   the ads spent on it and it sold nothing

Joins are by id first and by exact title second. A product the ads spent on
that matches nothing on the site is listed as unmatched with its spend,
never dropped and never guessed onto a similar name.
"""
from __future__ import annotations

import datetime as dt
import html
import statistics

try:
    import money as M
except ImportError:  # pragma: no cover - package layout
    from portal import money as M

PAID = {"Paid Search", "Paid Social", "Paid Shopping", "Paid Video", "Paid Other", "Cross-network", "Display"}
ORGANIC = {"Organic Search", "Organic Social", "Organic Shopping", "Organic Video"}
OWNED = {"Email", "SMS", "Mobile Push Notifications"}
GROUPS = (("paid", "Paid", PAID), ("organic", "Organic", ORGANIC), ("direct", "Direct", {"Direct"}),
          ("owned", "Email and SMS", OWNED))
MIN_VIEWS = 200
MIN_CARTS = 40
e = html.escape


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _norm(s) -> str:
    return " ".join(str(s or "").lower().split())


def fetch(dash, slug: str, token: str, start: dt.date, end: dt.date) -> dict:
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    params = [dash._p("slug", slug), dash._p("s", start, "DATE"), dash._p("e", end, "DATE")]
    out = {"items": None, "ads": None, "errors": {}}
    try:
        out["items"] = dash._rows(
            f"SELECT itemId AS id, ANY_VALUE(itemName) AS name, ANY_VALUE(itemCategory) AS cat, "
            f"IFNULL(sessionDefaultChannelGroup, '(not set)') AS ch, SUM(itemsViewed) AS vw, "
            f"SUM(itemsAddedToCart) AS ca, SUM(itemsPurchased) AS pu, SUM(itemRevenue) AS rv "
            f"FROM `{p}.ga4_items` WHERE client_slug=@slug AND date BETWEEN @s AND @e GROUP BY id, ch",
            params, token)
    except Exception as exc:  # noqa: BLE001 - said, never an empty catalog
        out["errors"]["items"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    try:
        out["ads"] = dash._rows(
            f"SELECT product_item_id AS id, ANY_VALUE(product_title) AS title, SUM(cost) AS cost, "
            f"SUM(clicks) AS clicks, SUM(impressions) AS imp, SUM(conversions) AS conv, "
            f"SUM(conversions_value) AS val FROM `{p}.gads_products` "
            f"WHERE client_slug=@slug AND date BETWEEN @s AND @e GROUP BY id",
            params, token)
    except Exception as exc:  # noqa: BLE001
        out["errors"]["ads"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    return out


def _formatter(code: str, sym: str):
    def fm(v, decimals=0):
        if v is None:
            return "not read"
        if code:
            return M.fmt(v, code, "symbol", decimals)
        return f"{sym}{v:,.{decimals}f}"
    return fm


def build(items: list | None, ads: list | None, sym: str = "", revenue_currency: str = "",
          ad_currency: str = "") -> dict:
    """Pure. {state, products, unmatched_ads, account, channel_split, notes}.

    Round 113 (Codex N05 to N07). The site side (GA4 items) and the ad side
    (Shopping and Performance Max by feed item id) are built independently
    and then joined, so neither can erase the other:

      items None   the GA4 item read failed: site figures are "not read"
      items []     GA4 recorded no ecommerce items: not proof of zero sales
      ads None     the product ad read failed: spend is "not read", never 0
      ads []       read, and no product ad spent in the window: a real none

    Ad totals cover EVERY product ad, matched to a site product or not; the
    matched and unmatched spend and the match coverage are stated beside
    them, and a matched only return says so. GA4 item metrics are item
    quantities (views, adds, purchases), not a cohort of shoppers, and are
    described that way. Revenue is in the GA4 property's currency; spend
    and ad value in the ad account's."""
    site_state = "unavailable" if items is None else ("empty" if not items else "read")
    ads_state = "unavailable" if ads is None else ("empty" if not ads else "read")
    fm_rev = _formatter(M.norm(revenue_currency), sym)
    fm_ad = _formatter(M.norm(ad_currency), sym)
    prods = {}
    channel_split = True
    for r in items or []:
        pid = str(r.get("id") or "") or _norm(r.get("name"))
        slot = prods.setdefault(pid, {"id": pid, "name": r.get("name") or pid, "category": r.get("cat") or "",
                                      "views": 0.0, "carts": 0.0, "purchased": 0.0, "revenue": 0.0,
                                      "by_channel": {}})
        ch = r.get("ch") or "(not set)"
        if ch == "(not available)":
            channel_split = False
        rv = _f(r.get("rv"))
        slot["views"] += _f(r.get("vw"))
        slot["carts"] += _f(r.get("ca"))
        slot["purchased"] += _f(r.get("pu"))
        slot["revenue"] += rv
        slot["by_channel"][ch] = slot["by_channel"].get(ch, 0.0) + rv
    if not prods and not ads:
        reason = {("unavailable", "unavailable"): "Neither the product read nor the product ad read answered.",
                  ("unavailable", "empty"): "The GA4 item read did not answer, and no product ad spent.",
                  ("empty", "unavailable"): "GA4 recorded no ecommerce items and the product ad read did not answer.",
                  }.get((site_state, ads_state),
                        "No product was viewed or sold (no GA4 ecommerce items) and no product ad spent in this window.")
        return {"state": "unavailable" if "unavailable" in (site_state, ads_state) else "empty",
                "reason": reason, "products": [], "unmatched_ads": [],
                "site_state": site_state, "ads_state": ads_state}
    by_id = {p["id"]: p for p in prods.values()}
    by_lower = {}
    for p in prods.values():
        by_lower.setdefault(str(p["id"]).lower(), p)
    by_title = {}
    for p in prods.values():
        by_title.setdefault(_norm(p["name"]), []).append(p)
    unmatched = []
    for a in ads or []:
        aid = str(a.get("id") or "")
        target = by_id.get(aid) or by_lower.get(aid.lower())
        if target is None:
            same = by_title.get(_norm(a.get("title"))) or []
            target = same[0] if len(same) == 1 else None
        spend = _f(a.get("cost"))
        if target is None:
            if spend or _f(a.get("val")):
                unmatched.append({"id": aid, "title": a.get("title") or aid, "spend": spend,
                                  "value": _f(a.get("val")), "conversions": _f(a.get("conv"))})
            continue
        target["ad_spend"] = target.get("ad_spend", 0.0) + spend
        target["ad_clicks"] = target.get("ad_clicks", 0.0) + _f(a.get("clicks"))
        target["ad_conversions"] = target.get("ad_conversions", 0.0) + _f(a.get("conv"))
        target["ad_value"] = target.get("ad_value", 0.0) + _f(a.get("val"))
    ads_known = ads_state != "unavailable"
    total_rev = sum(p["revenue"] for p in prods.values()) if site_state == "read" else None
    spend_all = sum(_f(a.get("cost")) for a in ads) if ads_known else None
    value_all = sum(_f(a.get("val")) for a in ads) if ads_known else None
    matched_spend = sum(p.get("ad_spend", 0.0) for p in prods.values()) if ads_known else None
    matched_value = sum(p.get("ad_value", 0.0) for p in prods.values()) if ads_known else None
    unmatched_spend = sum(u["spend"] for u in unmatched) if ads_known else None
    roas_all = (value_all / spend_all) if spend_all else None
    roas_matched = (matched_value / matched_spend) if matched_spend else None
    coverage = (matched_spend / spend_all) if spend_all else None
    v2c = [p["carts"] / p["views"] for p in prods.values() if p["views"] >= MIN_VIEWS]
    c2b = [p["purchased"] / p["carts"] for p in prods.values() if p["carts"] >= MIN_CARTS]
    med_v2c = statistics.median(v2c) if len(v2c) >= 3 else None
    med_c2b = statistics.median(c2b) if len(c2b) >= 3 else None
    ads_read = ads_state == "read"
    out = []
    for p in prods.values():
        rev = p["revenue"]
        if not ads_known:
            p["ad_spend"] = None
        else:
            p.setdefault("ad_spend", 0.0)
        p["revenue_share"] = rev / total_rev if total_rev else None
        p["spend_share"] = (p["ad_spend"] / spend_all) if (spend_all and p["ad_spend"] is not None) else None
        p["roas"] = (p.get("ad_value", 0.0) / p["ad_spend"]) if p.get("ad_spend") else None
        p["view_to_cart"] = p["carts"] / p["views"] if p["views"] else None
        p["cart_to_buy"] = p["purchased"] / p["carts"] if p["carts"] else None
        mix = {}
        for key, _label, groups in GROUPS:
            mix[key] = sum(v for ch, v in p["by_channel"].items() if ch in groups)
        mix["other"] = rev - sum(mix.values())
        p["mix"] = {k: (v / rev if rev else 0.0) for k, v in mix.items()} if channel_split else None
        flags = []
        big = p["revenue_share"] is not None and p["revenue_share"] >= 0.05
        if channel_split and p["mix"]:
            paid, organic, direct = p["mix"]["paid"], p["mix"]["organic"], p["mix"]["direct"]
            if ads_read and big and not p.get("ad_spend") and paid < 0.2 and (organic + direct) >= 0.5:
                flags.append({"kind": "organic_hero", "money": rev, "money_label": "revenue",
                              "money_currency": revenue_currency,
                              "sentence": f"Sells without a product ad: {fm_rev(rev)} in revenue, "
                                          f"{organic * 100:.0f}% from organic and {direct * 100:.0f}% from "
                                          f"direct sessions. Worth a Shopping or Performance Max test."})
            if big and paid >= 0.7:
                flags.append({"kind": "ad_dependent", "money": rev * paid, "money_label": "paid revenue",
                              "money_currency": revenue_currency,
                              "sentence": f"{paid * 100:.0f}% of its revenue in this window came from paid "
                                          f"sessions. That is an attribution share, not proof the sales need "
                                          f"the ads; a pause or holdout test would show how much depends on them."})
        if p["spend_share"] is not None and p["revenue_share"] is not None:
            gap = p["spend_share"] - p["revenue_share"]
            if gap >= 0.10 and p.get("ad_spend"):
                flags.append({"kind": "over_pushed", "money": p["ad_spend"], "money_label": "ad spend",
                              "money_currency": ad_currency,
                              "sentence": f"Takes {p['spend_share'] * 100:.0f}% of all product ad spend but earns "
                                          f"{p['revenue_share'] * 100:.0f}% of site product revenue: the ads push "
                                          f"it harder than customers buy it."})
            if (-gap) >= 0.10 and p["roas"] and roas_all and p["roas"] > roas_all:
                flags.append({"kind": "under_advertised", "money": rev, "money_label": "revenue",
                              "money_currency": revenue_currency,
                              "sentence": f"Earns {p['revenue_share'] * 100:.0f}% of site product revenue on "
                                          f"{p['spend_share'] * 100:.0f}% of product ad spend, and its ads "
                                          f"return {p['roas']:.1f}x in Google's reported conversion value "
                                          f"against {roas_all:.1f}x for all product ads."})
        if med_v2c and p["views"] >= MIN_VIEWS and p["view_to_cart"] is not None and p["view_to_cart"] < med_v2c / 2:
            flags.append({"kind": "leaky_page", "money": (p.get("ad_spend") or 0.0) or rev,
                          "money_label": "ad spend" if p.get("ad_spend") else "revenue",
                          "money_currency": ad_currency if p.get("ad_spend") else revenue_currency,
                          "sentence": f"{p['views']:,.0f} item views and {p['view_to_cart'] * 100:.1f} items added "
                                      f"to cart per 100 viewed, against a store median of {med_v2c * 100:.1f}: "
                                      f"look at the page, the price and stock. These are item counts, not "
                                      f"shoppers."})
        if med_c2b and p["carts"] >= MIN_CARTS and p["cart_to_buy"] is not None and p["cart_to_buy"] < med_c2b / 2:
            flags.append({"kind": "checkout_drop", "money": rev, "money_label": "revenue",
                          "money_currency": revenue_currency,
                          "sentence": f"{p['carts']:,.0f} items added to cart and {p['cart_to_buy'] * 100:.0f} "
                                      f"bought per 100 added, against a store median of {med_c2b * 100:.0f}: "
                                      f"shipping, price at checkout or availability. Item counts, not shoppers."})
        if (p.get("ad_spend") or 0.0) >= 100 and not p["purchased"] and not p.get("ad_conversions"):
            flags.append({"kind": "spend_no_sales", "money": p["ad_spend"], "money_label": "ad spend",
                          "money_currency": ad_currency,
                          "sentence": f"The ads spent {fm_ad(p['ad_spend'])} on it and neither GA4 nor Google "
                                      f"recorded a sale in the window."})
        p["flags"] = flags
        out.append(p)
    out.sort(key=lambda p: -p["revenue"])
    top3 = sum(p["revenue"] for p in out[:3]) / total_rev if total_rev else None
    advertised = (sum(p["revenue"] for p in out if p.get("ad_spend")) / total_rev
                  if (total_rev and ads_known) else None)
    notes = []
    if site_state == "unavailable":
        notes.append("The GA4 item read did not answer, so site revenue and sales per product are not read.")
    elif site_state == "empty":
        notes.append("GA4 recorded no ecommerce items in this window, so the ad spend below has no site match. "
                     "That is missing tracking or no activity, not proof of zero sales.")
    if not channel_split and prods:
        notes.append("GA4 does not offer the session channel beside item metrics for this property, so the "
                     "paid, organic and direct split per product is not shown.")
    if ads_state == "unavailable":
        notes.append("The product ad read did not answer, so ad spend per product is not read (not zero).")
    elif ads_state == "empty":
        notes.append("No Shopping or Performance Max product spent in this window: product ad spend is a "
                     "confirmed none, and product level returns do not apply.")
    if unmatched:
        notes.append(f"{len(unmatched)} advertised product{'s' if len(unmatched) != 1 else ''} "
                     f"({fm_ad(sum(u['spend'] for u in unmatched))} spend) "
                     f"match{'' if len(unmatched) != 1 else 'es'} no product GA4 recorded; check that "
                     f"the feed's item id matches the site's.")
    return {"state": "complete", "products": out, "unmatched_ads": unmatched, "sym": sym,
            "site_state": site_state, "ads_state": ads_state,
            "currencies": {"revenue": M.norm(revenue_currency), "ads": M.norm(ad_currency)},
            "account": {"revenue": total_rev, "ad_spend": spend_all, "ad_value": value_all, "roas": roas_all,
                        "matched_spend": matched_spend, "unmatched_spend": unmatched_spend,
                        "match_coverage": coverage, "roas_matched": roas_matched,
                        "top3_share": top3, "advertised_share": advertised,
                        "products": len(out), "products_sold": sum(1 for p in out if p["purchased"] > 0)},
            "channel_split": channel_split, "notes": notes}


def opportunities(graph: dict, limit: int = 5, *, mismatches: bool = False) -> list:
    """The product flags worth a decision, biggest money first. Round 132
    (L42): each names the product's item id (the follow up's key is
    {kind}:{id}); with mismatches, an advertised item that matches nothing on
    the site is a feed_mismatch opportunity of its own (its money is the ad
    spend, in the ad account's currency)."""
    out = []
    for p in graph.get("products") or []:
        for f in p.get("flags") or []:
            out.append({"product": p["name"], "id": str(p.get("id") or ""), "kind": f["kind"],
                        "money": f.get("money", 0.0), "money_label": f.get("money_label") or "revenue",
                        "money_currency": f.get("money_currency") or "", "sentence": f["sentence"]})
    if mismatches:
        ac = (graph.get("currencies") or {}).get("ads") or ""
        for u in graph.get("unmatched_ads") or []:
            out.append({"product": u.get("title") or u.get("id"), "id": str(u.get("id") or ""),
                        "kind": "feed_mismatch", "money": u.get("spend", 0.0), "money_label": "ad spend",
                        "money_currency": ac,
                        "sentence": (f"The ads spent {_formatter(M.norm(ac), graph.get('sym') or '')(u.get('spend'))} "
                                     f"on item {u.get('id')} ({u.get('title') or 'no title'}), and no product on "
                                     f"the site has that item id or that exact title. The feed's item id and the "
                                     f"site's must match before its sales can be read.")})
    out.sort(key=lambda x: -(x["money"] or 0))
    return out[:limit]


def money_by_currency(items) -> dict:
    """{currency: summed money} of opportunities (or any rows with money and
    money_currency). Money in different currencies is never added; an
    unrecorded currency is its own key ("")."""
    out: dict = {}
    for it in items or []:
        v = it.get("money")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        code = M.norm(it.get("money_currency")) or ""
        out[code] = out.get(code, 0.0) + float(v)
    return out


def one_total(by: dict):
    """(currency, total) when every amount is in one recorded currency, else
    None: a mixed set has no total."""
    keys = [k for k in (by or {})]
    if len(keys) != 1 or not keys[0]:
        return None
    return keys[0], by[keys[0]]


def product_facts(graph: dict, item_id: str) -> dict | None:
    """What the latest product read says about one item: its site figures in
    the GA4 currency and its ad figures in the ad account's, never summed."""
    iid = str(item_id or "")
    for p in graph.get("products") or []:
        if str(p.get("id")) == iid or str(p.get("id")).lower() == iid.lower():
            cur = graph.get("currencies") or {}
            return {"id": p.get("id"), "name": p.get("name"), "revenue": p.get("revenue"),
                    "revenue_currency": cur.get("revenue") or "", "purchased": p.get("purchased"),
                    "ad_spend": p.get("ad_spend"), "ad_value": p.get("ad_value"),
                    "ad_currency": cur.get("ads") or "", "flags": [f.get("kind") for f in p.get("flags") or []]}
    return None


KIND_LABEL = {"organic_hero": "Organic hero", "ad_dependent": "Ad dependent", "over_pushed": "Over pushed",
              "under_advertised": "Under advertised", "leaky_page": "Leaky page",
              "checkout_drop": "Checkout drop", "spend_no_sales": "Spend, no sales",
              "feed_mismatch": "Feed item not on the site"}


def _cell(v, code: str, sym: str, decimals: int = 0) -> str:
    if v is None:
        return "<span class='muted'>not read</span>"
    return e(M.fmt(v, code, "symbol", decimals) if code else f"{sym}{v:,.{decimals}f}")


def render(graph: dict, window: str = "") -> str:
    """The Products view: account strip, then one row per product with its
    channel mix bar, ad spend and return, and its flags. Unread is written
    as not read; a confirmed none as none; never one for the other."""
    if graph.get("state") != "complete":
        return (f"<section class='pg-empty ov-card'><h2>Products</h2><p>{e(graph.get('reason') or 'Unavailable.')}</p>"
                f"<p class='muted'>Products appear here when GA4 records ecommerce items (view_item, add_to_cart, "
                f"purchase with an items array) or product ads spend.</p></section>")
    a = graph["account"]
    sym = graph.get("sym") or ""
    rc = (graph.get("currencies") or {}).get("revenue") or ""
    ac = (graph.get("currencies") or {}).get("ads") or ""
    ads_state = graph.get("ads_state") or "read"
    roas_txt = ("<span class='muted'>not read</span>" if ads_state == "unavailable" else
                "&mdash;" if a["roas"] is None else f"{a['roas']:.1f}x")
    adv_txt = "&mdash;" if a["advertised_share"] is None else f"{a['advertised_share'] * 100:.0f}%"
    top3_txt = "&mdash;" if a["top3_share"] is None else f"{a['top3_share'] * 100:.0f}%"
    cover = ""
    if a.get("ad_spend"):
        cover = (f"<em>{_cell(a.get('matched_spend'), ac, sym)} matched, "
                 f"{_cell(a.get('unmatched_spend'), ac, sym)} unmatched"
                 + (f" ({a['match_coverage'] * 100:.0f}% matched)" if a.get("match_coverage") is not None else "")
                 + "</em>")
    strip = (f"<div class='pg-strip'>"
             f"<div><small>Product revenue (GA4)</small><b>{_cell(a['revenue'], rc, sym)}</b></div>"
             f"<div><small>Products with activity</small><b>{a['products']:,}</b>"
             f"<em>{a.get('products_sold', 0):,} with a sale</em></div>"
             f"<div><small>Top 3 share of revenue</small><b>{top3_txt}</b></div>"
             f"<div><small>Product ad spend, all product ads</small><b>{_cell(a['ad_spend'], ac, sym)}</b>{cover}</div>"
             f"<div><small>Return on product ads (Google's reported value)</small><b>{roas_txt}</b>"
             + (f"<em>{a['roas_matched']:.1f}x on matched products only</em>"
                if a.get("roas_matched") is not None and a.get("unmatched_spend") else "")
             + f"</div><div><small>Revenue on advertised products</small><b>{adv_txt}</b></div></div>")
    rows = ""
    for p in graph["products"][:60]:
        mix = p.get("mix")
        bar = ""
        if mix:
            segs = "".join(f"<i class='pg-m pg-{k}' style='width:{v * 100:.1f}%' title='{label}: {v * 100:.0f}%'></i>"
                           for k, label, _g in GROUPS for v in [mix.get(k, 0.0)] if v > 0.004)
            other = mix.get("other", 0.0)
            if other > 0.004:
                segs += f"<i class='pg-m pg-other' style='width:{other * 100:.1f}%' title='Other: {other * 100:.0f}%'></i>"
            bar = f"<span class='pg-mix'>{segs}</span>"
        flags = "".join(f"<span class='pg-flag pg-f-{e(f['kind'])}' title='{e(f['sentence'], quote=True)}'>"
                        f"{e(KIND_LABEL.get(f['kind'], f['kind']))}</span>" for f in p.get("flags") or [])
        v2c = "&mdash;" if p["view_to_cart"] is None else f"{p['view_to_cart'] * 100:.1f}"
        c2b = "&mdash;" if p["cart_to_buy"] is None else f"{p['cart_to_buy'] * 100:.0f}"
        roas = "&mdash;" if p["roas"] is None else f"{p['roas']:.1f}x"
        spend = ("<span class='muted'>not read</span>" if p.get("ad_spend") is None else
                 _cell(p["ad_spend"], ac, sym) if p["ad_spend"] else "<span class='muted'>none</span>")
        rows += (f"<tr><td class='pg-name'><b>{e(p['name'])}</b><small>{e(p['category'] or '')}</small>{flags}</td>"
                 f"<td class='n'>{_cell(p['revenue'], rc, sym)}</td><td class='n'>{p['purchased']:,.0f}</td>"
                 f"<td>{bar or '<span class=muted>not split</span>'}</td>"
                 f"<td class='n'>{v2c}</td><td class='n'>{c2b}</td>"
                 f"<td class='n'>{spend}</td><td class='n'>{roas}</td></tr>")
    legend = ("<div class='pg-legend'>" + "".join(f"<span><i class='pg-m pg-{k}'></i>{label}</span>"
                                                 for k, label, _g in GROUPS)
              + "<span><i class='pg-m pg-other'></i>Other</span></div>")
    notes = "".join(f"<p class='ov-foot'>{e(n)}</p>" for n in graph.get("notes") or [])
    notes += ("<p class='ov-foot'>Views, adds and purchases are GA4 item counts, not shoppers: the per 100 "
              "columns compare quantities, not a customer journey.</p>")
    unmatched = graph.get("unmatched_ads") or []
    um = ""
    if unmatched:
        um = ("<details class='pg-um' open><summary>Advertised products that match nothing on the site</summary><ul>"
              + "".join(f"<li>{e(u['title'])} ({e(u['id'])}): {_cell(u['spend'], ac, sym)} spent</li>"
                        for u in unmatched[:20])
              + "</ul></details>")
    return (f"<section class='ov-card pg'><div class='pg-head'><h2>Products</h2>"
            f"<span class='muted'>{e(window)}</span></div>{strip}{legend}"
            f"<div class='ov-tablewrap' tabindex='0' role='region' aria-label='Products'><table class='ov-table pg-table'><thead><tr><th>Product</th>"
            f"<th class='n'>Revenue</th><th class='n'>Items bought</th><th>Revenue by channel</th>"
            f"<th class='n'>Added per 100 viewed</th><th class='n'>Bought per 100 added</th><th class='n'>Ad spend</th>"
            f"<th class='n'>Ad return</th></tr></thead><tbody>{rows}</tbody></table></div>{notes}{um}</section>")
