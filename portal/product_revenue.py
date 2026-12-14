"""Revenue by source, per product (round 158).

Jefe (Oct 8, Example Nonprofit): for each product, the revenue, the items bought and
the orders, by every GA4 channel group as GA4 names it (no merged buckets),
by session source / medium and by session campaign, in dollars to the cent
and as a share of the product; a drill down per product; a CSV of the whole
table for any window; the Google Ads account where GA4 reports it, and never
a guess where it does not; and a revenue check that says why summed item
revenue and purchase revenue differ.

Two reads (src/extract.py GA4_REPORTS):

  ga4_items_attribution  item revenue and items bought by product, order id,
                         channel group, source / medium, campaign and the
                         Google Ads account (when GA4 offers it)
  ga4_purchases_check    purchase revenue, total revenue, refunds and event
                         counts by order id and event

Money is summed as Decimal from the values GA4 returned and shown with two
decimals: never rounded to the dollar. Rows GA4 rolled into (other) and rows
it recorded as (not set) are rows here, and each has a plain note.
"""
from __future__ import annotations

import csv
import datetime as dt
import html
import io
from decimal import Decimal, ROUND_HALF_UP

try:
    import money as M
except ImportError:  # pragma: no cover - package layout
    from portal import money as M

e = html.escape
CENT = Decimal("0.01")
ZERO = Decimal("0")
NO_ID = ("", "(not set)", "(not available)", "(other)")
PENDING = "This breakdown fills in after the next data refresh."
NOT_REPORTED = "GA4 did not report which Google Ads account the session came from"
NOT_IDENTIFIABLE = "account not identifiable from the campaign name"
REVENUE_EVENTS = ("purchase", "in_app_purchase")
ROW_CAP = 200_000
CUT_NOTE = "This read was cut at 200,000 rows, so figures here are lower than GA4's; narrow the window to see all of it."
NOT_ANSWERED = "The order read did not answer, so the revenue check is not shown."
CAMPAIGN_ROWS = 100
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
MICRO = Decimal("0.000001")


def safe_cell(v):
    """A text cell that a spreadsheet would read as a formula is written as
    text (the pattern in admin_clients.py)."""
    return ("'" + v) if isinstance(v, str) and v[:1] in FORMULA_START else v


def dec(v) -> Decimal:
    """A GA4 money value as Decimal, from its shortest float spelling (the
    value GA4 returned), never from the binary float."""
    if v is None or v == "":
        return ZERO
    if isinstance(v, Decimal):
        return v
    try:
        return Decimal(str(v))
    except Exception:  # noqa: BLE001
        return ZERO


def cents(v: Decimal) -> Decimal:
    return dec(v).quantize(CENT, rounding=ROUND_HALF_UP)


def money(v, code: str) -> str:
    """Two decimals in the property currency: 1234.5 is $1,234.50."""
    if v is None:
        return "not read"
    q = cents(v)
    c = M.norm(code)
    neg = q < 0
    body = f"{abs(q):,.2f}"
    s = (f"{M.symbol(c)}{body}" if c else body)
    return ("-" + s) if neg else s


def pct(part: Decimal, whole: Decimal) -> str:
    if not whole:
        return "no revenue"
    return f"{(dec(part) / dec(whole) * 100).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%"


def fmt_customer_id(cid) -> str:
    d = "".join(ch for ch in str(cid or "") if ch.isdigit())
    return f"{d[0:3]}-{d[3:6]}-{d[6:10]}" if len(d) == 10 else str(cid or "")


def _s(v, default="(not set)") -> str:
    v = "" if v is None else str(v)
    return v if v != "" else default


def _is_google_cpc(sm: str) -> bool:
    return " ".join(str(sm or "").lower().split()) == "google / cpc"


# ------------------------------------------------------------------ reads
def _missing_table(exc) -> bool:
    t = f"{type(exc).__name__} {exc}"
    return "NotFound" in t or "Not found" in t or "not found" in t


def _attr_sql(p: str, by_date: bool = False) -> str:
    """The item revenue read. by_date False is the round 158 read exactly
    (one row per product, order, channel, source / medium, campaign and
    account, dated by its first day). Round 493: by_date True also splits
    each row by day, for the daily revenue line in the preview view; the
    sums are the same rows, only cut finer."""
    sql = (f"SELECT IFNULL(itemName, '(not set)') AS name, IFNULL(transactionId, '(not set)') AS tx, "
           f"IFNULL(sessionDefaultChannelGroup, '(not set)') AS ch, "
           f"IFNULL(sessionSourceMedium, '(not set)') AS sm, IFNULL(sessionCampaignName, '(not set)') AS cp, "
           f"IFNULL(sessionGoogleAdsCustomerId, '') AS cid, IFNULL(sessionGoogleAdsAccountName, '') AS cname, "
           f"SUM(itemsPurchased) AS pu, SUM(itemRevenue) AS rv, "
           f"LOGICAL_OR(IFNULL(data_loss_other_row, FALSE)) AS dl, "
           f"LOGICAL_OR(IFNULL(subject_to_thresholding, FALSE)) AS th, "
           f"LOGICAL_OR(IFNULL(sampled, FALSE)) AS sp, MAX(IFNULL(dropped_dimensions, '')) AS dd, "
           f"MIN(date) AS d "
           f"FROM `{p}.ga4_items_attribution` WHERE client_slug=@slug AND date BETWEEN @s AND @e "
           f"GROUP BY name, tx, ch, sm, cp, cid, cname LIMIT {ROW_CAP + 1}")
    if by_date:
        sql = (sql.replace("MIN(date) AS d ", "date AS d ")
               .replace("GROUP BY name, tx, ch, sm, cp, cid, cname ", "GROUP BY name, tx, ch, sm, cp, cid, cname, d "))
    return sql


NO_ID_TX = ("", "(not set)")


def _no_id_sql(p: str) -> str:
    """Round 496: purchase events with no order id, scoped like the order
    read (this client, this window), one row per day, source / medium and
    campaign."""
    return (f"SELECT date AS d, IFNULL(sessionSourceMedium, '(not set)') AS sm, "
            f"IFNULL(sessionCampaignName, '(not set)') AS cp, "
            f"SUM(eventCount) AS n, SUM(purchaseRevenue) AS pr, "
            f"LOGICAL_OR(IFNULL(data_loss_other_row, FALSE)) AS dl, "
            f"LOGICAL_OR(IFNULL(subject_to_thresholding, FALSE)) AS th "
            f"FROM `{p}.ga4_purchases_check` WHERE client_slug=@slug AND date BETWEEN @s AND @e "
            f"AND IFNULL(transactionId, '(not set)') IN ('', '(not set)') "
            f"AND eventName IN ('purchase', 'in_app_purchase') "
            f"GROUP BY d, sm, cp LIMIT {ROW_CAP + 1}")


def has_no_id_revenue(purchases) -> bool:
    """Pure. Whether the order read holds purchase revenue with no order id
    (the rows revenue_check sums as no_id_revenue)."""
    return any(_s(r.get("tx")) == "(not set)" and str(r.get("ev") or "") in REVENUE_EVENTS
               and dec(r.get("pr")) != 0 for r in purchases or [])


