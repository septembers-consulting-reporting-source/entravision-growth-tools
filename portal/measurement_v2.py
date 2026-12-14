"""Measurement report contracts with explicit money units and source coverage.

The existing spend tables do not publish completed window receipts. Their rows
remain useful recorded subtotals, but cannot unlock a full business MER or CAC.
Nothing here changes attribution credit, platform conversions or fatigue rules.
"""
from __future__ import annotations

import datetime as dt
import re as _re
from decimal import Decimal, InvalidOperation

try:
    import channelmap
except ImportError:
    from portal import channelmap

# Exact supported units from collector.ledger.CURRENCIES; tested for parity.
MINOR_SCALES = {"USD": 2, "CAD": 2, "EUR": 2, "GBP": 2, "MXN": 2, "AUD": 2, "JPY": 0}
PLATFORMS = {"meta": ("Meta Ads", "meta_campaigns", "spend", "currency", "meta_ads"),
             "gads": ("Google Ads", "gads_campaigns", "cost", "customer_currency_code", "google_ads")}


def _day(value):
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    return dt.date.fromisoformat(str(value)[:10])


def _number(value):
    if value is None:
        raise ValueError("Missing numeric value")
    value = Decimal(str(value))
    if not value.is_finite():
        raise ValueError("Non-finite numeric value")
    return value


def money(value, currency, *, minor=False, per_customer=False):
    """No currency guessing, FX conversion or implicit /100 for JPY."""
    if currency not in MINOR_SCALES:
        return "Currency unavailable"
    amount = _number(value)
    if minor:
        amount /= Decimal(10) ** MINOR_SCALES[currency]
    # Average JPY revenue can contain fractional yen; retain two decimals
    # for a ratio, while an actual amount follows the ledger's scale.
    places = max(2, MINOR_SCALES[currency]) if per_customer else MINOR_SCALES[currency]
    return f"{currency} {amount:,.{places}f}"


# 2026-09-14 (Jefe): "Google shows USD spend it should not." A board full of
# "USD 10,115.59" reads like a ledger export, not a dashboard. money() above
# stays exactly as it is, because a receipt and a billing figure should carry
# the code. This is the on screen form: the currency's own symbol, and a
# distinct symbol wherever a bare dollar sign would be ambiguous, so a
# Canadian account never renders as if it were American. A currency we have no
# symbol for keeps its code rather than being guessed at, which is the rule
# money() was written to protect.
DISPLAY_SYMBOLS = {"USD": "$", "CAD": "CA$", "EUR": "\u20ac", "GBP": "\u00a3",
                   "MXN": "MX$", "AUD": "A$", "JPY": "\u00a5"}


def money_display(value, currency, *, places=None):
    """Money as a reader sees it. Use money() for receipts and billing."""
    currency = (currency or "").upper()
    if currency not in MINOR_SCALES:
        return "Currency unavailable"
    amount = _number(value)
    if places is None:
        places = MINOR_SCALES[currency]
    symbol = DISPLAY_SYMBOLS.get(currency)
    if not symbol:
        return f"{currency} {amount:,.{places}f}"
    return f"{symbol}{amount:,.{places}f}"


def confirmed_from_rows(rows, start, end):
    """Respect the union of declared import intervals, including zero days.

    A zero conversion day may have no row. A declaration on a row outside
    the selected window still certifies that day; disjoint uploads never
    become one fictitious continuous range. These are aggregate imports,
    so channel and person breakdowns are intentionally unavailable.
    """
    start, end = _day(start), _day(end)
    if start > end:
        raise ValueError("Invalid date range")
    expected = (end - start).days + 1
    covered, labels, total, latest = set(), set(), Decimal(0), ""
    seen = False
    for row in rows:
        day = _day(row["d"])
        lo, hi = row.get("lo"), row.get("hi")
        overlaps = False
        if lo and hi:
            lo, hi = _day(lo), _day(hi)
            if lo > hi:
                raise ValueError("Invalid CRM coverage declaration")
            a, z = max(start, lo), min(end, hi)
            overlaps = a <= z
            if overlaps:
                covered.update(a + dt.timedelta(days=i) for i in range((z - a).days + 1))
        if start <= day <= end:
            seen = True
            n = _number(row["n"])
            if n < 0 or n != n.to_integral_value():
                raise ValueError("Confirmed counts must be nonnegative whole records")
            total += n
            # A day with a row is evidence of a recorded count; without a
            # declared range it does not prove completeness, even that day.
        if overlaps or start <= day <= end:
            label = str(row.get("label") or "").strip()
            labels.add(label)
            latest = max(latest, str(row.get("imported_at") or ""))
    if len(labels) > 1:
        return {"status": "unavailable", "total": None, "detail": "Overlapping CRM imports have different outcome definitions. Choose one definition before combining them.", "covered_days": len(covered), "expected_days": expected}
    status = "complete" if len(covered) == expected else "partial" if seen or covered else "unavailable"
    return {"status": status, "total": int(total) if seen or covered else None,
            "label": next(iter(labels), ""), "covered_days": len(covered), "expected_days": expected,
            "imported_at": latest, "channel_status": "unavailable", "source": "crm_conversions",
            "detail": f"Client aggregate import; {len(covered)}/{expected} days declared covered. No person or channel allocation is inferred."}


def fetch_confirmed(slug, token, start, end, dashboard):
    try:
        rows = dashboard._rows(
            f"SELECT CAST(date AS STRING) AS d, count AS n, label, CAST(covers_from AS STRING) AS lo, "
            f"CAST(covers_to AS STRING) AS hi, CAST(imported_at AS STRING) AS imported_at "
            f"FROM `{dashboard.GCP_PROJECT}.{dashboard.BQ_DATASET}.crm_conversions` "
            "WHERE client_slug=@slug AND (date BETWEEN @start AND @end OR (covers_from<=@end AND covers_to>=@start))",
            [dashboard._p("slug", slug), dashboard._p("start", start, "DATE"), dashboard._p("end", end, "DATE")], token)
        return confirmed_from_rows(rows, start, end)
    except Exception as exc:  # one missing table must not blank other evidence
        return {"status": "unavailable", "total": None,
                "detail": f"Client confirmation read unavailable ({type(exc).__name__})."}


# Round 952: independent reads at once. Round 956: the one helper in read_together.py.
try:
    from read_together import together as _together
except ImportError:  # pragma: no cover - repo layout
    from portal.read_together import together as _together


