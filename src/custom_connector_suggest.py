"""Suggested column roles and types for a custom connector (P1a.2).

Reads a file's headers and a sample of its rows and proposes a
Mapping: each column's role, metric type and how it adds up, with a
plain reason. A person confirms every suggestion before anything
loads; nothing here writes data.
"""

from __future__ import annotations

import itertools
import re

from . import custom_connector as cc

SAMPLE = 200

_DATE_NAMES = {"date", "day", "report date", "week", "month", "period",
               "date start", "start date", "reporting date"}
_CLIENT_WORDS = ("account", "advertiser", "client", "brand", "customer",
                 "partner", "property")
_CAMPAIGN_WORDS = ("campaign",)
_CURRENCY_NAMES = {"currency", "cur", "ccy", "currency code"}
_ID_WORDS = ("id", "zip", "postal", "phone", "code", "sku", "upc")
_MONEY_WORDS = ("spend", "cost", "revenue", "amount", "price", "budget",
                "cpc", "cpm", "cpa", "cpl", "sales", "value", "fee", "aov")
_PERCENT_WORDS = ("ctr", "rate", "percent", "pct", "%", "share")
_AVERAGE_WORDS = ("ctr", "cpc", "cpm", "cpa", "cpl", "roas", "avg", "average",
                  "rate", "frequency", "position", "score", "aov", "percent",
                  "pct", "share")
_LATEST_WORDS = ("balance", "followers", "subscribers", "to date",
                 "cumulative", "inventory", "total fans", "lifetime")
_SYMBOL_CURRENCY = {"£": "GBP", "€": "EUR"}  # ¥ and $ name several currencies


def _words(header):
    h = str(header or "").strip().lower()
    return h, set(re.split(r"[^a-z0-9%]+", h)) - {""}


def _has(header, words):
    h, ws = _words(header)
    for w in words:
        if " " in w or not w.isalnum():
            if w in h:
                return True
        elif w in ws:
            return True
    return False


def _nonblank(values):
    return [v for v in values if v is not None and str(v).strip() != ""]


def _share(values, test):
    vals = _nonblank(values)
    if not vals:
        return 0.0
    return sum(1 for v in vals if test(v)) / len(vals)


def suggest_mapping(connector_id, headers, records):
    """Return (Mapping, notes). notes[i] is a plain reason for column i;
    the mapping may still need a currency (validate_mapping says so)."""
    sample = list(itertools.islice(records, SAMPLE))
    cols = []
    notes = []
    taken = set()
    symbols = set()
    for i, raw in enumerate(headers):
        header = str(raw).strip()
        values = [r[i] if i < len(r) else None for r in sample]
        vals = _nonblank(values)
        h, _ = _words(header)
        date_share = _share(values, lambda v: cc.parse_date(v) is not None)
        num_share = _share(values, lambda v: cc.parse_number(v) is not None)
        cur_share = _share(values, lambda v: bool(re.fullmatch(r"[A-Za-z]{3}", str(v).strip())))
        col = cc.Column(header, "text", label=header)
        why = "Text, so it can be filtered and grouped."
        if not vals:
            col.role, why = "ignore", (f"Empty in the first {SAMPLE} rows, so it is left out. "
                                       "Change it if later rows hold data.")
        elif "date" not in taken and date_share >= 0.8:
            col.role, why = "date", "Named like a date or holds dates."
        elif "currency" not in taken and (h in _CURRENCY_NAMES or (
                cur_share >= 0.95 and _has(header, ("currency", "cur", "ccy")))):
            col.role, why = "currency", "Holds three letter currency codes."
        elif "client" not in taken and _has(header, _CLIENT_WORDS) and num_share < 0.8:
            col.role, why = "client", "Named like an account or client, used to match clients."
        elif "campaign" not in taken and _has(header, _CAMPAIGN_WORDS) and num_share < 0.8:
            col.role, why = "campaign", "Named like a campaign."
        elif num_share >= 0.8 and not _has(header, _ID_WORDS):
            col.role = "metric"
            is_pct = _has(header, _PERCENT_WORDS) or (
                _share(values, lambda v: str(v).strip().endswith("%")) >= 0.8)
            is_money = not is_pct and (_has(header, _MONEY_WORDS) or _share(
                values, lambda v: any(s in str(v) for s in "$£€¥")) >= 0.8)
            col.metric_type = "percent" if is_pct else "money" if is_money else "number"
            if _has(header, _LATEST_WORDS):
                col.aggregation = "latest"
            elif is_pct or _has(header, _AVERAGE_WORDS):
                col.aggregation = "average"
            else:
                col.aggregation = "sum"
            how = {"sum": "adds up", "average": "is averaged",
                   "latest": "keeps the latest value"}[col.aggregation]
            why = f"Numbers, read as {col.metric_type}; over time it {how}."
            if col.metric_type == "money":
                for v in vals:
                    for sym, code in _SYMBOL_CURRENCY.items():
                        if sym in str(v):
                            symbols.add(code)
                    if "$" in str(v) or "¥" in str(v):
                        symbols.add("other")
        elif num_share >= 0.8:
            why = "Numbers that look like an id or code, so kept as text."
        if col.role in ("date", "client", "campaign", "currency"):
            taken.add(col.role)
        cols.append(col)
        notes.append(why)
    m = cc.Mapping(connector_id, cols)
    if len([c for c in cols if c.role == "text"]) > cc.TEXT_SLOTS:
        extra = [c for c in cols if c.role == "text"][cc.TEXT_SLOTS:]
        for c in extra:
            c.role = "ignore"
            notes[cols.index(c)] = f"Only {cc.TEXT_SLOTS} text columns fit, so this one is left out."
    if len([c for c in cols if c.role == "metric"]) > cc.METRIC_SLOTS:
        extra = [c for c in cols if c.role == "metric"][cc.METRIC_SLOTS:]
        for c in extra:
            c.role = "ignore"
            notes[cols.index(c)] = f"Only {cc.METRIC_SLOTS} metrics fit, so this one is left out."
    money = any(c.role == "metric" and c.metric_type == "money" for c in cols)
    if money and "currency" not in taken:
        codes = symbols - {"other"}
        if len(codes) == 1 and "other" not in symbols:
            m.currency = codes.pop()
    cc.assign_slots(m)
    return m, notes