def fetch(dash, slug: str, token: str, start: dt.date, end: dt.date, want_purchases: bool = True,
          by_date: bool = False) -> dict:
    """The three reads and whether each GA4 table has ever been filled for
    this client. Each read fails on its own. The CSV asks without the order
    read (want_purchases False), which it does not use. by_date: see
    _attr_sql (round 493 preview only)."""
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    params = [dash._p("slug", slug), dash._p("s", start, "DATE"), dash._p("e", end, "DATE")]
    out = {"attr": None, "purchases": None, "campaigns": None, "filled": None, "purchases_filled": None,
           "cut": False, "no_id": None, "no_id_cut": False, "errors": {}}
    try:
        got = dash._rows(f"SELECT COUNT(1) AS n FROM `{p}.ga4_items_attribution` WHERE client_slug=@slug",
                         params[:1], token)
        out["filled"] = bool(got and float((got[0] or {}).get("n") or 0) > 0)
    except Exception as exc:  # noqa: BLE001
        if _missing_table(exc):
            out["filled"] = False
        else:
            out["errors"]["attr"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    if out["filled"]:
        try:
            out["attr"] = dash._rows(_attr_sql(p, by_date), params, token)
            if out["attr"] is not None and len(out["attr"]) > ROW_CAP:
                out["attr"] = out["attr"][:ROW_CAP]
                out["cut"] = True
        except Exception as exc:  # noqa: BLE001
            out["errors"]["attr"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    if want_purchases:
        try:
            got = dash._rows(f"SELECT COUNT(1) AS n FROM `{p}.ga4_purchases_check` WHERE client_slug=@slug",
                             params[:1], token)
            out["purchases_filled"] = bool(got and float((got[0] or {}).get("n") or 0) > 0)
        except Exception as exc:  # noqa: BLE001
            if _missing_table(exc):
                out["purchases_filled"] = False
            else:
                out["errors"]["purchases"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    if want_purchases and out["purchases_filled"]:
        try:
            out["purchases"] = dash._rows(
                f"SELECT IFNULL(transactionId, '(not set)') AS tx, eventName AS ev, MIN(date) AS d, "
                f"ANY_VALUE(sessionSourceMedium) AS sm, ANY_VALUE(sessionCampaignName) AS cp, "
                f"SUM(eventCount) AS n, SUM(purchaseRevenue) AS pr, SUM(totalRevenue) AS tr, "
                f"SUM(ecommercePurchases) AS ep, SUM(refundAmount) AS rf, "
                f"LOGICAL_OR(IFNULL(data_loss_other_row, FALSE)) AS dl, "
                f"LOGICAL_OR(IFNULL(subject_to_thresholding, FALSE)) AS th "
                f"FROM `{p}.ga4_purchases_check` WHERE client_slug=@slug AND date BETWEEN @s AND @e "
                f"GROUP BY tx, ev LIMIT {ROW_CAP + 1}", params, token)
            if len(out["purchases"]) > ROW_CAP:
                out["purchases"] = out["purchases"][:ROW_CAP]
                out["cut"] = True
        except Exception as exc:  # noqa: BLE001
            out["errors"]["purchases"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    # Round 496: one grouped read of the purchase revenue that has no order
    # id, by day, source / medium and campaign, only when the order read
    # found some (the order read holds it as one row per event name).
    if want_purchases and out["purchases"] and has_no_id_revenue(out["purchases"]):
        try:
            out["no_id"] = dash._rows(_no_id_sql(p), params, token)
            if out["no_id"] is not None and len(out["no_id"]) > ROW_CAP:
                out["no_id"] = out["no_id"][:ROW_CAP]
                out["no_id_cut"] = True
        except Exception as exc:  # noqa: BLE001
            out["errors"]["no_id"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    try:
        out["campaigns"] = dash._rows(
            f"SELECT DISTINCT customer_id AS cid, campaign_name AS name FROM `{p}.gads_campaigns` "
            f"WHERE client_slug=@slug AND campaign_name IS NOT NULL", params[:1], token)
    except Exception as exc:  # noqa: BLE001 - no name matching, said
        out["errors"]["campaigns"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    return out


# ------------------------------------------------------------------ build
def campaign_index(campaigns) -> dict | None:
    """{exact campaign name: set of account ids} from the Google Ads
    campaign table. None when the table was not read (no matching then)."""
    if campaigns is None:
        return None
    idx: dict = {}
    for r in campaigns:
        name = str((r or {}).get("name") or "")
        cid = "".join(ch for ch in str((r or {}).get("cid") or "") if ch.isdigit())
        if name and cid:
            idx.setdefault(name, set()).add(cid)
    return idx


def account_label(sm: str, campaign: str, cid: str, cname: str, index: dict | None) -> dict:
    """What the page says about the Google Ads account of one row.

      GA4 reported the customer id      that account, "reported by GA4"
      google / cpc with no customer id  "GA4 did not report which ...", then
                                        an exact campaign name match to one
                                        campaign in one account may be named;
                                        two accounts or none: not identifiable
      anything else with no id          no account claimed
    Never a fuzzy match, never a guess."""
    if str(cid or "") not in NO_ID:
        name = "" if str(cname or "") in NO_ID else str(cname)
        return {"account": fmt_customer_id(cid), "account_name": name, "how": "reported by GA4"}
    if not _is_google_cpc(sm):
        return {"account": "", "account_name": "", "how": ""}
    how = NOT_REPORTED
    if index is not None and campaign not in NO_ID:
        hits = index.get(campaign) or set()
        if len(hits) == 1:
            only = next(iter(hits))
            return {"account": "", "account_name": "",
                    "how": f"{how}; matched by campaign name to {fmt_customer_id(only)}"}
        return {"account": "", "account_name": "", "how": f"{how}; {NOT_IDENTIFIABLE}"}
    return {"account": "", "account_name": "", "how": how}


def _group():
    return {"revenue": ZERO, "items": 0.0, "tx": set()}


def _add(g, rv, pu, tx):
    g["revenue"] += rv
    g["items"] += pu
    if tx not in NO_ID:
        g["tx"].add(tx)


def _rowsout(groups: dict, total: Decimal, tx_ok: bool, extra=None) -> list:
    out = []
    for key, g in groups.items():
        r = {"key": key, "revenue": g["revenue"], "share": pct(g["revenue"], total),
             "items": g["items"], "transactions": len(g["tx"]) if tx_ok else None}
        if extra:
            r.update(extra(key))
        out.append(r)
    out.sort(key=lambda r: (-r["revenue"], -r["items"], str(r["key"])))
    return out


def build(attr, campaigns=None, filled: bool | None = True, currency: str = "", regroup=None) -> dict:
    """Pure. The product table and each product's drill down.

    Round 164: regroup(source / medium, GA4 channel group) -> the group we
    count it in (channel_rules with the client's own changes). When given,
    each product also carries "ours", beside GA4's own channel groups,
    which are never merged or replaced.

    attr None with filled False  pending: the collector has not filled it
    attr None                    the read did not answer
    attr []                      filled before, nothing in this window
    """
    code = M.norm(currency)
    if filled is False:
        return {"state": "pending", "reason": PENDING, "products": [], "notes": [], "currency": code}
    if attr is None:
        return {"state": "unavailable", "reason": "The product revenue read did not answer.", "products": [],
                "notes": [], "currency": code}
    if not attr:
        return {"state": "empty", "reason": "GA4 recorded no item revenue in this window.", "products": [],
                "notes": [], "currency": code}
    index = campaign_index(campaigns)
    dropped = set()
    other = not_set = thresh = sampled = data_loss = False
    tx_seen = False
    prods: dict = {}
    for r in attr:
        name, tx = _s(r.get("name")), _s(r.get("tx"))
        ch, sm, cp = _s(r.get("ch")), _s(r.get("sm")), _s(r.get("cp"))
        cid, cname = str(r.get("cid") or ""), str(r.get("cname") or "")
        for d in str(r.get("dd") or "").split(","):
            if d:
                dropped.add(d)
        if tx == "(not available)":
            dropped.add("transactionId")
        if cid == "(not available)":
            dropped.add("sessionGoogleAdsCustomerId")
        if cp == "(not available)":
            dropped.add("sessionCampaignName")
        if tx not in NO_ID:
            tx_seen = True
        vals = (name, ch, sm, cp)
        other = other or "(other)" in vals or bool(r.get("dl"))
        data_loss = data_loss or bool(r.get("dl"))
        not_set = not_set or "(not set)" in vals
        thresh = thresh or bool(r.get("th"))
        sampled = sampled or bool(r.get("sp"))
        rv, pu = dec(r.get("rv")), float(r.get("pu") or 0)
        p = prods.setdefault(name, {"name": name, "all": _group(), "ch": {}, "sm": {}, "cp": {}, "ours": {}})
        _add(p["all"], rv, pu, tx)
        if regroup is not None:
            _add(p["ours"].setdefault(regroup(sm, ch), _group()), rv, pu, tx)
        _add(p["ch"].setdefault(ch, _group()), rv, pu, tx)
        _add(p["sm"].setdefault(sm, _group()), rv, pu, tx)
        _add(p["cp"].setdefault((cp, sm, cid if cid not in NO_ID else "", cname if cid not in NO_ID else ""),
                                _group()), rv, pu, tx)
    tx_ok = "transactionId" not in dropped
    total = sum((p["all"]["revenue"] for p in prods.values()), ZERO)
    products = []
    for p in prods.values():
        rev = p["all"]["revenue"]

        def acct(key, _i=index):
            cp, sm, cid, cname = key
            return dict(account_label(sm, cp, cid, cname, _i), campaign=cp, source_medium=sm)

        products.append({
            "name": p["name"], "revenue": rev, "items": p["all"]["items"],
            "transactions": len(p["all"]["tx"]) if tx_ok else None,
            "share": pct(rev, total),
            "channels": _rowsout(p["ch"], rev, tx_ok),
            "source_medium": _rowsout(p["sm"], rev, tx_ok),
            "campaigns": _rowsout(p["cp"], rev, tx_ok, acct),
        })
        if regroup is not None:
            products[-1]["ours"] = _rowsout(p["ours"], rev, tx_ok)
    products.sort(key=lambda p: (-p["revenue"], p["name"]))
    notes = []
    if other:
        notes.append("GA4 grouped some rows into (other) because this breakdown had more distinct values than "
                     "GA4 keeps in one report. Those rows are shown as they are: the revenue is real, but GA4 did "
                     "not say which product, channel or campaign it belongs to.")
    if thresh:
        notes.append("GA4 marked this read as subject to thresholding: it can withhold rows with few users to "
                     "protect privacy, so small rows may be missing and totals here can be lower than in GA4.")
    if sampled:
        notes.append("GA4 returned sampled data for this read, so the figures are estimates.")
    if not_set:
        notes.append("(not set) is what GA4 recorded when a session had no value for that field. Those rows "
                     "are kept and counted.")
    if not tx_ok:
        notes.append("GA4 does not offer the order id beside item revenue for this property, so the number of "
                     "transactions per product is not shown.")
    elif not tx_seen:
        notes.append("GA4 recorded no order id on these item rows, so transactions cannot be counted.")
    if "sessionCampaignName" in dropped:
        notes.append("GA4 does not offer the session campaign beside item revenue for this property, so campaign "
                     "rows read (not available).")
    if "sessionGoogleAdsCustomerId" in dropped:
        notes.append("GA4 does not offer the Google Ads account beside item revenue for this property. "
                     + ("A campaign name that matches exactly one campaign in one connected Google Ads account "
                        "is labelled with that account; any other campaign is not given an account."
                        if index is not None else "No account is given to any row."))
    return {"state": "complete", "products": products, "total": total, "notes": notes, "currency": code,
            "transactions_offered": tx_ok, "account_offered": "sessionGoogleAdsCustomerId" not in dropped,
            "flags": {"other": other, "thresholding": thresh, "sampled": sampled, "not_set": not_set,
                      "data_loss": data_loss}}


def revenue_check(attr, purchases, transactions_offered: bool = True, *, no_id_rows=None,
                  no_id_cut: bool = False, no_id_error: bool = False) -> dict | None:
    """Pure. Purchase revenue (purchase events) against summed item
    revenue for the window, and the parts of the difference.

      itemless     orders with purchase revenue and no item revenue
      duplicates   order ids sent more than once as purchase; the extra is
                   revenue x (count - 1) / count, and only when GA4 summed
                   the repeats (it counted each as a purchase); the part of
                   it that widens the difference is the part item revenue
                   did not repeat
      other events total revenue minus purchase revenue (subscriptions, ad
                   revenue): outside the difference, shown beside it
      refunds      what GA4 recorded as refunded: GA4 takes refunds sent
                   with items out of item revenue, so they can explain part
                   of what is left
      remainder    the difference less itemless and duplicates: not
                   explained by these checks
    With transactions_offered False (GA4 refused the order id beside item
    revenue) no order can be matched to its items, so the itemless and the
    duplicates in the difference parts and the remainder are None (said as
    not offered), never every order counted as itemless.
    Round 496: no_id_rows (fetch()["no_id"]) break the revenue with no
    order id down by amount per event and by source / medium
    (no_id_breakdown), and the itemless orders are grouped by amount and
    source / medium (itemless_groups, every itemless order, not only the
    50 listed).
    None when the order read is not there."""
    if purchases is None or attr is None:
        return None
    if attr and all(_s(r.get("tx")) == "(not available)" for r in attr):
        transactions_offered = False
    item_by_tx: dict = {}
    item_total = ZERO
    for r in attr:
        rv = dec(r.get("rv"))
        item_total += rv
        tx = _s(r.get("tx"))
        item_by_tx[tx] = item_by_tx.get(tx, ZERO) + rv
    orders: dict = {}
    other_events = ZERO
    refunds = ZERO
    flags = {"other": False, "thresholding": False}
    flagged = set()
    for r in purchases:
        tx, ev = _s(r.get("tx")), str(r.get("ev") or "")
        pr, tr = dec(r.get("pr")), dec(r.get("tr"))
        if r.get("dl") or r.get("th"):
            flagged.add(tx)
        flags["other"] = flags["other"] or bool(r.get("dl")) or tx == "(other)"
        flags["thresholding"] = flags["thresholding"] or bool(r.get("th"))
        other_events += tr - pr
        if ev == "refund":
            rf = dec(r.get("rf"))
            refunds += abs(rf) if rf else abs(pr)
            continue
        if ev not in REVENUE_EVENTS:
            continue
        o = orders.setdefault(tx, {"tx": tx, "revenue": ZERO, "count": 0.0, "purchases": 0.0,
                                   "date": str(r.get("d") or ""), "sm": _s(r.get("sm")), "cp": _s(r.get("cp"))})
        o["revenue"] += pr
        o["count"] += float(r.get("n") or 0)
        o["purchases"] += float(r.get("ep") or 0)
    purchase_total = sum((o["revenue"] for o in orders.values()), ZERO)
    if not transactions_offered:
        item_by_tx = {}
    diff = purchase_total - item_total
    itemless = [o for t, o in orders.items() if t not in NO_ID and o["revenue"] > 0
                and item_by_tx.get(t, ZERO) == 0]
    itemless.sort(key=lambda o: (-o["revenue"], o["tx"]))
    itemless_total = sum((o["revenue"] for o in itemless), ZERO)
    dups = []
    for t, o in orders.items():
        if t in NO_ID or o["count"] <= 1:
            continue
        n = Decimal(str(o["count"]))
        summed = o["purchases"] >= o["count"]
        extra = (o["revenue"] * (n - 1) / n) if summed else ZERO
        gap = o["revenue"] - item_by_tx.get(t, ZERO)
        in_diff = ZERO if item_by_tx.get(t, ZERO) == 0 else max(ZERO, min(extra, gap))
        dups.append({"tx": t, "count": int(o["count"]), "revenue": o["revenue"], "summed": summed,
                     "extra": extra, "in_difference": in_diff})
    dups.sort(key=lambda d: (-d["extra"], d["tx"]))
    dup_extra = sum((d["extra"] for d in dups), ZERO)
    dup_in_diff = sum((d["in_difference"] for d in dups), ZERO)
    no_id = orders.get("(not set)", {}).get("revenue", ZERO)
    extra_keys = {"no_id_breakdown": (no_id_breakdown(no_id_rows, no_id, cut=no_id_cut)
                                      if no_id and no_id_rows is not None else None),
                  "no_id_error": bool(no_id and no_id_error)}
    if not transactions_offered:
        for d in dups:
            d["in_difference"] = None
        return {"purchase_revenue": purchase_total, "item_revenue": item_total, "difference": diff,
                "itemless": [], "itemless_count": None, "itemless_total": None,
                "duplicates": dups, "duplicate_extra": dup_extra, "duplicate_in_difference": None,
                "duplicates_not_summed": sum(1 for d in dups if not d["summed"]),
                "other_events": other_events, "refunds": refunds, "no_id_revenue": no_id,
                "remainder": None, "flags": flags, "transactions_offered": False,
                "itemless_groups": None, **extra_keys}
    return {"purchase_revenue": purchase_total, "item_revenue": item_total, "difference": diff,
            "itemless": itemless[:50], "itemless_count": len(itemless), "itemless_total": itemless_total,
            "duplicates": dups, "duplicate_extra": dup_extra, "duplicate_in_difference": dup_in_diff,
            "duplicates_not_summed": sum(1 for d in dups if not d["summed"]),
            "other_events": other_events, "refunds": refunds, "no_id_revenue": no_id,
            "remainder": diff - itemless_total - dup_in_diff, "flags": flags, "transactions_offered": True,
            "itemless_groups": itemless_groups(itemless, flagged=flagged, other=flags["other"]), **extra_keys}


# ------------------------------------------------------------------ round 496
# Jefe (Oct 23): what is the purchase revenue with no order id, and what are
# the orders with no item revenue? Grouped by amount and by source / medium,
# with a neutral note on amounts that repeat. Never named as anything.
GROUP_ROWS = 10
MULTIPLE_MAX = 12
NO_COUNT = "no event count"


def per_event(pr, n):
    """Purchase revenue per event to the cent (half up, Decimal), or None
    when GA4 recorded no events for the row."""
    n = dec(n)
    if n <= 0:
        return None
    return (dec(pr) / n).quantize(CENT, rounding=ROUND_HALF_UP)


def _top(groups: dict, whole: Decimal, keyname: str, countname: str, limit: int) -> tuple:
    out = [{keyname: k, countname: c, "revenue": rv, "share": pct(rv, whole)} for k, (c, rv) in groups.items()]
    out.sort(key=lambda g: (-g["revenue"], -g[countname], str(g[keyname])))
    return out[:limit], len(out)


def no_id_breakdown(rows, no_id_total, cut: bool = False, limit: int = GROUP_ROWS) -> dict:
    """Pure. The no order id rows (one per day x source / medium x
    campaign) as amount per event = revenue / events, to the cent, then
    grouped by that amount, and grouped by source / medium. Shares are of
    no_id_total (the Revenue check line). floor: GA4 marked a row as
    subject to thresholding or rolled rows into (other), so counts are at
    least these."""
    whole = dec(no_id_total)
    by_amount: dict = {}
    by_sm: dict = {}
    total, events, floor = ZERO, 0, False
    for r in rows or []:
        pr, n = dec(r.get("pr")), dec(r.get("n"))
        if pr == 0 and n == 0:
            continue
        sm = _s(r.get("sm"))
        floor = floor or bool(r.get("dl")) or bool(r.get("th")) or sm == "(other)"
        amt = per_event(pr, n)
        k = NO_COUNT if amt is None else amt
        c, rv = by_amount.get(k, (0, ZERO))
        by_amount[k] = (c + int(n), rv + pr)
        c, rv = by_sm.get(sm, (0, ZERO))
        by_sm[sm] = (c + int(n), rv + pr)
        total += pr
        events += int(n)
    amounts, n_amounts = _top(by_amount, whole, "amount", "events", limit)
    sources, n_sources = _top(by_sm, whole, "source_medium", "events", limit)
    counts = {k: c for k, (c, _rv) in by_amount.items() if k != NO_COUNT}
    return {"total": total, "events": events, "matches": total == whole, "by_amount": amounts,
            "amount_groups": n_amounts, "by_source": sources, "source_groups": n_sources,
            "repeats": repeats(counts), "floor": floor, "cut": bool(cut)}


def itemless_groups(itemless, flagged=(), other: bool = False, limit: int = GROUP_ROWS) -> dict:
    """Pure. Orders with an id and no item revenue, grouped by order amount
    (the order's purchase revenue to the cent) and source / medium, with
    the count of distinct orders. floor: an order row GA4 marked, or rows
    rolled into (other) in the order read."""
    groups: dict = {}
    by_amount: dict = {}
    floor = bool(other)
    for o in itemless or []:
        amt = cents(o["revenue"])
        key = (amt, o["sm"])
        c, rv = groups.get(key, (0, ZERO))
        groups[key] = (c + 1, rv + o["revenue"])
        by_amount[amt] = by_amount.get(amt, 0) + 1
        floor = floor or o["tx"] in flagged or o["sm"] == "(other)"
    whole = sum((rv for _c, rv in groups.values()), ZERO)
    out = [{"amount": a, "source_medium": sm, "orders": c, "revenue": rv, "share": pct(rv, whole)}
           for (a, sm), (c, rv) in groups.items()]
    out.sort(key=lambda g: (-g["revenue"], -g["orders"], g["amount"], g["source_medium"]))
    return {"groups": out[:limit], "group_count": len(out), "orders": sum(by_amount.values()),
            "repeats": repeats(by_amount), "floor": floor}


def repeats(counts: dict, limit: int = 5) -> dict:
    """Pure. {amount: count} -> the amounts seen at least twice (most often
    first) and, among them, whole multiples of a smaller repeated amount
    of at least $1 (2 to 12 times). An observation only: it says nothing
    about what was bought."""
    rep = sorted(((a, c) for a, c in counts.items() if c >= 2 and a > 0), key=lambda x: (-x[1], x[0]))
    shown = rep[:limit]
    mult = []
    amts = sorted(a for a, _c in rep)
    for i, u in enumerate(amts):
        if u < 1:
            continue
        for b in amts[i + 1:]:
            k = b / u
            if k == k.to_integral_value() and 2 <= k <= MULTIPLE_MAX:
                mult.append((b, int(k), u))
    mult.sort(key=lambda x: (-counts[x[0]], x[0], x[2]))
    return {"amounts": shown, "more": len(rep) - len(shown), "multiples": mult[:3]}


def renewals(attr, purchases) -> dict:
    """Product names and order ids with "renewal" in them (any case)."""
    names: dict = {}
    ids = set()
    for r in attr or []:
        n = _s(r.get("name"))
        if "renewal" in n.lower():
            names[n] = names.get(n, ZERO) + dec(r.get("rv"))
        t = _s(r.get("tx"))
        if "renewal" in t.lower():
            ids.add(t)
    for r in purchases or []:
        t = _s(r.get("tx"))
        if "renewal" in t.lower():
            ids.add(t)
    return {"names": sorted(names.items(), key=lambda kv: (-kv[1], kv[0])), "ids": sorted(ids)}


# ------------------------------------------------------------------ CSV
CSV_COLUMNS = ["product", "session default channel group", "session source / medium", "session campaign",
               "google ads account id", "google ads account name", "google ads account note",
               "item revenue", "items purchased", "transactions"]


def csv_rows(attr, campaigns=None) -> list:
    """Product by channel group by source / medium by campaign (and account),
    revenue unrounded (as summed from what GA4 returned), items and distinct
    orders. The (other) and (not set) rows are rows."""
    index = campaign_index(campaigns)
    groups: dict = {}
    tx_ok = True
    for r in attr or []:
        tx = _s(r.get("tx"))
        if tx == "(not available)":
            tx_ok = False
        cid, cname = str(r.get("cid") or ""), str(r.get("cname") or "")
        key = (_s(r.get("name")), _s(r.get("ch")), _s(r.get("sm")), _s(r.get("cp")),
               cid if cid not in NO_ID else "", cname if cid not in NO_ID else "")
        _add(groups.setdefault(key, _group()), dec(r.get("rv")), float(r.get("pu") or 0), tx)
    out = []
    for key in sorted(groups, key=lambda k: (k[0], -groups[k]["revenue"], k[1:])):
        g = groups[key]
        name, ch, sm, cp, cid, cname = key
        lab = account_label(sm, cp, cid, cname, index)
        items = g["items"]
        out.append([name, ch, sm, cp, lab["account"], lab["account_name"], lab["how"],
                    csv_money(g["revenue"]),
                    f"{items:.0f}" if items == int(items) else f"{items}",
                    str(len(g["tx"])) if tx_ok else "not offered by GA4"])
    return out


def csv_money(v) -> str:
    """Revenue for the CSV: the Decimal sum held to six decimals (so float
    noise from the warehouse sum never shows), trailing zeros dropped, never
    rounded to cents."""
    q = dec(v).quantize(MICRO, rounding=ROUND_HALF_UP)
    if not q:
        return "0"
    t = format(q, "f")
    return t.rstrip("0").rstrip(".") if "." in t else t


def to_csv(attr, campaigns, property_id: str, start, end, currency: str = "", pending: bool = False,
           cut: bool = False) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([f"Source: GA4 property {property_id or 'not recorded'}, item revenue by session channel group, "
                f"source / medium and campaign"])
    w.writerow([f"Window: {start} to {end}"])
    w.writerow([f"Currency: {M.norm(currency) or 'not recorded'}; revenue as GA4 returned it, not rounded"])
    if cut:
        w.writerow([CUT_NOTE])
    if pending:
        w.writerow([PENDING])
        return buf.getvalue()
    w.writerow(CSV_COLUMNS)
    for row in csv_rows(attr, campaigns):
        # Text columns only (the first seven); the numbers stay numbers.
        w.writerow([safe_cell(c) for c in row[:7]] + row[7:])
    return buf.getvalue()


# ------------------------------------------------------------------ render
def _num(v) -> str:
    return "not offered" if v is None else f"{v:,.0f}"


NUMERIC_HEADS = {"Revenue", "Share of product", "Items", "Transactions", "Purchase revenue", "Times sent",
                 "Counted again", "Amount per event", "Events", "Share of no id revenue", "Order amount", "Orders",
                 "Share of these orders"}


def _table(caption: str, head: list, rows: list) -> str:
    num = {i for i, h in enumerate(head) if h in NUMERIC_HEADS}
    th = "".join(f"<th{' class=n' if i in num else ''}>{e(h)}</th>" for i, h in enumerate(head))
    body = "".join("<tr>" + "".join(f"<td{' class=n' if i in num else ''}>{c}</td>"
                                    for i, c in enumerate(r)) + "</tr>" for r in rows)
    return (f"<div class='ov-tablewrap'><table class='ov-table rbs-sub'><caption>{e(caption)}</caption>"
            f"<thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>")


def _fmt_ids(ids, limit=20) -> str:
    return ", ".join(e(i) for i in ids[:limit]) + (f" and {len(ids) - limit} more" if len(ids) > limit else "")


def render(graph: dict, check: dict | None, renew: dict | None, *, property_id: str, window: str,
           export_href: str = "", purchases_pending: bool = False, purchases_error: bool = False,
           cut: bool = False, grouping_href: str = "") -> str:
    src = f"GA4 property {property_id or 'not recorded'}, {window}"
    cur = graph.get("currency") or ""
    head = (f"<div class='pg-head'><h2>Revenue by source</h2><span class='muted'>{e(src)}; "
            f"{e('currency ' + cur if cur else 'currency not recorded')}</span></div>")
    if graph.get("state") != "complete":
        return (f"<section class='ov-card rbs' id='revenue-by-source'>{head}"
                f"<p>{e(graph.get('reason') or PENDING)}</p></section>")
    code = graph.get("currency") or ""
    tx_ok = graph.get("transactions_offered", True)
    rows = ""
    for i, p in enumerate(graph["products"][:200]):
        ch = _table(f"Channel group ({src})", ["Channel group", "Revenue", "Share of product", "Items",
                                               "Transactions"],
                    [[e(r["key"]), e(money(r["revenue"], code)), e(r["share"]), _num(r["items"]),
                      _num(r["transactions"])] for r in p["channels"]])
        ours = (_table(f"Our grouping ({src})", ["Our group", "Revenue", "Share of product", "Items", "Transactions"],
                       [[e(r["key"]), e(money(r["revenue"], code)), e(r["share"]), _num(r["items"]),
                         _num(r["transactions"])] for r in p["ours"]]) if p.get("ours") is not None else "")
        sm = _table(f"Source / medium ({src})", ["Source / medium", "Revenue", "Share of product", "Items",
                                                 "Transactions"],
                    [[e(r["key"]), e(money(r["revenue"], code)), e(r["share"]), _num(r["items"]),
                      _num(r["transactions"])] for r in p["source_medium"]])
        cp = _table(f"Campaign ({src})", ["Campaign", "Source / medium", "Google Ads account", "Revenue",
                                          "Share of product", "Items", "Transactions"],
                    [[e(r["campaign"]), e(r["source_medium"]),
                      ("<span class='rbs-acct'>" + e(" ".join(x for x in (r["account"], r["account_name"]) if x))
                       + (f" <small>{e(r['how'])}</small>" if r["how"] else "") + "</span>")
                      if (r["account"] or r["how"]) else "<span class='muted'>not a Google Ads click</span>",
                      e(money(r["revenue"], code)), e(r["share"]), _num(r["items"]), _num(r["transactions"])]
                     for r in p["campaigns"][:CAMPAIGN_ROWS]])
        if len(p["campaigns"]) > CAMPAIGN_ROWS:
            cp += (f"<p class='ov-foot'>and {len(p['campaigns']) - CAMPAIGN_ROWS:,} more campaign rows, "
                   f"see the export</p>")
        rows += (f"<details class='rbs-prod' data-product='{e(p['name'], quote=True)}'>"
                 f"<summary><span class='rbs-name'>{e(p['name'])}</span>"
                 f"<span class='n' data-k='revenue'>{e(money(p['revenue'], code))}</span>"
                 f"<span class='n'>{_num(p['items'])}</span>"
                 f"<span class='n'>{_num(p['transactions'])}</span>"
                 f"<span class='n'>{e(p['share'])}</span></summary>"
                 f"<div class='rbs-drill'>{ours}{ch}{sm}{cp}</div></details>")
    if len(graph["products"]) > 200:
        rows += (f"<p class='ov-foot'>The first 200 of {len(graph['products'])} products are listed; the CSV "
                 f"holds every product.</p>")
    cols = ("<div class='rbs-cols' aria-hidden='true'><span>Product</span><span class='n'>Revenue</span>"
            "<span class='n'>Items</span><span class='n'>Transactions</span>"
            "<span class='n'>Share of product revenue</span></div>")
    total = (f"<p class='rbs-total'>Item revenue, all products: <b>{e(money(graph['total'], code))}</b> "
             f"<span class='muted'>({e(src)})</span></p>")
    export = (f"<a class='btn' href='{e(export_href, quote=True)}' download>Export CSV</a>" if export_href else "")
    notes = (f"<p class='ov-foot'>{e(CUT_NOTE)}</p>" if cut else "")
    notes += "".join(f"<p class='ov-foot'>{e(n)}</p>" for n in graph.get("notes") or [])
    notes += ("<p class='ov-foot'>Channel groups are GA4's own, as it names them, never merged. Dollars are "
              "shown to the cent as GA4 returned them; shares are of the product's revenue in this window, rounded to one decimal, so they may not add to "
              "exactly 100%. "
              "Click a product to see its channel groups, sources and campaigns.</p>")
    if not tx_ok:
        notes += "<p class='ov-foot'>Transactions: not offered by GA4 beside item revenue for this property.</p>"
    if grouping_href and any(p.get("ours") is not None for p in graph["products"]):
        notes += (f"<p class='ov-foot'>Our grouping puts every Facebook and Instagram source and medium in one "
                  f"place, with this client's own changes; GA4's channel groups are shown beside it, unchanged. "
                  f"<a href='{e(grouping_href, quote=True)}' class='rg-link'>How we group your traffic</a></p>")
    return (f"<section class='ov-card rbs' id='revenue-by-source'>{head}"
            f"<div class='rbs-actions'>{total}{export}</div>{cols}<div class='rbs-list'>{rows}</div>{notes}"
            f"{render_check(check, renew, code, src, purchases_pending, purchases_error)}</section>")


def render_check(check: dict | None, renew: dict | None, code: str, src: str, pending: bool = False,
                 error: bool = False) -> str:
    def m(v):
        return "<span class='muted'>not offered</span>" if v is None else e(money(v, code))
    rn = _render_renew(renew, lambda v: e(money(v, code)), src)
    if error:
        return f"<div class='rbs-check'><h3>Revenue check</h3><p>{e(NOT_ANSWERED)}</p></div>{rn}"
    if check is None or pending:
        return f"<div class='rbs-check'><h3>Revenue check</h3><p>{e(PENDING)}</p></div>{rn}"
    tx_ok = check.get("transactions_offered", True)
    lines = [
        ("Purchase revenue (purchase events)", m(check["purchase_revenue"]), ""),
        ("Item revenue, summed over products", m(check["item_revenue"]), ""),
        ("Difference", m(check["difference"]), "purchase revenue minus item revenue"),
        (f"Orders with purchase revenue and no item revenue"
         + (f" ({check['itemless_count']})" if tx_ok else ""),
         m(check["itemless_total"]), "no matching net item revenue in this read; missing items, zero prices, refunds or incomplete data can cause this"),
        (f"Estimated duplicate revenue ({len(check['duplicates'])} repeated order ids)",
         m(check["duplicate_extra"]),
         "This estimate assumes each repeated purchase had the same value: revenue x (times sent "
         "less one) / times sent, only where the purchase count matches or exceeds the event count. "
         "Aggregate rows cannot prove the value of each repeat. "
         + (f"Of this estimate, {money(check['duplicate_in_difference'], code)} is allocated to the difference; "
            "this does not prove that repeats caused the gap" if tx_ok else
            "GA4 does not offer the order id beside item revenue, so how much of it widens the difference "
            "is not offered")
         + (f". {check['duplicates_not_summed']} repeated order id(s) are excluded from this estimate because "
            "their purchase count is below their event count"
            if check.get("duplicates_not_summed") else "")),
        ("Remaining difference after estimates", m(check["remainder"]),
         "the difference less the two lines above" if tx_ok else
         "not offered: GA4 does not offer the order id beside item revenue, so orders cannot be matched to items"),
        ("Revenue on events other than purchase", m(check["other_events"]),
         "total revenue minus purchase revenue: subscriptions or ad revenue; not part of the difference"),
        ("Refunds", m(check["refunds"]),
         "GA4 takes refunds sent with items out of item revenue, so refunds can explain part of what is left"),
    ]
    if check.get("no_id_revenue"):
        lines.append(("Purchase revenue with no order id", m(check["no_id_revenue"]),
                      "these cannot be matched to item rows by order"))
    tbl = "".join(f"<tr><th scope='row'>{e(a)}</th><td class='n'>{b}</td><td class='muted'>{e(c)}</td></tr>"
                  for a, b, c in lines)
    il = ""
    if check["itemless"]:
        il = _render_itemless_groups(check.get("itemless_groups"), m, code, src)
        il += _table(f"Orders with no item revenue, up to 50 ({src})",
                    ["Order id", "Date", "Purchase revenue", "Source / medium", "Campaign"],
                    [[e(o["tx"]), e(o["date"]), m(o["revenue"]), e(o["sm"]), e(o["cp"])]
                     for o in check["itemless"]])
    dp = ""
    if check["duplicates"]:
        dp = _table(f"Order ids sent more than once ({src})",
                    ["Order id", "Times sent", "Purchase revenue", "Estimated extra revenue"],
                    [[e(d["tx"]), str(d["count"]), m(d["revenue"]),
                      m(d["extra"]) if d["summed"] else "<span class='muted'>Not estimated: purchase count differs</span>"]
                     for d in check["duplicates"][:50]])
    flag = ""
    if check["flags"].get("thresholding") or check["flags"].get("other"):
        flag = ("<p class='ov-foot'>The order read is marked by GA4 as subject to thresholding or has rows "
                "rolled into (other), so some orders may be missing from it.</p>")
    return (f"<div class='rbs-check'><h3>Revenue check</h3><p class='muted'>{e(src)}</p>"
            f"<div class='ov-tablewrap'><table class='ov-table rbs-lines'><tbody>{tbl}</tbody></table></div>"
            f"{flag}{_render_no_id(check, m, code, src)}{il}{dp}</div>{rn}")


def _repeat_text(rp, unit: str, code: str) -> str:
    """Round 496: a neutral sentence on amounts that recur, or ""."""
    if not rp or not rp["amounts"]:
        return ""
    parts = [f"{c:,} {unit + ' ' if i == 0 else ''}at {money(a, code)}" for i, (a, c) in enumerate(rp["amounts"])]
    t = "Amounts that recur: " + ", ".join(parts)
    t += f", and {rp['more']:,} more amounts." if rp["more"] else "."
    for b, k, u in rp["multiples"]:
        t += f" {money(b, code)} is {k} times {money(u, code)}."
    return t + " This notes only that the same amounts repeat; it does not say what was bought."


FLOOR_NOTE = ("GA4 marked some of these rows as subject to thresholding or rolled some into (other), so these "
              "counts are a floor: the true counts can be higher.")


def _render_no_id(check: dict, m, code: str, src: str) -> str:
    """Round 496: under the line for purchase revenue with no order id, the
    revenue by amount per event and by source / medium. "" when there is no
    such revenue or no breakdown was read."""
    if not check.get("no_id_revenue"):
        return ""
    if check.get("no_id_error"):
        return ("<p class='ov-foot'>The breakdown of purchase revenue with no order id did not answer, "
                "so it is not shown.</p>")
    b = check.get("no_id_breakdown")
    if not b:
        return ""
    def amt(v):
        return e(NO_COUNT) if v == NO_COUNT else m(v)
    out = _table(f"Purchase revenue with no order id, by amount per event ({src})",
                 ["Amount per event", "Events", "Revenue", "Share of no id revenue"],
                 [[amt(g["amount"]), f"{g['events']:,}", m(g["revenue"]), e(g["share"])] for g in b["by_amount"]])
    if b["amount_groups"] > len(b["by_amount"]):
        out += f"<p class='ov-foot'>and {b['amount_groups'] - len(b['by_amount']):,} more amounts</p>"
    out += _table(f"Purchase revenue with no order id, by source / medium ({src})",
                  ["Source / medium", "Events", "Revenue", "Share of no id revenue"],
                  [[e(g["source_medium"]), f"{g['events']:,}", m(g["revenue"]), e(g["share"])]
                   for g in b["by_source"]])
    if b["source_groups"] > len(b["by_source"]):
        out += f"<p class='ov-foot'>and {b['source_groups'] - len(b['by_source']):,} more sources</p>"
    notes = ["Amount per event is the purchase revenue divided by the purchase events for each day, source / "
             "medium and campaign, rounded to the cent; a day that mixes amounts shows their average."]
    rt = _repeat_text(b["repeats"], "events", code)
    if rt:
        notes.append(rt)
    if b["cut"]:
        notes.append("This read was cut at 200,000 rows, so these figures are lower than GA4's.")
    elif not b["matches"]:
        notes.append(f"These rows add to {money(b['total'], code)}, not the "
                     f"{money(check['no_id_revenue'], code)} on the line above, so the two reads do not fully agree.")
    if b["floor"]:
        notes.append(FLOOR_NOTE)
    return out + "".join(f"<p class='ov-foot'>{e(n)}</p>" for n in notes)


def _render_itemless_groups(g, m, code: str, src: str) -> str:
    """Round 496: the orders with an id and no item revenue, grouped by
    order amount and source / medium, above the list of up to 50."""
    if not g or not g["groups"]:
        return ""
    out = _table(f"Orders with no item revenue, by amount and source / medium ({src})",
                 ["Order amount", "Source / medium", "Orders", "Revenue", "Share of these orders"],
                 [[m(x["amount"]), e(x["source_medium"]), f"{x['orders']:,}", m(x["revenue"]), e(x["share"])]
                  for x in g["groups"]])
    if g["group_count"] > len(g["groups"]):
        out += f"<p class='ov-foot'>and {g['group_count'] - len(g['groups']):,} more groups</p>"
    notes = []
    rt = _repeat_text(g["repeats"], "orders", code)
    if rt:
        notes.append(rt)
    if g["floor"]:
        notes.append(FLOOR_NOTE)
    return out + "".join(f"<p class='ov-foot'>{e(n)}</p>" for n in notes)


def _render_renew(renew, m, src) -> str:
    rn = ""
    if renew is not None:
        if renew["names"] or renew["ids"]:
            rn = "<div class='rbs-renew'><h3>Renewals</h3>"
            if renew["names"]:
                rn += ("<p>Products with renewal in the name: " + ", ".join(
                    f"{e(n)} ({m(v)})" for n, v in renew["names"][:20]) + f" <span class='muted'>({e(src)})</span></p>")
            if renew["ids"]:
                rn += f"<p>Order ids with renewal in them: {_fmt_ids(renew['ids'])}</p>"
            rn += "</div>"
        else:
            rn = ("<div class='rbs-renew'><h3>Renewals</h3><p>No product name or order id with renewal in it "
                  f"appears in this window ({e(src)}).</p></div>")
    return rn


# ------------------------------------------------------------------ round 493 preview
# Jefe (Oct 22): the Products view is hard to read. A redesigned view behind
# the table: the page keeps the round 158 render (render above, unchanged)
# unless the URL carries pv=new, so the new one can be approved from
# screenshots first. Same reads, plus one: the equal length window right
# before the selection, through the same item revenue read.
PREVIEW_ARG, PREVIEW_VALUE = "pv", "new"
OTHER_TYPE = "Other"
# Display order. A name is matched in DEFAULT_MATCH_ORDER (accessories first,
# so "Laptop charger" is an accessory, not a laptop); the first type with a
# keyword in the name wins; no match is Other.
DEFAULT_TYPES = (
    ("Hotspots", ("hotspot", "mifi", "jetpack", "mobile wifi", "mobile router")),
    ("Laptops", ("laptop", "chromebook", "notebook", "macbook", "thinkpad", "netbook", "ultrabook")),
    ("SIM and service", ("sim", "esim", "plan", "service", "data", "subscription", "renewal", "internet")),
    ("Accessories", ("cable", "charger", "adapter", "case", "sleeve", "bag", "mouse", "keyboard", "headset",
                     "headphone", "earbud", "stand", "hub", "battery", "power bank", "screen protector")),
)
DEFAULT_MATCH_ORDER = ("Accessories", "Hotspots", "Laptops", "SIM and service")
TYPE_MAX = 30
DRILL_CAMPAIGNS = 10
SPARK_H = 20
NO_PRIOR = "no prior period"
PRIOR_NOT_READ = "prior period not read"


def _words(s) -> str:
    """Lower case, every run of characters that are not letters or digits
    as one space, padded: " usb c charging cable "."""
    out, sp = [], True
    for ch in str(s or "").lower():
        if ch.isalnum():
            out.append(ch)
            sp = False
        elif not sp:
            out.append(" ")
            sp = True
    return " " + "".join(out).strip() + " "


def type_rules(report_config: dict | None) -> dict:
    """Pure. The product type rules for one client: report_config
    products_types, a list of {type, contains: [...]}, replaces the defaults
    when it holds at least one usable entry (a type name and one word or
    phrase); anything else is ignored. Returns {rules: [(type, (words, ...))]
    in match order, order: types in display order with Other last, custom}."""
    raw = (report_config or {}).get("products_types") if isinstance(report_config, dict) else None
    rules = []
    if isinstance(raw, list):
        for ent in raw:
            if not isinstance(ent, dict):
                continue
            name = " ".join(str(ent.get("type") or "").split())[:TYPE_MAX]
            kws = ent.get("contains")
            if isinstance(kws, str):
                kws = [kws]
            words = tuple(w for w in (_words(k).strip() for k in (kws or []) if isinstance(k, str)) if w)
            if name and words:
                rules.append((OTHER_TYPE if name.lower() == OTHER_TYPE.lower() else name, words))
    if rules:
        order = []
        for t, _w in rules:
            if t not in order and t != OTHER_TYPE:
                order.append(t)
        return {"rules": rules, "order": order + [OTHER_TYPE], "custom": True}
    by = dict(DEFAULT_TYPES)
    return {"rules": [(t, by[t]) for t in DEFAULT_MATCH_ORDER],
            "order": [t for t, _w in DEFAULT_TYPES] + [OTHER_TYPE], "custom": False}


def product_type(name, rules) -> str:
    """Pure. The first rule with a word or phrase in the name, as a whole
    word (a trailing s or es also counts: hotspot matches Hotspots), else
    Other. "sim" does not match "Simple"."""
    w = _words(name)
    for t, kws in rules:
        for k in kws:
            if f" {k} " in w or f" {k}s " in w or f" {k}es " in w:
                return t
    return OTHER_TYPE


def prior_window(start: dt.date, end: dt.date) -> tuple:
    """The equal length window right before the selection."""
    n = (end - start).days + 1
    pe = start - dt.timedelta(days=1)
    return pe - dt.timedelta(days=n - 1), pe


def fetch_prior(dash, slug: str, token: str, start: dt.date, end: dt.date) -> dict:
    """One read: the same item revenue read (_attr_sql) for the prior
    window. A failure is kept as an error, never read as no revenue."""
    ps, pe = prior_window(start, end)
    out = {"attr": None, "error": "", "start": ps, "end": pe, "cut": False}
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    params = [dash._p("slug", slug), dash._p("s", ps, "DATE"), dash._p("e", pe, "DATE")]
    try:
        rows = dash._rows(_attr_sql(p), params, token)
        if rows is not None and len(rows) > ROW_CAP:
            rows, out["cut"] = rows[:ROW_CAP], True
        out["attr"] = rows
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    return out


def prior_revenue(prior_attr) -> dict | None:
    """{product name: Decimal} for the prior window; None when not read."""
    if prior_attr is None:
        return None
    out: dict = {}
    for r in prior_attr:
        n = _s(r.get("name"))
        out[n] = out.get(n, ZERO) + dec(r.get("rv"))
    return out


def change(cur, prior) -> dict:
    """Pure. Revenue now against the prior window for one product.

      prior None (no row there)  state none, said as no prior period
      prior 0                    state from_zero: up from zero, no percent
      otherwise                  pct = (now - prior) / prior x 100, one decimal
    word is up, down or no change; never a number that was not read."""
    cur = cents(cur)
    if prior is None:
        return {"state": "none", "pct": None, "word": "", "prior": None}
    prior = cents(prior)
    if prior == 0:
        return {"state": "from_zero", "pct": None, "word": "up" if cur > 0 else ("down" if cur < 0 else "no change"),
                "prior": prior}
    raw = (cur - prior) / abs(prior) * 100
    pc = raw.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    word = "up" if cur > prior else ("down" if cur < prior else "no change")
    return {"state": "pct", "pct": pc, "word": word, "prior": prior}


def change_text(c: dict, code: str, read: bool = True) -> str:
    if not read:
        return PRIOR_NOT_READ
    if c["state"] == "none":
        return NO_PRIOR
    if c["state"] == "from_zero":
        return "no change" if c["word"] == "no change" else f"{c['word']} from {money(ZERO, code)}"
    if c["word"] == "no change":
        return "no change"
    a = abs(c["pct"])
    return f"{c['word']} {a}%" if a >= Decimal("0.1") else f"{c['word']} less than 0.1%"


def _day(v):
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    try:
        return dt.date.fromisoformat(str(v or "")[:10])
    except ValueError:
        return None


def daily_series(attr, start: dt.date, end: dt.date) -> dict:
    """Pure. {product name: [Decimal per day, start to end]}. A row without
    a date inside the window is left out of the line (never moved)."""
    n = (end - start).days + 1
    if n <= 0 or n > 400:
        return {}
    out: dict = {}
    for r in attr or []:
        d = _day(r.get("d"))
        if d is None or not (start <= d <= end):
            continue
        name = _s(r.get("name"))
        s = out.get(name)
        if s is None:
            s = out[name] = [ZERO] * n
        s[(d - start).days] += dec(r.get("rv"))
    return out


def sparkline_points(values) -> str:
    """Pure. Polyline points for a viewBox of (days less one) by SPARK_H:
    x is the day index, y = 19 - round(value / highest x 18); a window of
    one day is a flat line from 0 to 1."""
    if not values:
        return ""
    mx = max(values)
    ys = [(SPARK_H - 1) - (int((Decimal(v) / mx * (SPARK_H - 2)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
                           if mx > 0 and v > 0 else 0) for v in values]
    if len(ys) == 1:
        return f"0,{ys[0]} 1,{ys[0]}"
    return " ".join(f"{i},{y}" for i, y in enumerate(ys))


def _sparkline(values, start: dt.date, code: str, name: str) -> str:
    if not values:
        return "<span class='muted rbs2-nospark'>no daily figures</span>"
    pts = sparkline_points(values)
    w = max(1, len(values) - 1)
    end = start + dt.timedelta(days=len(values) - 1)
    mx = max(values)
    if mx > 0:
        at = start + dt.timedelta(days=values.index(mx))
        label = f"Daily revenue for {name}, {start} to {end}: highest {money(mx, code)} on {at}"
    else:
        label = f"Daily revenue for {name}, {start} to {end}: no revenue on any day"
    return (f"<svg class='rbs2-spark' viewBox='0 0 {w} {SPARK_H}' preserveAspectRatio='none' role='img' "
            f"aria-label='{e(label, quote=True)}'><polyline points='{pts}' fill='none' stroke='currentColor' "
            f"stroke-width='1.5' vector-effect='non-scaling-stroke'/></svg>")


def preview_model(graph: dict, attr, prior: dict | None, start: dt.date, end: dt.date,
                  report_config: dict | None = None) -> dict:
    """Pure. The grouped view: products in cents, grouped by type, each with
    its share of all revenue, its change against the prior window and its
    daily revenue. Subtotals are sums of the products' cents and the total
    is the sum of the subtotals, so they add exactly."""
    tr = type_rules(report_config)
    prior_attr = (prior or {}).get("attr")
    pmap = prior_revenue(prior_attr)
    series = daily_series(attr, start, end)
    prods = []
    for i, p in enumerate(graph.get("products") or []):
        rc = cents(p["revenue"])
        c = change(rc, None if pmap is None else pmap.get(p["name"]))
        prods.append({"i": i, "name": p["name"], "type": product_type(p["name"], tr["rules"]), "revenue": rc,
                      "items": p["items"], "transactions": p["transactions"], "change": c,
                      "series": series.get(p["name"]), "src": p})
    total = sum((p["revenue"] for p in prods), ZERO)
    groups = []
    for t in tr["order"]:
        members = [p for p in prods if p["type"] == t]
        if not members:
            continue
        sub = sum((p["revenue"] for p in members), ZERO)
        groups.append({"type": t, "revenue": sub, "share": pct(sub, total), "products": members})
    for p in prods:
        p["share"] = pct(p["revenue"], total)
        p["bar"] = float(p["revenue"] / total * 100) if total > 0 and p["revenue"] > 0 else 0.0
    return {"groups": groups, "total": total, "raw_total": graph.get("total", ZERO), "products": prods,
            "prior_read": pmap is not None, "prior_start": (prior or {}).get("start"),
            "prior_end": (prior or {}).get("end"), "prior_error": (prior or {}).get("error") or "",
            "prior_cut": bool((prior or {}).get("cut")), "prior_empty": pmap == {}, "custom_types": tr["custom"]}


def _bars(title: str, rows: list, code: str, label, whole, extra=None) -> str:
    """A small horizontal bar list: each bar is the row's share of the
    product's revenue, with the dollars and the share as text beside it."""
    li = ""
    whole = dec(whole)
    for r in rows:
        rv = dec(r["revenue"])
        w = float(rv / whole * 100) if whole > 0 and rv > 0 else 0.0
        more = extra(r) if extra else ""
        li += (f"<li><span class='rbs2-bl'>{e(label(r))}{more}</span>"
               f"<span class='rbs2-bt' aria-hidden='true'><i style='width:{w:.1f}%'></i></span>"
               f"<span class='rbs2-bv'>{e(money(rv, code))} <span class='muted'>{e(r['share'])}</span></span></li>")
    return f"<div class='rbs2-bars'><h4>{e(title)}</h4><ul>{li}</ul></div>"


PREVIEW_CSS = (
    "<style>"
    ".rbs2 .rbs2-sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}"
    ".rbs2-tools{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:end}"
    ".rbs2-tools label{display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--muted)}"
    ".rbs2-tools input,.rbs2-tools select{font:inherit;font-size:14px;padding:6px 8px;border:1px solid var(--border2);"
    "border-radius:8px;background:var(--inset);color:var(--text);min-width:0}"
    ".rbs2-tools input{width:min(260px,100%)}.rbs2-count{font-size:12px;color:var(--muted)}"
    ".rbs2-cols,.rbs2-prod>summary{display:grid;grid-template-columns:minmax(0,2.2fr) minmax(0,1fr) minmax(0,1.3fr)"
    " minmax(0,1.1fr) 84px minmax(0,.6fr);gap:10px;align-items:center;padding:8px 6px}"
    ".rbs2-cols{font-size:11.5px;color:var(--muted);border-bottom:1px solid var(--border)}"
    ".rbs2-group{margin-top:6px}"
    ".rbs2-gh{display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 12px;margin:10px 0 0;padding:8px 6px;"
    "font-size:14px;background:var(--inset);border-radius:8px}"
    ".rbs2-gh small{font-weight:400;color:var(--muted)}"
    ".rbs2-prod{border-bottom:1px solid var(--border)}"
    ".rbs2-prod>summary{cursor:pointer;list-style:none}.rbs2-prod>summary::-webkit-details-marker{display:none}"
    ".rbs2-prod>summary:hover{background:var(--surface)}"
    ".rbs2-prod>summary:focus-visible{outline:2px solid var(--accent);outline-offset:-2px}"
    ".rbs2-name{font-weight:600;overflow-wrap:anywhere}"
    ".rbs2-name::before{content:'\\25B8';display:inline-block;width:14px;color:var(--muted)}"
    ".rbs2-prod[open] .rbs2-name::before{content:'\\25BE'}"
    ".rbs2 .n{text-align:right;font-variant-numeric:tabular-nums}"
    ".rbs2-share{display:flex;align-items:center;gap:6px;font-variant-numeric:tabular-nums;font-size:13px}"
    ".rbs2-bar{flex:1;height:8px;background:var(--inset);border-radius:4px;overflow:hidden;min-width:30px}"
    ".rbs2-bar i,.rbs2-bt i{display:block;height:100%;background:var(--accent);border-radius:4px}"
    ".rbs2-chg{font-size:13px}.rbs2-chg small{display:block;color:var(--muted);font-size:11px}"
    ".rbs2-chg.up b{color:var(--pos)}.rbs2-chg.down b{color:var(--neg)}.rbs2-chg b{font-weight:600}"
    ".rbs2-spark{width:80px;height:20px;color:var(--accent);display:block}"
    ".rbs2-drill{padding:4px 6px 14px 20px;display:grid;"
    "grid-template-columns:repeat(auto-fit,minmax(min(280px,100%),1fr));"
    "gap:14px}"
    ".rbs2-drill>p{grid-column:1/-1;margin:0;font-size:13px}"
    ".rbs2-bars h4{margin:0 0 6px;font-size:12.5px;color:var(--muted);font-weight:600}"
    ".rbs2-bars ul{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:6px}"
    ".rbs2-bars li{display:grid;grid-template-columns:minmax(0,1.4fr) minmax(40px,1fr) auto;gap:8px;align-items:center;"
    "font-size:13px}"
    ".rbs2-bl{overflow-wrap:anywhere}.rbs2-bl small{display:block;color:var(--muted);font-size:11px}"
    ".rbs2-bt{height:8px;background:var(--inset);border-radius:4px;overflow:hidden}"
    ".rbs2-bv{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}"
    ".rbs2-info>summary{cursor:pointer;font-size:13px;color:var(--muted)}"
    ".rbs2-info>summary:focus-visible{outline:2px solid var(--accent)}"
    ".rbs2-info[open]>summary{margin-bottom:6px}"
    ".rbs2-l{display:none}"
    "@media (max-width:720px){"
    ".rbs2-cols{display:none}"
    ".rbs2-prod>summary{grid-template-columns:minmax(0,1fr) minmax(0,1fr);grid-template-areas:"
    "'nm nm' 'rv ch' 'sh sh' 'sp it';row-gap:6px}"
    ".rbs2-prod>summary>.rbs2-name{grid-area:nm}.rbs2-prod>summary>.rbs2-rev{grid-area:rv;text-align:left}"
    ".rbs2-prod>summary>.rbs2-share{grid-area:sh}.rbs2-prod>summary>.rbs2-chg{grid-area:ch;text-align:right}"
    ".rbs2-prod>summary>.rbs2-sp{grid-area:sp}.rbs2-prod>summary>.rbs2-items{grid-area:it}"
    ".rbs2-l{display:inline;color:var(--muted);font-size:11.5px;margin-right:4px}"
    ".rbs2-drill{padding-left:6px}"
    ".rbs2-bars li{grid-template-columns:minmax(0,1fr) auto;}"
    ".rbs2-bars li .rbs2-bt{grid-column:1/-1;grid-row:2}"
    "}"
    "</style>")

PREVIEW_JS = (
    "<script>(function(){var r=document.getElementById('rbs2');if(!r||r.dataset.on)return;r.dataset.on='1';"
    "var t=r.querySelector('.rbs2-tools'),q=r.querySelector('#rbs2-q'),s=r.querySelector('#rbs2-sort'),"
    "c=r.querySelector('.rbs2-count');t.hidden=false;"
    "function v(x,m){var n=parseFloat(m=='change'?x.dataset.chg:m=='items'?x.dataset.items:x.dataset.rev);"
    "return isNaN(n)?-Infinity:n}"
    "function sort(){var m=s.value;r.querySelectorAll('.rbs2-rows').forEach(function(g){"
    "var a=Array.prototype.slice.call(g.children);a.sort(function(x,y){var d;if(m=='name'){"
    "d=x.dataset.name<y.dataset.name?-1:x.dataset.name>y.dataset.name?1:0}else{var p=v(x,m),o=v(y,m);"
    "d=p==o?0:(o>p?1:-1)}return d||(x.dataset.i-y.dataset.i)});a.forEach(function(n){g.appendChild(n)})})}"
    "function find(){var w=q.value.trim().toLowerCase(),k=0,all=0;r.querySelectorAll('.rbs2-group').forEach("
    "function(g){var on=0;g.querySelectorAll('.rbs2-prod').forEach(function(p){all++;var h=!!w&&"
    "p.dataset.name.indexOf(w)<0;p.hidden=h;if(!h){on++;k++}});g.hidden=!on});"
    "c.textContent=w?('Showing '+k+' of '+all+' products'):''}"
    "s.addEventListener('change',sort);q.addEventListener('input',find)})();</script>")


def render_preview(graph: dict, check: dict | None, renew: dict | None, *, property_id: str, window: str,
                   view: dict, start: dt.date, export_href: str = "", purchases_pending: bool = False,
                   purchases_error: bool = False, cut: bool = False, grouping_href: str = "") -> str:
    """Round 493: the redesigned Products view (pv=new). A state that is not
    complete renders exactly as the round 158 view does."""
    if graph.get("state") != "complete":
        return render(graph, check, renew, property_id=property_id, window=window, export_href=export_href,
                      purchases_pending=purchases_pending, purchases_error=purchases_error, cut=cut,
                      grouping_href=grouping_href)
    src = f"GA4 property {property_id or 'not recorded'}, {window}"
    code = graph.get("currency") or ""
    head = (f"<div class='pg-head'><h2>Revenue by source</h2><span class='muted'>{e(src)}; "
            f"{e('currency ' + code if code else 'currency not recorded')}</span></div>")
    # Review QA493-2: a read cut at the row cap (this window or the prior)
    # makes every change wrong, so no change is shown and a note says why.
    cut_any = bool(cut or view["prior_cut"])
    read = view["prior_read"] and not cut_any
    ptxt = (f"{view['prior_start']} to {view['prior_end']}" if view.get("prior_start") else "the prior period")
    listed = {p["i"] for p in view["products"][:200]}
    body = ""
    for g in view["groups"]:
        rows = ""
        for p in g["products"]:
            if p["i"] not in listed:
                continue
            s = p["src"]
            c = p["change"]
            ct = change_text(c, code, read)
            cls = c["word"] if read and c["word"] in ("up", "down") else ""
            sub = (f"<small>from {e(money(c['prior'], code))}</small>"
                   if read and c["state"] == "pct" else "")
            chg_attr = f"{c['pct']}" if read and c["state"] == "pct" else ""
            ch = _bars("Channel group", s["channels"], code, lambda r: r["key"], s["revenue"])
            ours = (_bars("Our grouping", s["ours"], code, lambda r: r["key"], s["revenue"])
                    if s.get("ours") is not None else "")

            def acct(r):
                who = " ".join(x for x in (r["account"], r["account_name"]) if x)
                bits = [r["source_medium"]] + ([who] if who else []) + ([r["how"]] if r["how"] else [])
                return f"<small>{e('; '.join(bits))}</small>"
            cp = _bars("Campaign", s["campaigns"][:DRILL_CAMPAIGNS], code, lambda r: r["campaign"], s["revenue"], acct)
            if len(s["campaigns"]) > DRILL_CAMPAIGNS:
                cp += (f"<p class='ov-foot'>and {len(s['campaigns']) - DRILL_CAMPAIGNS:,} more campaign rows, "
                       f"see the export</p>")
            tx = "" if p["transactions"] is None else f", {_num(p['transactions'])} orders"
            rows += (f"<details class='rbs2-prod' data-name='{e(p['name'].lower(), quote=True)}' "
                     f"data-rev='{p['revenue']}' data-chg='{chg_attr}' data-items='{p['items']:g}' data-i='{p['i']}'>"
                     f"<summary><span class='rbs2-name'>{e(p['name'])}</span>"
                     f"<span class='n rbs2-rev'><span class='rbs2-l'>Revenue</span>"
                     f"{e(money(p['revenue'], code))}</span>"
                     f"<span class='rbs2-share'><span class='rbs2-bar' aria-hidden='true'>"
                     f"<i style='width:{p['bar']:.1f}%'></i></span>{e(p['share'])}"
                     f"<span class='rbs2-sr'> of all product revenue</span></span>"
                     f"<span class='rbs2-chg {cls}'><b>{e(ct)}</b>{sub}</span>"
                     f"<span class='rbs2-sp'>{_sparkline(p['series'], start, code, p['name'])}</span>"
                     f"<span class='n rbs2-items'><span class='rbs2-l'>Items</span>{_num(p['items'])}</span>"
                     f"</summary><div class='rbs2-drill'><p class='muted'>{_num(p['items'])} items{tx}; "
                     f"shares below are of this product's revenue</p>{ours}{ch}{cp}</div></details>")
        n = len(g["products"])
        body += (f"<section class='rbs2-group' data-type='{e(g['type'], quote=True)}'>"
                 f"<h3 class='rbs2-gh'><span>{e(g['type'])}</span><span class='n'>{e(money(g['revenue'], code))} "
                 f"<small>{e(g['share'])} of revenue, {n:,} product{'s' if n != 1 else ''}</small></span></h3>"
                 f"<div class='rbs2-rows'>{rows}</div></section>")
    nprod = len(view["products"])
    if nprod > 200:
        body += (f"<p class='ov-foot'>The first 200 of {nprod:,} products are listed; subtotals and the CSV count "
                 f"every product.</p>")
    tools = ("<div class='rbs2-tools' hidden><label for='rbs2-q'>Search products"
             "<input type='search' id='rbs2-q' autocomplete='off' placeholder='Product name'></label>"
             "<label for='rbs2-sort'>Sort by<select id='rbs2-sort'><option value='revenue'>Revenue</option>"
             "<option value='change'>Change</option><option value='name'>Name</option>"
             "<option value='items'>Items</option></select></label>"
             "<span class='rbs2-count' aria-live='polite'></span></div>")
    cols = ("<div class='rbs2-cols' aria-hidden='true'><span>Product</span><span class='n'>Revenue</span>"
            "<span>Share of all product revenue</span><span>Change from prior period</span>"
            "<span>Daily revenue</span><span class='n'>Items</span></div>")
    total = (f"<p class='rbs-total'>Item revenue, all products: <b>{e(money(view['total'], code))}</b> "
             f"<span class='muted'>({e(src)})</span></p>")
    export = (f"<a class='btn' href='{e(export_href, quote=True)}' download>Export CSV</a>" if export_href else "")
    notes = [e(CUT_NOTE)] if cut else []
    notes += [e(n) for n in graph.get("notes") or []]
    notes.append(e("Channel groups are GA4's own, as it names them, never merged. Dollars are shown to the cent; "
                   "shares are rounded to one decimal, so they may not add to exactly 100%. Open a product to "
                   "see its channel groups and campaigns; the CSV has every source and medium."))
    if view["total"] != cents(view["raw_total"]):
        notes.append(e(f"Each product is rounded to the cent before it is added up, so the total here is "
                       f"{money(view['total'], code)} where the unrounded sum is {money(view['raw_total'], code)}."))
    if read:
        notes.append(e(f"Change compares each product with the same number of days right before this window "
                       f"({ptxt}), from the same GA4 read. A product with no revenue recorded there says "
                       f"{NO_PRIOR}; one that had zero there says up from zero, with no percent."))
        if view["prior_empty"]:
            notes.append(e(f"No item revenue was recorded for {ptxt}, so no product has a prior figure."))
        if view["prior_cut"]:
            notes.append(e("The prior period read was cut at 200,000 rows, so its figures are lower than GA4's "
                           "and changes read high."))
    elif cut_any and view["prior_read"]:
        notes.append(e("A read was cut at 200,000 rows, so changes from the prior period are not shown; "
                       "narrow the window to compare."))
    else:
        notes.append(e(f"The prior period read ({ptxt}) did not answer, so no change is shown."))
    notes.append(e("Products are grouped by type from words in the product name"
                   + (", using this client's own type list." if view["custom_types"] else
                      ": hotspots, laptops, SIM and service, accessories; anything else is Other.")
                   + " The daily line shows revenue on each day of the window."))
    if not graph.get("transactions_offered", True):
        notes.append(e("Transactions: not offered by GA4 beside item revenue for this property."))
    if grouping_href and any(p.get("ours") is not None for p in graph["products"]):
        notes.append(e("Our grouping puts every Facebook and Instagram source and medium in one place, with "
                       "this client's own changes; GA4's channel groups are shown beside it, unchanged. ")
                     + f"<a href='{e(grouping_href, quote=True)}' class='rg-link'>How we group your traffic</a>")
    info = (f"<details class='rbs2-info'><summary>About these figures ({len(notes)} notes)</summary>"
            + "".join(f"<p class='ov-foot'>{n}</p>" for n in notes) + "</details>")
    return (f"{PREVIEW_CSS}<section class='ov-card rbs rbs2' id='rbs2'>{head}"
            f"<div class='rbs-actions'>{total}{export}</div>{tools}{cols}<div class='rbs2-list'>{body}</div>{info}"
            f"{render_check(check, renew, code, src, purchases_pending, purchases_error)}</section>{PREVIEW_JS}")