def fetch_spend(slug, token, start, end, connected, dashboard):
    """Read expected platforms independently, preserving missing and failures."""
    # Round 952 (speed): each connected platform's read is independent and fails on its own, so they
    # run at once; the order of the sources is still the platforms' order.
    def read(key, label, table, amount, currency, channel):
        try:
            rows = dashboard._rows(
                f"SELECT {currency} AS currency, SUM({amount}) AS amount, COUNT(*) AS n, "
                f"COUNT({amount}) AS valued_rows, COUNT(DISTINCT date) AS days "
                f"FROM `{dashboard.GCP_PROJECT}.{dashboard.BQ_DATASET}.{table}` "
                "WHERE client_slug=@slug AND date BETWEEN @start AND @end GROUP BY currency",
                [dashboard._p("slug", slug), dashboard._p("start", start, "DATE"), dashboard._p("end", end, "DATE")], token)
            if not rows:
                return {"id": key, "label": label, "status": "unavailable", "detail": "No report rows. Zero delivery has not been confirmed."}, []
            pending = []
            for row in rows:
                value = _number(row.get("amount"))
                if int(row.get("n") or 0) != int(row.get("valued_rows") or 0) or value < 0:
                    raise ValueError("Incomplete spend values")
                pending.append({"platform": key, "channel": channel, "currency": str(row.get("currency") or "UNKNOWN").upper(),
                                "amount": str(value), "rows": int(row["n"]), "days": int(row.get("days") or 0)})
            return {"id": key, "label": label, "status": "recorded", "detail": f"The platform's own campaign rows for the window ({sum(r['days'] for r in pending)} campaign days read)."}, pending
        except Exception as exc:
            return {"id": key, "label": label, "status": "unavailable", "detail": f"Spend read unavailable ({type(exc).__name__})."}, []

    asked = [(key, spec) for key, spec in PLATFORMS.items() if connected.get(key)]
    answers = dict(zip([key for key, _ in asked], _together(*[
        (lambda key=key, spec=spec: read(key, *spec)) for key, spec in asked])))
    sources, amounts = [], []
    for key, (label, *_rest) in PLATFORMS.items():
        if key not in answers:
            sources.append({"id": key, "label": label, "status": "not_connected", "detail": "Not connected in this workspace."})
            continue
        source, pending = answers[key]
        amounts.extend(pending)
        sources.append(source)
    answered = [s for s in sources if s["status"] == "recorded"]
    expected = [s for s in sources if s["status"] != "not_connected"]
    status = "recorded" if answered and len(answered) == len(expected) else "partial" if answered else "unavailable"
    return {"status": status, "amounts": amounts, "sources": sources,
            "detail": "Spend is each connected platform's own campaign rows for the window." if status == "recorded" else
                      "Spend is the platforms that answered; a connected platform that did not answer is named and its spend is not in any ratio."}


# Round 685: the client's own new customer cost segment, named by campaign
# name parts on chosen platforms. Stored on the client document as
# ncac_segment = {"platforms": [...], "campaigns": [...]}; an empty campaigns
# list or no field means not set.
SEGMENT_MAX_CAMPAIGNS = 50
SEGMENT_MAX_LEN = 120


class SegmentError(ValueError):
    pass


def validate_segment(payload):
    """Strict server side check. Returns {"platforms", "campaigns"}; an empty
    campaigns list is a cleared segment and keeps no platforms."""
    if not isinstance(payload, dict):
        raise SegmentError("The new customer segment could not be read.")
    platforms, campaigns = payload.get("platforms"), payload.get("campaigns")
    if platforms is None:
        platforms = []
    if campaigns is None:
        campaigns = []
    if not isinstance(platforms, list) or not isinstance(campaigns, list):
        raise SegmentError("The new customer segment could not be read.")
    if any(not isinstance(p, str) or p not in PLATFORMS for p in platforms):
        raise SegmentError("Choose Meta Ads, Google Ads or both.")
    if len(campaigns) > SEGMENT_MAX_CAMPAIGNS:
        raise SegmentError(f"Name at most {SEGMENT_MAX_CAMPAIGNS} campaign name parts.")
    cleaned, seen = [], set()
    for item in campaigns:
        if not isinstance(item, str):
            raise SegmentError("Each campaign name part must be text.")
        item = item.strip()
        if not item:
            raise SegmentError("Leave out blank campaign name parts.")
        if len(item) > SEGMENT_MAX_LEN:
            raise SegmentError(f"Keep each campaign name part to {SEGMENT_MAX_LEN} characters or fewer.")
        if any(ord(c) < 32 or ord(c) == 127 for c in item):
            raise SegmentError("Campaign name parts cannot contain control characters.")
        if item.lower() not in seen:
            seen.add(item.lower())
            cleaned.append(item)
    if not cleaned:
        return {"platforms": [], "campaigns": []}
    chosen = [k for k in PLATFORMS if k in set(platforms)]
    if not chosen:
        raise SegmentError("Choose the platforms these campaigns run on.")
    return {"platforms": chosen, "campaigns": cleaned}


def segment_of(doc):
    """The client's saved segment, or None when it is not set or unreadable."""
    raw = (doc or {}).get("ncac_segment") if isinstance(doc, dict) else None
    if not isinstance(raw, dict):
        return None
    try:
        seg = validate_segment({"platforms": raw.get("platforms"), "campaigns": raw.get("campaigns")})
    except SegmentError:
        return None
    return seg if seg["campaigns"] else None


class SegmentConflict(RuntimeError):
    pass


def segment_revision(doc):
    """Round 688: the saved segment's revision; 0 when none was saved yet
    (round 685 saves carried none) or the stored value is not a count."""
    raw = (doc or {}).get("ncac_segment") if isinstance(doc, dict) else None
    rev = raw.get("revision", 0) if isinstance(raw, dict) else 0
    return rev if isinstance(rev, int) and not isinstance(rev, bool) and rev >= 0 else 0


# Firestore's refusals of a conditional write, matched by name so the check
# holds where the client library is not importable.
_SEGMENT_STALE = {"FailedPrecondition", "Conflict", "NotFound", "Aborted"}


def save_segment(store, slug, segment, *, expected_revision, actor):
    """Round 688: save a validated segment only when the form was drawn from
    the revision stored now, and only when the document did not change
    between this read and the write (the goal form's own two checks)."""
    if not actor or "@" not in str(actor):
        raise SegmentError("Sign in to save the new customer segment.")
    seg = validate_segment(segment)
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
        raise SegmentError("Reload the client settings before saving.")
    client = store.db()
    ref = client.collection(store.COLLECTION).document(slug)
    snap = ref.get(timeout=5.0, retry=None)
    if not snap.exists:
        raise SegmentError("This client does not exist.")
    if segment_revision(snap.to_dict() or {}) != expected_revision or not snap.update_time:
        raise SegmentConflict("The new customer segment changed since this page loaded. "
                              "Your draft is preserved; reload and reconcile before saving.")
    result = dict(seg, revision=expected_revision + 1, updated_by=str(actor).lower(),
                  updated_at=dt.datetime.now(dt.timezone.utc).isoformat())
    try:
        ref.update({"ncac_segment": result}, option=client.write_option(last_update_time=snap.update_time),
                   timeout=5.0, retry=None)
    except Exception as exc:  # noqa: BLE001 - only a refused precondition is a conflict
        if type(exc).__name__ in _SEGMENT_STALE:
            raise SegmentConflict("The client changed during this save. Your draft is preserved; reload before saving.") from exc
        raise
    return result


