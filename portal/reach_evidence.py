"""The server side of the Reach and Competition inspector.

Round 69. The Codex round 68 pack shipped a renderer that read `reachEvidence`
off every row, and nothing in this product produced it, so the panel would have
said "comparison evidence has not been returned" on every campaign, ad group and
keyword forever. Both sides agreed that was the blocker. This is the producer.

Three rules shape it.

It is on demand, keyed to one row. Two windows per view on every table load
would double the Manage read for a panel nobody has opened. The workspace
already sets `state.detail` when a row is inspected, so the fetch hangs off that
and costs one row's read when a person actually asks.

It reads only fields this product already reads. Lost impression share by rank,
lost impression share by budget, cost per conversion and conversions are
registered columns on the views this serves, and the historical quality score
metrics are selectable from keyword_view, which is where the keywords view
already reads from. Nothing here needed a new capability from Google.

It refuses rather than approximates. Every comparison goes through
reach_diagnosis, which proves the two windows are the same length, do not
overlap, sit next to each other and have both finished in the account's own time
zone, and that the entity belongs to the account the request is authorized for.
A refusal carries its reason to the screen; it never becomes a zero.
"""
import datetime as dt
import math

# What each level is called in Google's query language, and how a row's ids
# become the resource this evidence is about. The resource name is built here,
# on the server, from the authorized customer id: a browser supplied resource
# name would be a browser choosing which account to read.
LEVELS = {
    "campaigns": {
        "level": "campaign",
        "from": "campaign",
        "id_field": "campaign.id",
        "identity_fields": ("campaign.id",),
        "returned": lambda row: {"id": str(_dig(row, "campaign.id") or "")},
        "resource": lambda cid, row: f"customers/{cid}/campaigns/{row['id']}",
        "where": lambda row: f"campaign.id = {int(row['id'])}",
        "metrics": ("metrics.search_impression_share",
                    "metrics.search_rank_lost_impression_share",
                    "metrics.search_budget_lost_impression_share",
                    "metrics.cost_per_conversion", "metrics.conversions"),
    },
    "adgroups": {
        "level": "adgroup",
        "from": "ad_group",
        "id_field": "ad_group.id",
        "identity_fields": ("ad_group.id",),
        "returned": lambda row: {"id": str(_dig(row, "ad_group.id") or "")},
        "resource": lambda cid, row: f"customers/{cid}/adGroups/{row['id']}",
        "where": lambda row: f"ad_group.id = {int(row['id'])}",
        "metrics": ("metrics.search_impression_share", "metrics.search_rank_lost_impression_share",
                    "metrics.cost_per_conversion", "metrics.conversions"),
    },
    "keywords": {
        "level": "keyword",
        "from": "keyword_view",
        "id_field": "ad_group_criterion.criterion_id",
        "identity_fields": ("ad_group_criterion.criterion_id", "ad_group.id"),
        "returned": lambda row: {
            "id": str(_dig(row, "ad_group_criterion.criterion_id") or ""),
            "adGroupId": str(_dig(row, "ad_group.id") or "")},
        "resource": lambda cid, row: (
            f"customers/{cid}/adGroupCriteria/{row['adGroupId']}~{row['id']}"),
        "where": lambda row: (
            f"ad_group_criterion.criterion_id = {int(row['id'])} "
            f"AND ad_group.id = {int(row['adGroupId'])}"),
        # Google's own API team names these as the way to read quality score
        # history: "the keyword_view report and SELECT the
        # metrics.search_impression_share and metrics.historical_quality_score
        # or metrics.historical_creative_quality_score". They are metrics, so a
        # window aggregates them the same way it aggregates cost.
        "metrics": ("metrics.search_impression_share", "metrics.search_rank_lost_impression_share",
                    "metrics.cost_per_conversion", "metrics.conversions",
                    "metrics.historical_quality_score",
                    "metrics.historical_creative_quality_score",
                    "metrics.historical_landing_page_quality_score",
                    "metrics.historical_search_predicted_ctr"),
    },
}


