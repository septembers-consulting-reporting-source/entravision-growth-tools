"""The Business Overview's blended summary (Growth workspace v5, round 16).

The eight default cards from the v5 design, on the recorded data this
account actually has -- and HONESTLY "Data needed" for every card whose
inputs have not been supplied. The v5 metric contracts hold verbatim:

- Customer-list revenue is counted once and never blended with platform
  attributed revenue; until a closed-deal import with revenue exists,
  net revenue, AOV and MER are unavailable rather than estimated.
- CAC needs supplied acquisition costs AND new-customer identity; nCAC
  additionally needs the agreed cost segment. Absent inputs, the cards
  say what is missing instead of showing a number.
- Qualified leads are the client's configured qualified action. The
  recorded read here is the configured GA4 event's key-event count for
  the window; when no event is configured the card says so.
- Ratios divide summed numerators by summed denominators, never
  averages of dailies.

Every card names its sources with badges, exactly like the design.

Round 17 adds the SOURCE BY SOURCE sections (the v5 pack's expandable
Meta / Google Ads / GA4 details), still on recorded data only:

- Platform cards name ATTRIBUTED purchase value separately from
  customer-list revenue -- the platform reports it, the blended summary
  never sums it.
- Rolling 3/7/14/30-day comparisons: each trailing window against its
  immediately preceding equal window, both anchored at the reporting
  end date, computed as aggregated ratios -- never averages of daily
  CPA or ROAS.
- The strategy breakdown reads EXPLICIT saved campaign classification
  (store.campaign_strategies); campaigns without a saved label land in
  Unclassified. A strategy label never establishes new-customer
  identity.
"""
from __future__ import annotations

import html
import json
import threading
import time


def _f(v) -> float:
    return float(v) if v not in (None, "") else 0.0


# Round 132 (Jefe, Sep 27 2026: money "should just be based on how the ad
# account is or at the client account"): the ad platforms' money is written
# in the currency their rows recorded, else the currency the client has on
# record, else as the bare number with one sentence saying the currency is
# not recorded. Never a guessed dollar sign, and spend in two currencies is
# never added: each currency is shown on its own.
CURRENCY_NOT_RECORDED = ("Currency not recorded, so these amounts are shown as numbers without a currency "
                         "symbol.")
_CUR_SQL = {
    "meta": ("SELECT UPPER(IFNULL(currency, '')) AS cur, SUM(IF(date BETWEEN @ws AND @we, spend, 0)) AS a "
             "FROM `{p}.meta_campaigns` WHERE client_slug=@slug AND date BETWEEN @s AND @e GROUP BY cur"),
    "gads": ("SELECT UPPER(IFNULL(customer_currency_code, '')) AS cur, SUM(IF(date BETWEEN @ws AND @we, cost, 0)) "
             "AS a FROM `{p}.gads_campaigns` WHERE client_slug=@slug AND date BETWEEN @s AND @e GROUP BY cur"),
    # Round 415 (section 8 round 2b part 2): Microsoft Ads, read in Leads mode
    # only. msads_campaigns carries Google's column names (round 280).
    "msads": ("SELECT UPPER(IFNULL(customer_currency_code, '')) AS cur, SUM(IF(date BETWEEN @ws AND @we, cost, 0)) "
              "AS a FROM `{p}.msads_campaigns` WHERE client_slug=@slug AND date BETWEEN @s AND @e GROUP BY cur"),
}


# Round 132 (L06): who reads the goal card's follow up (the chip and the
# measured observation). loop_budget.install binds it to the portal; a render
# outside a request, or in a test, has none and shows none.
follow_reader = None


def _slug_of(url) -> str:
    import urllib.parse
    parts = urllib.parse.urlsplit(str(url or "")).path.split("/")
    return parts[2] if len(parts) > 2 and parts[1] == "c" else ""


def goal_totals(slug: str, token: str, start, end, kpi_event: str, project: str, dataset: str, rows_fn,
                recorded: dict | None = None) -> dict:
    """Round 132 (L06): one window's goal economics on the same reads the
    cards use (fetch): spend in its one currency (None when the spend is in
    more than one: never added), the goal event's GA4 count, and the ad
    platforms' impressions and clicks (counts, which add). Absence is None."""
    d = fetch(slug, token, start, end, kpi_event, project, dataset, rows_fn)
    sm = spend_money(d, "", recorded)
    split = bool(sm["mixed"] or sm.get("unread"))
    out = {"start": str(start), "end": str(end), "currency": sm["cur"] if not split else "",
           "mixed": list(sm["mixed"]), "spend": None if split else d.get("spend"),
           "results": d.get("leads"), "impressions": None, "clicks": None}
    p = f"{project}.{dataset}"
    prm = [{"name": "slug", "parameterType": {"type": "STRING"}, "parameterValue": {"value": slug}},
           {"name": "s", "parameterType": {"type": "DATE"}, "parameterValue": {"value": str(start)}},
           {"name": "e", "parameterType": {"type": "DATE"}, "parameterValue": {"value": str(end)}}]
    imp = clk = None
    for table in ("meta_campaigns", "gads_campaigns"):
        try:
            r = rows_fn(f"SELECT SUM(impressions) AS imp, SUM(clicks) AS clk FROM `{p}.{table}` "
                        f"WHERE client_slug=@slug AND date BETWEEN @s AND @e", prm, token)
        except Exception:  # noqa: BLE001 - absence, never zero
            continue
        if r and r[0].get("imp") is not None:
            imp = (imp or 0.0) + _f(r[0].get("imp"))
            clk = (clk or 0.0) + _f(r[0].get("clk"))
    out["impressions"], out["clicks"] = imp, clk
    return out


# Round 954: independent reads at once. Round 956: the one helper in read_together.py.
try:
    from read_together import together as _together
except ImportError:  # pragma: no cover - repo layout
    from portal.read_together import together as _together


def _code(value) -> str:
    text = str(value or "").strip().upper()
    return text if len(text) == 3 and text.isalpha() else ""


def _currencies(rows_fn, p: str, pid: str, slug: str, token: str, s, e, ws, we):
    """{code: the window's amount} the platform's rows recorded between s
    and e (the amount summed over ws to we); None when the read failed."""
    def prm(name, value, kind="DATE"):
        return {"name": name, "parameterType": {"type": kind}, "parameterValue": {"value": str(value)}}
    try:
        rows = rows_fn(_CUR_SQL[pid].format(p=p), [prm("slug", slug, "STRING"), prm("s", s), prm("e", e),
                                                   prm("ws", ws), prm("we", we)], token)
    except Exception:  # noqa: BLE001 - an unread currency is not recorded, never guessed
        return None
    out: dict = {}
    for r in rows or []:
        code = _code((r or {}).get("cur"))
        if code:
            out[code] = out.get(code, 0.0) + _f(r.get("a"))
    return out


def _money_in(v, cur: str) -> str:
    """One amount in its currency: USD exactly as this page always wrote it
    ($1,234.50), another code as measurement_v2.money writes it (MXN
    1,234.50), and the bare number when the currency is not recorded."""
    code = _code(cur)
    if code == "USD" or not code:
        return f"${v:,.2f}" if code else f"{v:,.2f}"
    try:
        from measurement_v2 import money as _m
    except ImportError:  # pragma: no cover - repo layout
        from portal.measurement_v2 import money as _m
    try:
        shown = _m(v, code)
    except Exception:  # noqa: BLE001
        shown = ""
    return shown if shown and "unavailable" not in shown.lower() else f"{code} {v:,.2f}"


def _per_currency(by: dict | None, sep: str = "<br>") -> str:
    """Each currency's amount on its own, never added."""
    return sep.join(_money_in(v, c) if c != "USD" else f"USD {v:,.2f}"
                    for c, v in sorted((by or {}).items()) if _code(c))


# Round 831: the summary's scalar sums as one statement. Each value is its own scalar
# subquery, so a table with no rows for the client gives NULL (absence), never zero.
_ONE_SPEND = (("meta", "meta_campaigns", "spend"), ("gads", "gads_campaigns", "cost"),
              ("ms", "msads_campaigns", "cost"))


def _summary_sql(p: str, kpi: bool, with_ms: bool) -> tuple:
    """(sql, the column names it answers)."""
    cols, parts = [], []

    def add(name, expr):
        cols.append(name)
        parts.append(f"({expr}) AS {name}")
    for key, table, field in _ONE_SPEND:
        if key == "ms" and not with_ms:
            continue
        for w, s, e in (("w", "s", "e"), ("p", "ps", "pe")):
            add(f"ov_{key}_{w}", f"SELECT SUM({field}) FROM `{p}.{table}` "
                                 f"WHERE client_slug=@slug AND date BETWEEN @{s} AND @{e}")
    if kpi:
        for w, s, e in (("w", "s", "e"), ("p", "ps", "pe")):
            add(f"ov_leads_{w}", f"SELECT SUM(keyEvents) FROM `{p}.ga4_key_events` "
                                 f"WHERE client_slug=@slug AND eventName=@ev AND date BETWEEN @{s} AND @{e}")
    for w, s, e in (("w", "s", "e"), ("p", "ps", "pe")):
        for c, agg in (("v", "SUM(value)"), ("c", "SUM(count)"), ("l", "ANY_VALUE(label)")):
            add(f"ov_crm_{c}_{w}", f"SELECT {agg} FROM `{p}.crm_conversions` "
                                   f"WHERE client_slug=@slug AND date BETWEEN @{s} AND @{e}")
    # Round 832 (slice 2): each platform's currencies, the same grouping _CUR_SQL makes
    # (rows from the prior start to the window end, the amount summed over the window),
    # carried as one JSON text so the flat row reader can hold it.
    for pid in (("meta", "gads", "msads") if with_ms else ("meta", "gads")):
        add(f"ov_cur_{pid}", "SELECT TO_JSON_STRING(ARRAY_AGG(STRUCT(cur, a))) FROM ("
                             + _CUR_SQL[pid].format(p=p).replace("@ws", "@s").replace("@we", "@e")
                             .replace("BETWEEN @s AND @e GROUP BY", "BETWEEN @ps AND @e GROUP BY") + ")")
    return "SELECT " + ", ".join(parts), tuple(cols)


# A dataset whose one statement was refused (a table it names is missing, say) is not
# asked again for ONE_REFUSED_S seconds in this process, so a cold Overview there pays
# the one by one reads only, never a refused statement first on every visit.
ONE_REFUSED_S = 600.0
_one_refused: dict = {}
_one_lock = threading.Lock()


def _cur_json(text) -> dict:
    """{code: amount} from the statement's JSON text for one platform, exactly as
    _currencies sums its rows; {} when there were no rows. Anything else raises
    ValueError, and the caller then reads one by one."""
    if text is None or text == "null":
        return {}
    rows = json.loads(text) if isinstance(text, str) else None
    if not isinstance(rows, list):
        raise ValueError("currencies")
    out: dict = {}
    for r in rows:
        if not isinstance(r, dict) or "cur" not in r or "a" not in r:
            raise ValueError("currencies")
        code = _code(r.get("cur"))
        if code:
            out[code] = out.get(code, 0.0) + _f(r.get("a"))
    return out


def _summary_in_one(rows_fn, p, slug, token, start, end, p_start, p_end, kpi_event, with_ms, now=None):
    """The summary's sums from one statement, as the keys fetch sets; None when the
    statement failed or its answer is not exactly one row with every column, and the
    caller then reads one by one. A value that is NULL stays None, never zero."""
    sql, cols = _summary_sql(p, bool(kpi_event), with_ms)
    key = (p, bool(kpi_event), bool(with_ms))
    now = time.monotonic() if now is None else now
    with _one_lock:
        at = _one_refused.get(key)
        if at is not None and 0 <= now - at < ONE_REFUSED_S:
            return None

    def prm(name, value, kind="DATE"):
        return {"name": name, "parameterType": {"type": kind}, "parameterValue": {"value": str(value)}}
    params = [prm("slug", slug, "STRING"), prm("s", start), prm("e", end), prm("ps", p_start), prm("pe", p_end)]
    if kpi_event:
        params.append(prm("ev", kpi_event, "STRING"))
    try:
        rows = rows_fn(sql, params, token)
    except Exception:  # noqa: BLE001 - the one by one reads decide, card by card
        with _one_lock:
            if len(_one_refused) >= 256:
                _one_refused.clear()
            _one_refused[key] = now
        return None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) \
            or any(c not in rows[0] for c in cols):
        return None
    r = rows[0]

    def num(name):
        v = r.get(name)
        if v is None:
            return None
        try:
            return _f(v)
        except Exception:  # noqa: BLE001 - not a number: trust nothing from this answer
            raise ValueError(name)
    try:
        got = {k: num(k) for k in cols if not k.startswith(("ov_crm_l_", "ov_cur_"))}
        curs = {k[len("ov_cur_"):]: _cur_json(r.get(k)) for k in cols if k.startswith("ov_cur_")}
    except (ValueError, TypeError):
        return None
    out: dict = {}
    for w, key in (("w", "spend"), ("p", "spend_prior")):
        meta, gads = got[f"ov_meta_{w}"], got[f"ov_gads_{w}"]
        ms = got.get(f"ov_ms_{w}") if with_ms else None
        total = None
        if meta is not None or gads is not None or ms is not None:
            total = (meta or 0.0) + (gads or 0.0) + (ms or 0.0)
        out[key] = total
        if w == "w":
            out["spend_meta"], out["spend_gads"] = meta, gads
            if with_ms:
                out["spend_msads"] = ms
    if kpi_event:
        out["leads"], out["leads_prior"] = got["ov_leads_w"], got["ov_leads_p"]
    out["spend_currencies"] = curs
    for w, vk, ck in (("w", "crm_value", "crm_count"), ("p", "crm_value_prior", "crm_count_prior")):
        if got[f"ov_crm_v_{w}"] is not None:
            out[vk] = got[f"ov_crm_v_{w}"]
        if got[f"ov_crm_c_{w}"] is not None:
            out[ck] = got[f"ov_crm_c_{w}"]
            if w == "w":
                out["crm_label"] = str(r.get("ov_crm_l_w") or "").strip()
    return out