def fetch_segment_spend(slug, token, start, end, connected, dashboard, segment):
    """Spend on the client's named new customer campaigns, read like
    fetch_spend: per platform, per currency, parameters only. The name parts
    are an ARRAY<STRING> parameter and never part of the SQL text."""
    fragments = list((segment or {}).get("campaigns") or [])
    chosen = set((segment or {}).get("platforms") or [])

    # Round 952 (speed): like fetch_spend, the chosen platforms' reads run at once (the nCAC frame
    # waits for one round trip); the sources keep the platforms' order.
    def read(key, label, table, amount, currency, channel):
        try:
            rows = dashboard._rows(
                f"SELECT {currency} AS currency, SUM({amount}) AS amount, COUNT(*) AS n, "
                f"COUNT({amount}) AS valued_rows, COUNT(DISTINCT date) AS days "
                f"FROM `{dashboard.GCP_PROJECT}.{dashboard.BQ_DATASET}.{table}` "
                "WHERE client_slug=@slug AND date BETWEEN @start AND @end "
                "AND EXISTS (SELECT 1 FROM UNNEST(@fragments) AS f "
                "WHERE STRPOS(LOWER(campaign_name), LOWER(f)) > 0) GROUP BY currency",  # review R685-2: a plain substring; % and _ are literal
                [dashboard._p("slug", slug), dashboard._p("start", start, "DATE"), dashboard._p("end", end, "DATE"),
                 dashboard._parr("fragments", fragments)], token)
            if not rows:
                return {"id": key, "label": label, "status": "unavailable",
                        "detail": "No report rows for the named campaigns. Zero delivery has not been confirmed."}, []
            pending = []
            for row in rows:
                value = _number(row.get("amount"))
                if int(row.get("n") or 0) != int(row.get("valued_rows") or 0) or value < 0:
                    raise ValueError("Incomplete spend values")
                pending.append({"platform": key, "channel": channel, "currency": str(row.get("currency") or "UNKNOWN").upper(),
                                "amount": str(value), "rows": int(row["n"]), "days": int(row.get("days") or 0)})
            return {"id": key, "label": label, "status": "recorded",
                    "detail": f"Campaign rows matching the named campaigns ({sum(r['days'] for r in pending)} campaign days read)."}, pending
        except Exception as exc:
            return {"id": key, "label": label, "status": "unavailable", "detail": f"Spend read unavailable ({type(exc).__name__})."}, []

    asked = [(key, spec) for key, spec in PLATFORMS.items() if key in chosen and connected.get(key)]
    answers = dict(zip([key for key, _ in asked], _together(*[
        (lambda key=key, spec=spec: read(key, *spec)) for key, spec in asked])))
    sources, amounts = [], []
    for key, (label, *_rest) in PLATFORMS.items():
        if key not in chosen:
            continue
        if key not in answers:
            sources.append({"id": key, "label": label, "status": "not_connected", "detail": "Not connected in this workspace."})
            continue
        source, pending = answers[key]
        amounts.extend(pending)
        sources.append(source)
    answered = [s for s in sources if s["status"] == "recorded"]
    # Review R685-1: the client chose these platforms, so one that is not connected
    # leaves the segment partial; it is never silently left out.
    status = "recorded" if answered and len(answered) == len(sources) else "partial" if answered else "unavailable"
    return {"status": status, "amounts": amounts, "sources": sources}


def _ncac_metric(segment, segment_spend, converted, outcomes, totals, ledger_status, target, reporting, n):
    """Round 685: nCAC from the client's named new customer cost segment."""
    unset = ("Needs the agreed new customer cost segment and eligible new customers. "
             + ("First recorded payers are counted (" + f"{n(totals.get('new_customers', [])):,}" + " in this window) but a targeting label or first payment rank never establishes which spend acquired them; supply the cost segment to compute this."
                if outcomes.get("new_customer_cohort") and totals.get("new_customers") else
                "Neither the cost segment nor eligible new customers are recorded.")
             + " Name the new customer segment in this client's reporting settings, under New customer segment.")
    item = {"id": "ncac", "label": "nCAC", "value": "Unavailable", "status": "unavailable", "detail": unset}
    if not segment:
        return item
    answered_ids = {s.get("id") for s in ((segment_spend or {}).get("sources") or []) if s.get("status") == "recorded"}
    chosen_ids = set(segment.get("platforms") or [])
    # Review R685-1: once spend is read, the scope names only the platforms that answered.
    labels = [PLATFORMS[k][0] for k in PLATFORMS if k in (chosen_ids & answered_ids or chosen_ids)]
    names = " and ".join(sorted(labels))
    parts = len(segment.get("campaigns") or [])
    scope = f"{parts:,} name part{'s' if parts != 1 else ''} on {names}"
    seg = segment_spend or {"status": "unavailable", "amounts": [], "sources": []}
    sources = seg.get("sources") or []
    missing = [s.get("label", s.get("id")) for s in sources if s.get("status") == "unavailable"]
    unconnected = [s.get("label", s.get("id")) for s in sources if s.get("status") == "not_connected"]
    cohort = outcomes.get("new_customer_cohort")
    customers = n(totals.get("new_customers", [])) if cohort else None
    if seg.get("status") not in ("recorded", "partial"):
        why = (", ".join(missing) + " did not answer for the campaigns you named" if missing else
               ", ".join(unconnected) + " is not connected in this workspace" if unconnected else
               "the spend on the campaigns you named was not read")
        item["detail"] = f"The new customer segment is set ({scope}) but {why}, so nCAC is not shown."
        return item
    if not customers:
        item["detail"] = (f"The new customer segment is set ({scope}) but "
                          + ("there are no first recorded payers in this window, so there is nothing to divide by."
                             if cohort else
                             # Review R685 note 5: a failed ledger read is said as one, not as a version gap.
                             "the client's ledger could not be read for this window, so first recorded payers are not counted."
                             if ledger_status != "recorded" else
                             "the independent first payment cohort is not available from the ledger yet."))
        return item
    money_ = converted(seg.get("amounts") or [], field="amount", minor=False)
    days = sum(int(r.get("days") or 0) for r in seg.get("amounts") or [])   # as fetch_spend counts campaign days
    if money_["total"] is None:
        item["detail"] = (f"The new customer segment is set ({scope}) but its spend could not be converted to "
                          f"{target}. " + money_["detail"])
        return item
    cohort_status = str((cohort or {}).get("status") or ledger_status)
    recorded = seg.get("status") == "recorded" and money_["status"] == "recorded" and cohort_status in ("recorded", "complete")
    detail = (f"Recorded spend on the campaigns you named as the new customer segment ({scope}, {days:,} campaign "
              f"day{'s' if days != 1 else ''}) / {customers:,} first recorded payer{'s' if customers != 1 else ''} in this window.")
    if missing:
        detail += " " + ", ".join(missing) + " did not answer, so its spend is not included."
    if unconnected:
        detail += " " + ", ".join(unconnected) + " is not connected in this workspace, so its spend is not included."
    if money_["detail"]:
        detail += " " + money_["detail"]
    detail += " A campaign name match says which spend you set aside for new customers; it does not prove that spend acquired them."
    item.update(value=reporting.format_money(money_["total"] / Decimal(customers), target),
                status="recorded" if recorded else "partial", detail=detail, source_money=money_["source_money"])
    return item


def _money_rows(rows, *, field="minor", denominator=None):
    parts = []
    for row in sorted(rows, key=lambda r: str(r.get("currency") or "")):
        divisor = _number(row.get(denominator) or 0) if denominator else Decimal(1)
        if divisor > 0:
            parts.append(money(_number(row.get(field) or 0) / divisor, row.get("currency"), minor=True, per_customer=bool(denominator)))
    return " · ".join(parts) or "Unavailable"


def _spend_total(rows):
    totals = {}
    for row in rows:
        currency = row["currency"]
        totals[currency] = totals.get(currency, Decimal(0)) + _number(row["amount"])
    return " · ".join(money(value, currency) for currency, value in sorted(totals.items())) or "Unavailable"


def _reporting():
    try:
        import client_reporting
    except ImportError:
        from portal import client_reporting
    return client_reporting