class EvidenceUnavailable(RuntimeError):
    """The comparison could not be established, with its reason."""


# How many FINISHED days each of the table's ranges is worth, for the purpose
# of a comparison. Codex found that the inspector always used 30 days while the
# table offered ten ranges, so the summary and the panel could describe
# different periods with nothing saying so.
#
# The partial ranges are absent on purpose. TODAY and the two "this" ranges are
# still filling, and a filling window compared against a finished one
# manufactures a fall that is not there. They are refused by name rather than
# quietly rounded to something else.
RANGE_DAYS = {
    "YESTERDAY": 1,
    "LAST_7_DAYS": 7,
    "LAST_14_DAYS": 14,
    "LAST_30_DAYS": 30,
    "LAST_90_DAYS": 90,
    "LAST_WEEK_SUN_SAT": 7,
    "LAST_MONTH": None,      # a calendar month, resolved against the account date
}
PARTIAL_RANGES = ("TODAY", "THIS_WEEK_SUN_TODAY", "THIS_MONTH")


def windows(account_today, days=30, date_range=None):
    """Two finished windows of equal length, from the range being looked at.

    Yesterday rather than today because today is still filling. The account's
    own date decides, not the server's.
    """
    try:
        today = dt.date.fromisoformat(str(account_today))
    except (TypeError, ValueError):
        raise EvidenceUnavailable(
            "The account did not report its own date, so a finished window "
            "cannot be chosen. A comparison is refused rather than run on the "
            "server's date, which may be a day out from the account's.") from None

    if date_range:
        chosen = str(date_range).upper()
        if '..' in chosen:
            try:
                first, last = chosen.split('..')
                start, end = dt.date.fromisoformat(first), dt.date.fromisoformat(last)
            except (ValueError, TypeError):
                raise EvidenceUnavailable('The comparison dates are invalid.') from None
            days = (end-start).days + 1
            if not 1 <= days <= 366 or end >= today:
                raise EvidenceUnavailable('Compare 1 to 366 completed days in the account timezone.')
            prev_end = start - dt.timedelta(days=1)
            prev_start = prev_end - dt.timedelta(days=days-1)
            return (f'{start}..{end}', f'{prev_start}..{prev_end}', True)
        if chosen in PARTIAL_RANGES:
            raise EvidenceUnavailable(
                f"{chosen.replace('_', ' ').title()} is still filling, so it "
                "cannot be compared with a finished window. Choose a completed "
                "range to compare this row.")
        if chosen not in RANGE_DAYS:
            raise EvidenceUnavailable(
                f"There is no comparison window for {chosen}.")
        if chosen == "LAST_MONTH":
            first_this = today.replace(day=1)
            end = first_this - dt.timedelta(days=1)
            start = end.replace(day=1)
            prev_end = start - dt.timedelta(days=1)
            prev_start = prev_end.replace(day=1)
            # Calendar months differ in length, so this one comparison is the
            # exception the diagnosis is told about rather than one it refuses.
            return (f"{start.isoformat()}..{end.isoformat()}",
                    f"{prev_start.isoformat()}..{prev_end.isoformat()}", False)
        days = RANGE_DAYS[chosen]

    end = today - dt.timedelta(days=1)
    start = end - dt.timedelta(days=days - 1)
    prev_end = start - dt.timedelta(days=1)
    prev_start = prev_end - dt.timedelta(days=days - 1)
    return (f"{start.isoformat()}..{end.isoformat()}",
            f"{prev_start.isoformat()}..{prev_end.isoformat()}", True)


def _query(spec, row, period, *, dated=False):
    start, _sep, end = period.partition("..")
    fields = list(dict.fromkeys(spec["identity_fields"] + spec["metrics"]))
    if dated:
        # A history needs the date on every row. Without segments.date this is
        # two aggregates over two windows, which is a comparison and not a
        # timeline, and calling it a history would be a claim the read does
        # not support. Codex was right to separate them.
        fields.insert(0, "segments.date")
    return (f"SELECT {', '.join(fields)} FROM {spec['from']} "
            f"WHERE {spec['where'](row)} "
            f"AND segments.date BETWEEN '{start}' AND '{end}'")