def fetch(slug: str, token: str, start, end, kpi_event: str,
          project: str, dataset: str, rows_fn, mode: str = "revenue") -> dict:
    """Window + prior-window sums for the cards that have recorded data.

    rows_fn is dashboard._rows (the one reader). Absence stays None --
    a failed or empty read never becomes a zero.

    Round 415: in Leads mode the spend also reads Microsoft Ads
    (`spend_msads`, and its currencies). Revenue mode reads exactly what it
    read before and its dict has no Microsoft key.
    """
    with_ms = _leads(mode)
    import datetime as dt
    window = (end - start).days + 1
    p_end = start - dt.timedelta(days=1)
    p_start = p_end - dt.timedelta(days=window - 1)
    p = f"{project}.{dataset}"

    def prm(s, e, extra=None):
        out = [{"name": "slug", "parameterType": {"type": "STRING"},
                "parameterValue": {"value": slug}},
               {"name": "s", "parameterType": {"type": "DATE"},
                "parameterValue": {"value": str(s)}},
               {"name": "e", "parameterType": {"type": "DATE"},
                "parameterValue": {"value": str(e)}}]
        return out + (extra or [])

    out = {"window": window, "spend": None, "spend_prior": None,
           "spend_meta": None, "spend_gads": None,
           "leads": None, "leads_prior": None, "kpi_event": kpi_event}

    # Round 831 (circles audit Nov 14, rank 20, Overview round C, slice 1): the window and
    # prior sums below are one statement first. On a cold Overview that is one warehouse
    # round trip instead of eight (ten with Microsoft in Leads mode). Any doubt about its
    # answer (a refusal, a missing table, a row that is not exactly the one expected) and
    # the reads below run one by one exactly as before, so a failure still blanks only
    # its own card.
    one = _summary_in_one(rows_fn, p, slug, token, start, end, p_start, p_end,
                          kpi_event, with_ms)
    if one is not None:
        out.update(one)
        return out

    # Round 955: the reads below are the fallback when the one statement is refused (a
    # client without one of its tables keeps it refused for ONE_REFUSED_S). Each read is
    # independent and already failed on its own, so they now run at once: one warehouse
    # round trip deep instead of ten (thirteen in Leads mode). Every read answers into its
    # own slot as an (answer, error) pair, and the answers are applied below in the old
    # order, so the dict comes out with the same keys, values and key order as before.
    # One difference, review R955-1: when _currencies raises (it catches its own read, so
    # only a malformed amount can), the request still fails with that error, but the leads
    # and customer list reads have run beside it instead of never starting.
    def caught(read):
        def run():
            try:
                return read(), None
            except Exception as exc:  # noqa: BLE001 - kept with its slot, decided below
                return None, exc
        return run

    def sum_read(table, col, s, e, extra=None):
        return caught(lambda: rows_fn(f"SELECT SUM({col}) AS a FROM `{p}.{table}` "
                                      + ("WHERE client_slug=@slug AND eventName=@ev AND date BETWEEN @s AND @e"
                                         if extra else
                                         "WHERE client_slug=@slug AND date BETWEEN @s AND @e"),
                                      prm(s, e, extra), token))

    def crm_read(s, e):
        return caught(lambda: rows_fn(
            f"SELECT SUM(value) AS v, SUM(count) AS c, "
            f"ANY_VALUE(label) AS lbl "
            f"FROM `{p}.crm_conversions` "
            f"WHERE client_slug=@slug AND date BETWEEN @s AND @e",
            prm(s, e), token))

    cur_pids = ("meta", "gads", "msads") if with_ms else ("meta", "gads")
    plan = []   # (name, read) in the old order
    for w, s, e in (("w", start, end), ("p", p_start, p_end)):
        plan.append((("meta", w), sum_read("meta_campaigns", "spend", s, e)))
        plan.append((("gads", w), sum_read("gads_campaigns", "cost", s, e)))
        if with_ms:
            plan.append((("ms", w), sum_read("msads_campaigns", "cost", s, e)))
    for pid in cur_pids:
        plan.append((("cur", pid), caught(lambda pid=pid: _currencies(rows_fn, p, pid, slug, token,
                                                                      p_start, end, start, end))))
    if kpi_event:
        ev = [{"name": "ev", "parameterType": {"type": "STRING"},
               "parameterValue": {"value": kpi_event}}]
        plan.append((("leads", "w"), sum_read("ga4_key_events", "keyEvents", start, end, ev)))
        plan.append((("leads", "p"), sum_read("ga4_key_events", "keyEvents", p_start, p_end, ev)))
    plan.append((("crm", "w"), crm_read(start, end)))
    plan.append((("crm", "p"), crm_read(p_start, p_end)))
    got = dict(zip([name for name, _ in plan], _together(*[read for _, read in plan])))

    def amount(name):
        """(number, failed) for a sum read: a failed or unreadable answer is failed, an empty or
        NULL one is absence; neither is ever zero."""
        r, exc = got[name]
        if exc is not None:
            return None, True
        try:
            if r and r[0].get("a") is not None:
                return _f(r[0]["a"]), False
        except Exception:  # noqa: BLE001 - as before: the read's own try held the number too
            return None, True
        return None, False

    def spend(w):
        meta, gads = amount(("meta", w))[0], amount(("gads", w))[0]
        ms, ms_failed = amount(("ms", w)) if with_ms else (None, False)
        total = None
        if meta is not None or gads is not None or ms is not None:
            total = (meta or 0.0) + (gads or 0.0) + (ms or 0.0)
        return total, meta, gads, ms, ms_failed

    out["spend"], out["spend_meta"], out["spend_gads"], _ms, _ms_failed = spend("w")
    out["spend_prior"] = spend("p")[0]
    if with_ms:
        out["spend_msads"] = _ms
        if _ms_failed:
            out["spend_msads_err"] = True   # review T415-2: the window's read only, said on the cards
    # Round 132: the currencies the window's spend is in, per platform (the
    # prior window's too, so a delta is only drawn in one shared currency).
    # _currencies answers None for a failed read; anything it raises was raised here before.
    for pid in cur_pids:
        if got[("cur", pid)][1] is not None:
            raise got[("cur", pid)][1]
    out["spend_currencies"] = {pid: got[("cur", pid)][0] for pid in cur_pids}

    if kpi_event:
        for key, w in (("leads", "w"), ("leads_prior", "p")):
            v = amount(("leads", w))[0]
            if v is not None:
                out[key] = v

    # Round 18: the customer list, once the closed-deal import has
    # recorded rows. Value and orders are the import's own numbers --
    # counted once, never blended with platform attribution -- and a
    # window with no import stays None, never zero.
    for vk, ck, w in (("crm_value", "crm_count", "w"), ("crm_value_prior", "crm_count_prior", "p")):
        r, exc = got[("crm", w)]
        if exc is not None:
            # TR-159C-1: a failed read is not "no CRM"; apply_truth says so.
            if vk == "crm_value":
                out["crm_err"] = type(exc).__name__
            continue
        try:
            if r and r[0].get("v") is not None:
                out[vk] = _f(r[0]["v"])
            # Round 159c (TR-159C-3): the count stands on its own, so an
            # import that leaves value empty still counts for the truth.
            if r and r[0].get("c") is not None:
                out[ck] = _f(r[0]["c"])
                if vk == "crm_value":
                    out["crm_label"] = str(r[0].get("lbl") or "").strip()
        except Exception as exc:  # noqa: BLE001 - a row that cannot be read, as before
            if vk == "crm_value":
                out["crm_err"] = type(exc).__name__
    return out


BADGE = {"meta": ("&#8734;", "Meta"), "gads": ("G", "Google Ads"),
         "ga4": ("&#9638;", "GA4"), "tag": ("T", "Client tag"),
         "crm": ("C", "Customer list"), "msads": ("M", "Microsoft Ads")}


def _spend_pids(data: dict) -> tuple:
    """Round 415: the spend badges. Microsoft Ads joins only when its spend
    was read (Leads mode) and recorded; Revenue mode keeps Meta and Google."""
    return ("meta", "gads") + (("msads",) if data.get("spend_msads") is not None else ())


MS_UNREAD = "Microsoft Ads spend could not be read just now and is not included"


def _ms_note(data: dict) -> str:
    """Review T415-2: a Microsoft spend read that failed is named, so a total
    without it never passes for the whole spend."""
    return f" &middot; {MS_UNREAD}" if data.get("spend_msads_err") else ""


def _spend_parts(data: dict) -> list:
    """The platforms that recorded spend in the window, by name."""
    return [n for n, v in (("Meta", data["spend_meta"]), ("Google Ads", data["spend_gads"]),
                           ("Microsoft Ads", data.get("spend_msads")))
            if v is not None]


def _badges(keys) -> str:
    return "".join(
        f"<span class='ov-badge' title='{BADGE[k][1]}'>{BADGE[k][0]}</span>"
        for k in keys if k in BADGE)


def _delta(now: float, before, window: int, flip: bool = False,
           neutral: bool = False) -> str:
    if before in (None, 0):
        return ""
    ch = (now - before) / abs(before) * 100
    if abs(ch) < 1:
        word, cls = "flat", ""
    else:
        up = ch > 0
        word = f"{abs(ch):,.0f}% {'up' if up else 'down'}"
        if neutral:
            # Spend movement is neutral: higher spend is not automatically
            # good or bad (the pack's own rule).
            cls = ""
        else:
            good = (not up) if flip else up
            cls = " pos" if good else " neg"
    return (f"<span class='ov-delta{cls}'>{word} vs prior "
            f"{window} days</span>")


CARD_KEYS = ("spend", "leads", "cpl", "revenue", "cac", "ncac",
             "aov", "mer")
OPTIONAL_KEYS = ("ltv", "ltv_cac", "ram", "email_opens", "email_clicks")
CARD_NAMES = {"spend": "Media spend", "leads": "Qualified leads",
              "cpl": "Cost per qualified lead",
              "revenue": "Net customer revenue", "cac": "CAC",
              "ncac": "nCAC", "aov": "Average order value", "mer": "MER",
              "ltv": "Observed LTV", "ltv_cac": "LTV / CAC",
              "ram": "Revenue after media",
              "email_opens": "Email opens", "email_clicks": "Email clicks"}

# Round 412 (section 8 round 2a, decisions Oct 18 2026): the Overview in
# Leads mode. The route passes mode, the client's effective measurement mode
# (portal/measurement_mode.py); anything but "leads" is Revenue and renders
# exactly as before. In Leads mode the revenue economics are neither shown
# nor offered; a saved card set that names them is filtered on read, never
# rewritten.
LEADS = "leads"
LEADS_CARD_KEYS = ("spend", "leads", "cpl", "cac", "ncac")
LEADS_OPTIONAL_KEYS = ("email_opens", "email_clicks")


def _leads(mode) -> bool:
    return mode == LEADS


ALSO_REVENUE_LABEL = "Customer revenue"   # round 413: the secondary card in Leads mode


def card_keys(mode: str = "revenue") -> tuple:
    """The (default, optional) card keys a mode shows and offers."""
    if _leads(mode):
        return LEADS_CARD_KEYS, LEADS_OPTIONAL_KEYS
    return CARD_KEYS, OPTIONAL_KEYS


def apply_truth(data: dict, sot: dict | None, mode: str = "revenue") -> dict:
    """Round 159c (docket T1, slice 2): the result card counts the source of
    truth. When the truth resolves to the CRM (Automatic with CRM rows in the
    window, or the CRM pinned) the result and its prior window are the CRM's
    own counts; GA4's count is kept beside it as `ga4_leads`. A pinned CRM
    with no rows leaves the result absent, never GA4's number and never zero.
    A pinned platform has no single deduplicated Overview result yet; keep
    that result unavailable and direct the reader to the individual tabs."""
    try:
        import truth as _truth
    except ImportError:  # pragma: no cover - repo layout
        from portal import truth as _truth
    has_crm = data.get("crm_count") is not None
    tr = _truth.resolve(sot, has_crm)
    if data.get("crm_err") and _truth.saved_choice(sot) in ("auto", "crm"):
        # TR-159C-1: the CRM could not be read, so the truth is unavailable
        # and GA4 is not promoted in its place.
        tr = {"source": "crm", "missing": True,
              "why": f"The CRM could not be read just now ({data['crm_err']})."}
    if _leads(mode):
        # Round 415 (decision Oct 18, 6.5): in Leads mode a CRM with rows for
        # the window is the headline and drives cost per lead whatever the
        # setting; the setting then names the platform count shown beside it
        # (GA4's deduplicated key events, or each ad platform on its own tab,
        # never added across platforms).
        data["platform_src"] = "pixel" if tr["source"] == "pixel" else "ga4"
        if has_crm and tr["source"] != "crm":
            tr = {"source": "crm", "missing": False,
                  "why": "Leads mode: your CRM has rows for the window, so its count leads."}
    data["truth_source"], data["truth_why"] = tr["source"], tr["why"]
    if tr["source"] == "crm":
        data["ga4_leads"], data["ga4_leads_prior"] = data.get("leads"), data.get("leads_prior")
        data["leads"] = data.get("crm_count") if has_crm else None
        data["leads_prior"] = data.get("crm_count_prior")
    elif tr["source"] == "pixel":
        data["ga4_leads"], data["ga4_leads_prior"] = data.get("leads"), data.get("leads_prior")
        data["leads"] = data["leads_prior"] = None
        data["truth_why"] = ("The ad platforms are your selected source of truth. "
                             "Open each platform tab for its own results; a combined platform count "
                             "is unavailable here because attribution can overlap.")
    return data


PLATFORM_LABEL = "Reported by the platforms"


def platform_line(data: dict) -> str:
    """Round 415 (Leads mode, CRM headline): the platform count beside the
    CRM's, as its own smaller line. It follows the source of truth setting:
    GA4's key events (one deduplicated count) by default, or, when the ad
    platforms are the chosen source, a pointer to each platform's tab, since
    leads are never added across platforms. Absent stays absent, never zero."""
    if data.get("platform_src") == "pixel":
        return (f"<span class='ov-plat'>{PLATFORM_LABEL}: each ad platform counts its own on its tab, "
                "never added together</span>")
    g = data.get("ga4_leads")
    ev = html.escape(str(data.get("kpi_event") or ""))
    if g is None:
        why = (f"no recorded {ev} rows in GA4 for this window" if ev
               else "no Analytics key event is set")
        return f"<span class='ov-plat'>{PLATFORM_LABEL}: {why}</span>"
    return (f"<span class='ov-plat'>{PLATFORM_LABEL}: <b>{g:,.0f}</b> &middot; {ev} in GA4, "
            "counted once</span>")


def event_names(data: dict) -> tuple[str, str]:
    """Name the GA4 event actually queried, without claiming tag verification.
    Round 159c: when the CRM is the truth, the CRM's own label names it."""
    if data.get("truth_source") == "crm":
        lbl = str(data.get("crm_label") or "").strip()
        return ((lbl[:1].upper() + lbl[1:]) if lbl else "Results in your CRM", "Cost per CRM result")
    if data.get("truth_source") == "pixel":
        return "Platform results", "Cost per platform result"
    event = str(data.get("kpi_event") or "").strip()
    known = {"purchase": ("Purchases", "Cost per purchase"),
             "qualified_signup": ("Qualified signups", "Cost per qualified signup"),
             "qualified_signups": ("Qualified signups", "Cost per qualified signup"),
             # Round 94: a lead generation account whose event is named
             # qualified_lead fell through to "Configured key events", so the
             # headline card on the most common funnel in the book carried
             # the generic label while the account next to it read correctly.
             "qualified_lead": ("Qualified leads", "Cost per qualified lead"),
             "qualified_leads": ("Qualified leads", "Cost per qualified lead"),
             "lead": ("Leads", "Cost per lead"),
             "generate_lead": ("Leads", "Cost per lead"),
             "sign_up": ("Sign ups", "Cost per sign up"),
             "start_trial": ("Trial starts", "Cost per trial start"),
             "demo_booked": ("Demos booked", "Cost per demo booked"),
             "book_appointment": ("Appointments", "Cost per appointment"),
             "submit_application": ("Applications", "Cost per application"),
             "subscribe": ("Subscriptions", "Cost per subscription")}
    return known.get(event.lower(), (event or "Configured key events", "Cost per key event"))


_SPEND_KEYS = (("meta", "spend_meta", "Meta"), ("gads", "spend_gads", "Google Ads"),
               ("msads", "spend_msads", "Microsoft Ads"))