GOALS = {
    "imported_results": (None, "Confirmed outcomes", "Client aggregate import; no person or channel allocation is inferred."),
    "confirmed_lead": ("confirmed_people", "Confirmed leads", "Client-confirmed lead records in the selected confirmation window."),
    "signup": ("signup", "Signups", "Identified first party signup observations, one stored signup per lead. These are not verified customers or all browser event instances."),
    "application": ("applications", "Applications", "Distinct client system application records confirmed in this window."),
    "approval": ("approvals", "Approvals", "First approved decision per application in this window, even if its latest decision changes."),
    "qualified_call": ("qualified_calls", "Qualified calls", "Client-system calls qualified in this window. Phone link clicks do not count."),
    "purchase": ("orders", "Purchases", "Eligible orders placed in this window, including zero value and fully refunded orders. This is not a unique customer count."),
    "new_customer": ("new_customers", "First recorded paying customers", "Known people with a first recorded paid order in the selected payment window. Earlier history may be missing; this does not verify a customer is new to the business."),
    "revenue": ("orders", "Net revenue", "Current net revenue after recorded refunds for eligible orders placed in the selected window."),
}


def _converted_money(rows, settings, *, field="minor", minor=True, available=False, start=None, end=None):
    """Convert complete recorded amounts only; retain every source currency."""
    reporting = _reporting()
    target = settings.get("currency") or "USD"
    sources, missing, converted = [], [], Decimal(0)
    has_value = False
    for row in rows:
        currency = str(row.get("currency") or "UNKNOWN").upper()
        try:
            value = _number(row.get(field))
            if minor:
                if currency not in MINOR_SCALES:
                    raise ValueError("Unknown minor unit scale")
                value /= Decimal(10) ** MINOR_SCALES[currency]
        except (ValueError, InvalidOperation):
            missing.append(currency)
            sources.append({"currency": currency, "amount": None, "recorded_value": row.get(field), "minor": minor})
            continue
        sources.append({"currency": currency, "amount": str(value)})
        result = reporting.convert(value, currency, settings, start=start, end=end)
        if result is None:
            missing.append(currency)
        else:
            converted += result
            has_value = True
    if not rows and available:
        has_value = True
    complete_value = has_value and not missing
    value = reporting.format_money(converted, target) if has_value else "Unavailable"
    if missing and has_value:
        value += " + unconverted"
    details = []
    if missing:
        details.append("No valid conversion rate or amount for " + ", ".join(sorted(set(missing))) + "; blended ratios using these amounts are unavailable.")
    if any(r["currency"] != target and r.get("amount") is not None for r in sources):
        details.append("Recorded source amounts: " + " · ".join(reporting.format_money(r["amount"], r["currency"]) for r in sources if r.get("amount") is not None) + ". Converted amounts are a reporting view; source amounts are unchanged.")
    return {"value": value, "total": converted if complete_value else None,
            "status": "recorded" if complete_value else "partial" if has_value else "unavailable", "detail": " ".join(details),
            "source_money": sources, "unconverted_currencies": sorted(set(missing))}


def _ledger_absence(state: str) -> str:
    """Say which failure this is, in the words an operator can act on.

    `state` is the caller's own read of the collector call, carrying the HTTP
    code it got back. Three different failures used to share one sentence --
    the collector was never reached, it answered an error, or it answered an
    older payload -- so an operator could not tell a misconfigured URL from a
    stale deploy from a broken query without reading Cloud Run logs.

    The code is MATCHED, not searched for as a substring: 503 and 500 both
    contain a 5, and reading them as the same failure would send somebody to
    the wrong place. Anything unrecognised is repeated verbatim rather than
    smoothed into a generic line, because an unrecognised state is still more
    information than none.
    """
    state = str(state or "").strip()
    if not state:
        return ("The aggregate ledger endpoint was not read on this request, "
                "so nothing is claimed about the client's own records.")
    found = _re.search(r"answered (\d{3})", state)
    code = int(found.group(1)) if found else 0
    if state == 'collector_not_configured':
        return ("This portal has no collector URL configured "
                "(SEPT_COLLECTOR_URL is empty), so the ledger was never "
                "asked. A deploy sets it from the running collector service.")
    if code == 502:
        return ("The collector could not be reached from this portal "
                f"({state}). The service may be down, or the portal may be "
                f"pointed at a URL that no longer exists.")
    if code == 404:
        return ("The collector has no outcomes endpoint at this URL (404), "
                "which means the deployed collector is older than this "
                "portal. Redeploy it with scripts/deploy_collector.sh.")
    if code in (401, 403):
        return (f"The collector refused this portal's identity ({code}). "
                "The portal's service account needs invoker access on the "
                "collector service.")
    if 500 <= code < 600:
        return (f"The collector failed while reading the client's records "
                f"({code}). Nothing is claimed about the ledger; the "
                f"collector's own logs carry the reason.")
    if code:
        return (f"The collector answered {code}, which this page does not "
                f"know how to read, so nothing is claimed about the ledger.")
    if "not the current one" in state:
        return ("The collector answered, but with an older outcomes payload "
                "than this page reads. Redeploy the collector so the two "
                "match; nothing is claimed from a shape that is not the "
                "current one.")
    return f"The aggregate ledger endpoint is unavailable: {state}."


def goal_gap(channel, pipeline, revenue, spend):
    """Round 137 (L44): one channel's goal gap. won_rate is won over
    decided (None under nothing decided). Money metrics are eligible only
    when the channel's revenue is recorded, never on partial or missing
    revenue: missing revenue is not zero revenue."""
    won = decided = None
    if pipeline is not None:
        won, decided = int(pipeline.get("won") or 0), int(pipeline.get("decided") or 0)
    rstate = str((revenue or {}).get("status") or "unavailable")
    total = (revenue or {}).get("total")
    eligible = rstate == "recorded" and total is not None
    state = ("no_outcomes" if won is None else "no_wins" if not won else
             "money_eligible" if eligible else "won_without_revenue")
    return {"channel": channel, "won": won, "decided": decided,
            "won_rate": (won / decided) if decided else None,
            "revenue": total if eligible else None, "revenue_state": rstate,
            "spend": spend, "money_eligible": eligible, "state": state,
            "numerator": "won", "denominator": "won plus lost",
            "lineage": {"won": "the client's stage records (pipeline)", "revenue": "the ledger's paid orders"}}


def build_pipeline(outcomes, cfg):
    """The client's own stages, counted, with a close rate and no money.

    Round 97 (Jefe): "the crm should be dynamic so it does not just rely on
    monetary value if clients do not want to attach that, so like salesforce
    close won, lost, etc."

    Three states this has to keep apart, because collapsing any two of them
    is how a report lies:

      no pipeline configured   the client has not named their stages yet.
                               Not zero, not a failure, simply not set up.
      configured, read failed  the query did not answer. Every stage is
                               UNKNOWN, and nothing is reported as empty.
      configured, read fine    every stage the client named gets a number,
                               and a stage with no records gets 0, because
                               "nobody was marked not interested" is a real
                               finding and has to look different from "we
                               cannot see that stage".
    """
    pipeline_cfg = (cfg or {}).get("pipeline") or {}
    stages_cfg = pipeline_cfg.get("stages") or []
    if not stages_cfg:
        return {"status": "unconfigured", "stages": [], "close_rate": None,
                "detail": "No outcome stages are set up for this client, so "
                          "nothing is counted as won or lost. Stages are named "
                          "by the client, in their own words."}
    block = (outcomes or {}).get("pipeline") or {}
    if block.get("status") != "recorded":
        return {"status": "unavailable", "stages": [], "close_rate": None,
                "label": pipeline_cfg.get("label") or "Pipeline",
                "detail": block.get("detail") or "The stage counts were not read."}
    try:
        totals = _store().pipeline_totals(block.get("counts") or {}, pipeline_cfg,
                                          block.get("conflicted") or 0)
    except (ValueError, TypeError, AttributeError) as exc:
        return {'status':'unavailable','stages':[],'close_rate':None,
                'detail':f'Pipeline configuration or counts are invalid: {exc}'}
    return {"status": "recorded", "label": pipeline_cfg.get("label") or "Pipeline",
            "stages": totals["stages"], "won": totals["won"], "lost": totals["lost"],
            "open": totals["open"], "decided": totals["decided"],
            "conflicted": totals["conflicted"],
            'unmapped': totals['unmapped'], 'unmapped_total': totals['unmapped_total'],
            "total": totals["total"], "close_rate": totals["close_rate"],
            "detail": block.get("detail") or ""}