def _dig(row, dotted):
    node = row
    for part in dotted.split("."):
        if not isinstance(node, dict):
            return None
        camel = part.split("_")[0] + "".join(p.title() for p in part.split("_")[1:])
        node = node.get(camel)
        if node is None:
            return None
    return node


# Google's historical quality COMPONENTS are enums, not scores. Only the
# overall historical_quality_score is a number. Codex found this by feeding
# realistic values rather than numeric stand-ins, and it was right: every
# component came back null because the whole row went through float().
QUALITY_BUCKETS = ("ABOVE_AVERAGE", "AVERAGE", "BELOW_AVERAGE")

# Metrics that are numbers. Anything read as a quality component is not here.
NUMERIC_METRICS = frozenset((
    "metrics.search_impression_share",
    "metrics.search_rank_lost_impression_share",
    "metrics.search_budget_lost_impression_share",
    "metrics.cost_per_conversion",
    "metrics.conversions",
    "metrics.historical_quality_score",
))


def _number(value):
    """A finite number, or None.

    Infinity and NaN are rejected rather than carried. They are not values a
    metric takes, and json.dumps writes them as bare Infinity and NaN, which
    is not valid JSON and which the browser's JSON.parse refuses outright. A
    single one of them would take down the whole panel.
    """
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _bucket(value):
    """A quality component as Google reports it: a named band, not a score.

    UNKNOWN and UNSPECIFIED are Google saying it has no reading, which is an
    absence and must not render as a band. Anything outside the three real
    bands is returned as absent too, because inventing a fourth band is worse
    than saying nothing.
    """
    text = str(value or "").strip().upper()
    return text if text in QUALITY_BUCKETS else None


def _verify(rows, spec, row):
    """Google answered about the entity we asked about, or it did not.

    Building the response identity from the REQUESTED ids proves only that we
    can echo our own request. If a filter is ever wrong, or a resource is
    reused, the panel would attribute one entity's numbers to another and look
    entirely normal doing it.
    """
    wanted = {"id": str(row.get("id") or "")}
    if "adGroupId" in spec["returned"]({}):
        wanted["adGroupId"] = str(row.get("adGroupId") or "")
    for got in (spec["returned"](r) for r in rows):
        for key, value in wanted.items():
            if value and got.get(key) and got[key] != value:
                raise EvidenceUnavailable(
                    f"Google answered about {key} {got[key]} when "
                    f"{value} was asked for, so nothing here is attributed.")


def _fold(rows, spec):
    """One window's metrics, from however many rows Google returned.

    A window without segments.date in the SELECT comes back as one row, but a
    resource can still answer with none at all, and none is not zero. An absent
    metric stays absent all the way to the screen.
    """
    if not rows:
        return None
    got = {}
    for field in spec["metrics"]:
        value = None
        for row in rows:
            found = _dig(row, field)
            if found is not None:
                value = found
                break
        # A number is read as a number and a band as a band. Sending every
        # metric through float() is what discarded every quality component.
        got[field] = (_number(value) if field in NUMERIC_METRICS
                      else _bucket(value))
        # Google monetary metrics use account-currency micros; the browser
        # and diagnosis consume ordinary account-currency units.
        if field == 'metrics.cost_per_conversion' and got[field] is not None:
            got[field] /= 1_000_000
    return got