def _saved(data: dict, recorded=None) -> dict:
    """Review R437-1: the client's saved currency per platform (app.py's
    _rec_o), passed in or carried on the data as `recorded_currencies`."""
    rec = recorded if isinstance(recorded, dict) else data.get("recorded_currencies")
    return rec if isinstance(rec, dict) else {}


def _unread_spend(data: dict, sc: dict, recorded=None) -> list:
    """Round 437 (T415-3): the platforms, by name, whose window spend is
    above zero but whose currency read failed or recorded no code, with no
    currency saved for that platform either, when a second platform also
    spent (so their spend would otherwise be added under a currency it may
    not be in). One platform alone, or an unread platform with no spend,
    changes nothing."""
    rec = _saved(data, recorded)
    spending = [(pid, name) for pid, key, name in _SPEND_KEYS if (data.get(key) or 0) > 0]
    if len(spending) < 2:
        return []
    return [name for pid, name in spending
            if not any(_code(c) for c in (sc.get(pid) or {})) and not _code(rec.get(pid))]


def unread_note(names, together: bool = False) -> str:
    """Round 437: the one line reason an unread currency's spend is not
    added. together: no spending platform's currency was read (R437-4)."""
    who = " and ".join([", ".join(names[:-1]), names[-1]]) if len(names) > 1 else names[0]
    tail = "added together" if together else "added to the others"
    return f"{who} spend has no recorded currency for this window, so it is not {tail}."


def spend_money(data: dict, cur: str, recorded=None) -> dict:
    """Round 132: the currency the window's ad spend is in. {"cur": the one
    code (the rows', else `cur`, the client's recorded currency, else ""),
    "mixed": the codes when the spend is in more than one, "by": each code's
    amount, "delta": whether the prior window shares it}. A data dict with
    no currency read (older callers) keeps `cur`, as before.

    Round 437: a platform that spent with no currency read and none saved
    for it (recorded, else data["recorded_currencies"]) sets "unread" (its
    names), "together" and "lines" ((platform, code or "", amount)), and
    no currency; a saved per platform currency counts as read."""
    sc = data.get("spend_currencies")
    if not isinstance(sc, dict):
        return {"cur": cur, "mixed": [], "by": {}, "delta": True}
    rec = _saved(data, recorded)
    by: dict = {}
    seen: set = set()
    lines: list = []
    for pid, key, name in _SPEND_KEYS:
        # Review R437-3: only real codes count.
        got = {c: a for c, a in (sc.get(pid) or {}).items() if _code(c)}
        if not got and _code(rec.get(pid)) and (data.get(key) or 0) > 0:
            # Review R437-1: the platform's saved currency, as the pulse reads it.
            got = {_code(rec.get(pid)): _f(data.get(key))}
        for code, amount in got.items():
            seen.add(code)
            if amount:
                by[code] = by.get(code, 0.0) + amount
                lines.append((name, code, amount))
    unread = _unread_spend(data, sc, rec)
    if unread:
        # Round 437: a platform's spend in an unread currency is never added
        # to the others under a currency it may not be in.
        lines += [(n, "", _f(data.get(k))) for _p, k, n in _SPEND_KEYS if n in unread]
        return {"cur": "", "mixed": sorted(by), "by": by, "delta": False, "unread": unread,
                "together": not by, "lines": lines}
    now = sorted(by)
    if len(now) > 1:
        return {"cur": "", "mixed": now, "by": by, "delta": False}
    one = now[0] if now else (sorted(seen)[0] if len(seen) == 1 else "")
    return {"cur": one or cur, "mixed": [], "by": by, "delta": len(seen) <= 1}


def _cards(data: dict, cur: str, missing: list | None = None, ncac_url: str = ""):
    """Every card the summary can show, keyed. Live where the inputs
    are recorded, honest Data needed everywhere else -- per key."""
    sm = spend_money(data, cur)
    scur, smixed = sm["cur"], sm["mixed"]
    sunread = sm.get("unread") or []
    missing = missing if missing is not None else []

    def money(v, code=None):
        # 2026-09-14 (Jefe): this printed a dollar sign on every account
        # regardless of the account's own currency, so a non USD client would
        # have been shown their money under the wrong symbol. The symbol now
        # comes from the currency, and the footnote under the card still names
        # the code so the symbol is never ambiguous.
        try:
            from measurement_v2 import money_display
        except ImportError:  # pragma: no cover - repo layout
            from portal.measurement_v2 import money_display
        code = cur if code is None else code
        if not code:
            # Round 132: a currency not recorded is the bare number, never a
            # guessed dollar sign; the summary then says so once.
            missing.append(True)
            return f"{v:,.2f}"
        try:
            shown = money_display(v, code.upper())
        except Exception:  # noqa: BLE001
            shown = ""
        # A currency money_display does not know answers "Currency
        # unavailable". Name the code rather than lose the figure, and never
        # fall back to a dollar sign on money that is not dollars.
        if shown and "unavailable" not in shown.lower():
            return shown
        return f"{html.escape(code.upper())} {v:,.2f}".strip()
    mixed_words = " and ".join([", ".join(smixed[:-1]), smixed[-1]]) if smixed else ""
    not_added = (f"Not added: the ad spend is in {mixed_words}, and money in different currencies is never "
                 "added.")
    if sunread:
        # Round 437: an unread currency is treated as an unverifiable one.
        not_added = unread_note(sunread, sm.get("together", False))

    w = data["window"]
    event_label, cost_label = map(html.escape, event_names(data))
    crm_v, crm_c = data.get("crm_value"), data.get("crm_count")
    crm_pv, crm_pc = data.get("crm_value_prior"), data.get("crm_count_prior")
    crm_lbl = html.escape(str(data.get("crm_label") or "Customer list"))
    out = {}

    # 1. Media spend -- recorded platform sums; movement is NEUTRAL.
    sp = _spend_pids(data)
    if data["spend"] is not None and sunread:
        parts = _spend_parts(data)
        # Review R437-4: every line names its platform.
        shown = [f"{html.escape(n)} {_per_currency({c: a}) if c else f'{a:,.2f}'}" for n, c, a in sm["lines"]]
        out["spend"] = ("ov-blue", CARD_NAMES["spend"],
                        _badges(sp), "<br>".join(shown), "",
                        f"{' + '.join(parts)} &middot; {not_added}{_ms_note(data)}")
    elif data["spend"] is not None and smixed:
        parts = _spend_parts(data)
        out["spend"] = ("ov-blue", CARD_NAMES["spend"],
                        _badges(sp), _per_currency(sm["by"]), "",
                        f"{' + '.join(parts)} &middot; {html.escape(mixed_words)}, each on its own and never added"
                        f"{_ms_note(data)}")
    elif data["spend"] is not None:
        parts = _spend_parts(data)
        out["spend"] = ("ov-blue", CARD_NAMES["spend"],
                        _badges(sp), money(data["spend"], scur),
                        _delta(data["spend"], data["spend_prior"], w,
                               neutral=True) if sm["delta"] else "",
                        f"{' + '.join(parts)} &middot; {html.escape(scur) or 'currency not recorded'}"
                        f"{_ms_note(data)}")
    else:
        out["spend"] = ("ov-blue", CARD_NAMES["spend"],
                        _badges(sp), None, "",
                        "No recorded platform spend in this window.")

    # 2. Qualified leads -- the configured qualified action.
    # Round 159c: or the CRM's own count when the CRM is the truth.
    if data.get("truth_source") == "crm":
        g = data.get("ga4_leads")
        beside = (f" &middot; GA4 counted {g:,.0f} {html.escape(str(data.get('kpi_event') or ''))}"
                  if g is not None and data.get("kpi_event") else "")
        if "platform_src" in data:
            # Round 415 (Leads mode only): the platform count sits beside the
            # CRM's, smaller, on its own line.
            beside = platform_line(data)
        if data["leads"] is not None:
            out["leads"] = ("ov-green", event_label, _badges(("crm",)), f"{data['leads']:,.0f}",
                            _delta(data["leads"], data["leads_prior"], w),
                            f"Your CRM &middot; the source of truth{beside}")
        elif data.get("crm_err"):
            out["leads"] = ("ov-green", event_label, _badges(("crm",)), None, "",
                            f"Your CRM is the source of truth and could not be read just now "
                            f"({html.escape(str(data['crm_err']))}).{beside}")
        else:
            out["leads"] = ("ov-green", event_label, _badges(("crm",)), None, "",
                            f"Your CRM is the source of truth and has no rows in this window: absent, "
                            f"not zero.{beside}")
    elif data.get("truth_source") == "pixel":
        out["leads"] = ("ov-green", event_label, _badges(sp), None, "",
                        html.escape(data["truth_why"]))
    elif data["leads"] is not None:
        out["leads"] = ("ov-green", event_label,
                        _badges(("ga4",)), f"{data['leads']:,.0f}",
                        _delta(data["leads"], data["leads_prior"], w),
                        f"{html.escape(data['kpi_event'])} &middot; "
                        f"GA4 event count")
    elif data["kpi_event"]:
        out["leads"] = ("ov-green", event_label,
                        _badges(("ga4",)), None, "",
                        f"No recorded {html.escape(data['kpi_event'])} "
                        f"rows in this window.")
    else:
        out["leads"] = ("ov-green", event_label,
                        _badges(("ga4",)), None, "",
                        "No Analytics key event is set. With Analytics, choose one "
                        "in Settings; without it, each ad platform's tab shows "
                        "its own results.")

    # 3. Cost per qualified lead -- only when both inputs exist.
    #
    # 2026-09-14 (Jefe): "removing doesn't make sense as more information
    # comes in it will update". The tile stays, so the footnote has to say
    # what is inside the blend right now and what is not, otherwise the
    # number silently changes meaning the day a second platform starts
    # spending. It names the platforms that actually contributed spend in
    # this window, names the event being counted, and says outright when a
    # connected platform contributed nothing.
    if data.get("truth_source") == "pixel":
        out["cpl"] = ("ov-purple", cost_label, _badges(sp), None, "",
                      "Open each platform tab for its own cost per result; no combined denominator is available.")
    elif data["spend"] is not None and (data["leads"] or 0) > 0 and (smixed or sunread):
        out["cpl"] = ("ov-purple", cost_label,
                      _badges(sp + ("crm" if data.get("truth_source") == "crm" else "ga4",)),
                      None, "", not_added)
    elif data["spend"] is not None and (data["leads"] or 0) > 0:
        cpl = data["spend"] / data["leads"]
        p_cpl = (data["spend_prior"] / data["leads_prior"]
                 if data["spend_prior"] and data["leads_prior"] else None)
        # Round 415: Microsoft is never named as absent; most clients have none.
        absent = [n for n, v in (("Meta", data["spend_meta"]),
                                 ("Google Ads", data["spend_gads"]))
                  if v is None]
        inputs = (f"{' + '.join(parts) if parts else 'Recorded'} spend / "
                  + ("your CRM's confirmed count" if data.get("truth_source") == "crm"
                     else f"{html.escape(data['kpi_event'])} in GA4"))
        if absent:
            inputs += (f" &middot; no recorded {' or '.join(absent)} spend "
                       f"in this window")
        inputs += _ms_note(data)
        out["cpl"] = ("ov-purple", cost_label,
                      _badges(sp + ("crm" if data.get("truth_source") == "crm" else "ga4",)),
                      money(cpl, scur),
                      _delta(cpl, p_cpl, w, flip=True) if (p_cpl and sm["delta"]) else "",
                      inputs)
    else:
        out["cpl"] = ("ov-purple", cost_label,
                      _badges(sp + ("crm" if data.get("truth_source") == "crm" else "ga4",)), None, "",
                      "Needs recorded spend and a confirmed count in your CRM."
                      if data.get("truth_source") == "crm" else
                      "Needs recorded spend and the configured GA4 event.")

    # 4. Net customer revenue -- LIVE once the closed-deal import has
    # recorded value in this window (round 18). Counted once, never
    # blended with platform attribution.
    if crm_v is not None:
        out["revenue"] = ("ov-orange", CARD_NAMES["revenue"],
                          _badges(("crm",)), money(crm_v),
                          _delta(crm_v, crm_pv, w),
                          f"{crm_lbl} &middot; counted once, never "
                          f"blended with platform attribution")
    else:
        out["revenue"] = ("ov-orange", CARD_NAMES["revenue"],
                          _badges(("crm",)), None, "",
                          "Import closed deals with revenue (orders "
                          "less refunds). Customer-list revenue is "
                          "counted once, never blended with platform "
                          "attribution.")

    # 5-6. CAC and nCAC stay unavailable until their own inputs exist:
    # the customer list alone carries neither acquisition costs nor
    # new-customer identity.
    out["cac"] = ("ov-blue", CARD_NAMES["cac"],
                  _badges(("meta", "gads", "crm")), None, "",
                  "Needs supplied acquisition costs and new customer "
                  "identity from the customer list.")
    # Round 715 (circles audit Nov 7, rank 10): with the client's segment
    # saved, the card no longer asks for it; it points at Measurement, where
    # nCAC is worked out for the window. The Overview reads nothing more.
    if ncac_url:
        out["ncac"] = ("ov-green", CARD_NAMES["ncac"],
                       _badges(("meta", "gads", "crm")), None, "",
                       "The new customer segment is set. "
                       f"<a href='{html.escape(ncac_url, quote=True)}' data-turbo-frame='_top'>See nCAC on "
                       "Measurement</a>, worked out for this window.")
    else:
        out["ncac"] = ("ov-green", CARD_NAMES["ncac"],
                       _badges(("meta", "gads", "crm")), None, "",
                       "Needs the agreed new customer cost segment and "
                       "eligible new customers.")

    # 7. AOV -- net revenue / imported orders, when both are recorded.
    if crm_v is not None and (crm_c or 0) > 0:
        aov = crm_v / crm_c
        p_aov = (crm_pv / crm_pc if crm_pv and crm_pc else None)
        out["aov"] = ("ov-orange", CARD_NAMES["aov"],
                      _badges(("crm",)), money(aov),
                      _delta(aov, p_aov, w) if p_aov else "",
                      "Net revenue / imported orders")
    else:
        out["aov"] = ("ov-orange", CARD_NAMES["aov"],
                      _badges(("crm",)), None, "",
                      "Net revenue / imported orders. Needs the closed "
                      "deal import.")

    # 8. MER -- always a multiple, never a percentage; and never profit.
    # Round 132: revenue over (or less) spend needs both in one currency.
    other = bool(smixed) or bool(sunread) or bool(cur and scur and scur != cur)
    why_other = (not_added if (smixed or sunread) else
                 f"Not computed: the ad spend is in {html.escape(scur)} and revenue in {html.escape(cur)}, and "
                 "money in different currencies is never combined.")
    if crm_v is not None and (data["spend"] or 0) > 0 and other:
        out["mer"] = ("ov-blue", CARD_NAMES["mer"], _badges(("meta", "gads", "crm")), None, "", why_other)
    elif crm_v is not None and (data["spend"] or 0) > 0:
        mer = crm_v / data["spend"]
        p_mer = (crm_pv / data["spend_prior"]
                 if crm_pv and data["spend_prior"] else None)
        out["mer"] = ("ov-blue", CARD_NAMES["mer"],
                      _badges(("meta", "gads", "crm")),
                      f"{mer:,.2f}&times;",
                      _delta(mer, p_mer, w) if p_mer else "",
                      "Net revenue / connected media spend &middot; a "
                      "multiple, not profit")
    else:
        out["mer"] = ("ov-blue", CARD_NAMES["mer"],
                      _badges(("meta", "gads", "crm")), None, "",
                      "Net revenue / connected media spend, as a "
                      "multiple. Needs the closed deal import.")

    # Optional cards (round 19). Each holds its own v5 contract.
    out["ltv"] = ("ov-purple", CARD_NAMES["ltv"], _badges(("crm",)),
                  None, "",
                  "Observed cohort value through a date, not a "
                  "forecast. Needs the customer cohort import.")
    out["ltv_cac"] = ("ov-purple", CARD_NAMES["ltv_cac"],
                      _badges(("meta", "gads", "crm")), None, "",
                      "Needs acquisition costs assigned by cohort and "
                      "observed LTV; unavailable without both.")
    if crm_v is not None and data["spend"] is not None and other:
        out["ram"] = ("ov-green", CARD_NAMES["ram"], _badges(("meta", "gads", "crm")), None, "", why_other)
    elif crm_v is not None and data["spend"] is not None:
        ram = crm_v - data["spend"]
        p_ram = (crm_pv - data["spend_prior"]
                 if crm_pv is not None and data["spend_prior"] is not None
                 else None)
        out["ram"] = ("ov-green", CARD_NAMES["ram"],
                      _badges(("meta", "gads", "crm")), money(ram),
                      _delta(ram, p_ram, w) if p_ram else "",
                      "Net revenue less connected media spend, "
                      "not profit")
    else:
        out["ram"] = ("ov-green", CARD_NAMES["ram"],
                      _badges(("meta", "gads", "crm")), None, "",
                      "Net revenue less connected media spend. "
                      "Needs the closed deal import. Not profit.")
    for k, nm in (("email_opens", CARD_NAMES["email_opens"]),
                  ("email_clicks", CARD_NAMES["email_clicks"])):
        out[k] = ("ov-purple", nm, "", None, "",
                  "Needs a connected email source of its own; "
                  "platform proxies never stand in.")
    return out