# Round 421 (section 8 round 6, decisions Oct 18 2026 section 6): the
# Measurement tab for a client whose measurement mode is Leads. The report is
# built exactly as for Revenue; this view only leaves out what a Leads client
# does not read (net revenue, MER, order value, revenue per customer, nCAC,
# the order stages and the revenue columns) and adds the close rate and the
# customers won from the client's own stages. Revenue that is really tracked
# stays as one secondary tile unless the client hid it (round 413's
# leads_hide_revenue). Revenue clients never pass through here.
LEADS_DROP_METRICS = ("revenue", "mer", "aov", "ltv", "ncac")
LEADS_DROP_STAGES = ("purchases", "new_customers", "repeat", "refunds", "customer_value")
LEADS_DROP_CHANNEL_VALUES = ("Net revenue", "MER", "Eligible orders", "AOV")
LEADS_FIRST = ("spend", "outcomes", "cac", "close_rate")
LEADS_NOTICE = ("This client measures leads, so net revenue, MER, order value, revenue per customer and nCAC are "
                "not shown, and won deals without revenue are not raised as a gap.")
LEADS_NOTICE_TRACKED = ("This client measures leads, so MER, order value, revenue per customer and nCAC are not "
                        "shown, net revenue shows once as also tracked, and won deals without revenue are not raised "
                        "as a gap.")
LEADS_NOTICE_GOAL = ("This client measures leads, so MER, order value, revenue per customer and nCAC are not shown, "
                     "and won deals without revenue are not raised as a gap.")
LEADS_REVENUE_GOAL = ("The client goal is revenue. Set a lead goal in client settings to see the cost per lead here.")
# The order stages a goal itself reads stay on the map for that goal.
GOAL_ORDER_STAGES = {"purchase": ("purchases", "refunds"), "new_customer": ("purchases", "new_customers")}


def leads_view(report: dict, show_revenue: bool = False, revenue_source: bool = False) -> dict:
    """A copy of build_report's result as a Leads client reads it.

    revenue_source: the client has a value source set up (a CRM value column
    or Shopify). Review T421-1: an empty ledger reads "USD 0.00, recorded",
    so a zero is tracked revenue only with a source behind it, the rule the
    Overview follows (review T413-1)."""
    import copy
    out = copy.deepcopy(report or {})
    metrics = list(out.get("metrics") or [])
    goal_kind = str(((out.get("goal") or {}) if isinstance(out.get("goal"), dict) else {}).get("kind") or "")
    goal_label = str(((out.get("goal") or {}) if isinstance(out.get("goal"), dict) else {}).get("label") or "")
    revenue = next((m for m in metrics if m.get("id") == "revenue"), None)
    tracked = bool(revenue_source) and bool(revenue) and str(revenue.get("status") or "") in ("recorded", "partial") \
        and str(revenue.get("value") or "Unavailable") != "Unavailable"
    keep_orders = tracked and show_revenue
    drop = set(LEADS_DROP_METRICS)
    if goal_kind == "revenue" and not keep_orders:
        # Review T421-2: under a revenue goal the goal tile and its cost are
        # revenue, so they follow the same rule as the revenue tile.
        drop |= {"outcomes", "cac"}
    kept = [m for m in metrics if m.get("id") not in drop]
    pipe = out.get("pipeline") or {}
    recorded = pipe.get("status") == "recorded"
    decided = int(pipe.get("decided") or 0) if recorded else 0
    won = int(pipe.get("won") or 0) if recorded else 0
    cr = pipe.get("close_rate") if recorded else None
    if cr is None and recorded and decided:
        cr = won / decided
    if recorded and decided and cr is not None:
        rate, rstatus = f"{100 * float(cr):.1f}%", "recorded"
    else:
        rate, rstatus = "Unavailable", "unavailable"
    kept.append({"id": "close_rate", "label": "Close rate", "value": rate, "status": rstatus,
                 "detail": ("Won over won plus lost, from the client's own stages in this window. Open records are "
                            "not counted either way.") if recorded else
                           ("Needs the client's stages (won and lost) set up and read for this window. "
                            + str(pipe.get("detail") or ""))})
    kept.append({"id": "won", "label": "Customers won", "value": f"{won:,}" if recorded else "Unavailable",
                 "status": "recorded" if recorded else "unavailable",
                 "detail": "Records the client marked won in this window, from the client's own stages."})
    if keep_orders and goal_kind != "revenue":
        r = dict(revenue)
        r["id"], r["label"] = "revenue_tracked", "Net revenue, also tracked"
        kept.append(r)
    kept = [m for k in LEADS_FIRST for m in kept if m.get("id") == k] + \
           [m for m in kept if m.get("id") not in LEADS_FIRST]
    out["metrics"] = kept
    if not keep_orders:
        goal_keep = set(GOAL_ORDER_STAGES.get(goal_kind, ()))
        out["stages"] = [st for st in out.get("stages") or []
                         if st.get("id") not in LEADS_DROP_STAGES or st.get("id") in goal_keep]
    revenue_goal_cols = ({goal_label, "Ad spend / revenue"} if goal_kind == "revenue" and not keep_orders else set())
    for ch in out.get("channels") or []:
        vals = ch.get("values")
        if isinstance(vals, dict):
            ch["values"] = {("Close rate" if k == "Win rate · closed" else k): v for k, v in vals.items()
                            if (k not in LEADS_DROP_CHANNEL_VALUES or (keep_orders and k == "Net revenue"))
                            and k not in revenue_goal_cols}
    out["goal_gaps"] = []
    out["mode"] = "leads"
    lead = [LEADS_NOTICE_GOAL if (keep_orders and goal_kind == "revenue")
            else LEADS_NOTICE_TRACKED if keep_orders else LEADS_NOTICE]
    if goal_kind == "revenue":
        lead.append(LEADS_REVENUE_GOAL)
    out["notices"] = lead + list(out.get("notices") or [])
    return out


def _store():
    try:
        from src import store
    except ImportError:  # pragma: no cover - container layout
        import store
    return store