def build(read, *, view, row, customer_id, account_today, days=30,
          date_range=None, context=None, diagnosis=None, history_days=0):
    """`reachEvidence` for one inspected row, or a refusal saying why not.

    `read` is a callable taking a GAQL string and returning Google's rows. It is
    injected so this module never holds credentials and never chooses an
    account; the caller has already authorized one.
    """
    if diagnosis is None:
        try:
            import reach_diagnosis
        except ImportError:  # pragma: no cover - package import path
            from portal import reach_diagnosis
        diagnosis = reach_diagnosis
    spec = LEVELS.get(view)
    if not spec:
        raise EvidenceUnavailable(
            "Reach comparison is offered on campaigns, ad groups and keywords.")
    if not str(row.get("id") or "").strip():
        raise EvidenceUnavailable("That row carries no resource id.")
    if view == "keywords" and not str(row.get("adGroupId") or "").strip():
        raise EvidenceUnavailable(
            "A keyword needs its ad group to be identified.")

    period, previous_period, equal_length = windows(
        account_today, days=days, date_range=date_range)
    try:
        now_rows = read(_query(spec, row, period))
        was_rows = read(_query(spec, row, previous_period))
    except Exception as exc:  # noqa: BLE001 - the cause belongs on the screen
        raise EvidenceUnavailable(
            f"The comparison read did not complete ({type(exc).__name__}). "
            "Nothing here is a zero; it is a read that did not finish.") from exc

    _verify(now_rows, spec, row)
    _verify(was_rows, spec, row)
    now, was = _fold(now_rows, spec), _fold(was_rows, spec)
    if now is None or was is None:
        missing = "the current window" if now is None else "the previous window"
        raise EvidenceUnavailable(
            f"Google returned no rows for {missing}, so there is nothing to "
            "compare. That is an absent read, not a result of zero.")

    resource = spec["resource"](customer_id, row)
    rank = "metrics.search_rank_lost_impression_share"
    budget = "metrics.search_budget_lost_impression_share"
    current = {"customer_id": str(customer_id), "level": spec["level"],
               "resource_name": resource, "period": period,
               "lost_rank": now.get(rank), "lost_budget": now.get(budget)}
    previous = {"customer_id": str(customer_id), "level": spec["level"],
                "resource_name": resource, "period": previous_period,
                "lost_rank": was.get(rank), "lost_budget": was.get(budget)}

    # Every comparability rule lives in one place, and it is not this one.
    # A version number the browser sent is not context verification. Only a
    # context the server itself loaded and validated may stamp a version, so an
    # unverified one is passed through as absent and the diagnosis then says
    # business context is needed rather than claiming it has some.
    held_context = context if isinstance(context, dict) else {}
    if not held_context.get("serverVerified"):
        held_context = {k: v for k, v in held_context.items() if k != "version"}
    verdict = diagnosis.diagnose(
        current, previous, held_context,
        authorized_customer_id=str(customer_id),
        account_today=account_today,
        require_equal_length=equal_length)

    # Censoring is resolved here, on the server. The browser never sees 0.0999
    # or 0.9001 and so cannot render one as a precise 9.99 percent, which is
    # what the first version of the renderer did.
    def pair(field):
        a, b = diagnosis.rate(now.get(field)), diagnosis.rate(was.get(field))
        if a is None or b is None:
            return None, {"current": diagnosis.censoring(now.get(field)),
                          "previous": diagnosis.censoring(was.get(field))}
        return {"current": a, "previous": b}, None

    share_pair, share_why = pair("metrics.search_impression_share")
    rank_pair, rank_why = pair(rank)
    budget_pair, budget_why = (pair(budget) if spec["level"] == "campaign"
                               else (None, None))

    quality = None
    if spec["level"] == "keyword":
        # The current score is READ, not accepted. It used to come from
        # row.quality_score, which is a browser supplied field displayed as an
        # account fact. Codex was right that trusted evidence cannot arrive
        # from the page it is being rendered on.
        current_score = None
        try:
            held = read(
                f"SELECT ad_group_criterion.quality_info.quality_score "
                f"FROM keyword_view WHERE {spec['where'](row)}")
            for one in held or []:
                found = _dig(one, "ad_group_criterion.quality_info.quality_score")
                if found is not None:
                    current_score = _number(found)
                    break
        except Exception:  # noqa: BLE001 - an unread score is absent, not wrong
            current_score = None
        # Current and historical are kept apart on purpose. "Your score is 6"
        # and "your score was 6 across July" are different sentences, and the
        # panel must not let one stand in for the other.
        quality = {
            "current": current_score,
            "currentSource": ("Google Ads, ad_group_criterion.quality_info"
                              if current_score is not None
                              else "not returned by this read"),
            "historical": {
                "overall": now.get("metrics.historical_quality_score"),
                "adRelevance": now.get("metrics.historical_creative_quality_score"),
                "landingPage": now.get("metrics.historical_landing_page_quality_score"),
                "expectedCtr": now.get("metrics.historical_search_predicted_ctr"),
            },
            "previousHistorical": {
                "overall": was.get("metrics.historical_quality_score"),
                "adRelevance": was.get("metrics.historical_creative_quality_score"),
                "landingPage": was.get("metrics.historical_landing_page_quality_score"),
                "expectedCtr": was.get("metrics.historical_search_predicted_ctr"),
            },
        }

    # The dated history is a SEPARATE read, and it is a timeline rather than a
    # comparison. Codex was right that selecting period metrics without
    # segments.date gives two aggregates and not a history, and right again
    # that the components are categorical: a band cannot be averaged across a
    # window, so each day keeps its own band and nothing is folded.
    history = None
    if spec["level"] == "keyword" and history_days:
        try:
            history_today = str(dt.date.fromisoformat(period.split('..')[1]) + dt.timedelta(days=1))
            dated = read(_query(spec, row,
                                windows(history_today, days=history_days)[0],
                                dated=True))
            _verify(dated, spec, row)
            points = []
            for one in dated or []:
                day = _dig(one, "segments.date")
                if not day:
                    continue
                points.append({
                    "date": str(day),
                    "overall": _number(_dig(one, "metrics.historical_quality_score")),
                    "adRelevance": _bucket(_dig(one, "metrics.historical_creative_quality_score")),
                    "landingPage": _bucket(_dig(one, "metrics.historical_landing_page_quality_score")),
                    "expectedCtr": _bucket(_dig(one, "metrics.historical_search_predicted_ctr")),
                })
            history = {"state": "complete", "days": history_days,
                       "points": sorted(points, key=lambda p: p["date"])}
        except EvidenceUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - a missing history is not a wrong one
            history = {"state": "unavailable", "days": history_days,
                       "error": f"The dated history did not read "
                                f"({type(exc).__name__})."}

    return {
        "period": period,
        "previousPeriod": previous_period,
        "observedAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "source": f"Google Ads, {spec['from']}, segments.date",
        "identity": {"customerId": str(customer_id), "level": spec["level"],
                     "resourceName": resource},
        # Round 78 (Jefe): the share itself, beside the two losses. It carries
        # Google's censored markers like every other impression share metric,
        # so it goes through the same pair builder and can come back absent.
        "share": share_pair,
        "shareUnavailable": share_why,
        "rank": rank_pair,
        "rankUnavailable": rank_why,
        "budget": budget_pair,
        "budgetUnavailable": budget_why,
        "budgetScope": ("This campaign." if spec["level"] == "campaign"
                        else "Budget is a campaign setting, so no budget cause "
                             "is attributed to this row."),
        "quality": quality,
        "qualityHistory": history,
        "previousCPA": was.get("metrics.cost_per_conversion"),
        "previousConversions": was.get("metrics.conversions"),
        "currentCPA": now.get("metrics.cost_per_conversion"),
        "currentConversions": now.get("metrics.conversions"),
        "diagnosis": verdict,
        # Codex, twice now, and right both times: I keep asserting an
        # account level fact I have not established. Google restricts this
        # feature to allowlisted accounts and says the allowlist is closed,
        # which establishes that access HAS NOT BEEN ESTABLISHED here. It does
        # not establish that this account is ineligible, and those are
        # different sentences.
        "auctionInsights": {"state": "not_imported",
                            "message": "API access to Auction Insights has not "
                                       "been established for this account. "
                                       "Export it from Google Ads and import it "
                                       "to compare it here."},
    }