def card_selection(saved, mode: str = "revenue") -> list:
    """The saved card set (1-10, ordered), or the eight defaults. Only
    known keys count; an empty or invalid save falls back whole.

    Round 412: in Leads mode the same pick is read through the Leads keys
    (revenue, AOV, MER, LTV, LTV / CAC and revenue after media drop out);
    nothing left falls back to the Leads defaults. The saved value itself
    is never changed here."""
    if _leads(mode):
        base, opt = card_keys(mode)
        kept = [k for k in card_selection(saved) if k in base or k in opt]
        return kept or list(base)
    if isinstance(saved, list):
        keys = [k for k in saved
                if k in CARD_KEYS or k in OPTIONAL_KEYS]
        # de-dup, keep order
        seen, out = set(), []
        for k in keys:
            if k not in seen:
                seen.add(k)
                out.append(k)
        if 1 <= len(out) <= 10:
            return out
    return list(CARD_KEYS)


def render_summary(data: dict, currency: str, measurement_url: str,
                   saved_cards=None, editor: dict | None = None, follow: dict | None = None,
                   mode: str = "revenue", hide_revenue: bool = False,
                   revenue_source: bool = False, ncac_set: bool = False) -> str:
    """The blended summary grid: live cards where the data is recorded,
    "Data needed" cards that say exactly what is missing everywhere
    else. Round 19: the card set is the client's saved pick of 1-10,
    reorderable, with the honest optional metrics available.

    Round 132 (L06): the goal card carries its follow up when one is on
    record: the drawer's chip and where it stands, or its measured
    observation (before and after, never lift). follow is {"card", "html"};
    when it is not given the installed reader is asked."""
    # Round 132: no guessed currency. An empty one is written as bare
    # numbers, and the summary says so once.
    cur = html.escape(currency or "")
    missing: list = []
    # Round 715: Measurement shows nCAC in Revenue mode only.
    ncac_on = bool(ncac_set and not _leads(mode) and measurement_url)
    cards = _cards(data, cur, missing, ncac_url=(measurement_url or "") if ncac_on else "")
    chosen = card_selection(saved_cards, mode)
    if follow is None and follow_reader is not None:
        try:
            follow = follow_reader(_slug_of(measurement_url), str(data.get("kpi_event") or "")) or None
        except Exception:  # noqa: BLE001 - a follow up is never a reason to fail the summary
            follow = None
    follow = follow if isinstance(follow, dict) else {}

    tiles = ""
    for key in chosen:
        tint, label, badges, value, delta, sub = cards[key]
        extra = (follow.get("html") or "") if follow.get("card") == key else ""
        if value is None:
            tiles += (
                f"<article class='kpi ov-card {tint} ov-needed'>"
                f"<div class='ov-head'><span class='ov-label'>{label}"
                f"</span>{badges}</div>"
                f"<div class='metric ov-muted'>"
                f"{'On Measurement' if key == 'ncac' and ncac_on else 'Data needed'}</div>"
                f"<small>{sub}</small>{extra}</article>")
        else:
            tiles += (
                f"<article class='kpi ov-card {tint}'>"
                f"<div class='ov-head'><span class='ov-label'>{label}"
                f"</span>{badges}</div>"
                f"<div class='metric'>{value}</div>"
                f"{delta}<small>{sub}</small>{extra}</article>")

    custom = ""
    if editor:
        # Choose 1-10 and order them; a select per card, server-side.
        # Position 'Off' drops the card; saved order wins next render.
        pos = {k: i + 1 for i, k in enumerate(chosen)}
        rows = ""
        for key in [k for keys in card_keys(mode) for k in keys]:
            opts = "<option value=''>Off</option>" + "".join(
                f"<option value='{n}'"
                f"{' selected' if pos.get(key) == n else ''}>{n}"
                f"</option>" for n in range(1, 11))
            rows += (f"<div class='gx-strat-row'>"
                     f"<span>{cards[key][1]}</span>"
                     f"<select name='card:{key}'>{opts}</select></div>")
        custom = (
            f"<details class='gx-tables'><summary>Customize metrics"
            f"</summary><form method='post' "
            f"action='{html.escape(editor['action'])}'>"
            f"<input type='hidden' name='t' value='{editor['token']}'>"
            f"<p class='small'>Choose up to 10 cards and their order. "
            f"Optional metrics keep their own requirements: a "
            f"card without its inputs stays Data needed.</p>{rows}"
            f"<button class='btn' type='submit'>Save card set</button>"
            f"</form></details>")

    if _leads(mode):
        # Round 412: the badge line stays; the revenue sentence and the
        # customer data door do not, since no card here reads revenue.
        head = ("<div class='card-head' style='margin-top:6px'><div>"
                "<h2>Blended summary</h2>"
                "<p class='small'>Source badges name the inputs on each card.</p>"
                "</div></div>")
    else:
        head = ("<div class='card-head' style='margin-top:6px'><div>"
                "<h2>Blended summary</h2>"
                "<p class='small'>Source badges name the inputs on each card. "
                "Customer revenue is counted once; platform-attributed revenue "
                "stays in its own section.</p></div>"
                f"<a class='text-btn' href='{html.escape(measurement_url)}'>"
                "Add customer data &#8599;</a></div>")
    return (
        head
        + f"<div class='ov-grid'>{tiles}</div>"
        + (render_also_tracked(cards, data, revenue_source) if _leads(mode) and not hide_revenue else "")
        + (f"<p class='small'>{CURRENCY_NOT_RECORDED}</p>" if missing else "")
        + custom)


def render_also_tracked(cards: dict, data: dict | None = None, revenue_source: bool = False) -> str:
    """Round 413 (decision 6, Oct 18 2026): in Leads mode, customer revenue
    as one secondary card below the grid, only when the revenue card would
    show a live value (the same signal: a recorded value, never Data
    needed). Nothing at all otherwise, never an empty tile. Not part of the
    card chooser. The caller decides the mode and the client's hide setting."""
    _tint, _label, badges, value, delta, sub = cards["revenue"]
    if value is None:
        return ""
    # Review T413-1: a CRM import with no value column stores 0.0 per day, so
    # a zero total is revenue only when a value source is really set up (a
    # mapped value column or Shopify). Any positive total is recorded value.
    raw = (data or {}).get("crm_value")
    if raw is None or (float(raw) <= 0 and not revenue_source):
        return ""
    return ("<section class='ov-also' aria-label='Also tracked'>"
            "<h3 class='ov-also-head'>Also tracked</h3>"
            "<div class='kpi ov-card ov-also-card'>"
            f"<div class='ov-head'><span class='ov-label'>{ALSO_REVENUE_LABEL}</span>{badges}</div>"
            f"<div class='metric'>{value}</div>{delta}<small>{sub}</small></div></section>")


def headline(data: dict, currency: str = "") -> str:
    """The focus headline: only claims the computed values support. Round
    132: money in the spend's own currency (spend_money), never added
    across two."""
    sm = spend_money(data, _code(currency))
    if sm.get("unread") and data["spend"] is not None:
        return (f"<p class='ov-glance-label'>Performance at a glance</p>"
                f"<h2 class='ov-glance'>More signal, source by source.</h2>"
                f"<p class='small'>Connected media spend in this window is not added into one number. "
                f"{unread_note(sm['unread'], sm.get('together', False))}</p>")
    if sm["mixed"] and data["spend"] is not None:
        return (f"<p class='ov-glance-label'>Performance at a glance</p>"
                f"<h2 class='ov-glance'>More signal, source by source.</h2>"
                f"<p class='small'>Connected media spend in this window is {_per_currency(sm['by'], ' and ')}, "
                f"each on its own and never added.</p>")
    unknown = "" if sm["cur"] else f" {CURRENCY_NOT_RECORDED}"
    if (data["leads"] or 0) > 0 and data["spend"] is not None:
        cpl = data["spend"] / data["leads"]
        lead_bit = (f"{data['leads']:,.0f} {html.escape(event_names(data)[0].lower())} "
                    + ("confirmed in your CRM" if data.get("truth_source") == "crm" else "recorded in GA4"))
        if (data.get("truth_source") == "crm" and data.get("platform_src") == "ga4"
                and data.get("ga4_leads") is not None):
            # Round 415 (Leads mode only): the platform count, named after the CRM's.
            lead_bit += f" (the platforms reported {data['ga4_leads']:,.0f})"
        if data["leads_prior"]:
            ch = (data["leads"] - data["leads_prior"]) / data["leads_prior"] * 100
            if abs(ch) >= 1:
                lead_bit += f", {abs(ch):,.0f}% {'more' if ch > 0 else 'fewer'} than the prior period"
        return (f"<p class='ov-glance-label'>Performance at a glance</p>"
                f"<h2 class='ov-glance'>More signal, source by source.</h2>"
                f"<p class='small'>{lead_bit}. {html.escape(event_names(data)[1])} "
                f"is {_money_in(cpl, sm['cur'])} across connected media.{unknown}</p>")
    if data.get("truth_source") == "pixel":
        return ("<p class='ov-glance-label'>Performance at a glance</p>"
                "<h2 class='ov-glance'>Platform results stay with their source.</h2>"
                f"<p class='small'>{html.escape(data['truth_why'])}</p>")
    if data["spend"] is not None:
        return (f"<p class='ov-glance-label'>Performance at a glance</p>"
                f"<h2 class='ov-glance'>The spend is recorded. The result "
                f"needs its event.</h2>"
                f"<p class='small'>{_money_in(data['spend'], sm['cur'])} of connected media "
                f"spend in this window. Choose a reporting key event in Settings.{unknown}</p>")
    return ""


def next_moves(links: dict, mode: str = "revenue") -> str:
    """Three doors into the real working surfaces. Descriptive only --
    no counts are claimed here that this page did not compute.
    Round 412 (review T412-3): Leads mode says results, not value."""
    items = []
    if links.get("meta"):
        items.append(("Creative", "Review the creative signals.",
                      "See which ads need a fresh variation and why.",
                      # Round 523 (circles audit Oct 24, rank 12): no element
                      # carried #creative-review. The creative review is the
                      # gallery frame (id ms-gallery), drawn on the Meta tab's
                      # Creatives area; in Meta's account menu the same area
                      # link lands on /ads/meta/creative, which draws that frame.
                      links["meta"] + "&marea=creatives#ms-gallery", "Inspect the signals"))
    if links.get("pacing"):
        items.append(("Pacing", "Check the campaign allocations.",
                      "Plans, spent and pace bands, at the current "
                      "checkpoint.", links["pacing"], "Review pacing"))
    if links.get("measurement"):
        items.append(("Measurement", ("Review how results are counted." if _leads(mode)
                                      else "Review how value is assigned."),
                      "Channel evidence and the models, before judging "
                      "any channel.", links["measurement"], "Open measurement"))
    if not items:
        return ""
    rows = "".join(
        f"<div class='decision'><div class='decision-head'>"
        f"<span class='ov-cat'>{cat}</span></div>"
        f"<h3>{title}</h3><p>{sub}</p>"
        f"<a class='text-btn' href='{html.escape(href)}'>{cta} &rarr;</a></div>"
        for cat, title, sub, href, cta in items)
    return (f"<section class='card'><div class='card-head'><div>"
            f"<span class='label'>Next moves</span>"
            f"<h2>Worth your attention.</h2></div></div><div class='ov-moves'>{rows}</div></section>")


# ---------------------------------------------------------------- round 17
# Source by source: the v5 expandable platform sections on recorded data.

# Plain text, not entities: these strings are form values and stored
# labels as well as display copy, so they must round-trip a POST.
STRATEGIES = ("Acquisition \u00b7 prospecting",
              "Acquisition \u00b7 re-engagement",
              "Retargeting", "Retention")
_STRAT_COLORS = {STRATEGIES[0]: "#8a6bc5", STRATEGIES[1]: "#c477a5",
                 "Retargeting": "#3ea8b8", "Retention": "#3F83E8",
                 "Unclassified": "#5D6E82"}
_ROLL_DAYS = (3, 7, 14, 30)