def build_report(*, slug, start, end, model="first", spend=None, confirmed=None, outcomes=None,
                 sessions=None, sessions_state="ok", outcome_label="Confirmed outcomes", connections=None, gtm=None,
                 report_settings=None, outcomes_state="", segment=None, segment_spend=None):
    """Show usable recorded source ratios without claiming complete acquisition."""
    reporting = _reporting()
    settings = report_settings or {"currency": "USD", "goal": {"kind": "imported_results"}, "fx_rates": {}}
    def converted(rows, **kwargs):
        return _converted_money(rows, settings, start=start, end=end, **kwargs)
    target = settings.get("currency") or "USD"
    goal = settings.get("goal") or {}
    goal_kind = goal.get("kind") if goal.get("kind") in GOALS else "imported_results"
    goal_key, default_label, goal_definition = GOALS[goal_kind]
    model = model if model in ("first", "signup", "last") else "first"
    spend = spend or {"amounts": [], "sources": [], "status": "unavailable", "detail": "Spend read unavailable."}
    confirmed = confirmed or {"status": "unavailable", "total": None, "detail": "Client confirmation source unavailable."}
    available = bool(outcomes and outcomes.get("version") == 2)
    # Round 95: the caller already knows WHICH of three different things
    # went wrong -- the collector was never reached, it answered an error
    # code, or it answered an older payload -- and until now it threw that
    # away and this line said one sentence covering all three. The page is
    # the only place anybody looks, so an operator could not tell a
    # misconfigured URL from a stale deploy from a broken query without
    # reading Cloud Run logs. A diagnosis computed and not surfaced is a
    # diagnosis nobody has.
    outcomes = outcomes if available else {"totals": {}, "models": {}, "coverage": {
        "status": "unavailable",
        "detail": _ledger_absence(outcomes_state)}}
    totals, selected = outcomes.get("totals") or {}, outcomes.get("models", {}).get(model, {})
    orders, lifetime = totals.get("orders") or [], totals.get("lifetime") or []
    ledger_status = "recorded" if available else "unavailable"
    ledger_detail = outcomes.get("coverage", {}).get("detail") or "The client's records as published to the ledger."
    confirmed_label = confirmed.get("label") or outcome_label
    goal_label = goal.get("label") or (confirmed_label if goal_kind == "imported_results" else default_label)
    goal_detail = (confirmed.get("detail") or goal_definition) if goal_kind == "imported_results" else goal_definition
    if goal_kind == "new_customer":
        goal_detail = outcomes.get("new_customer_cohort", {}).get("definition") or goal_definition
    spend_rows = spend.get("amounts") or []
    spend_money = converted(spend_rows, field="amount", minor=False)
    # Round 4u (Claude): a ratio over spend is "recorded" only when every
    # connected platform answered and every amount converted; a platform
    # that did not answer makes the ratio partial, and is named.
    if spend_money["status"] == "recorded" and any(s.get("status") == "unavailable" for s in spend.get("sources", [])):
        spend_money["status"] = "partial"
    revenue = converted(orders, available=available)
    life_money = converted(lifetime, available=available)
    refunds = converted(orders, field="refunds_minor", available=available)
    readable_platforms = {r.get("platform") for r in spend_rows}
    scope_names = [PLATFORMS[k][0] for k in PLATFORMS if k in readable_platforms]
    scope = "Recorded spend from " + (", ".join(scope_names) or "no readable ad source") + "."
    missing_sources = [s.get("label", s.get("id", "Source")) for s in spend.get("sources", []) if s.get("status") == "unavailable"]
    if missing_sources:
        scope += " Unavailable connected sources are excluded: " + ", ".join(missing_sources) + "."
    ratio_scope = scope + " A ratio is spend that answered over the selected result in this window; it says nothing about cause."
    def n(rows):
        return sum(int(r.get("n") or 0) for r in rows)
    def count(kind):
        return f"{n(totals.get(kind, [])):,}" if available else "Unavailable"
    goal_count = (confirmed.get("total") if confirmed.get("status") != "unavailable" else None) if goal_kind == "imported_results" else (n(totals.get(goal_key, [])) if available else None)
    goal_status = confirmed.get("status", "unavailable") if goal_kind == "imported_results" else ledger_status
    # Older version-2 collectors have no independent first payment cohort. Do
    # not substitute the order date filtered new_customers field.
    if goal_kind == "new_customer" and not outcomes.get("new_customer_cohort"):
        goal_count, goal_status = None, "unavailable"
        goal_detail += " The collector update providing the independent payment date cohort is required."
    goal_value = revenue["value"] if goal_kind == "revenue" else f"{goal_count:,}" if goal_count is not None else "Unavailable"
    if goal_kind == "revenue":
        goal_status = revenue["status"]
    spend_total, revenue_total = spend_money["total"], revenue["total"]
    mer = revenue_total / spend_total if revenue_total is not None and spend_total is not None and spend_total > 0 else None
    cac = spend_total / Decimal(goal_count) if goal_kind != "revenue" and goal_count is not None and goal_count > 0 and spend_total is not None else None
    revenue_cost = spend_total / revenue_total * 100 if revenue_total is not None and revenue_total > 0 and spend_total is not None else None
    money_detail = "Eligible orders placed in the selected window, at current net after recorded refunds. Matched and unassigned orders are retained. This is not payment date cash flow. " + revenue["detail"]
    ratio_missing = " " + " ".join(r["detail"] for r in (spend_money, revenue) if r["detail"])
    cost_detail = goal_detail + " " + ratio_scope
    if goal_kind != "new_customer":
        cost_detail += " This is cost per selected recorded goal, not verified new customer acquisition cost."
    else:
        cost_detail += " This is cost per first recorded payer, with prior customer history coverage unverified."
    cost_detail += " " + spend_money["detail"]
    def metric(identifier, label, value, status, detail, sources=None):
        item = {"id": identifier, "label": label, "value": value, "status": status, "detail": detail}
        if sources is not None:
            item["source_money"] = sources
        return item
    order_count = n(orders)
    aov = reporting.format_money(revenue_total / order_count, target) if revenue_total is not None and order_count > 0 else "Unavailable"
    customer_count = n(totals.get("lifetime_customers", [])) if "lifetime_customers" in totals else (int(lifetime[0].get("customers") or 0) if len(lifetime) == 1 else None)
    customer_value = reporting.format_money(life_money["total"] / customer_count, target) if life_money["total"] is not None and customer_count and customer_count > 0 else "Unavailable"
    life_detail = outcomes.get("cohort", {}).get("definition", "Known-customer cohort revenue unavailable.") + " Converted observed revenue divided by distinct active known customers across currencies. This is historical customer revenue, not predicted LTV, profit, or a forecast. Any historical foreign currency revenue is translated with the reporting rate covering this selected window, not reconstructed transaction date FX. " + life_money["detail"]
    if customer_count is None:
        life_detail += " A deduplicated cross currency customer count is unavailable."
    metrics = [
        metric("spend", "Ad spend", spend_money["value"], spend_money["status"], scope + " " + spend.get("detail", "") + " " + spend_money["detail"], spend_money["source_money"]),
        metric("revenue", "Net revenue", revenue["value"], revenue["status"], money_detail, revenue["source_money"]),
        metric("mer", "MER", f"{mer:,.2f}×" if mer is not None else "Unavailable", ("recorded" if spend_money["status"] == "recorded" and revenue["status"] == "recorded" else "partial") if mer is not None else "unavailable", "Net revenue over ad spend. " + ratio_scope + ratio_missing),
        metric("cac", "Ad spend / revenue" if goal_kind == "revenue" else "Cost per goal · " + goal_label,
               f"{revenue_cost:,.2f}%" if goal_kind == "revenue" and revenue_cost is not None else reporting.format_money(cac, target) if cac is not None else "Unavailable",
               ("recorded" if spend_money["status"] == "recorded" and goal_status in ("recorded", "complete") else "partial") if (revenue_cost if goal_kind == "revenue" else cac) is not None else "unavailable",
               "Recorded ad spend / recorded net revenue, as a percentage. " + ratio_scope + ratio_missing if goal_kind == "revenue" else cost_detail),
        metric("outcomes", goal_label, goal_value, goal_status, goal_detail),
        # Round 21 (v3 economics): CPL and nCAC join the table with the
        # same honesty rules. CPL divides recorded spend by the client's
        # CONFIRMED qualified leads (the import/tag count, never a
        # platform's own conversion column). nCAC stays unavailable
        # until its defined cost segment is supplied -- eligible new
        # customers alone do not make an nCAC.
        metric("cpl", "Cost per client-confirmed outcome",
               reporting.format_money(spend_money["total"] / confirmed["total"], target)
               if spend_money.get("total") is not None and (confirmed.get("total") or 0) > 0
               else "Unavailable",
               ("recorded" if spend_money["status"] == "recorded" and confirmed["status"] in ("recorded", "complete") else "partial")
               if spend_money.get("total") is not None and (confirmed.get("total") or 0) > 0 else "unavailable",
               ("Recorded ad spend / client-confirmed outcomes. These are the client's confirmed records, not platform-attributed conversions. The configured import may represent leads, purchases or another goal; it is not automatically a qualified lead count. " + confirmed["detail"])
               if (confirmed.get("total") or 0) > 0 else
               "Needs recorded spend and the client's confirmed outcomes; a platform conversion column never stands in. " + confirmed["detail"]),
        # Round 685: nCAC from the client's named new customer cost segment
        # (validate_segment, fetch_segment_spend); unset reads as before.
        _ncac_metric(segment, segment_spend, converted, outcomes, totals, ledger_status, target, reporting, n),
        metric("aov", "Average order value", aov, revenue["status"] if aov != "Unavailable" else "unavailable", "Converted current net revenue / all eligible recorded orders, including zero value and fully refunded orders. " + revenue["detail"]),
        metric("ltv", "Revenue per customer to date", customer_value, life_money["status"] if customer_value != "Unavailable" else "unavailable", life_detail, life_money["source_money"]),
    ]
    sessions = sessions or {}
    session_available = sessions_state == "ok" and bool(sessions)
    sources = [*spend.get("sources", []),
               {"id": "ga4", "label": "GA4", "status": "recorded" if session_available else "unavailable", "detail": "Sessions by GA4 session source, credited last click by GA4; sessions are not people." if session_available else "Session data unavailable or no rows; no verified zero."},
               {"id": "crm", "label": "Client confirmations", "status": confirmed["status"], "detail": confirmed["detail"]},
               {"id": "ledger", "label": "Orders and customer ledger", "status": ledger_status, "detail": ledger_detail},
               {"id": "gtm", "label": "Google Tag Manager", "status": (gtm or {}).get("status", "unavailable"), "detail": (gtm or {}).get("detail", "Tag definitions are inspected on Connections. A configured tag does not prove that an event occurred.")}]
    channel_keys = set(sessions) | {r["channel"] for r in spend_rows}
    for kind in ("orders", "signup", "confirmed_people", "applications", "approvals", "qualified_calls", "new_customers"):
        channel_keys.update(r["channel"] for r in selected.get(kind, []))
    pipeline_block=outcomes.get('pipeline') or {}
    pipe_channels=(pipeline_block.get('channels') or {}).get(model,{})
    channel_keys.update(pipe_channels)
    channels = []
    gaps = []
    for key in sorted(channel_keys):
        record_orders = [r for r in selected.get("orders", []) if r["channel"] == key]
        channel_spend = converted([r for r in spend_rows if r["channel"] == key], field="amount", minor=False)
        channel_revenue = converted(record_orders, available=available)
        channel_goal = None if goal_kind == "imported_results" or not available or goal_status == "unavailable" else n([r for r in selected.get(goal_key, []) if r["channel"] == key])
        cspend, crevenue = channel_spend["total"], channel_revenue["total"]
        cmer = crevenue / cspend if crevenue is not None and cspend is not None and cspend > 0 else None
        ccost = cspend / channel_goal if cspend is not None and channel_goal and goal_kind != "revenue" else None
        cpercent = cspend / crevenue * 100 if cspend is not None and crevenue is not None and crevenue > 0 else None
        channel_orders = n(record_orders) if available else None
        channel_aov = reporting.format_money(crevenue / channel_orders, target) if crevenue is not None and channel_orders else "Unavailable"
        values = {"Spend": channel_spend["value"], "GA4 sessions": f"{sessions[key].get('sessions', 0):,.0f}" if key in sessions and session_available else "Unavailable",
                  "Net revenue": channel_revenue["value"], "MER": f"{cmer:,.2f}×" if cmer is not None else "Unavailable",
                  "Eligible orders": f"{channel_orders:,}" if channel_orders is not None else "Unavailable", "AOV": channel_aov,
                  goal_label: channel_revenue["value"] if goal_kind == "revenue" else f"{channel_goal:,}" if channel_goal is not None else "Unallocated" if goal_kind == "imported_results" and confirmed.get("total") is not None else "Unavailable",
                  "Ad spend / revenue" if goal_kind == "revenue" else "Cost per goal · " + goal_label: f"{cpercent:,.2f}%" if goal_kind == "revenue" and cpercent is not None else reporting.format_money(ccost, target) if ccost is not None else "Unavailable"}
        # Round 99b: two fixes on the way in, both from this file's own rules.
        #
        # FIRST, `overall` below used to be computed OUTSIDE any guard while
        # the channel call twelve lines up was wrapped. pipeline_totals now
        # RAISES on a malformed count rather than coercing it, so one bad
        # figure in the account wide counts would have taken the whole
        # Measurement page down while the channel that triggered it rendered
        # fine. A failed read states itself; it never costs the page.
        #
        # SECOND, the channel read caught its exception and passed, so a
        # channel's outcomes would vanish from the table with nothing said.
        # Unavailable is never empty in this product, so the reason is
        # carried and the row says so.
        channel_pipeline=None
        channel_pipeline_error=""
        overall=None
        if pipeline_block.get('channel_status')=='recorded':
            bucket=pipe_channels.get(key,{'counts':{},'conflicted':0})
            try:
                channel_pipeline=_store().pipeline_totals(bucket['counts'],settings.get('pipeline') or {},bucket.get('conflicted',0))
                overall=_store().pipeline_totals(pipeline_block.get('counts') or {},settings.get('pipeline') or {},pipeline_block.get('conflicted',0))
            except (ValueError,KeyError,TypeError) as exc:
                channel_pipeline=None
                channel_pipeline_error=f"{type(exc).__name__}"
        if channel_pipeline is not None and overall is not None:
            cp=channel_pipeline
            pct=lambda a,b:f'{100*a/b:.1f}%' if b else 'Not yet'
            values.update({'Recorded people':f"{cp['total']:,}",'Won':f"{cp['won']:,}",'Lost':f"{cp['lost']:,}",'Open':f"{cp['open']:,}",
                           'Win rate · closed':pct(cp['won'],cp['decided']),'Won / all records':pct(cp['won'],cp['total']),
                           'Share of all wins':pct(cp['won'],overall['won']),'Loss rate · closed':pct(cp['lost'],cp['decided']),
                           'Needs reconciliation':f"{cp['conflicted']+cp['unmapped_total']:,}"})
            for st in cp['stages']:values['Stage · '+st['label']]=f"{st['n']:,}"
        else:
            values.update({k:'Unavailable' for k in ('Recorded people','Won','Lost','Open','Win rate · closed','Won / all records','Share of all wins','Loss rate · closed','Needs reconciliation')})
            # Round 99b: name the reason rather than leaving nine Unavailables
            # with no account of why. An unreadable count and a channel that
            # simply has no outcome records are different facts.
            if channel_pipeline_error:
                values['Outcomes read'] = f'Unavailable ({channel_pipeline_error})'
        # Round 137 (L44): the channel's goal gap as numbers, with where each
        # side comes from. A won deal with no revenue moves the won rate
        # only; money metrics stay withheld until the ledger's revenue for
        # the channel is recorded (trusted), then the same channel's insight
        # is read again.
        gaps.append(goal_gap(key, channel_pipeline, channel_revenue, cspend))
        channels.append({"id": key, "label": {"not_recorded": "Not recorded · GA4", "unassigned": "Unassigned · outcomes"}.get(key, channelmap.label(key)),
                         "detail": "Pipeline counts use each person’s latest stage transition inside this window, with a stored touch no later than that transition. Win rate = won / (won + lost); won / all includes unresolved records; share of wins uses the full account won denominator. These are transition-window counts, not acquisition-cohort rates or current inventory. The channel on the record under the model chosen above; a count, not a credit split. " + ("The client's import carries no channel. " if goal_kind == "imported_results" else goal_detail + " ") + channel_spend["detail"] + " " + channel_revenue["detail"],
                         "values": values, "href": f"/c/{slug}/crm?model={model}&ch={key}" if key not in ("not_recorded", "unassigned") else f"/c/{slug}/crm?model={model}",
                         "source_money": {"spend": channel_spend["source_money"], "revenue": channel_revenue["source_money"]}})
    def stage(identifier, label, value, status, source, detail, evidence="client_confirmed", href=None):
        return {"id": identifier, "label": label, "value": value, "status": status, "source": source,
                "detail": detail, "definition": detail, "evidence_kind": evidence, "href": href or f"/c/{slug}/crm"}
    stages = [
        stage("paid", "Ad platforms", spend_money["value"], spend_money["status"], ", ".join(scope_names) or "Ad platforms", scope + " " + spend_money["detail"], "aggregate_context", f"/c/{slug}?tab=meta"),
        stage("visits", "Site visits", f"{sum(_number(r.get('sessions', 0)) for r in sessions.values()):,.0f}" if session_available else "Unavailable", "recorded" if session_available else "unavailable", "GA4", "GA4 sessions in the window; sessions are not people, and a session is joined to an ad by its channel, never by a person.", "observed", f"/c/{slug}?tab=ga4"),
        stage("signup", "Signups observed", count("signup"), ledger_status, "The tag", GOALS["signup"][2], "observed"),
        stage("confirmed", confirmed_label, f"{confirmed['total']:,}" if confirmed.get("total") is not None else "Unavailable", confirmed["status"], "The client's export", confirmed["detail"]),
        stage("confirmed_leads", "Confirmed leads", count("confirmed_people"), ledger_status, "The client's records", GOALS["confirmed_lead"][2]),
        stage("applications", "Confirmed applications", count("applications"), ledger_status, "The client's records", GOALS["application"][2]),
        stage("approvals", "First approvals", count("approvals"), ledger_status, "The client's records", GOALS["approval"][2]),
        stage("calls", "Qualified calls", count("qualified_calls"), ledger_status, "The client's records", GOALS["qualified_call"][2]),
        stage("purchases", "Purchases", count("orders"), ledger_status, "The client's orders", money_detail),
        stage("new_customers", "First recorded payers", count("new_customers") if outcomes.get("new_customer_cohort") else "Unavailable", ledger_status if outcomes.get("new_customer_cohort") else "unavailable", "The client's payments", outcomes.get("new_customer_cohort", {}).get("definition", GOALS["new_customer"][2])),
        stage("repeat", "Repeat purchases", f"{sum(r.get('repeat_orders', 0) for r in orders):,}" if available else "Unavailable", ledger_status, "The client's orders", "Eligible orders after a known person's first recorded paid order. Unknown people are not labelled new or repeat."),
        stage("refunds", "Refunds", refunds["value"], refunds["status"], "The client's orders", "Recorded refunds for orders placed in this window. Already deducted from net revenue. " + refunds["detail"]),
        stage("customer_value", "Revenue per customer to date", customer_value, life_money["status"] if customer_value != "Unavailable" else "unavailable", "Known customer order history", life_detail),
    ]
    # Round 4u (Claude), held in 4v: an edge is drawn only where a join
    # exists and is named by its key. It is a statement about how two
    # sources meet (by channel; the same record in the client's system),
    # never a count of people who moved and never a rate between stages;
    # the disclaimer says so. Codex's 4v asked to relabel every line
    # "conceptual, unverified" because the outcomes read returns no per
    # edge receipt; refused: the join key is a fact of the ledger's
    # construction, not of the window. The 4u label "by session" between
    # sessions and signups was wrong (the tag and GA4 count sessions
    # separately) and is corrected to the channel join.
    edges = [
        {"from": "paid", "to": "visits", "kind": "aggregate", "label": "joined by channel (the session's source read as the channel it is paid for), never by person"},
        {"from": "visits", "to": "signup", "kind": "aggregate", "label": "joined by channel; the tag and GA4 count sessions separately, so this is counts beside counts"},
        {"from": "signup", "to": "confirmed_leads", "kind": "ordered", "label": "the same lead record, confirmed by the client's own system"},
        {"from": "confirmed_leads", "to": "applications", "kind": "ordered", "label": "the same person's application in the client's records"},
        {"from": "applications", "to": "approvals", "kind": "ordered", "label": "the same application's first approval"},
        {"from": "purchases", "to": "new_customers", "kind": "ordered", "label": "the same person's first paid order"},
        {"from": "purchases", "to": "repeat", "kind": "ordered", "label": "the same person's later orders"},
        {"from": "purchases", "to": "refunds", "kind": "ordered", "label": "refunds recorded against these orders"},
    ]
    goal_stages = {
        "imported_results": ["confirmed"], "signup": ["signup"],
        "confirmed_lead": ["signup", "confirmed_leads"],
        "application": ["signup", "confirmed_leads", "applications"],
        "approval": ["signup", "confirmed_leads", "applications", "approvals"],
        "qualified_call": ["calls"], "purchase": ["purchases", "refunds"],
        "revenue": ["purchases", "refunds", "customer_value"],
        "new_customer": ["purchases", "new_customers"],
    }
    # The tag's signups are context for every goal: the site's own count.
    focus_ids = {"paid", "visits", "signup", *goal_stages[goal_kind]}
    for item in stages:
        item["goal_focus"] = item["id"] in focus_ids
    return {"version": 2, "title": "Measurement", "subtitle": "What every connected source recorded for this window, with the evidence behind each number.",
            "window": f"{start} to {end}", "metrics": metrics, "channels": channels, "sources": sources,
            "stages": stages, "edges": edges, "currencies": sorted({r.get("currency") or "UNKNOWN" for r in orders}),
            "reporting_currency": target, "currency": target,
            "goal": {"kind": goal_kind, "label": goal_label, "detail": goal_detail, "href": f"/admin/{slug}/reporting"},
            "cohorts": [outcomes["cohort"]] if outcomes.get("cohort") else [],
            "pipeline": build_pipeline(outcomes, settings), "goal_gaps": gaps, "model": model,
            "notices": ["Each stage is one source's own count on its own reporting dates (an application confirmed in August and approved in September is in September's approvals and not in September's applications). A solid line is a record relationship in the client's system; a dotted line is channel alignment; neither is a matched journey or a rate between stages. The client's import joins nothing: it is an aggregate.",
                        ratio_scope, "The model, the reporting currency and the goal change how a number is read, never what happened: results, revenue and refunds are the sources' own."]}