def fetch_sources(slug: str, token: str, start, end,
                  project: str, dataset: str, rows_fn, mode: str = "revenue") -> dict:
    """Daily rows (60 days back from the end anchor, for the rolling
    windows), window campaign sums, and the GA4 window read. Absence
    stays None -- a failed or empty read never becomes a zero.

    Round 415 (review T415-1): in Leads mode Microsoft Ads' daily rows and
    currencies are read too (`msads`), so the pulse's media spend matches
    the spend card. Revenue mode reads exactly what it read before."""
    import datetime as dt
    p = f"{project}.{dataset}"
    roll_start = end - dt.timedelta(days=59)
    d0 = min(start, roll_start)

    def prm(s, e):
        return [{"name": "slug", "parameterType": {"type": "STRING"},
                 "parameterValue": {"value": slug}},
                {"name": "s", "parameterType": {"type": "DATE"},
                 "parameterValue": {"value": str(s)}},
                {"name": "e", "parameterType": {"type": "DATE"},
                 "parameterValue": {"value": str(e)}}]

    def daily(table, cols):
        try:
            r = rows_fn(
                f"SELECT date, {cols} FROM `{p}.{table}` "
                f"WHERE client_slug=@slug AND date BETWEEN @s AND @e "
                f"GROUP BY date ORDER BY date", prm(d0, end), token)
        except Exception:  # noqa: BLE001 - absence, never zero
            return None
        if not r:
            return None
        out = {}
        for row in r:
            try:
                d = dt.date.fromisoformat(str(row.get("date"))[:10])
            except (TypeError, ValueError):
                continue
            out[d] = {k: _f(row.get(k)) for k in
                      ("spend", "res", "val", "clicks", "imp")}
        return out or None

    def camps(table, cols):
        try:
            r = rows_fn(
                f"SELECT campaign_name AS n, {cols} FROM `{p}.{table}` "
                f"WHERE client_slug=@slug AND date BETWEEN @s AND @e "
                f"GROUP BY campaign_name ORDER BY 2 DESC LIMIT 200",
                prm(start, end), token)
        except Exception:  # noqa: BLE001
            return None
        if not r:
            return None
        return [{"name": str(row.get("n") or ""),
                 **{k: _f(row.get(k)) for k in
                    ("spend", "res", "val", "clicks")}} for row in r]

    meta_cols = ("SUM(spend) AS spend, SUM(primary_conversions) AS res, "
                 "SUM(purchase_value) AS val, SUM(link_clicks) AS clicks")
    gads_cols = ("SUM(cost) AS spend, SUM(conversions) AS res, "
                 "SUM(conversions_value) AS val, SUM(clicks) AS clicks")

    def ga4():
        try:
            r = rows_fn(
                f"SELECT SUM(sessions) AS s, SUM(engagedSessions) AS g, "
                f"SUM(keyEvents) AS k FROM `{p}.ga4_traffic` "
                f"WHERE client_slug=@slug AND date BETWEEN @s AND @e",
                prm(start, end), token)
            if r and r[0].get("s") is not None:
                return {"sessions": _f(r[0]["s"]),
                        "engaged": _f(r[0].get("g")),
                        "key_events": (_f(r[0]["k"])
                                       if r[0].get("k") is not None
                                       else None)}
        except Exception:  # noqa: BLE001
            pass
        return None

    # Round 132: each platform's currencies over the days its section reads
    # (the rolling windows reach 60 days back), with the window's amount of
    # each; None when that read failed.
    # Round 954 (speed): every read here is independent and fails on its own, so they run at once;
    # the Overview's sources and pulse frames wait for one warehouse round trip, not seven (nine in
    # Leads mode). The answer is built in the same shape and order as before.
    reads = [lambda: daily("meta_campaigns", meta_cols + ", SUM(impressions) AS imp"),
             lambda: camps("meta_campaigns", meta_cols),
             lambda: _currencies(rows_fn, p, "meta", slug, token, d0, end, start, end),
             lambda: daily("gads_campaigns", gads_cols + ", SUM(impressions) AS imp"),
             lambda: camps("gads_campaigns", gads_cols),
             lambda: _currencies(rows_fn, p, "gads", slug, token, d0, end, start, end),
             ga4]
    if _leads(mode):
        reads += [lambda: daily("msads_campaigns", gads_cols + ", SUM(impressions) AS imp"),
                  lambda: _currencies(rows_fn, p, "msads", slug, token, d0, end, start, end)]
    got = _together(*reads)
    out = {"start": start, "end": end,
           "meta": {"daily": got[0], "camps": got[1], "currencies": got[2]},
           "gads": {"daily": got[3], "camps": got[4], "currencies": got[5]},
           "ga4": None}
    if _leads(mode):
        out["msads"] = {"daily": got[7], "currencies": got[8]}
    out["ga4"] = got[6]
    return out


def _win_sum(daily: dict, s, e) -> dict | None:
    """Sum the recorded dailies inside [s, e]. None when NO day in the
    range is recorded -- absence, never zero."""
    rows = [v for d, v in daily.items() if s <= d <= e]
    if not rows:
        return None
    return {k: sum(r[k] for r in rows)
            for k in ("spend", "res", "val", "clicks")}


def _roll_value(t: dict | None, metric: str):
    if t is None:
        return None
    if metric == "cpa":
        return t["spend"] / t["res"] if t["res"] > 0 else None
    if metric == "roas":
        return t["val"] / t["spend"] if t["spend"] > 0 else None
    return t["val"]


def strategy_map(entries) -> dict:
    """{platform: {campaign_name: strategy}} from the saved list. Only
    explicit saved labels count; anything else is Unclassified."""
    out: dict = {}
    for e in entries or []:
        try:
            plat, camp, strat = e["platform"], e["campaign"], e["strategy"]
        except (TypeError, KeyError):
            continue
        if strat in STRATEGIES:
            out.setdefault(plat, {})[camp] = strat
    return out


def _money(v) -> str:
    return f"${v:,.2f}"


def _num(v) -> str:
    return f"{v:,.0f}"


def _sel_form(base: str, hidden: str, extras: dict, name: str,
              label: str, options, value: str) -> str:
    """One select as its own GET form. The OTHER section selects ride
    along as hidden inputs so changing one never resets another."""
    opts = "".join(
        f"<option value='{v}'{' selected' if v == value else ''}>{t}"
        f"</option>" for v, t in options)
    keep = "".join(
        f"<input type='hidden' name='{k}' value='{html.escape(str(v))}'>"
        for k, v in extras.items() if k != name)
    return (f"<form method='get' action='{html.escape(base)}' "
            f"class='rangeform'>{hidden}{keep}"
            f"<div class='ctl-field'><label class='ctl-label' "
            f"for='ctl-{name}'>{label}</label>"
            f"<select id='ctl-{name}' name='{name}' "
            f"onchange='this.form.requestSubmit()'>{opts}</select>"
            f"</div></form>")


def _trend_svg(daily: dict, start, end, color: str, cur: str, money=None) -> str:
    """The window's recorded daily spend as the v5 line chart -- drawn
    from recorded days only, real dates on the axis. Round 132: money(v)
    writes the platform's own currency (USD exactly as before)."""
    money = money or _money
    days = sorted(d for d in daily if start <= d <= end)
    if not days:
        return ""
    vals = [daily[d]["spend"] for d in days]
    mx = max(max(vals), 1.0) * 1.15
    n = len(vals)

    def x(i):
        return 38 + (i * 500 / max(1, n - 1) if n > 1 else 250)

    def y(v):
        return 170 - v / mx * 140

    grid = "".join(
        f"<path d='M38 {y(mx * f):.1f}H538' stroke='var(--border)'/>"
        f"<text x='0' y='{y(mx * f) - 4:.1f}'>{_num(mx * f)}</text>"
        for f in (0, .5, 1))
    pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
    dots = "".join(
        f"<circle cx='{x(i):.1f}' cy='{y(v):.1f}' r='3' fill='{color}'>"
        f"<title>{days[i]}: {money(v)}</title></circle>"
        for i, v in enumerate(vals))
    gid = f"bovg-{color.lstrip('#')}-{days[0].toordinal() % 97}"
    import workspace as _ws
    hover = _ws.chart_hover([{"x": x(i), "y": y(v), "day": _ws.day_label(days[i]), "value": money(v)}
                             for i, v in enumerate(vals)], top=30, bottom=170, color=color, label="Ad spend")
    return (
        f"<svg viewBox='0 0 560 210' role='img'{hover} aria-label='Ad spend by "
        f"day'><defs><linearGradient id='{gid}' x1='0' y1='0' x2='0' "
        f"y2='1'><stop stop-color='{color}' stop-opacity='.28'/>"
        f"<stop offset='1' stop-color='{color}' stop-opacity='0'/>"
        f"</linearGradient></defs>{grid}"
        f"<polygon points='38,170 {pts} 538,170' fill='url(#{gid})'/>"
        f"<polyline points='{pts}' fill='none' stroke='{color}' "
        f"stroke-width='3'/>{dots}"
        f"<text x='38' y='197'>{days[0]:%b %-d}</text>"
        f"<text x='494' y='197'>{days[-1]:%b %-d}</text></svg>")


_ROLL_LABEL = {"cpa": "Cost per qualified result",
               "roas": "Platform ROAS",
               "value": "Attributed purchase value"}


def _platform_section(pid: str, name: str, chip: str, color: str,
                      pdata: dict, sdata: dict, cur: str, wlabel: str,
                      sels: dict, link: str,
                      base: str, hidden: str, strat_of: dict,
                      editor: dict | None, recorded: str = "",
                      mode: str = "revenue") -> str:
    rollsel, stratsel = sels[f"roll_{pid}"], sels[f"strat_{pid}"]
    leads = _leads(mode)
    # Round 412: Leads mode reads results and cost per result only; a saved
    # or linked ROAS or value pick falls back to cost per result.
    roll_label = {"cpa": _ROLL_LABEL["cpa"]} if leads else _ROLL_LABEL
    if rollsel not in roll_label:
        rollsel = "cpa"
    import datetime as dt
    start, end = sdata["start"], sdata["end"]
    daily, camps_rows = pdata.get("daily"), pdata.get("camps")
    # Round 132: this platform's money in the currency its rows recorded,
    # else the client's recorded currency for it, else (older callers with
    # no currency read) the page's; two or more currencies are never added.
    pc = pdata.get("currencies")
    codes = sorted(c for c in (pc or {}) if _code(c))
    pmixed = codes if len(codes) > 1 else []
    if isinstance(pc, dict):
        unit = codes[0] if len(codes) == 1 else ("" if codes else (_code(recorded) or _code(cur)))
    else:
        unit = _code(cur) if cur else ""
    unit_missing = not unit and not pmixed

    def _money(v, _u=unit):  # noqa: F811 - this section's own writer
        return _money_in(v, _u)
    head = (
        f"<details class='card biz-platform' data-biz-platform='{pid}'>"
        f"<summary><span class='biz-platform-title'>"
        f"<span class='biz-source-chips'><span title='{name}'>{chip}"
        f"</span></span><b>{name}</b>"
        f"<small>Platform attribution &middot; {wlabel}</small></span>"
        f"<span class='biz-expand'>Explore &darr;</span></summary>"
        f"<div class='biz-platform-body'>")
    tail = (f"<a class='btn' href='{html.escape(link)}'>Open {name} "
            f"workspace &#8599;</a></div></details>")

    if not daily:
        return (head + f"<p class='muted'>No recorded {name} rows in "
                f"this window.</p>" + tail)

    t = _win_sum(daily, start, end)
    body = ""
    if pmixed:
        words = " and ".join([", ".join(pmixed[:-1]), pmixed[-1]])
        body += ("<div class='biz-platform-kpis'>"
                 f"<div><span>Ad spend, per currency</span><strong>{_per_currency(pc)}</strong></div></div>"
                 f"<p class='scope'>{name}'s ad accounts report in {html.escape(words)}. Money is shown per "
                 + ("currency and never added, so this section draws no total, cost, rolling "
                    if leads else
                    "currency and never added, so this section draws no total, cost, return on spend, rolling ")
                 + "money window or spend trend. Each account's own tab has its figures in its currency.</p>")
        body += _strategy_block(pid, name, camps_rows, stratsel, base,
                                hidden, sels, strat_of, editor, money=None, mode=mode)
        return head + body + tail
    if t:
        cells = [("Ad spend", _money(t["spend"]))]
        if leads:
            cells.append(("Qualified results", _num(t["res"])))
            cells.append(("Cost per result", _money(t["spend"] / t["res"])
                          if t["res"] > 0 else "&mdash;"))
        else:
            cells.append(("Attributed purchase value",
                          _money(t["val"]) if t["val"] > 0 else "&mdash;"))
            cells.append(("Platform ROAS",
                          f"{t['val'] / t['spend']:,.2f}&times;"
                          if t["val"] > 0 and t["spend"] > 0 else "&mdash;"))
        imp = sum(daily[d]["imp"] for d in daily if start <= d <= end)
        cells.append(("CPM", _money(t["spend"] / imp * 1000)
                      if imp > 0 else "&mdash;"))
        body += ("<div class='biz-platform-kpis'>" + "".join(
            f"<div><span>{l}</span><strong>{v}</strong></div>"
            for l, v in cells) + "</div>")
        body += (f"<p class='scope'>{name} reports these results "
                 f"with its own attribution.</p>" if leads else
                 f"<p class='scope'>{name} reports these attributed "
                 f"values. Customer-list revenue in the blended summary "
                 f"is a separate read.</p>")

    # Rolling performance: trailing windows through the end anchor,
    # each against its immediately preceding equal window.
    body += (
        f"<div class='biz-rolling-head'><div><h3>Rolling performance"
        f"</h3><p class='small'>Trailing windows through {end:%b %-d} "
        f"&middot; compared with each preceding equal window</p></div>"
        + _sel_form(base, hidden, sels, f"roll_{pid}", "Rolling metric",
                    [(k, v) for k, v in roll_label.items()], rollsel)
        + "</div><div class='biz-rolling'>")
    tpls = ""
    for days in _ROLL_DAYS:
        c_s, c_e = end - dt.timedelta(days=days - 1), end
        p_s, p_e = (end - dt.timedelta(days=2 * days - 1),
                    end - dt.timedelta(days=days))
        cur_t, pri_t = _win_sum(daily, c_s, c_e), _win_sum(daily, p_s, p_e)
        cv, pv = _roll_value(cur_t, rollsel), _roll_value(pri_t, rollsel)

        def fmt(v):
            return (f"{v:,.2f}&times;" if rollsel == "roas"
                    else _money(v))
        tid = f"bov-roll-{pid}-{days}"
        if cv is None:
            card_val, delta = "<span class='ov-muted'>&mdash;</span>", ""
            why = ("No recorded days in this window." if cur_t is None
                   else "No qualified results recorded in this window."
                   if rollsel == "cpa" else
                   "No recorded spend in this window.")
        else:
            card_val = fmt(cv)
            delta = (_delta(cv, pv, days, flip=(rollsel == "cpa"))
                     if pv not in (None, 0) else "")
            why = ""
        tpls += (
            f"<template id='{tid}'>"
            f"<div class='gx-evidence-row'><span>Source</span>"
            f"<b>{name}</b></div>"
            f"<div class='gx-evidence-row'><span>Metric</span>"
            f"<b>{_ROLL_LABEL[rollsel]}</b></div>"
            f"<div class='gx-evidence-row'><span>Current window "
            f"({c_s} to {c_e})</span>"
            f"<b>{card_val if cv is not None else 'no value'}</b></div>"
            f"<div class='gx-evidence-row'><span>Preceding {days} days "
            f"({p_s} to {p_e})</span>"
            f"<b>{fmt(pv) if pv is not None else 'no value'}</b></div>"
            f"{f'<p>{why}</p>' if why else ''}"
            f"<p class='scope'>Both windows end at the reporting anchor "
            f"or its preceding boundary. These are aggregated ratios, "
            + ("never averages of daily cost per result.</p></template>" if leads else
               "never averages of daily CPA or ROAS.</p></template>"))
        body += (
            f"<button type='button' data-gx-inspect='{tid}' "
            f"data-gx-title='Last {days} days'>"
            f"<span>Last {days} days</span><strong>{card_val}</strong>"
            f"{delta}</button>")
    body += "</div>" + tpls

    # The ad-spend trend with daily values.
    svg = _trend_svg(daily, start, end, color, cur, money=_money)
    if svg:
        wdays = sorted(d for d in daily if start <= d <= end)
        rows = "".join(f"<tr><td>{d}</td><td>{_money(daily[d]['spend'])}"
                       f"</td></tr>" for d in wdays)
        body += (
            f"<section class='card biz-trend'><div class='card-head'>"
            f"<h3>{name} &middot; ad spend</h3>"
            f"<span class='small'>{html.escape(unit) or 'currency not recorded'} &middot; {wlabel}</span></div>"
            f"{svg}<button type='button' class='text-btn' "
            f"data-gx-inspect='bov-trend-{pid}' "
            f"data-gx-title='Platform spend by day'>Explore daily "
            f"values &#8599;</button>"
            f"<template id='bov-trend-{pid}'><table class='tbl'>"
            f"<thead><tr><th>Date</th><th>Ad spend</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></template></section>")

    body += _strategy_block(pid, name, camps_rows, stratsel, base,
                            hidden, sels, strat_of, editor, money=_money, mode=mode)
    if unit_missing and t:
        body += f"<p class='scope'>{CURRENCY_NOT_RECORDED}</p>"
    return head + body + tail


def _strategy_block(pid: str, name: str, camps_rows, stratsel: str,
                    base: str, hidden: str, sels: dict, strat_of: dict,
                    editor: dict | None, money=_money, mode: str = "revenue") -> str:
    """The strategy breakdown: EXPLICIT saved classification only, with
    the Unclassified row carrying everything unlabeled. Round 132:
    money(v) writes the platform's currency; money None (accounts in two
    currencies) leaves every amount and ratio over it not added."""
    _money = money or (lambda v: "Not added")  # noqa: N806
    leads = _leads(mode)
    if leads:
        # Round 412: results only, so no outcome switch to offer.
        stratsel = "res"
    out = (
        f"<div class='biz-strategy'><div class='biz-rolling-head'><div>"
        f"<h3>Strategy breakdown</h3><p class='small'>Explicit saved "
        f"campaign groups &middot; unlabeled campaigns stay "
        f"Unclassified</p></div>"
        + ("" if leads else
           _sel_form(base, hidden, sels, f"strat_{pid}", "Table outcome",
                     [("res", "Qualified results"),
                      ("val", "Attributed purchase value")], stratsel))
        + "</div>")
    if not camps_rows:
        return out + (f"<p class='muted'>No recorded {name} campaigns "
                      f"in this window.</p></div>")

    labels = strat_of.get(pid, {})
    groups: dict = {}
    for r in camps_rows:
        strat = labels.get(r["name"], "Unclassified")
        g = groups.setdefault(strat, {"spend": 0.0, "res": 0.0,
                                      "val": 0.0, "clicks": 0.0,
                                      "camps": []})
        for k in ("spend", "res", "val", "clicks"):
            g[k] += r[k]
        g["camps"].append(r["name"])
    order = [s for s in STRATEGIES if s in groups]
    if "Unclassified" in groups:
        order.append("Unclassified")
    mx = max(g["spend"] for g in groups.values()) or 1.0

    head_val = ("Qualified results" if stratsel == "res"
                else "Purchase value")
    head_ratio = "Cost each" if stratsel == "res" else "Platform ROAS"
    rows, tpls = "", ""
    for i, sname in enumerate(order):
        g = groups[sname]
        color = _STRAT_COLORS.get(sname, "#5D6E82")
        if stratsel == "res":
            val = _num(g["res"])
            ratio = (_money(g["spend"] / g["res"]) if g["res"] > 0
                     else "&mdash;")
        else:
            val = _money(g["val"]) if g["val"] > 0 else "&mdash;"
            ratio = (f"{g['val'] / g['spend']:,.2f}&times;"
                     if g["val"] > 0 and g["spend"] > 0 and money else
                     "Not added" if (g["val"] > 0 and g["spend"] > 0) else "&mdash;")
        shade = .05 + (g["spend"] / mx) * .22
        tid = f"bov-strat-{pid}-{i}"
        clist = "".join(f"<li>{html.escape(c)}</li>"
                        for c in sorted(g["camps"])[:40])
        tpls += (
            f"<template id='{tid}'>"
            f"<div class='gx-evidence-row'><span>Platform</span>"
            f"<b>{name}</b></div>"
            f"<div class='gx-evidence-row'><span>Spend</span>"
            f"<b>{_money(g['spend'])}</b></div>"
            f"<div class='gx-evidence-row'><span>Qualified platform "
            f"results</span><b>{_num(g['res'])}</b></div>"
            + ("" if leads else
               f"<div class='gx-evidence-row'><span>Attributed purchase "
               f"value</span><b>{_money(g['val'])}</b></div>")
            + f"<h3>Campaigns</h3><ul>{clist}</ul>"
            f"<p class='scope'>Saved classification groups campaigns. "
            f"A strategy label never establishes new customer identity."
            f"</p></template>")
        rows += (
            f"<tr><td style='border-left:3px solid {color}'>"
            f"<button type='button' class='text-btn' "
            f"data-gx-inspect='{tid}' data-gx-title='{sname}'>{sname}"
            f"</button></td>"
            f"<td style='background:rgba(63,131,232,{shade:.2f})'>"
            f"{_money(g['spend'])}</td>"
            f"<td>{val}</td><td>{ratio}</td>"
            f"<td>{_num(g['clicks'])}</td></tr>")
    out += (
        f"<table class='tbl'><thead><tr><th>Strategy</th><th>Spend</th>"
        f"<th>{head_val}</th><th>{head_ratio}</th><th>Link clicks</th>"
        f"</tr></thead><tbody>{rows}</tbody></table>{tpls}")
    if not labels:
        out += ("<p class='scope'>No saved campaign classification "
                "yet, so every campaign sits in Unclassified. Classify "
                "campaigns below to break this down.</p>")
    else:
        out += ("<p class='scope'>Saved campaign classifications, with "
                "the Unclassified row carrying anything unlabeled. "
                "These groups never establish new customer identity."
                "</p>")
    if editor:
        opts_of = lambda cur_v: "".join(  # noqa: E731
            f"<option value='{v}'{' selected' if v == cur_v else ''}>"
            f"{t}</option>" for v, t in
            [("", "Unclassified")] + [(s, s) for s in STRATEGIES])
        edit_rows = "".join(
            f"<div class='gx-strat-row'><span>{html.escape(r['name'])}"
            f"</span><select name='strat:{pid}:{html.escape(r['name'], quote=True)}'>"
            f"{opts_of(labels.get(r['name'], ''))}</select></div>"
            for r in camps_rows)
        out += (
            f"<details class='gx-tables'><summary>Classify {name} "
            f"campaigns</summary>"
            f"<form method='post' action='{html.escape(editor['action'])}'>"
            f"<input type='hidden' name='t' value='{editor['token']}'>"
            f"{editor.get('hidden', '')}"
            f"{edit_rows}"
            f"<button class='btn' type='submit'>Save classification"
            f"</button></form></details>")
    return out + "</div>"


def render_sources(sdata: dict, currency: str, links: dict,
                   sels: dict, strategies,
                   base: str, hidden: str, wlabel: str,
                   editor: dict | None, recorded: dict | None = None,
                   mode: str = "revenue") -> str:
    """Source by source: the v5 expandable Meta / Google Ads / GA4
    sections, each on its own recorded reads. Round 132: each platform's
    money in its own accounts' currency (recorded: the client's recorded
    currency per platform, the fallback when the rows record none)."""
    cur = html.escape(currency or "")
    recorded = recorded or {}
    strat_of = strategy_map(strategies)
    out = (
        "<section id='biz-platforms'><div class='biz-heading'><div>"
        "<span class='label'>Source by source</span>"
        "<h2>Go deeper without losing the big picture.</h2></div></div>")
    out += _platform_section(
        "meta", "Meta", "&#8734;", "#3F83E8", sdata["meta"], sdata, cur,
        wlabel, sels, links.get("meta", "#"), base, hidden, strat_of,
        editor, recorded.get("meta", ""), mode=mode)
    out += _platform_section(
        "gads", "Google Ads", "G", "#119c80", sdata["gads"], sdata, cur,
        wlabel, sels, links.get("gads", "#"), base, hidden, strat_of,
        editor, recorded.get("gads", ""), mode=mode)

    g = sdata.get("ga4")
    out += (
        "<details class='card biz-platform' data-biz-platform='ga4'>"
        "<summary><span class='biz-platform-title'>"
        "<span class='biz-source-chips'><span title='GA4'>&#9638;"
        "</span></span><b>Google Analytics</b>"
        f"<small>Site behavior &middot; {wlabel}</small></span>"
        "<span class='biz-expand'>Explore &darr;</span></summary>"
        "<div class='biz-platform-body'>")
    if g:
        er = (f"{g['engaged'] / g['sessions'] * 100:,.0f}%"
              if g["sessions"] > 0 else "&mdash;")
        ke = (_num(g["key_events"]) if g.get("key_events") is not None
              else "&mdash;")
        out += ("<div class='biz-platform-kpis'>" + "".join(
            f"<div><span>{l}</span><strong>{v}</strong></div>" for l, v in
            (("Sessions", _num(g["sessions"])),
             ("Engagement rate", er), ("Key events", ke),
             ("Source", "GA4 property"))) + "</div>")
    else:
        out += ("<p class='muted'>No recorded GA4 traffic in this "
                "window.</p>")
    out += (f"<a class='btn' href='{html.escape(links.get('ga4', '#'))}'>"
            f"Explore channels, locations &amp; funnels &#8599;</a>"
            f"</div></details></section>")
    return out


# ---------------------------------------------------------------- round 18
# The paired customer charts and the performance pulse: recorded daily
# series only, the prior window as an overlay when it is fully recorded.

def fetch_pulse(slug: str, token: str, start, end, kpi_event: str,
                project: str, dataset: str, rows_fn) -> dict:
    """Daily customer-list rows (with their declared coverage) and daily
    qualified-action counts, across the window AND its prior equal
    window so the pulse can overlay them. Absence stays None."""
    import datetime as dt
    p = f"{project}.{dataset}"
    window = (end - start).days + 1
    p_start = start - dt.timedelta(days=window)

    def prm(s, e, extra=None):
        return [{"name": "slug", "parameterType": {"type": "STRING"},
                 "parameterValue": {"value": slug}},
                {"name": "s", "parameterType": {"type": "DATE"},
                 "parameterValue": {"value": str(s)}},
                {"name": "e", "parameterType": {"type": "DATE"},
                 "parameterValue": {"value": str(e)}}] + (extra or [])

    out = {"start": start, "end": end, "window": window,
           "crm": None, "leads_daily": None, "kpi_event": kpi_event}

    def crm():
        try:
            r = rows_fn(
                f"SELECT date, SUM(count) AS c, SUM(value) AS v, "
                f"CAST(MIN(covers_from) AS STRING) AS lo, "
                f"CAST(MAX(covers_to) AS STRING) AS hi, "
                f"ANY_VALUE(label) AS lbl "
                f"FROM `{p}.crm_conversions` "
                f"WHERE client_slug=@slug AND date BETWEEN @s AND @e "
                f"GROUP BY date ORDER BY date", prm(p_start, end), token)
            if r:
                days, los, his, lbl = {}, [], [], ""
                for row in r:
                    try:
                        d = dt.date.fromisoformat(str(row.get("date"))[:10])
                    except (TypeError, ValueError):
                        continue
                    days[d] = {"orders": _f(row.get("c")),
                               "value": _f(row.get("v"))}
                    if row.get("lo"):
                        los.append(str(row["lo"]))
                    if row.get("hi"):
                        his.append(str(row["hi"]))
                    lbl = lbl or str(row.get("lbl") or "").strip()
                if days:
                    return {"days": days,
                            "covers_from": min(los) if los else "",
                            "covers_to": max(his) if his else "",
                            "label": lbl}
        except Exception:  # noqa: BLE001 - absence, never zero
            pass
        return None

    def leads():
        if kpi_event:
            ev = [{"name": "ev", "parameterType": {"type": "STRING"},
                   "parameterValue": {"value": kpi_event}}]
            try:
                r = rows_fn(
                    f"SELECT date, SUM(keyEvents) AS a "
                    f"FROM `{p}.ga4_key_events` "
                    f"WHERE client_slug=@slug AND eventName=@ev "
                    f"AND date BETWEEN @s AND @e GROUP BY date ORDER BY date",
                    prm(p_start, end, ev), token)
                if r:
                    days = {}
                    for row in r:
                        try:
                            d = dt.date.fromisoformat(str(row.get("date"))[:10])
                        except (TypeError, ValueError):
                            continue
                        days[d] = _f(row.get("a"))
                    return days or None
            except Exception:  # noqa: BLE001
                pass
        return None

    # Round 954 (speed): the customer list and the key events are independent reads, so they run at once.
    out["crm"], out["leads_daily"] = _together(crm, leads) if kpi_event else (crm(), None)
    return out


def _crm_series(crm: dict, s, e, key: str):
    """Daily values across [s, e] under the DECLARED coverage: a covered
    day with no row is a real zero, an uncovered day is unknown -- the
    series stops at the coverage edge instead of inventing zeros."""
    import datetime as dt
    try:
        lo = dt.date.fromisoformat(crm["covers_from"][:10])
    except (ValueError, TypeError, KeyError):
        lo = min(crm["days"]) if crm["days"] else None
    try:
        hi = dt.date.fromisoformat(crm["covers_to"][:10])
    except (ValueError, TypeError, KeyError):
        hi = max(crm["days"]) if crm["days"] else None
    if lo is None or hi is None:
        return [], []
    a, b = max(s, lo), min(e, hi)
    if a > b:
        return [], []
    days, vals = [], []
    d = a
    while d <= b:
        days.append(d)
        vals.append(crm["days"].get(d, {}).get(key, 0.0)
                    if d in crm["days"] else 0.0)
        d += dt.timedelta(days=1)
    return days, vals


def _series_svg(days, vals, color: str, fmt, prior=None,
                bars: bool = False, gid: str = "s", label: str = "",
                prior_days=None) -> str:
    """One recorded series as the v5 chart; the prior window rides as a
    dashed overlay when supplied (same length, aligned by position).
    Round 130: the hover layer reads each day, its value and the prior
    window's value for the same position (with its date when known)."""
    if not days:
        return ""
    allv = list(vals) + list(prior or [])
    mx = max(max(allv), 1.0) * 1.15
    n = len(vals)

    def x(i):
        return 38 + (i * 500 / max(1, n - 1) if n > 1 else 250)

    def y(v):
        return 170 - v / mx * 140

    grid = "".join(
        f"<path d='M38 {y(mx * f):.1f}H538' stroke='var(--border)'/>"
        f"<text x='0' y='{y(mx * f) - 4:.1f}'>{_num(mx * f)}</text>"
        for f in (0, .5, 1))
    if bars:
        wpx = max(3.0, min(10.0, 440.0 / n))
        main = "".join(
            f"<rect x='{x(i) - wpx / 2:.1f}' y='{y(v):.1f}' "
            f"width='{wpx:.1f}' height='{170 - y(v):.1f}' rx='2' "
            f"fill='{color}'><title>{days[i]}: {fmt(v)}</title></rect>"
            for i, v in enumerate(vals))
    else:
        pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
        dots = "".join(
            f"<circle cx='{x(i):.1f}' cy='{y(v):.1f}' r='3' "
            f"fill='{color}'><title>{days[i]}: {fmt(v)}</title></circle>"
            for i, v in enumerate(vals))
        main = (f"<polygon points='38,170 {pts} 538,170' "
                f"fill='url(#{gid})'/>"
                f"<polyline points='{pts}' fill='none' stroke='{color}' "
                f"stroke-width='3'/>{dots}")
    overlay = ""
    if prior and len(prior) == n:
        ppts = " ".join(f"{x(i):.1f},{y(v):.1f}"
                        for i, v in enumerate(prior))
        overlay = (f"<polyline points='{ppts}' fill='none' "
                   f"stroke='var(--muted)' stroke-width='2' "
                   f"stroke-dasharray='5 5' opacity='.75'/>")
    import workspace as _ws
    has_prior = bool(prior and len(prior) == n)
    hover = _ws.chart_hover([
        {"x": x(i), "y": y(v), "day": _ws.day_label(days[i]), "value": fmt(v),
         "py": y(prior[i]) if has_prior else None, "prior": fmt(prior[i]) if has_prior else "",
         "prior_day": _ws.day_label(prior_days[i]) if has_prior and prior_days and i < len(prior_days) else ""}
        for i, v in enumerate(vals)], top=30, bottom=170, color=color, label=label)
    return (
        f"<svg viewBox='0 0 560 210' role='img'{hover} aria-label='Daily "
        f"values'><defs><linearGradient id='{gid}' x1='0' y1='0' "
        f"x2='0' y2='1'><stop stop-color='{color}' stop-opacity='.28'/>"
        f"<stop offset='1' stop-color='{color}' stop-opacity='0'/>"
        f"</linearGradient></defs>{grid}{overlay}{main}"
        f"<text x='38' y='197'>{days[0]:%b %-d}</text>"
        f"<text x='494' y='197'>{days[-1]:%b %-d}</text></svg>")


def render_customer_charts(pdata: dict, currency: str,
                           measurement_url: str, mode: str = "revenue") -> str:
    """The v5 paired Customer revenue / Confirmed orders charts, from
    the closed-deal import's own daily rows -- and the preserved state for
    when there is no customer list yet. Round 132: the revenue's currency as
    recorded, never a guessed one. Round 412: none of it in Leads mode."""
    if _leads(mode):
        return ""
    cur = html.escape(currency or "")
    crm = pdata.get("crm")
    start, end = pdata["start"], pdata["end"]
    if not crm:
        return (
            "<div class='biz-paired'><section class='card "
            "biz-unavailable'><div><h3>Customer revenue &amp; confirmed "
            "orders</h3><p>Connect Shopify or import customer orders and closed deals. "
            "Revenue and confirmed orders appear for every day "
            "covered by your customer data; "
            "platform attribution never stands in.</p></div>"
            f"<a class='btn' href='{html.escape(measurement_url)}'>"
            f"Add customer data &#8599;</a></section></div>")
    days_v, vals_v = _crm_series(crm, start, end, "value")
    days_o, vals_o = _crm_series(crm, start, end, "orders")
    if not days_v:
        return (
            "<div class='biz-paired'><section class='card "
            "biz-unavailable'><div><h3>Customer revenue &amp; confirmed "
            "orders</h3><p>The customer list has imports, but none "
            "whose declared coverage reaches this window. Days outside "
            "a declared range stay unknown rather than zero.</p></div>"
            f"<a class='btn' href='{html.escape(measurement_url)}'>"
            f"Add customer data &#8599;</a></section></div>")
    lbl = html.escape(crm.get("label") or "closed-deal import")
    out = "<div class='biz-paired'>"
    for title, days, vals, color, fmt, bars, tid in (
            ("Customer revenue", days_v, vals_v, "#177056", lambda v: _money_in(v, cur),
             False, "bov-cust-rev"),
            ("Confirmed orders", days_o, vals_o, "#3F83E8", _num,
             True, "bov-cust-ord")):
        rows = "".join(f"<tr><td>{d}</td><td>{fmt(v)}</td></tr>"
                       for d, v in zip(days, vals))
        out += (
            f"<section class='card biz-trend'><div class='card-head'>"
            f"<h3>{title}</h3><span class='small'>"
            f"{(cur or 'currency not recorded') if title == 'Customer revenue' else 'Count'} &middot; "
            f"{lbl}</span></div>"
            # Round 741 (review C735-1): the gradient id never shadows the inspector template.
            + _series_svg(days, vals, color, fmt, bars=bars, gid=f"{tid}-g", label=title)
            + f"<button type='button' class='text-btn' "
              f"data-gx-inspect='{tid}' data-gx-title='{title} by day'>"
              f"Explore daily values &#8599;</button>"
              f"<template id='{tid}'><table class='tbl'><thead><tr>"
              f"<th>Date</th><th>{title}</th></tr></thead>"
              f"<tbody>{rows}</tbody></table>"
              f"<p class='scope'>Days the import's declared range "
              f"covers; a covered day with nothing recorded is a real "
              f"zero, an uncovered day is unknown and not shown.</p>"
              f"</template></section>")
    return out + "</div>"


PULSE_METRICS = (("spend", "Media spend"), ("leads", "Qualified leads"),
                 ("orders", "Confirmed orders"),
                 ("revenue", "Customer revenue"))


def render_pulse(sdata: dict, pdata: dict, sel: str, base: str,
                 hidden: str, extras: dict, currency: str, recorded: dict | None = None,
                 mode: str = "revenue") -> str:
    """The performance pulse: one recorded daily metric at a time, the
    prior equal window as a dashed overlay when its days are recorded.
    Tabs only offer metrics that have recorded rows. Round 132: media spend
    is drawn in the currency the platforms' rows recorded (recorded: the
    client's recorded currency per platform, else the page's); Meta and
    Google Ads in different currencies are never added, so the spend line
    is then not drawn."""
    import datetime as dt
    cur = html.escape(currency or "")
    recorded = recorded or {}
    s_codes, s_read = set(), False
    # Round 415: Microsoft Ads is in sdata only in Leads mode.
    pids = ("meta", "gads", "msads") if "msads" in sdata else ("meta", "gads")

    # Round 437 (T415-3): a platform that spent in the window with no currency
    # read (and none saved for it) is never added to another's spend.
    def _wspend(pid):
        dly = (sdata.get(pid) or {}).get("daily") or {}
        return sum(_f((v or {}).get("spend")) for d, v in dly.items() if pdata["start"] <= d <= pdata["end"])
    for pid in pids:
        pc = (sdata.get(pid) or {}).get("currencies")
        if isinstance(pc, dict) and (sdata.get(pid) or {}).get("daily"):
            s_read = True
            got = {c for c in pc if _code(c)}
            s_codes |= got or ({_code(recorded.get(pid))} - {""})
        elif pc is None and _code(recorded.get(pid)) and _wspend(pid) > 0:
            # Review R437-1: a failed read with a saved currency counts as
            # that currency, as the cards count it.
            s_read = True
            s_codes.add(_code(recorded.get(pid)))
    if s_read:
        s_cur = next(iter(s_codes)) if len(s_codes) == 1 else ""
    else:
        s_cur = _code(cur)
    s_mixed = sorted(s_codes) if len(s_codes) > 1 else []
    spending = [pid for pid in pids if _wspend(pid) > 0]
    s_unread = []
    if len(spending) > 1:
        for pid in spending:
            pc = (sdata.get(pid) or {}).get("currencies")
            if not ({c for c in (pc or {}) if _code(c)} or _code(recorded.get(pid))):
                s_unread.append(BADGE[pid][1])

    def s_money(v):
        return _money_in(v, s_cur)
    start, end = pdata["start"], pdata["end"]
    window = pdata["window"]
    p_start, p_end = (start - dt.timedelta(days=window),
                      start - dt.timedelta(days=1))

    def spend_day(d):
        v, seen = 0.0, False
        for pid in pids:
            daily = (sdata.get(pid) or {}).get("daily")
            if daily and d in daily:
                v += daily[d]["spend"]
                seen = True
        return v if seen else None

    series = {}
    md = [(sdata.get(p) or {}).get("daily") for p in pids]
    if any(md) and not s_mixed and not s_unread:
        days = [start + dt.timedelta(days=i) for i in range(window)]
        vals = [spend_day(d) for d in days]
        keep = [(d, v) for d, v in zip(days, vals) if v is not None]
        if keep:
            pv = [spend_day(p_start + dt.timedelta(days=i))
                  for i in range(window)]
            series["spend"] = ([d for d, _ in keep],
                               [v for _, v in keep],
                               pv if all(v is not None for v in pv)
                               and len(keep) == window else None,
                               s_money, "#3F83E8", False, s_cur or "currency not recorded",
                               [p_start + dt.timedelta(days=i) for i in range(window)])
    ld = pdata.get("leads_daily")
    if ld:
        # An event table emits rows only for days the event fired, so
        # inside a window that HAS rows, a missing day is a real zero.
        # A window with no rows at all stays unknown -- no overlay.
        cur_has = any(start <= d <= end for d in ld)
        pri_has = any(p_start <= d <= p_end for d in ld)
        if cur_has:
            days = [start + dt.timedelta(days=i) for i in range(window)]
            pv = ([ld.get(p_start + dt.timedelta(days=i), 0.0)
                   for i in range(window)] if pri_has else None)
            series["leads"] = (days, [ld.get(d, 0.0) for d in days],
                               pv, _num, "#177056", False, "Count",
                               [p_start + dt.timedelta(days=i) for i in range(window)])
    # Round 412: Leads mode draws no confirmed orders and no customer revenue.
    crm = None if _leads(mode) else pdata.get("crm")
    if crm:
        for key, mk, color, fmt, unit in (
                ("orders", "orders", "#8a6bc5", _num, "Count"),
                ("revenue", "value", "#177056", lambda v: _money_in(v, cur), cur or "currency not recorded")):
            days, vals = _crm_series(crm, start, end, mk)
            if days:
                pdays, pvals = _crm_series(crm, p_start, p_end, mk)
                series[key] = (days, vals,
                               pvals if len(pvals) == len(days) else None,
                               fmt, color, key == "orders", unit, pdays)
    if not series:
        return ""
    if sel not in series:
        sel = next(iter(series))
    who = "The ad platforms" if "msads" in sdata else "Meta and Google Ads"
    mixed_note = (f" Media spend is not drawn: {who} report in {html.escape(' and '.join(s_mixed))}, "
                  "and a day's spend in different currencies is not one number." if s_mixed else "")
    if s_unread:
        mixed_note = f" Media spend is not drawn: {unread_note(s_unread, len(s_unread) == len(spending))}"
    unknown_note = (f" {CURRENCY_NOT_RECORDED}" if sel == "spend" and not s_cur else "")
    metrics = tuple((key, html.escape(event_names(pdata)[0]) if key == "leads" else label)
                    for key, label in PULSE_METRICS)
    tabs = "".join(
        (f"<span class='tabpill active'>{label}</span>" if key == sel
         else f"<form method='get' action='{html.escape(base)}' "
              f"class='pulse-tab'>{hidden}"
              + "".join(f"<input type='hidden' name='{k}' "
                        f"value='{html.escape(str(v))}'>"
                        for k, v in extras.items() if k != "pulse")
              + f"<button class='tabpill' name='pulse' value='{key}'>"
                f"{label}</button></form>")
        for key, label in metrics if key in series)
    days, vals, prior, fmt, color, bars, unit, pdays = series[sel]
    label = dict(metrics)[sel]
    rows = "".join(f"<tr><td>{d}</td><td>{fmt(v)}</td></tr>"
                   for d, v in zip(days, vals))
    note = ("Dashed line: the preceding equal window, day by day."
            if prior else
            "No fully recorded preceding window to overlay.") + mixed_note + unknown_note
    return (
        f"<section class='card biz-trend biz-pulse'><div "
        f"class='card-head'><div><h3>Performance pulse</h3>"
        f"<p class='small'>{note}</p></div>"
        f"<div class='pulse-tabs'>{tabs}</div></div>"
        + _series_svg(days, vals, color, fmt, prior=prior, bars=bars,
                      gid=f"bov-pulse-{sel}", label=html.unescape(label), prior_days=pdays)
        + f"<button type='button' class='text-btn' "
          f"data-gx-inspect='bov-pulse-t' data-gx-title='{label} by "
          f"day'>Explore daily values &#8599;</button>"
          f"<template id='bov-pulse-t'><table class='tbl'><thead><tr>"
          f"<th>Date</th><th>{label} ({unit})</th></tr></thead>"
          f"<tbody>{rows}</tbody></table></template></section>")


# ---------------------------------------------------------------- round 23
def render_outcome_banner(import_url: str, mode: str = "revenue", connections_url: str = "") -> str:
    """The v5 business-outcome banner, shown while the customer list is
    missing: leads are the start, closed deals complete the view. Three
    labeled stages and the doors -- descriptive only, no invented
    numbers, and it leaves the page once real customer rows exist.
    Round 412: never in Leads mode, where customer value is not the goal.
    Round 523 (circles audit Oct 24, rank 12): the door used to point at
    Measurement, but the import of closed deals lives on client settings
    (CRM import, /admin/<slug>#crm). `import_url` is that page, given only
    to a person who may open it; without it the door is Connections."""
    if _leads(mode):
        return ""
    stages = (("Tracked activity", "ov-stage-blue"),
              ("Orders or closed deals", "ov-stage-green"),
              ("Customer value", "ov-stage-purple"))
    strip = "".join(
        f"<div class='ov-stage {cls}'><span>{label}</span></div>"
        for label, cls in stages)
    if import_url:
        door = (f"<a class='btn' href='{html.escape(import_url)}'>"
                f"Import closed deals &#8599;</a>")
        how = "import"
    else:
        door = (f"<a class='btn' href='{html.escape(connections_url)}'>"
                f"Open connections &#8599;</a>") if connections_url else ""
        how = "ask an admin to import"
    return (
        f"<section class='card bov-outcome'>"
        f"<span class='label'>The business outcome</span>"
        f"<h2>Connect your activity.<br>See the customer value.</h2>"
        f"<p class='small'>Keep marketing activity and confirmed "
        f"customer revenue side by side. Customer revenue is counted "
        f"once and never blended with platform attribution.</p>"
        f"<div class='ov-stages'>{strip}</div>"
        + door
        + f"<p class='scope'>Connect Shopify on Connections, or {how} "
        f"closed deals in client settings, and every day the source "
        f"covers becomes a real number here.</p></section>")


# ---------------------------------------------------------------- round 416
# Section 8 round 3 (decisions Oct 18 2026, 6.4): leads by type on the
# Overview, Leads mode only. A lead is a call, a form fill, a booked
# appointment, a contact action or a Meta message conversation; direction
# requests and website clicks are engagement, not leads. Each platform's own
# count stands in its own column and is never added across platforms.
LEAD_TYPES = (("calls", "Calls"), ("forms", "Forms"), ("bookings", "Bookings"),
              ("contact", "Contact"), ("messages", "Messages"))
# Google Ads conversion action categories, and Microsoft's goal categories in
# the same words (src/extract.py _upper: "SignUp" reads SIGN_UP).
# Review T416-1: Microsoft's phone goal category is InboundCall (INBOUND_CALL).
SEARCH_LEAD_TYPE = {"PHONE_CALL_LEAD": "calls", "INBOUND_CALL": "calls",
                    "SUBMIT_LEAD_FORM": "forms", "REQUEST_QUOTE": "forms",
                    "BOOK_APPOINTMENT": "bookings", "CONTACT": "contact"}
SEARCH_ENGAGEMENT = {"GET_DIRECTIONS": "Direction requests", "OUTBOUND_CLICK": "Website clicks"}
# Review T416-2: later lead stages repeat leads already counted, and sign ups
# are not on the list of lead types; they are named, never added.
SEARCH_NOT_COUNTED = {"QUALIFIED_LEAD": "Qualified leads", "CONVERTED_LEAD": "Converted leads",
                      "IMPORTED_LEAD": "Imported leads", "SIGNUP": "Sign ups", "SIGN_UP": "Sign ups"}
# Meta: the lead family counted the way src/transform.py counts it (the first
# of these present), and message conversations started.
META_LEAD_KEYS = ("lead", "offsite_conversion.fb_pixel_lead", "onsite_conversion.lead_grouped")
META_MESSAGES = "onsite_conversion.messaging_conversation_started_7d"
LEAD_PLATFORMS = (("gads", "Google Ads"), ("msads", "Microsoft Ads"), ("meta", "Meta"))


# Round 533 (CallRail round B; Jefe, Oct 24 2026): CallRail's own column. The
# lead rule is callrail_api.LEAD_SQL (is_lead in SQL). Review R533-3: the read
# is inbound calls only; grouped, at most CALLRAIL_GROUPS groups in a stable
# order (most calls first, review R533-4), and a read that hit the cap says so.
CALLRAIL_COL = ("callrail", "CallRail")
CALLRAIL_GROUPS = 5000
CALLRAIL_TOP = 8
CALL_SOURCES = ("platform", "callrail")


def _callrail_lead_sql() -> str:
    try:
        from src import callrail_api as _cr
    except ImportError:  # pragma: no cover - repo layout
        import callrail_api as _cr
    return _cr.LEAD_SQL


def callrail_tags(raw) -> list:
    """The tags of a callrail_calls row (JSON text list). Bad JSON, a value
    that is not a list, and items that are not text are ignored."""
    try:
        got = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return []
    if not isinstance(got, list):
        return []
    out = []
    for t in got:
        if isinstance(t, str) and t.strip() and t.strip() not in out:
            out.append(t.strip())
    return out


def fetch_lead_types(slug: str, token: str, start, end, project: str, dataset: str, rows_fn,
                     callrail: bool = False) -> dict:
    """{"gads" | "msads" | "meta": {"leads": {type: count}, "engagement":
    {label: count}} or None when that read failed}. A platform with no rows
    in the window has empty dicts: nothing recorded, never a zero. The three
    reads are independent and run together.

    Round 533: with callrail=True (the caller checked the client reads a
    CallRail company), a fourth read in the same pool fills "callrail" with
    CallRail's own calls, leads (its lead rule), sources, lead statuses and
    tags. Without it, nothing is read from callrail_calls."""
    import contextvars
    from concurrent.futures import ThreadPoolExecutor
    p = f"{project}.{dataset}"
    prm = [{"name": "slug", "parameterType": {"type": "STRING"}, "parameterValue": {"value": slug}},
           {"name": "s", "parameterType": {"type": "DATE"}, "parameterValue": {"value": str(start)}},
           {"name": "e", "parameterType": {"type": "DATE"}, "parameterValue": {"value": str(end)}}]

    def search(table):
        rows = rows_fn(f"SELECT UPPER(IFNULL(conversion_action_category, '')) AS cat, SUM(conversions) AS c "
                       f"FROM `{p}.{table}` WHERE client_slug=@slug AND date BETWEEN @s AND @e GROUP BY cat",
                       prm, token)
        out = {"leads": {}, "engagement": {}, "stages": {}}
        for r in rows or []:
            cat, c = str((r or {}).get("cat") or ""), (r or {}).get("c")
            if c is None:
                continue
            if cat in SEARCH_LEAD_TYPE:
                k = SEARCH_LEAD_TYPE[cat]
                out["leads"][k] = out["leads"].get(k, 0.0) + _f(c)
            elif cat in SEARCH_ENGAGEMENT:
                k = SEARCH_ENGAGEMENT[cat]
                out["engagement"][k] = out["engagement"].get(k, 0.0) + _f(c)
            elif cat in SEARCH_NOT_COUNTED:
                k = SEARCH_NOT_COUNTED[cat]
                out["stages"][k] = out["stages"].get(k, 0.0) + _f(c)
        return out

    def meta():
        keys = ", ".join(f"'{k}'" for k in META_LEAD_KEYS + (META_MESSAGES,))   # constants, never input
        rows = rows_fn(f"SELECT action_type AS t, SUM(actions) AS c FROM `{p}.meta_actions` "
                       f"WHERE client_slug=@slug AND date BETWEEN @s AND @e AND action_type IN ({keys}) "
                       f"GROUP BY t", prm, token)
        got = {str((r or {}).get("t") or ""): _f(r.get("c")) for r in rows or [] if (r or {}).get("c") is not None}
        out = {"leads": {}, "engagement": {}, "stages": {}}
        # Review T416-4: the first key present, as transform._pick reads it.
        lead = next((got[k] for k in META_LEAD_KEYS if k in got), None)
        if lead:
            out["leads"]["forms"] = lead
        if got.get(META_MESSAGES):
            out["leads"]["messages"] = got[META_MESSAGES]
        return out

    def calls():
        rows = rows_fn(f"SELECT source, lead_status, tags, COUNT(*) AS calls, "
                       f"COUNTIF({_callrail_lead_sql()}) AS leads "      # a constant, never input
                       f"FROM `{p}.callrail_calls` WHERE client_slug=@slug AND date BETWEEN @s AND @e "
                       f"AND direction = 'inbound' "                         # leads: inbound only, a constant
                       f"GROUP BY source, lead_status, tags "
                       f"ORDER BY calls DESC, source, lead_status, tags LIMIT {CALLRAIL_GROUPS}", prm, token)
        out = {"leads": {}, "engagement": {}, "stages": {}, "by_source": {}, "status": {}, "tags": {},
               "calls": 0}
        n_rows, total, leads = 0, 0, 0
        for r in rows or []:
            n_rows += 1
            r = r if isinstance(r, dict) else {}
            n, ld = int(_f(r.get("calls"))), int(_f(r.get("leads")))
            if n <= 0:
                continue
            total += n
            leads += max(0, min(ld, n))
            src = str(r.get("source") or "").strip()
            st = str(r.get("lead_status") or "").strip()
            out["by_source"][src] = out["by_source"].get(src, 0) + n
            out["status"][st] = out["status"].get(st, 0) + n
            for t in callrail_tags(r.get("tags")):
                out["tags"][t] = out["tags"].get(t, 0) + n
        out["calls"] = total
        if leads > 0:
            out["leads"]["calls"] = leads
        if n_rows >= CALLRAIL_GROUPS:
            out["capped"] = True
        return out

    def safe(fn, *a):
        try:
            return fn(*a)
        except Exception:  # noqa: BLE001 - a failed read is unavailable, never zero
            return None

    jobs = [("gads", (search, "gads_conversion_actions")), ("msads", (search, "msads_conversion_actions")),
            ("meta", (meta,))]
    if callrail is True:
        jobs.append(("callrail", (calls,)))
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futs = {pid: pool.submit(contextvars.copy_context().run, safe, *job) for pid, job in jobs}
    return {pid: f.result() for pid, f in futs.items()}


def _and(names: list) -> str:
    """"A", "A and B", "A, B and C"."""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


# Round 533: CallRail's own status values in CallRail's own screen words
# (the same words as the report dataset, portal/report_catalog.py).
CALLRAIL_STATUS_WORDS = {"good_lead": "Good lead", "not_a_lead": "Not a lead",
                         "previously_marked_good_lead": "Previously marked good lead"}


def _status_words(counts) -> dict:
    out = {}
    for k, v in (counts or {}).items() if isinstance(counts, dict) else ():
        w = CALLRAIL_STATUS_WORDS.get(k, k)
        out[w] = out.get(w, 0) + v
    return out


def _top(counts: dict, empty: str) -> str:
    """CallRail's own labels, escaped, most calls first, at most CALLRAIL_TOP."""
    items = sorted(((str(k), int(v)) for k, v in (counts or {}).items() if v), key=lambda kv: (-kv[1], kv[0]))
    got = [f"{html.escape(k or empty)} {_num(v)}" for k, v in items[:CALLRAIL_TOP]]
    more = len(items) - CALLRAIL_TOP
    return " &middot; ".join(got) + (f" and {more} more" if more > 0 else "")


def _callrail_foot(lt: dict, in_table: bool, named: dict) -> str:
    """Round 533: CallRail's footnote under Leads by type. Its calls by
    source, then its own lead statuses and tags, and the lead rule in words.
    Nothing here is added to another column."""
    if "callrail" not in lt:
        return ""
    d = lt.get("callrail")
    if d is None:
        return "<p class='ov-foot'>CallRail could not be read just now.</p>" if in_table else ""
    out = ""
    for pid, name in LEAD_PLATFORMS:
        if pid in named:
            out += (f"<p class='ov-foot'>Call source is CallRail, so {html.escape(name)}' {_num(named[pid])} calls "
                    "are named here and not counted.</p>")
    calls = int(d.get("calls") or 0)
    if calls <= 0:
        return out + "<p class='ov-foot'>CallRail recorded no inbound calls for this window.</p>"
    out += (f"<p class='ov-foot'>CallRail: {_num(calls)} inbound call{'s' if calls != 1 else ''} in this "
            "window. "
            f"Calls by source: {_top(d.get('by_source'), 'No source')}.</p>"
            f"<p class='ov-foot'>CallRail's lead status: {_top(_status_words(d.get('status')), 'Not marked')}.")
    if d.get("tags"):
        out += f" CallRail's tags: {_top(d.get('tags'), '')}."
    out += ("</p><p class='ov-foot'>CallRail's column counts answered inbound calls of 60 seconds or more that "
            "CallRail does not mark not a lead. It is never added to another column, and calls CallRail credits "
            "to an ad platform are never added to that platform.</p>")
    if d.get("capped"):
        out += (f"<p class='ov-foot'>CallRail's read stopped at {_num(CALLRAIL_GROUPS)} groups, so its counts "
                "may be short.</p>")
    return out


def render_lead_types(lt: dict | None, truth_source: str = "", call_source: str = "platform") -> str:
    """The Leads by type card. Columns are the platforms that answered with
    rows (or failed, said plainly); each column is that platform's own count
    and is never added to another. A type a platform did not record is a
    dash, never a zero.

    Round 533: CallRail is its own column when the read ran. With the
    client's call source set to CallRail and CallRail's read answered with at
    least one inbound call, Google Ads' and Microsoft Ads' own calls are
    named, not counted; otherwise they stay counted."""
    lt = lt if isinstance(lt, dict) else {}
    all_cols = LEAD_PLATFORMS + (CALLRAIL_COL,)

    def answered(pid):
        d = lt.get(pid) or {}
        return any(d.get(k) for k in ("leads", "engagement", "stages")) or (pid == "callrail" and d.get("calls"))
    cols = [(pid, name) for pid, name in all_cols
            if (pid in lt and lt[pid] is None)            # failed: said in its column
            or answered(pid)]
    cr = lt.get("callrail")
    named = {}
    if call_source == "callrail" and isinstance(cr, dict) and int(cr.get("calls") or 0) > 0:
        for pid in ("gads", "msads"):
            v = ((lt.get(pid) or {}).get("leads") or {}).get("calls")
            if v is not None:
                named[pid] = v
    head = ("<section class='card bov-leadtypes'><div class='card-head'><div><h3>Leads by type</h3>"
            "<p class='small'>Calls, forms, bookings, contact actions and message conversations, as each "
            "platform counts them. A lead one platform credits may also be credited by another, so the "
            "columns are never added.</p></div></div>")
    def notes(cols_):
        out = ""
        for key, lead_in in (("engagement", "Engagement, not leads: "),
                             ("stages", "Lead stages and sign ups, named and never added again: ")):
            got = [f"{html.escape(k)} {_num(v)} ({html.escape(n)})"
                   for pid, n in cols_ for k, v in sorted(((lt.get(pid) or {}).get(key) or {}).items())]
            if got:
                out += f"<p class='ov-foot'>{lead_in}" + " &middot; ".join(got) + ".</p>"
        return out

    if not any((lt.get(pid) or {}).get("leads") for pid, _n in all_cols):
        failed = [name for pid, name in all_cols if pid in lt and lt[pid] is None]
        answered_ = [name for pid, name in all_cols if pid in lt and lt[pid] is not None]
        if failed:
            # Review T416-3: a read that failed is said first, never as "nothing recorded".
            msg = (f"{_and(failed)} could not be read just now"
                   + (f"; {_and(answered_)} recorded no leads by type for this window." if answered_ else "."))
        else:
            msg = "No leads by type are recorded for this window."
        return (head + f"<p class='ov-empty'>{msg}</p>"
                + notes([(p, n) for p, n in LEAD_PLATFORMS if lt.get(p)])
                + _callrail_foot(lt, False, {}) + "</section>")

    def cell(pid, key):
        d = lt.get(pid)
        if d is None:
            return "<td class='muted'>Not read</td>"
        if key == "calls" and pid in named:
            return "<td class='muted'>Not counted</td>"
        v = (d.get("leads") or {}).get(key)
        return f"<td>{_num(v)}</td>" if v is not None else "<td class='muted'>&ndash;</td>"

    def counted(pid):
        return {k: v for k, v in ((lt[pid].get("leads") or {}).items()) if not (k == "calls" and pid in named)}
    th = "".join(f"<th>{html.escape(n)}</th>" for _p, n in cols)
    body = ""
    for key, label in LEAD_TYPES:
        if not any(((lt.get(pid) or {}).get("leads") or {}).get(key) is not None for pid, _n in cols):
            continue
        body += f"<tr><td>{label}</td>" + "".join(cell(pid, key) for pid, _n in cols) + "</tr>"
    tot = "".join(
        "<td class='muted'>Not read</td>" if lt.get(pid) is None
        else f"<td><b>{_num(sum(counted(pid).values()))}</b></td>"
        if counted(pid) else "<td class='muted'>&ndash;</td>"
        for pid, _n in cols)
    body += f"<tr><td><b>Leads on this platform</b></td>{tot}</tr>"
    foot = notes([(p, n) for p, n in cols if p != "callrail"]) + _callrail_foot(lt, True, named)
    src = {"crm": "your CRM", "ga4": "GA4", "pixel": "each platform's own tab"}.get(truth_source, "")
    note = (f"<p class='ov-foot'>The lead count in the summary comes from {src}; this table shows how the "
            "platforms split their own counts. &ndash; means none recorded.</p>") if src else (
            "<p class='ov-foot'>&ndash; means none recorded.</p>")
    return (head + f"<div class='ov-tablewrap' tabindex='0' role='region' aria-label='Leads by type'><table class='tbl'><thead><tr><th>Type</th>{th}</tr></thead>"
            f"<tbody>{body}</tbody></table></div>{foot}{note}</section>")
