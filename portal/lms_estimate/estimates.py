"""Saved estimates (round 327): the estimate list behind "Estimate list, new
estimate" in MISSION's estimate flow. Stdlib only.

A store keeps every saved version of an estimate package and lists the
estimates newest first with what the list screen shows (name, prepared for,
website, date, valid until, tiers, category). Nothing is ever overwritten or
deleted here: saving an estimate again adds a version, so an approved
estimate can always be shown as it was when it was pushed.

Three stores share one interface (`save`, `get`, `versions`, `list`):
  MemoryStore()         tests and a single process
  FolderStore(folder)   one folder per estimate, one JSON file per version,
                        written create only (a second writer can never replace
                        a version); for a standalone install with a disk
  DocumentStore(col)    round 328: over a document database collection with
                        Firestore's calls (document, get, create, set,
                        collection, order_by, limit, stream); for a host on
                        Cloud Run, whose disk is not kept
Round 389 (approval): every version is Pending until a team member approves
it. `approve(estimate_id, version, by=...)` records who and when, once and
create only (the first approval stands; it is never undone or replaced), and
`approval(estimate_id, version)` reads it back. Versions and list rows carry
`approval` ("pending" or "approved"), `approved_by` and `approved_at`. A new
version is always Pending; an approved version stays approved and readable.
Who may approve is the host's rule (a signed in team member, never a client).

Round 617 (MISSION "Push to account": the estimate records which account and
campaign it became, so the forecast can be checked against real results after
30 days): `record_sent(estimate_id, version, sent, by=...)` keeps one sent
record per version and Google Ads account, create only like an approval (a
retried record of the same campaign returns the first one; another campaign for
the same version and account is refused), and only for an approved version.
`sent_records(estimate_id, version=None)` reads them back, oldest first. The
record names the account, the campaign, its budget and ad groups as Google's
resource names, the tier sent and when; `compare_from(record)` is the first day
a 30 day comparison of the forecast with real clicks, cost per click and spend
can cover. Nothing here talks to Google; the host records what its send got.

Round 731 (review C723-1): delete_pending, approve and save no longer race. The
memory store holds one lock for every call; the folder store holds a lock on its
folder (shared by threads and processes) for every write; the document store
uses Firestore's last update time precondition (made by the collection's own
client, so nothing outside the standard library is imported): an approval touches its version
document under the time it read after the approval was made, and a delete
removes the version document (and, for an only version, first the list row)
only as it read them before its checks, so one of the two always loses and says
so.

Round 829 (circles audit Nov 14, rank 19, slice 1): the 30 day comparison of
the forecast with the campaign's real results is kept on the estimate, so a
later estimate for the same category can be calibrated by it.
`record_comparison(estimate_id, version, comparison, by=...)` keeps one
comparison per version, account, campaign and account day (`compared_on`),
create only: comparing the same campaign again the same day returns the first
one kept. Only a campaign this version is recorded as sent to that account can
be compared. `comparisons(estimate_id, version=None)` reads them back, oldest
first. Round 837 (review C829-1): the whole requested history is read (the
document store filters by version first and reads pages of
COMPARISONS_PAGE documents); more than COMPARISONS_MAX for one request is
refused (TOO_MANY_COMPARISONS) rather than read in part. `newest=n` reads
at most n, those of the latest days, for a bounded scan (review note R837-1). A comparison holds plain numbers and our own words only (the category
ids and name of the estimate, the tier, the window, forecast and actual
clicks, cost and conversions, at most COMPARE_ROWS_MAX table rows), never
Google's own text and nothing about a person but who kept it.

The host app may bring its own store with the same methods;
`tests/check_estimates.py` holds the contract any store must pass
(`contract(store)`).
"""
import copy
import datetime
import json
import math
import os
import re
import secrets
import threading
from contextlib import contextmanager

try:   # Round 731: a lock on the folder store's folder, shared with other processes (not on every system)
    import fcntl
except ImportError:  # pragma: no cover - a system without it keeps the in process lock only
    fcntl = None

ID_RE = re.compile(r"^est_[0-9a-f]{16}$")
MAX_PACKAGE_BYTES = 2_000_000
LIST_LIMIT_MAX = 500
VALID_DAYS_DEFAULT = 90
SUMMARY_TEXT_MAX = 200
# Round 838 (decision Nov 15 D1): the client an estimate belongs to, by its id only.
CLIENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class EstimateError(ValueError):
    """An estimate that cannot be saved or found. The message is plain.
    `estimate_id` is set when a new estimate's version was kept but its list
    row was not (round 328 review O1), so the caller can save it again under
    the same id instead of making a second estimate."""

    def __init__(self, message, estimate_id=None):
        super().__init__(message)
        self.estimate_id = estimate_id


def new_id():
    return "est_" + secrets.token_hex(8)


def _check_id(estimate_id):
    if not isinstance(estimate_id, str) or not ID_RE.fullmatch(estimate_id):
        raise EstimateError("that is not an estimate id")
    return estimate_id


def _text(v):
    t = " ".join(str(v if v is not None else "").split())
    return t[:SUMMARY_TEXT_MAX]


def _date(v):
    try:
        return datetime.date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _plus(d, days):
    try:
        return (d + datetime.timedelta(days=days)).isoformat() if d else ""
    except OverflowError:   # review R327-2: a date near the year 9999
        return ""


def client_id(v):
    """Round 838: the client id of an estimate's `client` ({"id": slug}), or ""."""
    c = v.get("id") if isinstance(v, dict) else None
    return c if isinstance(c, str) and CLIENT_ID_RE.fullmatch(c) else ""


def _checked_client(est):
    """Round 838 (decision Nov 15 D1): keep only {"id": slug} of the estimate's client.
    No client (missing, None or "") is allowed; anything else that is not a client id is refused."""
    if est.get("client") in (None, "", {}):
        est.pop("client", None)
        return
    cid = client_id(est["client"])
    if not cid:
        raise EstimateError("the estimate's client is not a client id")
    est["client"] = {"id": cid}


def summary(pkg):
    """What the estimate list shows for one package."""
    est = pkg.get("estimate") if isinstance(pkg.get("estimate"), dict) else {}
    cat = pkg.get("category") if isinstance(pkg.get("category"), dict) else {}
    d = _date(est.get("date"))
    try:
        days = int(est.get("expires_days", VALID_DAYS_DEFAULT))
    except (TypeError, ValueError):
        days = VALID_DAYS_DEFAULT
    days = days if 0 < days <= 3650 else VALID_DAYS_DEFAULT
    tiers = []
    raw_tiers = pkg.get("tiers") if isinstance(pkg.get("tiers"), list) else []
    for t in raw_tiers:
        b = t.get("budget") if isinstance(t, dict) else t
        if isinstance(b, (int, float)) and not isinstance(b, bool) and b == b and abs(b) != float("inf"):
            tiers.append(b)
    return {
        "name": _text(est.get("name")) or "Untitled estimate",
        "prepared_for": _text(est.get("prepared_for")),
        "url": _text(est.get("url")),
        "date": d.isoformat() if d else "",
        "valid_until": _plus(d, days),
        "tiers": tiers[:10],
        "category": _text(cat.get("name")),
        "client": client_id(est.get("client")),
    }


def status(summary_row, today):
    """"valid", "expired" or "undated" for a list row on `today` (a date)."""
    until = _date(summary_row.get("valid_until"))
    if until is None:
        return "undated"
    return "valid" if today <= until else "expired"


MAX_DEPTH = 64


def _depth_ok(v, depth=0):
    """No deeper than MAX_DEPTH, checked without recursion (review R327 recheck)."""
    stack = [(v, depth)]
    while stack:
        x, d = stack.pop()
        if d > MAX_DEPTH:
            return False
        if isinstance(x, dict):
            stack.extend((y, d + 1) for y in x.values())
        elif isinstance(x, (list, tuple)):
            stack.extend((y, d + 1) for y in x)
    return True


def _by(by):
    try:
        return _text(by)
    except Exception:  # noqa: BLE001 - any object whose text cannot be read
        raise EstimateError("who saved the estimate must be plain text") from None


def _checked_package(pkg):
    if not isinstance(pkg, dict) or not isinstance(pkg.get("estimate"), dict):
        raise EstimateError("an estimate package needs its estimate details")
    if not _depth_ok(pkg):
        raise EstimateError(f"the estimate package is nested more than {MAX_DEPTH} levels deep")
    try:
        raw = json.dumps(pkg, ensure_ascii=False, allow_nan=False, sort_keys=True)
    except (TypeError, ValueError, RecursionError):   # review R327-2: too deep is refused too
        raise EstimateError("the estimate package has values that cannot be saved") from None
    if len(raw.encode("utf-8")) > MAX_PACKAGE_BYTES:
        raise EstimateError(f"the estimate package is over {MAX_PACKAGE_BYTES // 1_000_000} MB")
    out = json.loads(raw)   # a deep copy the caller cannot change afterwards
    _checked_client(out["estimate"])
    return out


def _record(estimate_id, version, pkg, by, now):
    return {"id": estimate_id, "version": version, "saved_at": now, "saved_by": _text(by),
            "summary": summary(pkg), "package": pkg}


def _now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _limit(limit):
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= LIST_LIMIT_MAX:
        raise EstimateError(f"the list shows 1 to {LIST_LIMIT_MAX} estimates")
    return limit


PENDING, APPROVED = "pending", "approved"
DAMAGED_APPROVAL = ("this version's approval record is damaged, so it stays pending; it is never replaced "
                    "automatically, so ask whoever looks after the estimate store to check it")
APPROVAL_LABEL = {PENDING: "Pending", APPROVED: "Approved"}


def _check_version(version):
    """Round 389: an approval always names its version (never "the newest"),
    so a person approves exactly the version they looked at."""
    if isinstance(version, bool) or not isinstance(version, int) or not 1 <= version <= 999_999:
        raise EstimateError("that estimate has no such version")
    return version


def _approval_record(estimate_id, version, by, now):
    by = _by(by)
    if not by:
        raise EstimateError("who approved the estimate must be named")
    return {"id": estimate_id, "version": version, "approved_by": by, "approved_at": now}


def _approval_fields(appr):
    """The three fields a version row carries for its approval (None: pending)."""
    if not appr:
        return {"approval": PENDING, "approved_by": "", "approved_at": ""}
    return {"approval": APPROVED, "approved_by": _text(appr.get("approved_by")),
            "approved_at": str(appr.get("approved_at") or "")}


def _approval_shape(d, estimate_id, version):
    """A well formed approval document, held or not (round 738)."""
    return (isinstance(d, dict) and d.get("id") == estimate_id and d.get("version") == version
            and isinstance(d.get("approved_by"), str) and d["approved_by"].strip()
            and isinstance(d.get("approved_at"), str) and d["approved_at"])


def _approval_ok(d, estimate_id, version):
    """Round 738 (review C731-1): an approval counts only once its version is held.
    A document store writes the approval with held False, holds the version, then
    sets held True; until then no reader (the send gate included) sees an approval.
    Approvals saved before round 738 carry no held field and stay approvals."""
    return _approval_shape(d, estimate_id, version) and d.get("held", True) is True


def approval_state(row_or_record):
    """ "approved" or "pending" for a version row or a record (anything else is pending)."""
    return APPROVED if isinstance(row_or_record, dict) and row_or_record.get("approval") == APPROVED else PENDING


def _row(rec, appr=None):
    return {"id": rec["id"], "version": rec["version"], "saved_at": rec["saved_at"],
            "saved_by": rec["saved_by"], **rec["summary"], **_approval_fields(appr)}


def _with_approval(rec, appr):
    out = copy.deepcopy(rec)
    out.update(_approval_fields(appr))
    return out


SENT_FIELDS = ("customer_id", "campaign", "campaign_name", "budget", "ad_groups", "monthly_budget",
               "daily_budget", "bid_strategy", "sent_at", "send_key")
SENT_AD_GROUPS_MAX = 100
SENT_CAMPAIGNS_MAX = 10   # round 638: one campaign per category, at most push.GROUPS_MAX categories
COMPARE_DAYS = 30
CID_RE = re.compile(r"[0-9]{10}")
NOT_APPROVED_SENT = "only an approved version can be recorded as sent"
SENT_TAKEN = "this version is already recorded as sent to that account with another campaign"


_COLLECTION_WORDS = {"campaigns": "campaign", "campaignBudgets": "budget", "adGroups": "ad group"}


def _resource(v, cid, collection, required=True):
    """A Google Ads resource name in this account and collection, ASCII digits only."""
    if v in (None, "") and not required:
        return ""
    if not isinstance(v, str) or not re.fullmatch(rf"customers/{cid}/{collection}/[0-9]{{1,19}}", v):
        word = _COLLECTION_WORDS[collection]   # review N617-3: plain words on the page
        raise EstimateError(f"the sent record's {word} is not a {word} in account {cid}")
    return v


def _money_or_none(v, top):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or not 0 < v <= top:
        raise EstimateError("the sent record's budget is not a plain positive number")
    return int(v) if float(v).is_integer() else float(v)


def _utc_time(v):
    if not isinstance(v, str) or len(v) > 40:
        raise EstimateError("the sent record needs the time it was sent")
    try:
        t = datetime.datetime.fromisoformat(v)
        if t.tzinfo is None:
            raise EstimateError("the sent record's time must say its time zone")
        return t.astimezone(datetime.timezone.utc).replace(microsecond=0).isoformat()
    except (ValueError, OverflowError):   # review R617-B1: a time at the edge of the calendar is unreadable, never a crash
        raise EstimateError("the sent record needs the time it was sent") from None


def _sent_campaigns(rows, cid, first, monthly):
    """Round 638: the campaigns of a one campaign per category send, each with
    its own campaign, name, budget, ad groups and monthly and daily budget, in
    campaign order. The first is the record's own campaign (what a retried
    record and the send log match on); no campaign twice; when every monthly
    budget is known they add up to the record's plan to the cent."""
    if not isinstance(rows, list) or not 2 <= len(rows) <= SENT_CAMPAIGNS_MAX:
        raise EstimateError(f"the sent record takes 2 to {SENT_CAMPAIGNS_MAX} campaigns")
    out = []
    for r in rows:
        if not isinstance(r, dict):
            raise EstimateError("a campaign in the sent record is not readable")
        groups = r.get("ad_groups") if r.get("ad_groups") is not None else []
        if not isinstance(groups, list) or len(groups) > SENT_AD_GROUPS_MAX:
            raise EstimateError(f"the sent record takes at most {SENT_AD_GROUPS_MAX} ad groups a campaign")
        out.append({
            "campaign": _resource(r.get("campaign"), cid, "campaigns"),
            "campaign_name": _text(r.get("campaign_name"))[:255],
            "budget": _resource(r.get("budget"), cid, "campaignBudgets", required=False),
            "ad_groups": [_resource(g, cid, "adGroups") for g in groups],
            "monthly_budget": _money_or_none(r.get("monthly_budget"), 100_000_000),
            "daily_budget": _money_or_none(r.get("daily_budget"), 100_000_000),
        })
    if out[0]["campaign"] != first:
        raise EstimateError("the sent record's first campaign must be its own campaign")
    if len({c["campaign"] for c in out}) != len(out):
        raise EstimateError("the sent record names a campaign twice")
    parts = [c["monthly_budget"] for c in out]
    if monthly is not None and all(m is not None for m in parts):
        if sum(round(m * 100) for m in parts) != round(monthly * 100):
            raise EstimateError("the sent record's campaign budgets do not add up to its plan")
    return out


def sent_record(estimate_id, version, sent, by, now=None):
    """The checked sent record for one version and account (raises EstimateError).

    `sent` is a dict: customer_id (10 digits, dashes and spaces ignored),
    campaign (customers/<id>/campaigns/<n>), campaign_name, budget
    (customers/<id>/campaignBudgets/<n> or empty), ad_groups (at most 100
    customers/<id>/adGroups/<n>), monthly_budget and daily_budget (the tier and
    its daily budget, or None), bid_strategy, sent_at (ISO time with its zone)
    and send_key (what the host's send log matched the send on).

    Round 638: a one campaign per category send also keeps `campaigns`, a list
    of 2 to SENT_CAMPAIGNS_MAX rows ({campaign, campaign_name, budget,
    ad_groups, monthly_budget, daily_budget}, checked like the record's own),
    the first being the record's own campaign. A record without it reads
    exactly as before."""
    _check_id(estimate_id)
    version = _check_version(version)
    by = _by(by)
    if not by:
        raise EstimateError("who recorded the send must be named")
    if not isinstance(sent, dict):
        raise EstimateError("the sent record is not readable")
    raw = sent.get("customer_id")
    cid = re.sub(r"[-\s]", "", raw) if isinstance(raw, str) else ""
    if not CID_RE.fullmatch(cid):
        raise EstimateError("the sent record needs the Google Ads account, 10 digits")
    groups = sent.get("ad_groups") if sent.get("ad_groups") is not None else []
    if not isinstance(groups, list) or len(groups) > SENT_AD_GROUPS_MAX:
        raise EstimateError(f"the sent record takes at most {SENT_AD_GROUPS_MAX} ad groups")
    out = {
        "id": estimate_id, "version": version, "customer_id": cid,
        "campaign": _resource(sent.get("campaign"), cid, "campaigns"),
        "campaign_name": _text(sent.get("campaign_name"))[:255],
        "budget": _resource(sent.get("budget"), cid, "campaignBudgets", required=False),
        "ad_groups": [_resource(g, cid, "adGroups") for g in groups],
        "monthly_budget": _money_or_none(sent.get("monthly_budget"), 100_000_000),
        "daily_budget": _money_or_none(sent.get("daily_budget"), 100_000_000),
        "bid_strategy": _text(sent.get("bid_strategy"))[:60],
        "sent_at": _utc_time(sent.get("sent_at")),
        "send_key": _text(sent.get("send_key"))[:120],
        "recorded_by": by, "recorded_at": now or _now(),
    }
    if sent.get("campaigns") is not None:
        out["campaigns"] = _sent_campaigns(sent.get("campaigns"), cid, out["campaign"], out["monthly_budget"])
    return out


def _sent_ok(d, estimate_id, version=None):
    """A stored sent record that still reads as one (a damaged one is left out)."""
    if not isinstance(d, dict) or d.get("id") != estimate_id or (version is not None and d.get("version") != version):
        return False
    try:
        again = sent_record(estimate_id, d.get("version"), d, d.get("recorded_by"), now=d.get("recorded_at"))
    except EstimateError:
        return False
    keys = SENT_FIELDS + (("campaigns",) if "campaigns" in again or "campaigns" in d else ())
    return isinstance(d.get("recorded_at"), str) and all(again.get(k) == d.get(k) for k in keys)


def _same_send(a, b):
    return a["campaign"] == b["campaign"]


def _sorted_sent(rows):
    return sorted(rows, key=lambda r: (r["version"], r["sent_at"], r["customer_id"]))


def compare_from(record, date=None):
    """The first day (YYYY-MM-DD) a 30 day comparison of the forecast with
    the campaign's real results can cover in full: 30 days after it was sent.
    Ads are created paused, so the real start is when a person turns them on;
    this is the earliest the comparison makes sense. The day is the UTC date of
    the send, or `date` (YYYY-MM-DD) when the host passes the send's date in its
    own time zone, so the screen counts from the same day it shows as sent."""
    if date is not None:
        try:
            return (datetime.date.fromisoformat(str(date)) + datetime.timedelta(days=COMPARE_DAYS)).isoformat()
        except (ValueError, OverflowError):
            raise EstimateError("the sent record's date is not a date") from None
    t = datetime.datetime.fromisoformat(_utc_time(record.get("sent_at") if isinstance(record, dict) else None))
    try:
        return (t.date() + datetime.timedelta(days=COMPARE_DAYS)).isoformat()
    except OverflowError:
        raise EstimateError("the sent record's time is too far ahead to compare") from None


# Round 829 (circles audit Nov 14, rank 19, slice 1): the comparison kept on the estimate.
COMPARE_ROWS_MAX = 40
COMPARE_CATEGORIES_MAX = 20
COMPARE_NUMBER_MAX = 1e12
COMPARE_METRIC_MAX = 60
COMPARE_STATES = ("partial", "complete")            # actuals.PARTIAL and actuals.COMPLETE; not_started is never kept
COMPARE_VERDICTS = ("within", "above", "below", "")
COMPARE_TOTALS = ("clicks", "cost", "conversions")
COMPARISON_FIELDS = ("customer_id", "campaign", "compared_on", "state", "window", "tier", "share", "category_ids",
                     "category_name") + COMPARE_TOTALS + ("rows",)
NO_SEND_TO_COMPARE = "this version has no record of a send of that campaign to that account"
DAMAGED_COMPARISON = ("this comparison on the estimate is damaged; it is never replaced automatically, "
                      "so ask whoever looks after the estimate store to check it")
_CAMPAIGN_OF = re.compile(r"customers/([0-9]{10})/campaigns/([0-9]{1,19})")


def _cmp_day(v, what):
    if not isinstance(v, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v):
        raise EstimateError(f"the comparison's {what} is not a date")
    try:
        return datetime.date.fromisoformat(v)
    except ValueError:
        raise EstimateError(f"the comparison's {what} is not a date") from None


def _cmp_number(v, what, none_ok=True, top=COMPARE_NUMBER_MAX):
    """A finite number from 0 to `top` (None when allowed). Floats keep 4 places,
    so a stored comparison reads back exactly the same."""
    if v is None and none_ok:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= top:
        raise EstimateError(f"the comparison's {what} is not a plain number")
    return v if isinstance(v, int) else round(float(v), 4)


def _cmp_categories(v):
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > COMPARE_CATEGORIES_MAX:
        raise EstimateError(f"the comparison takes at most {COMPARE_CATEGORIES_MAX} category ids")
    out = []
    for x in v:
        if isinstance(x, str) and re.fullmatch(r"[0-9]{1,12}", x):
            x = int(x)
        if isinstance(x, bool) or not isinstance(x, int) or not 0 < x < 10 ** 12:
            raise EstimateError("a category id in the comparison is not a plain number")
        if x not in out:
            out.append(x)
    return out


def _cmp_totals(v, what):
    if v is None:
        return {"forecast": None, "actual": None}
    if not isinstance(v, dict):
        raise EstimateError(f"the comparison's {what} are not readable")
    return {"forecast": _cmp_number(v.get("forecast"), what), "actual": _cmp_number(v.get("actual"), what)}


def _cmp_rows(rows):
    if rows is None:
        return []
    if not isinstance(rows, list) or len(rows) > COMPARE_ROWS_MAX:
        raise EstimateError(f"the comparison takes at most {COMPARE_ROWS_MAX} rows")
    out = []
    for r in rows:
        if not isinstance(r, dict):
            raise EstimateError("a row of the comparison is not readable")
        metric = _text(r.get("metric"))[:COMPARE_METRIC_MAX]
        if not metric:
            raise EstimateError("a row of the comparison does not say what it measures")
        verdict = r.get("verdict") if r.get("verdict") is not None else ""
        if verdict not in COMPARE_VERDICTS:
            raise EstimateError("a row of the comparison has a verdict that is not one")
        out.append({"metric": metric, **{k: _cmp_number(r.get(k), "row values") for k in ("forecast", "low", "high", "actual")},
                    "verdict": verdict})
    return out


def comparison_record(estimate_id, version, comparison, by, now=None):
    """The checked comparison for one version (raises EstimateError).

    `comparison` is a dict: customer_id (10 digits, dashes and spaces ignored),
    campaign (customers/<id>/campaigns/<n>, the campaign compared), compared_on
    (the account's own day the comparison was made, YYYY-MM-DD), state
    (partial or complete), window ({start, end, days}: the days compared, 1 to
    30, ending before compared_on), tier (the monthly budget compared against),
    share (the campaign's share of the plan, above 0 up to 1; 1 for a one
    campaign send), category_ids and category_name (the estimate's), clicks,
    cost and conversions (each {forecast, actual}, a number or None) and rows
    (at most COMPARE_ROWS_MAX {metric, forecast, low, high, actual, verdict}).
    Anything else in it is dropped."""
    _check_id(estimate_id)
    version = _check_version(version)
    by = _by(by)
    if not by:
        raise EstimateError("who kept the comparison must be named")
    if not isinstance(comparison, dict):
        raise EstimateError("the comparison is not readable")
    raw = comparison.get("customer_id")
    cid = re.sub(r"[-\s]", "", raw) if isinstance(raw, str) else ""
    if not CID_RE.fullmatch(cid):
        raise EstimateError("the comparison needs the Google Ads account, 10 digits")
    camp = comparison.get("campaign")
    m = _CAMPAIGN_OF.fullmatch(camp) if isinstance(camp, str) else None
    if not m or m.group(1) != cid:
        raise EstimateError(f"the comparison's campaign is not a campaign in account {cid}")
    on = _cmp_day(comparison.get("compared_on"), "day")
    state = comparison.get("state")
    if state not in COMPARE_STATES:
        raise EstimateError("only a comparison with results can be kept")
    w = comparison.get("window")
    if not isinstance(w, dict):
        raise EstimateError("the comparison needs the days it compared")
    start, end = _cmp_day(w.get("start"), "first day"), _cmp_day(w.get("end"), "last day")
    days = w.get("days")
    if (isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= COMPARE_DAYS
            or not start <= end < on or (end - start).days + 1 != days):
        raise EstimateError("the comparison's days do not add up")
    tier = _cmp_number(comparison.get("tier"), "tier", none_ok=False, top=100_000_000)
    if not tier:
        raise EstimateError("the comparison's tier is not a plain number")
    share = comparison.get("share", 1)
    if isinstance(share, bool) or not isinstance(share, (int, float)) or not math.isfinite(share) or not 0 < share <= 1:
        raise EstimateError("the comparison's share of the plan is not a plain number")
    # Review note N829-1: a share that rounds to 0 would be kept and then refused on read.
    if not isinstance(share, int) and round(float(share), 6) <= 0:
        raise EstimateError("the comparison's share of the plan is too small to keep")
    out = {
        "id": estimate_id, "version": version, "customer_id": cid, "campaign": camp, "compared_on": on.isoformat(),
        "state": state, "window": {"start": start.isoformat(), "end": end.isoformat(), "days": days},
        "tier": tier, "share": share if isinstance(share, int) else round(float(share), 6),
        "category_ids": _cmp_categories(comparison.get("category_ids")),
        "category_name": _text(comparison.get("category_name")),
        **{k: _cmp_totals(comparison.get(k), k) for k in COMPARE_TOTALS},
        "rows": _cmp_rows(comparison.get("rows")),
        "recorded_by": by, "recorded_at": now or _now(),
    }
    return out


def comparison_key(rec):
    """(customer id, campaign, compared_on): one comparison a day for a campaign."""
    return rec["customer_id"], rec["campaign"], rec["compared_on"]


def _comparison_name(rec):
    """The key as plain characters: <version>_<account>_<campaign number>_<YYYYMMDD>."""
    return f"{rec['version']}_{rec['customer_id']}_{rec['campaign'].rsplit('/', 1)[1]}_{rec['compared_on'].replace('-', '')}"


def _comparison_ok(d, estimate_id, version=None):
    """A stored comparison that still reads as one (a damaged one is left out)."""
    if not isinstance(d, dict) or d.get("id") != estimate_id or (version is not None and d.get("version") != version):
        return False
    try:
        again = comparison_record(estimate_id, d.get("version"), d, d.get("recorded_by"), now=d.get("recorded_at"))
    except EstimateError:
        return False
    return (isinstance(d.get("recorded_at"), str) and again.get("recorded_by") == d.get("recorded_by")
            and all(again.get(k) == d.get(k) for k in COMPARISON_FIELDS))


def _sent_covers(sent, rec):
    """True when a good sent record of this version and account names the compared campaign."""
    if not _sent_ok(sent, rec["id"], rec["version"]) or sent.get("customer_id") != rec["customer_id"]:
        return False
    names = [sent.get("campaign")] + [c.get("campaign") for c in sent.get("campaigns") or [] if isinstance(c, dict)]
    return rec["campaign"] in names


def _sorted_comparisons(rows):
    return sorted(rows, key=lambda r: (r["version"], r["compared_on"], r["customer_id"], r["campaign"]))


# Round 837 (review C829-1): `comparisons` returns the whole requested history. The
# document store asks for the version first and then reads it in pages of
# COMPARISONS_PAGE documents, in document id order. A request that finds more than
# COMPARISONS_MAX stored comparisons is refused in every store, never answered in part
# (one a day for each campaign sent is far below it).
COMPARISONS_PAGE = LIST_LIMIT_MAX
COMPARISONS_MAX = 10_000
TOO_MANY_COMPARISONS = (f"this estimate has more than {COMPARISONS_MAX:,} kept comparisons for that request, "
                        "so they are not read; ask whoever looks after the estimate store to check it")


def _within_ceiling(n):
    if n > COMPARISONS_MAX:
        raise EstimateError(TOO_MANY_COMPARISONS)


# Round 837 (review note R837-1): `comparisons(estimate_id, newest=n)` reads at most n
# stored comparisons, those of the latest account days (`compared_on`), and returns the
# good ones among them, oldest first. It is for a bounded read of the whole estimate
# (the calibration scan), so it does not take a version, and the ceiling does not apply.
NEWEST_WITH_VERSION = "the newest comparisons are read for the whole estimate, not for one version"


def _check_newest(newest, version):
    if newest is None:
        return None
    if isinstance(newest, bool) or not isinstance(newest, int) or not 1 <= newest <= COMPARISONS_MAX:
        raise EstimateError(f"newest must be a whole number from 1 to {COMPARISONS_MAX:,}")
    if version is not None:
        raise EstimateError(NEWEST_WITH_VERSION)
    return newest


def _newest_first(r):
    return (r["compared_on"], r["version"], r["customer_id"], r["campaign"])


# Round 723 (decisions Nov 8 item 2.5): only a pending version that was never sent
# can be deleted; anything with an approval or a sent record (even a damaged one) stays.
APPROVED_NO_DELETE = "an approved version cannot be deleted"
SENT_NO_DELETE = "a version that was sent cannot be deleted"
# Round 723: the newest version goes only when it is the only one, so a version number
# that was printed or shared is never given to a later save.
NEWEST_NO_DELETE = "the newest version can be deleted only when it is the only version"


def _deleted_by(by):
    by = _by(by)
    if not by:
        raise EstimateError("who deleted the version must be named")
    return by


def _locked(method):
    """Round 731: run a store method holding the store's own lock (`self._lock`)."""
    def run(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    run.__name__, run.__doc__ = method.__name__, method.__doc__
    return run


# Round 731 (review C723-1): the document store's conditional writes.
TRIES = 8
# Review R731-5: the approval document may exist but its version could not be held.
APPROVAL_UNSURE = "the approval could not be confirmed; check the estimate before approving again"
# Round 738 (review note): an approval whose version hold never finished refuses a delete too.
APPROVAL_UNFINISHED_NO_DELETE = ("an approval of this version did not finish; approve it again "
                                 "or check the estimate before deleting")


def _precondition(ref, stamp):
    """Firestore's last update time precondition for a write to `ref`, made by the
    document's own client (`write_option`), so this package imports nothing but
    the standard library. A client without it gets a dict, which the test fake
    checks and the real client refuses, so a real write never goes out unconditioned."""
    make = getattr(getattr(ref, "_client", None), "write_option", None)
    if callable(make):
        return make(last_update_time=stamp)
    return {"last_update_time": stamp}


def _conflict(exc):
    """A rival changed or removed the document first (a lost race, not an outage)."""
    return type(exc).__name__ in ("AlreadyExists", "Conflict", "Exists", "FailedPrecondition", "Aborted", "NotFound")


class MemoryStore:
    """Round 731 (review C723-1): every call holds one lock, so a delete never
    interleaves with an approval, a sent record or a save."""

    def __init__(self):
        self._v = {}
        self._a = {}
        self._s = {}
        self._c = {}   # round 829: comparisons
        self._lock = threading.RLock()

    @_locked
    def save(self, pkg, *, by, estimate_id=None):
        pkg, by = _checked_package(pkg), _by(by)
        if estimate_id is None:
            estimate_id = new_id()
        elif _check_id(estimate_id) not in self._v:
            raise EstimateError("no saved estimate has that id")
        vs = self._v.get(estimate_id, [])
        rec = _record(estimate_id, (vs[-1]["version"] if vs else 0) + 1, pkg, by, _now())   # review R327-1
        self._v[estimate_id] = vs + [rec]
        return _with_approval(rec, None)

    @_locked
    def versions(self, estimate_id):
        vs = self._v.get(_check_id(estimate_id))
        if not vs:
            raise EstimateError("no saved estimate has that id")
        return [_row(r, self._a.get((estimate_id, r["version"]))) for r in vs]

    @_locked
    def approve(self, estimate_id, version, *, by):
        vs = self._v.get(_check_id(estimate_id))
        if not vs:
            raise EstimateError("no saved estimate has that id")
        version = _check_version(version)
        if all(r["version"] != version for r in vs):
            raise EstimateError("that estimate has no such version")
        rec = _approval_record(estimate_id, version, by, _now())
        return copy.deepcopy(self._a.setdefault((estimate_id, version), rec))   # the first approval stands

    @_locked
    def approval(self, estimate_id, version):
        _check_id(estimate_id)
        a = self._a.get((estimate_id, _check_version(version)))
        return copy.deepcopy(a) if a else None

    @_locked
    def record_sent(self, estimate_id, version, sent, *, by):
        rec = sent_record(estimate_id, version, sent, by)
        if self.approval(estimate_id, rec["version"]) is None:
            raise EstimateError(NOT_APPROVED_SENT)
        k = (estimate_id, rec["version"], rec["customer_id"])
        have = self._s.setdefault(k, rec)
        if have is not rec and not _same_send(have, rec):
            raise EstimateError(SENT_TAKEN)
        return copy.deepcopy(have)   # a retried record of the same send returns the first

    @_locked
    def sent_records(self, estimate_id, version=None):
        _check_id(estimate_id)
        if version is not None:
            version = _check_version(version)
        if estimate_id not in self._v:
            raise EstimateError("no saved estimate has that id")
        return copy.deepcopy(_sorted_sent([r for (e, v, _c), r in self._s.items()
                                           if e == estimate_id and (version is None or v == version)]))

    @_locked
    def record_comparison(self, estimate_id, version, comparison, *, by):
        """Round 829: keep a 30 day comparison; the same campaign the same account day returns the first."""
        rec = comparison_record(estimate_id, version, comparison, by)
        vs = self._v.get(estimate_id)
        if not vs:
            raise EstimateError("no saved estimate has that id")
        if all(r["version"] != rec["version"] for r in vs):
            raise EstimateError("that estimate has no such version")
        if not _sent_covers(self._s.get((estimate_id, rec["version"], rec["customer_id"])), rec):
            raise EstimateError(NO_SEND_TO_COMPARE)
        return copy.deepcopy(self._c.setdefault((estimate_id, rec["version"]) + comparison_key(rec), rec))

    @_locked
    def comparisons(self, estimate_id, version=None, *, newest=None):
        _check_id(estimate_id)
        if version is not None:
            version = _check_version(version)
        newest = _check_newest(newest, version)
        if estimate_id not in self._v:
            raise EstimateError("no saved estimate has that id")
        rows = [r for (e, v, *_k), r in self._c.items() if e == estimate_id and (version is None or v == version)]
        if newest is not None:
            rows = sorted(rows, key=_newest_first, reverse=True)[:newest]
        else:
            _within_ceiling(len(rows))
        return copy.deepcopy(_sorted_comparisons(rows))

    @_locked
    def get(self, estimate_id, version=None):
        vs = self._v.get(_check_id(estimate_id))
        if not vs:
            raise EstimateError("no saved estimate has that id")
        if version is None:
            rec = vs[-1]
        else:
            rec = next((r for r in vs if not isinstance(version, bool) and r["version"] == version), None)
            if rec is None:
                raise EstimateError("that estimate has no such version")
        return _with_approval(rec, self._a.get((estimate_id, rec["version"])))

    @_locked
    def delete_pending(self, estimate_id, version, *, by):
        """Round 723: remove one pending version that was never sent. Nothing else changes."""
        _check_id(estimate_id)
        version = _check_version(version)
        _deleted_by(by)
        vs = self._v.get(estimate_id)
        if not vs:
            raise EstimateError("no saved estimate has that id")
        if all(r["version"] != version for r in vs):
            raise EstimateError("that estimate has no such version")
        if len(vs) > 1 and version == max(r["version"] for r in vs):
            raise EstimateError(NEWEST_NO_DELETE)
        if any(e == estimate_id and v == version for (e, v, _c) in self._s):
            raise EstimateError(SENT_NO_DELETE)
        if (estimate_id, version) in self._a:
            raise EstimateError(APPROVED_NO_DELETE)
        rest = [r for r in vs if r["version"] != version]
        if rest:
            self._v[estimate_id] = rest
        else:
            del self._v[estimate_id]
        return {"id": estimate_id, "version": version, "estimate_left": not rest}

    @_locked
    def list(self, limit=100):
        rows = [_row(vs[-1], self._a.get((k, vs[-1]["version"]))) for k, vs in self._v.items()]
        rows.sort(key=lambda r: (r["saved_at"], r["id"]), reverse=True)
        return rows[:_limit(limit)]


class FolderStore:
    """<folder>/<estimate id>/v<n>.json, each published once and never replaced.

    A version is written to a temporary file in the estimate's folder, flushed
    to disk, then published with a hard link to v<n>.json, which fails if that
    name exists (create only, and a reader never sees a half written version).
    The temporary name is then removed; nothing else is ever removed. Round
    389: an approval is <folder>/<estimate id>/a<n>.json, published the same
    create only way, so the first approval of a version stands. Folders
    and files that are symbolic links are refused, so nothing is read or
    written outside the store (review R327-3 and R327-O1)."""

    _VERSION_RE = re.compile(r"v([1-9][0-9]*)\.json")
    _APPROVAL = "a{}.json"

    def __init__(self, folder):
        self.folder = os.path.abspath(str(folder))

    _PROCESS_LOCKS = {}
    _PROCESS_LOCKS_GUARD = threading.Lock()

    @contextmanager
    def _writing(self, message, make=False):
        """Round 731 (review C723-1): one write at a time in this store, so a delete
        never interleaves with an approval, a sent record or a save. A lock in this
        process, and a lock on the store's folder itself that other processes share
        (no lock file is made, so the folder holds only estimates). A store whose
        folder is not there yet has nothing to race; a save makes the folder first."""
        with FolderStore._PROCESS_LOCKS_GUARD:
            lock = FolderStore._PROCESS_LOCKS.setdefault(self.folder, threading.Lock())
        with lock:
            fd = None
            if fcntl is not None:
                try:
                    if make:
                        os.makedirs(self.folder, exist_ok=True)
                    if os.path.isdir(self.folder):
                        fd = os.open(self.folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                        fcntl.flock(fd, fcntl.LOCK_EX)
                except OSError:
                    if fd is not None:
                        os.close(fd)
                    raise EstimateError(message) from None
            try:
                yield
            finally:
                if fd is not None:
                    os.close(fd)   # closing the folder releases its lock

    def _dir(self, estimate_id):
        d = os.path.join(self.folder, _check_id(estimate_id))
        if os.path.islink(d):
            raise EstimateError("a saved estimate could not be read")
        return d

    def _version_numbers(self, d):
        try:
            names = os.listdir(d)
        except (FileNotFoundError, NotADirectoryError):
            return []
        except OSError:
            raise EstimateError("the estimate folder could not be read") from None
        return sorted(int(m.group(1)) for m in (self._VERSION_RE.fullmatch(n) for n in names) if m)

    def _read(self, d, version, estimate_id):
        try:
            fd = os.open(os.path.join(d, f"v{version}.json"), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError, RecursionError):
            raise EstimateError("a saved estimate could not be read") from None
        if (not isinstance(rec, dict) or rec.get("id") != estimate_id or rec.get("version") != version
                or not isinstance(rec.get("summary"), dict) or "package" not in rec or not isinstance(rec.get("saved_at"), str)):
            raise EstimateError("a saved estimate could not be read")
        rec["saved_by"] = _text(rec.get("saved_by"))
        return rec

    def _readable(self, d, estimate_id):
        """[(version, record)] for every version that reads cleanly, oldest first."""
        out = []
        for n in self._version_numbers(d):
            try:
                out.append((n, self._read(d, n, estimate_id)))
            except EstimateError:
                continue   # a damaged version never hides the others
        return out

    def save(self, pkg, *, by, estimate_id=None):
        pkg, by = _checked_package(pkg), _by(by)
        summary(pkg)   # review R327-1: anything that would fail does so before a folder is made
        with self._writing("the estimate could not be saved to its folder", make=True):
            try:
                if estimate_id is None:
                    for _ in range(5):
                        estimate_id = new_id()
                        try:
                            os.makedirs(self._dir(estimate_id), exist_ok=False)
                            break
                        except FileExistsError:
                            continue
                    else:
                        raise EstimateError("could not make a new estimate id; try again")
                elif not os.path.isdir(self._dir(estimate_id)) or not self._version_numbers(self._dir(estimate_id)):
                    # Review R723-1: a folder left with no version (its only version was deleted and
                    # the folder could not go) is no estimate, so a stale tab never starts a new v1 in it.
                    raise EstimateError("no saved estimate has that id")
                d = self._dir(estimate_id)
                # The record carries its own number, so each try writes the next free
                # number and publishes it only if nobody took that number meanwhile.
                for _ in range(20):
                    nums = self._version_numbers(d)
                    v = (nums[-1] if nums else 0) + 1
                    rec = _record(estimate_id, v, pkg, by, _now())
                    data = json.dumps(rec, ensure_ascii=False, indent=1).encode("utf-8")
                    got = self._publish_as(d, data, v)
                    if got:
                        return _with_approval(rec, None)
                raise EstimateError("the estimate is being saved by someone else; try again")
            except OSError:
                raise EstimateError("the estimate could not be saved to its folder") from None

    def _publish_as(self, d, data, v, name=None):
        """Publish data as exactly v<v>.json (or `name`); False when that name was taken meanwhile."""
        tmp = os.path.join(d, f".tmp-{secrets.token_hex(8)}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(tmp, os.path.join(d, name or f"v{v}.json"))
            except FileExistsError:
                return False
            return True
        finally:
            try:
                os.unlink(tmp)   # only the temporary name; the published version stays
            except OSError:
                pass

    def _approval_in(self, d, estimate_id, version):
        """The approval record of a version, or None (a damaged one counts as none)."""
        try:
            fd = os.open(os.path.join(d, self._APPROVAL.format(version)), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, encoding="utf-8") as fh:
                rec = json.load(fh)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError):
            return None
        return rec if _approval_ok(rec, estimate_id, version) else None

    def versions(self, estimate_id):
        d = self._dir(estimate_id)
        recs = self._readable(d, estimate_id)
        if not recs:
            raise EstimateError("no saved estimate has that id")
        return [_row(r, self._approval_in(d, estimate_id, n)) for n, r in recs]

    def approve(self, estimate_id, version, *, by):
        d = self._dir(estimate_id)
        version = _check_version(version)
        with self._writing("the approval could not be saved to its folder"):
            if version not in self._version_numbers(d):
                raise EstimateError("that estimate has no such version" if self._version_numbers(d)
                                    else "no saved estimate has that id")
            self._read(d, version, estimate_id)   # a damaged version is never approved
            rec = _approval_record(estimate_id, version, by, _now())
            try:
                if not self._publish_as(d, json.dumps(rec, ensure_ascii=False).encode("utf-8"), version,
                                        name=self._APPROVAL.format(version)):
                    got = self._approval_in(d, estimate_id, version)
                    if got is None:   # review R389-F2: a damaged approval file is never replaced
                        raise EstimateError(DAMAGED_APPROVAL)
                    return got   # someone approved it first: their approval stands
            except OSError:
                raise EstimateError("the approval could not be saved to its folder") from None
            return rec

    def approval(self, estimate_id, version):
        return self._approval_in(self._dir(estimate_id), estimate_id, _check_version(version))

    _SENT = "s{}_{}.json"
    _SENT_RE = re.compile(r"s([1-9][0-9]*)_([0-9]{10})\.json")

    def _sent_in(self, d, name):
        try:
            fd = os.open(os.path.join(d, name), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError):
            return False   # damaged: never replaced, never read as a record

    def record_sent(self, estimate_id, version, sent, *, by):
        d = self._dir(estimate_id)
        rec = sent_record(estimate_id, version, sent, by)
        with self._writing("the sent record could not be saved to its folder"):
            if self._approval_in(d, estimate_id, rec["version"]) is None:
                raise EstimateError(NOT_APPROVED_SENT)
            name = self._SENT.format(rec["version"], rec["customer_id"])
            try:
                if self._publish_as(d, json.dumps(rec, ensure_ascii=False).encode("utf-8"), rec["version"], name=name):
                    return rec
            except OSError:
                raise EstimateError("the sent record could not be saved to its folder") from None
            have = self._sent_in(d, name)
            if not _sent_ok(have, estimate_id, rec["version"]):
                raise EstimateError("this version's sent record for that account is damaged; it is never replaced "
                                    "automatically, so ask whoever looks after the estimate store to check it")
            if not _same_send(have, rec):
                raise EstimateError(SENT_TAKEN)
            return have

    def sent_records(self, estimate_id, version=None):
        d = self._dir(estimate_id)
        if version is not None:
            version = _check_version(version)
        if not self._version_numbers(d):
            raise EstimateError("no saved estimate has that id")
        try:
            names = os.listdir(d)
        except OSError:
            raise EstimateError("the estimate folder could not be read") from None
        out = []
        for n in names:
            m = self._SENT_RE.fullmatch(n)
            if not m or (version is not None and int(m.group(1)) != version):
                continue
            r = self._sent_in(d, n)
            if _sent_ok(r, estimate_id, int(m.group(1))) and r["customer_id"] == m.group(2):
                out.append(r)
        return _sorted_sent(out)

    # Round 829: c<version>_<account>_<campaign number>_<YYYYMMDD>.json, published create only.
    _COMPARISON = "c{}.json"
    _COMPARISON_RE = re.compile(r"c(([1-9][0-9]*)_[0-9]{10}_[0-9]{1,19}_[0-9]{8})\.json")

    def record_comparison(self, estimate_id, version, comparison, *, by):
        """Round 829: keep a 30 day comparison; the same campaign the same account day returns the first.
        A damaged file under the same name is never replaced."""
        d = self._dir(estimate_id)
        rec = comparison_record(estimate_id, version, comparison, by)
        with self._writing("the comparison could not be saved to its folder"):
            nums = self._version_numbers(d)
            if not nums:
                raise EstimateError("no saved estimate has that id")
            if rec["version"] not in nums:
                raise EstimateError("that estimate has no such version")
            if not _sent_covers(self._sent_in(d, self._SENT.format(rec["version"], rec["customer_id"])), rec):
                raise EstimateError(NO_SEND_TO_COMPARE)
            name = self._COMPARISON.format(_comparison_name(rec))
            try:
                if self._publish_as(d, json.dumps(rec, ensure_ascii=False).encode("utf-8"), rec["version"], name=name):
                    return rec
            except OSError:
                raise EstimateError("the comparison could not be saved to its folder") from None
            have = self._sent_in(d, name)
            if not _comparison_ok(have, estimate_id, rec["version"]) or comparison_key(have) != comparison_key(rec):
                raise EstimateError(DAMAGED_COMPARISON)
            return have   # the first comparison of the day stands

    def comparisons(self, estimate_id, version=None, *, newest=None):
        d = self._dir(estimate_id)
        if version is not None:
            version = _check_version(version)
        newest = _check_newest(newest, version)
        if not self._version_numbers(d):
            raise EstimateError("no saved estimate has that id")
        try:
            names = os.listdir(d)
        except OSError:
            raise EstimateError("the estimate folder could not be read") from None
        matched = []
        for n in names:
            m = self._COMPARISON_RE.fullmatch(n)
            if m and (version is None or int(m.group(2)) == version):
                matched.append((n, m))
        if newest is not None:   # round 837 (R837-1): only the files of the latest days are read
            matched = sorted(matched, key=lambda nm: (nm[0][-13:-5], int(nm[1].group(2)), nm[0]), reverse=True)[:newest]
        else:
            _within_ceiling(len(matched))   # round 837: the same ceiling as the other stores
        out = []
        for n, m in matched:
            r = self._sent_in(d, n)
            if _comparison_ok(r, estimate_id, int(m.group(2))) and _comparison_name(r) == m.group(1):
                out.append(r)
        return _sorted_comparisons(out)

    def get(self, estimate_id, version=None):
        d = self._dir(estimate_id)
        if version is None:
            recs = self._readable(d, estimate_id)
            if not recs:
                raise EstimateError("no saved estimate has that id")
            n, rec = recs[-1]
            return _with_approval(rec, self._approval_in(d, estimate_id, n))
        if isinstance(version, bool) or not isinstance(version, int) or version not in self._version_numbers(d):
            raise EstimateError("that estimate has no such version")
        return _with_approval(self._read(d, version, estimate_id), self._approval_in(d, estimate_id, version))

    def delete_pending(self, estimate_id, version, *, by):
        """Round 723: remove one pending, never sent version: only its v<n>.json in
        this estimate's own folder. The folder goes too when no version is left
        in it (and nothing else is; a folder with anything else in it stays).
        An approval or sent file for the version, even a damaged one, refuses."""
        d = self._dir(estimate_id)
        version = _check_version(version)
        _deleted_by(by)
        with self._writing("that version could not be deleted from its folder"):
            nums = self._version_numbers(d)
            if not nums:
                raise EstimateError("no saved estimate has that id")
            if version not in nums:
                raise EstimateError("that estimate has no such version")
            if len(nums) > 1 and version == max(nums):
                raise EstimateError(NEWEST_NO_DELETE)
            try:
                names = os.listdir(d)
            except OSError:
                raise EstimateError("the estimate folder could not be read") from None
            if any((m := self._SENT_RE.fullmatch(n)) and int(m.group(1)) == version for n in names):
                raise EstimateError(SENT_NO_DELETE)
            if self._APPROVAL.format(version) in names:
                raise EstimateError(APPROVED_NO_DELETE)
            path = os.path.join(d, f"v{version}.json")
            if os.path.islink(path) or not os.path.isfile(path):
                raise EstimateError("that version could not be deleted")
            try:   # review R723-2: an approval or send that landed since the first look still refuses
                names = os.listdir(d)
            except OSError:
                raise EstimateError("the estimate folder could not be read") from None
            if self._APPROVAL.format(version) in names or any(
                    (m := self._SENT_RE.fullmatch(n)) and int(m.group(1)) == version for n in names):
                raise EstimateError(APPROVED_NO_DELETE if self._APPROVAL.format(version) in names else SENT_NO_DELETE)
            try:
                os.unlink(path)
            except OSError:
                raise EstimateError("that version could not be deleted from its folder") from None
            left = not self._version_numbers(d)
            if left:
                try:
                    os.rmdir(d)   # only when empty; anything else in it keeps the folder
                except OSError:
                    pass
            return {"id": estimate_id, "version": version, "estimate_left": left}

    def list(self, limit=100):
        """Newest first. Reads each estimate's newest readable version, so it
        suits a standalone install with hundreds of estimates; a host with
        thousands brings its own store over its database."""
        limit = _limit(limit)
        try:
            names = os.listdir(self.folder)
        except (FileNotFoundError, NotADirectoryError):
            return []
        except OSError:
            raise EstimateError("the estimate folder could not be read") from None
        rows = []
        for n in names:
            d = os.path.join(self.folder, n)
            if not ID_RE.fullmatch(n) or os.path.islink(d):
                continue
            recs = self._readable(d, n)
            if recs:
                rows.append(_row(recs[-1][1], self._approval_in(d, n, recs[-1][0])))
        rows.sort(key=lambda r: (r["saved_at"], r["id"]), reverse=True)
        return rows[:limit]


class DocumentStore:
    """Round 328: saved estimates in a document database (Firestore's calls).

      <col>/<estimate id>                    the list row of the newest version
      <col>/<estimate id>/versions/v000001   one document per version, made with
                                             create (never replaced)

    A version document holds the record with the package as JSON text, so any
    package the other stores take fits (Firestore refuses arrays inside arrays
    and some map keys) up to MAX_DOCUMENT_BYTES, under Firestore's 1 MiB limit.
    Round 389: <col>/<estimate id>/approvals/v000001 holds a version's approval,
    made with create, so the first approval stands. The list row of the newest
    version also carries `approved_version` and who and when (written after the
    approval; a save writes a fresh row without them, so a new version lists as
    Pending). The approval document is the truth: versions, get and approval
    read it, and the push gate reads it again before anything is built.

    The row is written after its version; if that write is lost, the next save
    and every read step past it (`_newest`), so a stale row only lags the list
    until the next save. Ids, versions and limits are checked before any call."""

    MAX_DOCUMENT_BYTES = 900_000
    VERSIONS = "versions"
    APPROVALS = "approvals"
    _PROBE = 20

    def __init__(self, collection):
        self.col = collection

    @staticmethod
    def _vid(v):
        return f"v{v:06d}"

    def _versions(self, estimate_id):
        _check_id(estimate_id)
        try:
            return self.col.document(estimate_id).collection(self.VERSIONS)
        except Exception:  # noqa: BLE001 - review R328-S1: never a raw error from the database client
            raise EstimateError("the saved estimates could not be read") from None

    def _head(self, estimate_id):
        try:
            snap = self.col.document(estimate_id).get()
        except Exception:  # noqa: BLE001 - a failed read is a plain sentence, never a raw error
            raise EstimateError("the saved estimates could not be read") from None
        d = snap.to_dict() if getattr(snap, "exists", False) else None
        return d if isinstance(d, dict) else None

    def _exists(self, vcol, v):
        try:
            return bool(getattr(vcol.document(self._vid(v)).get(), "exists", False))
        except Exception:  # noqa: BLE001
            raise EstimateError("the saved estimates could not be read") from None

    def _newest(self, estimate_id, head):
        """The newest version number: the row's, then any version saved past it."""
        v = head.get("version") if head else None
        v = v if isinstance(v, int) and not isinstance(v, bool) and v >= 1 else 0
        vcol = self._versions(estimate_id)
        if v == 0 and not self._exists(vcol, 1):
            return 0
        v = max(v, 1)
        for _ in range(self._PROBE):
            if not self._exists(vcol, v + 1):
                break
            v += 1
        return v

    def _read(self, estimate_id, v):
        try:
            snap = self._versions(estimate_id).document(self._vid(v)).get()
            d = snap.to_dict() if getattr(snap, "exists", False) else None
        except Exception:  # noqa: BLE001
            raise EstimateError("the saved estimates could not be read") from None
        if d is None:
            raise EstimateError("that estimate has no such version")
        try:
            if not isinstance(d, dict) or not isinstance(d.get("package_json"), str):
                raise ValueError
            pkg = json.loads(d["package_json"])
            rec = {"id": d["id"], "version": d["version"], "saved_at": d["saved_at"],
                   "saved_by": _text(d.get("saved_by")), "summary": d["summary"], "package": pkg}
        except (KeyError, TypeError, ValueError, RecursionError):
            raise EstimateError("a saved estimate could not be read") from None
        if (rec["id"] != estimate_id or rec["version"] != v or not isinstance(rec["summary"], dict)
                or not isinstance(rec["saved_at"], str) or not isinstance(pkg, dict)):
            raise EstimateError("a saved estimate could not be read")
        return rec

    def save(self, pkg, *, by, estimate_id=None):
        pkg, by = _checked_package(pkg), _by(by)
        raw = json.dumps(pkg, ensure_ascii=False, allow_nan=False, sort_keys=True)
        if len(raw.encode("utf-8")) > self.MAX_DOCUMENT_BYTES:
            raise EstimateError("the estimate package is too large to save here (900 KB at most)")
        summary(pkg)
        if estimate_id is None:
            estimate_id, start = new_id(), 0
            if self._head(estimate_id) is not None:
                raise EstimateError("could not make a new estimate id; try again")
        else:
            head = self._head(_check_id(estimate_id))
            start = self._newest(estimate_id, head)
            if start == 0:
                raise EstimateError("no saved estimate has that id")
        vcol = self._versions(estimate_id)
        for v in range(start + 1, start + 1 + self._PROBE):
            rec = _record(estimate_id, v, pkg, by, _now())
            body = {k: rec[k] for k in ("id", "version", "saved_at", "saved_by", "summary")}
            body["package_json"] = raw
            try:
                vcol.document(self._vid(v)).create(body)
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ not in ("AlreadyExists", "Conflict", "Exists"):
                    raise EstimateError("the estimate could not be saved") from None
                # Review R328-O3: a create whose answer was lost and was retried by
                # the client finds its own document; that is this save, not a rival.
                mine = self._mine(vcol, v, body)
                if mine is None:
                    continue   # someone else saved this number meanwhile: take the next one
                rec = dict(rec, saved_at=mine)
            try:
                self.col.document(estimate_id).set(_row(rec))
            except Exception:  # noqa: BLE001 - the version is saved; the next save repairs the row
                raise EstimateError("the estimate was saved but the list could not be updated; "
                                    "save it again to update the list", estimate_id=estimate_id) from None
            return _with_approval(rec, None)
        raise EstimateError("the estimate is being saved by someone else; try again")

    def _mine(self, vcol, v, body):
        """The stored saved_at when version v holds exactly this save, else None."""
        try:
            snap = vcol.document(self._vid(v)).get()
            d = snap.to_dict() if getattr(snap, "exists", False) else None
        except Exception:  # noqa: BLE001
            return None
        if (isinstance(d, dict) and d.get("package_json") == body["package_json"] and d.get("saved_by") == body["saved_by"]
                and d.get("id") == body["id"] and d.get("version") == v and isinstance(d.get("saved_at"), str)):
            return d["saved_at"]
        return None

    def _approvals(self, estimate_id):
        _check_id(estimate_id)
        try:
            return self.col.document(estimate_id).collection(self.APPROVALS)
        except Exception:  # noqa: BLE001
            raise EstimateError("the saved estimates could not be read") from None

    def _approval_raw(self, estimate_id, version):
        """Round 738: the approval document held or not, or None when missing or damaged."""
        try:
            snap = self._approvals(estimate_id).document(self._vid(version)).get()
            d = snap.to_dict() if getattr(snap, "exists", False) else None
        except EstimateError:
            raise
        except Exception:  # noqa: BLE001
            raise EstimateError("the approval could not be read") from None
        return d if _approval_shape(d, estimate_id, version) else None

    def _approval_doc(self, estimate_id, version):
        """The approval of a version, or None. A failed read is an error, never "pending"
        silently turned into "approved" or the other way round."""
        try:
            snap = self._approvals(estimate_id).document(self._vid(version)).get()
            d = snap.to_dict() if getattr(snap, "exists", False) else None
        except EstimateError:
            raise
        except Exception:  # noqa: BLE001
            raise EstimateError("the approval could not be read") from None
        if not _approval_ok(d, estimate_id, version):
            return None
        return {k: v for k, v in d.items() if k != "held"}   # round 738: readers see the approval itself

    def approve(self, estimate_id, version, *, by):
        _check_id(estimate_id)
        version = _check_version(version)
        head = self._head(estimate_id)
        n = self._newest(estimate_id, head)
        if n == 0:
            raise EstimateError("no saved estimate has that id")
        if version > n:
            raise EstimateError("that estimate has no such version")
        self._read(estimate_id, version)   # a damaged version is never approved
        rec = _approval_record(estimate_id, version, by, _now())
        aref = self._approvals(estimate_id).document(self._vid(version))
        held = False
        try:
            # Round 738 (review C731-1): written unheld, so no reader sees it before the hold.
            aref.create(dict(rec, held=False))
        except EstimateError:
            raise
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ not in ("AlreadyExists", "Conflict", "Exists"):
                raise EstimateError("the approval could not be saved") from None
            got = self._approval_raw(estimate_id, version)   # someone approved it first, or a retried create
            if got is None:   # review R389-F2: a damaged approval document is never replaced
                raise EstimateError(DAMAGED_APPROVAL) from None
            held = got.get("held", True) is True
            rec = {k: got[k] for k in ("id", "version", "approved_by", "approved_at")}
        # Round 731 (review C723-1): the approval holds only while its version is still there.
        self._hold_version(estimate_id, version)
        if not held:
            # Round 738: only now, with the version held, does the approval count anywhere.
            # A failure leaves it unheld: never sent from, never deleted past; approving again finishes it.
            try:
                aref.update({"held": True})
            except Exception:  # noqa: BLE001
                raise EstimateError(APPROVAL_UNSURE) from None
        # The list row shows the approval only when it is the newest version's.
        if head and head.get("version") == version and self._newest(estimate_id, head) == version:
            try:
                self.col.document(estimate_id).set(dict(head, approved_version=version,
                                                        approved_by=rec["approved_by"], approved_at=rec["approved_at"]))
                self._repair_row(estimate_id, version)
            except Exception:  # noqa: BLE001 - the approval is saved; only the list badge lags
                pass
        return copy.deepcopy(rec)

    def _hold_version(self, estimate_id, version):
        """Round 731 (review C723-1): after its approval document exists, an approval
        reads the version document and touches it under the update time it read
        (a precondition). delete_pending removes the version only under the update
        time it read before looking for an approval. So either the delete saw the
        approval and refused, or the touch finds the version gone or changed and the
        approval says so; never both an approval reported and its version deleted."""
        ref = self._versions(estimate_id).document(self._vid(version))
        for _ in range(TRIES):
            try:
                snap = ref.get()
            except Exception:  # noqa: BLE001
                raise EstimateError(APPROVAL_UNSURE) from None
            if not getattr(snap, "exists", False):
                raise EstimateError("that estimate has no such version")
            stamp = getattr(snap, "update_time", None)
            if stamp is None:   # a store without update times cannot hold the version: fail closed
                raise EstimateError(APPROVAL_UNSURE)
            try:
                ref.update({"approval_check": secrets.token_hex(8)}, option=_precondition(ref, stamp))
                return
            except Exception as exc:  # noqa: BLE001
                if not _conflict(exc):
                    raise EstimateError(APPROVAL_UNSURE) from None
                # another approver touched it, or a delete removed it: read it again
        raise EstimateError(APPROVAL_UNSURE)

    def _repair_row(self, estimate_id, version):
        """Review R389-F1: a save that landed between the check above and the row
        write was overwritten by the older row; put the newest version's row back
        (with its own approval, normally none), so the list never shows Approved
        for a version that is not the newest."""
        n = self._newest(estimate_id, {"version": version})
        if n <= version:
            return
        newest = self._read(estimate_id, n)
        row = _row(newest)
        appr = self._approval_doc(estimate_id, n)
        if appr:
            row.update(approved_version=n, approved_by=appr["approved_by"], approved_at=appr["approved_at"])
        self.col.document(estimate_id).set(row)

    def _live_approval(self, estimate_id, version):
        """Review R731-2: an approval that lost its race to a delete can leave its
        document behind; with its version gone it is no approval (never sent from)."""
        appr = self._approval_doc(estimate_id, version)
        if appr is not None and not self._exists(self._versions(estimate_id), version):
            return None
        return appr

    def approval(self, estimate_id, version):
        return self._live_approval(_check_id(estimate_id), _check_version(version))

    SENT = "sent"

    def _sent_col(self, estimate_id):
        _check_id(estimate_id)
        try:
            return self.col.document(estimate_id).collection(self.SENT)
        except Exception:  # noqa: BLE001
            raise EstimateError("the sent records could not be read") from None

    def record_sent(self, estimate_id, version, sent, *, by):
        rec = sent_record(estimate_id, version, sent, by)
        if self._live_approval(estimate_id, rec["version"]) is None:
            raise EstimateError(NOT_APPROVED_SENT)
        doc_id = f"{self._vid(rec['version'])}_{rec['customer_id']}"
        try:
            self._sent_col(estimate_id).document(doc_id).create(dict(rec, ad_groups=list(rec["ad_groups"])))
            return rec
        except EstimateError:
            raise
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ not in ("AlreadyExists", "Conflict", "Exists"):
                raise EstimateError("the sent record could not be saved") from None
        try:   # taken: a retried create of this same send, or another campaign
            snap = self._sent_col(estimate_id).document(doc_id).get()
            have = snap.to_dict() if getattr(snap, "exists", False) else None
        except EstimateError:
            raise
        except Exception:  # noqa: BLE001
            raise EstimateError("the sent record could not be read") from None
        if not _sent_ok(have, estimate_id, rec["version"]):
            raise EstimateError("this version's sent record for that account is damaged; it is never replaced "
                                "automatically, so ask whoever looks after the estimate store to check it")
        if not _same_send(have, rec):
            raise EstimateError(SENT_TAKEN)
        return have

    def sent_records(self, estimate_id, version=None):
        if version is not None:
            version = _check_version(version)
        if self._newest(_check_id(estimate_id), self._head(estimate_id)) == 0:
            raise EstimateError("no saved estimate has that id")
        try:
            snaps = list(self._sent_col(estimate_id).limit(LIST_LIMIT_MAX).stream())
            rows = [(getattr(x, "id", ""), x.to_dict()) for x in snaps]
        except EstimateError:
            raise
        except Exception:  # noqa: BLE001
            raise EstimateError("the sent records could not be read") from None
        out = []
        for doc_id, r in rows:
            m = re.fullmatch(r"v([0-9]{6})_([0-9]{10})", doc_id or "")
            if not m or (version is not None and int(m.group(1)) != version):
                continue
            if _sent_ok(r, estimate_id, int(m.group(1))) and r["customer_id"] == m.group(2):
                out.append(r)
        return _sorted_sent(out)

    COMPARISONS = "comparisons"   # round 829: <col>/<estimate id>/comparisons/v000001_<account>_<campaign>_<YYYYMMDD>

    def _comparison_col(self, estimate_id):
        _check_id(estimate_id)
        try:
            return self.col.document(estimate_id).collection(self.COMPARISONS)
        except Exception:  # noqa: BLE001
            raise EstimateError("the comparisons could not be read") from None

    def _comparison_id(self, rec):
        v, rest = _comparison_name(rec).split("_", 1)
        return f"{self._vid(int(v))}_{rest}"

    def record_comparison(self, estimate_id, version, comparison, *, by):
        """Round 829: keep a 30 day comparison, made with create; the same campaign the
        same account day returns the first. A damaged document is never replaced, and a
        document over MAX_DOCUMENT_BYTES (under Firestore's 1 MiB) is refused unwritten."""
        rec = comparison_record(estimate_id, version, comparison, by)
        try:
            body = json.dumps(rec, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise EstimateError("the comparison has values that cannot be saved") from None
        if len(body.encode("utf-8")) > self.MAX_DOCUMENT_BYTES:
            raise EstimateError(f"the comparison is too large to save here ({self.MAX_DOCUMENT_BYTES // 1000} KB at most)")
        try:
            snap = self._sent_col(estimate_id).document(f"{self._vid(rec['version'])}_{rec['customer_id']}").get()
            sent = snap.to_dict() if getattr(snap, "exists", False) else None
        except EstimateError:
            raise
        except Exception:  # noqa: BLE001
            raise EstimateError("the sent records could not be read") from None
        if not _sent_covers(sent, rec):
            n = self._newest(estimate_id, self._head(estimate_id))
            if n == 0:
                raise EstimateError("no saved estimate has that id")
            if rec["version"] > n:
                raise EstimateError("that estimate has no such version")
            raise EstimateError(NO_SEND_TO_COMPARE)
        ref = self._comparison_col(estimate_id).document(self._comparison_id(rec))
        try:
            ref.create(copy.deepcopy(rec))
            return rec
        except EstimateError:
            raise
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ not in ("AlreadyExists", "Conflict", "Exists"):
                raise EstimateError("the comparison could not be saved") from None
        try:   # taken: compared earlier the same day, or a retried create of this one
            snap = ref.get()
            have = snap.to_dict() if getattr(snap, "exists", False) else None
        except Exception:  # noqa: BLE001
            raise EstimateError("the comparison could not be read") from None
        if not _comparison_ok(have, estimate_id, rec["version"]) or comparison_key(have) != comparison_key(rec):
            raise EstimateError(DAMAGED_COMPARISON)
        return have   # the first comparison of the day stands

    def _comparison_rows(self, estimate_id, version):
        """Round 837 (review C829-1): (document id, data) for every stored comparison
        of the request. The version is asked for first (a where on the stored
        `version`), then the documents are read in pages of COMPARISONS_PAGE in
        document id order, each page starting after the last document of the one
        before, until a short page. More than COMPARISONS_MAX is refused, never
        answered in part."""
        try:
            q = self._comparison_col(estimate_id)
            if version is not None:
                q = q.where("version", "==", version)
            q = q.order_by("__name__")
            rows, last = [], None
            while True:
                want = min(COMPARISONS_PAGE, COMPARISONS_MAX + 1 - len(rows))
                page = list((q if last is None else q.start_after(last)).limit(want).stream())
                rows.extend((getattr(x, "id", ""), x.to_dict()) for x in page)
                if len(page) < want or len(rows) > COMPARISONS_MAX:
                    break
                last = page[-1]
        except EstimateError:
            raise
        except Exception:  # noqa: BLE001
            raise EstimateError("the comparisons could not be read") from None
        _within_ceiling(len(rows))
        return rows

    def _newest_comparison_rows(self, estimate_id, newest):
        """Round 837 (review note R837-1): (document id, data) of at most `newest`
        documents, the latest `compared_on` first, in one query (one field order,
        no filter, so no composite index)."""
        try:
            q = self._comparison_col(estimate_id).order_by("compared_on", direction="DESCENDING").limit(newest)
            return [(getattr(x, "id", ""), x.to_dict()) for x in q.stream()]
        except EstimateError:
            raise
        except Exception:  # noqa: BLE001
            raise EstimateError("the comparisons could not be read") from None

    def comparisons(self, estimate_id, version=None, *, newest=None):
        if version is not None:
            version = _check_version(version)
        newest = _check_newest(newest, version)
        if self._newest(_check_id(estimate_id), self._head(estimate_id)) == 0:
            raise EstimateError("no saved estimate has that id")
        rows = (self._comparison_rows(estimate_id, version) if newest is None
                else self._newest_comparison_rows(estimate_id, newest))
        out = []
        for doc_id, r in rows:
            m = re.fullmatch(r"v([0-9]{6})_[0-9]{10}_[0-9]{1,19}_[0-9]{8}", doc_id or "")
            if not m or (version is not None and int(m.group(1)) != version):
                continue
            if _comparison_ok(r, estimate_id, int(m.group(1))) and self._comparison_id(r) == doc_id:
                out.append(r)
        return _sorted_comparisons(out)

    def delete_pending(self, estimate_id, version, *, by):
        """Round 723: remove one pending, never sent version document. An approval
        or sent document for the version, even a damaged one, refuses. When it was
        the list row's version, the row moves to the newest version left, or goes
        when none is left. Other versions and estimates are never touched.

        Round 731 (review C723-1): the version document is read (with its update
        time) before the approval and sent checks, and removed only under that
        update time; an approval touches it after its approval document exists
        (`_hold_version`), so an approval that landed meanwhile makes the delete
        refuse. An only version first removes the list row under the row's update
        time, so a save that landed meanwhile (it rewrites the row) makes the
        delete refuse, and nothing is removed. Every list row write after the
        version is gone is conditional too and is worked out again when a save
        changed the row meanwhile, so a successful save stays readable and listed."""
        _check_id(estimate_id)
        version = _check_version(version)
        _deleted_by(by)
        head_ref = self.col.document(estimate_id)
        vcol = self._versions(estimate_id)
        vref = vcol.document(self._vid(version))

        def snap_of(ref):
            try:
                return ref.get()
            except Exception:  # noqa: BLE001
                raise EstimateError("the saved estimates could not be read") from None

        def stamp_of(snap):
            stamp = getattr(snap, "update_time", None)
            if stamp is None:   # a store without update times cannot delete safely: fail closed
                raise EstimateError("that version could not be deleted")
            return stamp

        def check(head_snap):
            """The round 723 checks against what is stored now; the version's snapshot."""
            head = head_snap.to_dict() if getattr(head_snap, "exists", False) else None
            head = head if isinstance(head, dict) else None
            n = self._newest(estimate_id, head)
            if n == 0:
                raise EstimateError("no saved estimate has that id")
            if version > n or not self._exists(vcol, version):
                raise EstimateError("that estimate has no such version")
            if version == n and any(self._exists(vcol, v) for v in range(n - 1, 0, -1)):
                raise EstimateError(NEWEST_NO_DELETE)
            vsnap = snap_of(vref)   # read before the approval check: its update time guards the delete
            if not getattr(vsnap, "exists", False):
                raise EstimateError("that estimate has no such version")
            try:
                sent = [getattr(x, "id", "") for x in self._sent_col(estimate_id).limit(LIST_LIMIT_MAX).stream()]
                appr = self._approvals(estimate_id).document(self._vid(version)).get()
            except EstimateError:
                raise
            except Exception:  # noqa: BLE001
                raise EstimateError("the saved estimates could not be read") from None
            if any(str(i or "").startswith(self._vid(version) + "_") for i in sent):
                raise EstimateError(SENT_NO_DELETE)
            if getattr(appr, "exists", False):
                try:
                    unheld = (appr.to_dict() or {}).get("held") is False
                except Exception:  # noqa: BLE001 - a damaged document still refuses
                    unheld = False
                raise EstimateError(APPROVAL_UNFINISHED_NO_DELETE if unheld else APPROVED_NO_DELETE)
            return n, vsnap

        def lost():
            """A rival won the race: its own refusal when one applies now, else a plain one."""
            check(snap_of(head_ref))
            return EstimateError("that version could not be deleted")

        def settle():
            """Point the list row at the newest version stored now (or remove it when
            none is left), each write under the row's update time, worked out again
            when a save or another write changed the row meanwhile."""
            for _ in range(TRIES):
                hs = snap_of(head_ref)
                head = hs.to_dict() if getattr(hs, "exists", False) else None
                head = head if isinstance(head, dict) else None
                k = n
                while k < n + self._PROBE and self._exists(vcol, k + 1):
                    k += 1   # review R723-2: a version saved past n keeps the estimate and its row
                left = next((v for v in range(k, 0, -1) if self._exists(vcol, v)), 0)
                try:
                    if not left:
                        if head is not None:
                            head_ref.delete(option=_precondition(head_ref, stamp_of(hs)))
                        return 0
                    if head is not None and head.get("version") == left:
                        return left   # the row already shows it (a save's own row, say)
                    # Review R723-3: a missing list row is written too, so the versions left stay listed.
                    row = _row(self._read(estimate_id, left))
                    a = self._approval_doc(estimate_id, left)
                    row["approved_version"] = None
                    if a:
                        row.update(approved_version=left, approved_by=a["approved_by"], approved_at=a["approved_at"])
                    if head is None:
                        head_ref.create(row)
                    else:
                        head_ref.update(row, option=_precondition(head_ref, stamp_of(hs)))
                    return left
                except Exception as exc:  # noqa: BLE001
                    if not _conflict(exc):
                        raise
            raise EstimateError("the version was deleted but the list could not be updated")

        hsnap = snap_of(head_ref)   # the row's update time, read before the checks
        n, vsnap = check(hsnap)
        vstamp = stamp_of(vsnap)
        row_gone = False
        if version == n and getattr(hsnap, "exists", False):
            # An only version: the row goes first, and only as it was read; a save since refuses.
            try:
                head_ref.delete(option=_precondition(head_ref, stamp_of(hsnap)))
                row_gone = True
            except EstimateError:
                raise
            except Exception as exc:  # noqa: BLE001
                # Review R731-1: the removal may have landed with its answer lost (a retried
                # call then fails its precondition, or the call timed out), so the row is read
                # again and put back for the version that stays before the delete refuses.
                try:
                    settle()
                except Exception:  # noqa: BLE001 - reads still step past a missing row
                    pass
                if _conflict(exc):
                    raise lost() from None
                raise EstimateError("that version could not be deleted") from None
        try:
            vref.delete(option=_precondition(vref, vstamp))
        except Exception as exc:  # noqa: BLE001
            if row_gone:   # put the row back for the version that stays
                try:
                    settle()
                except Exception:  # noqa: BLE001 - reads still step past a missing row
                    pass
            if _conflict(exc):
                raise lost() from None
            raise EstimateError("that version could not be deleted") from None
        try:
            left = settle()
        except Exception:  # noqa: BLE001 - the version is gone; only the list row lags
            raise EstimateError("the version was deleted but the list could not be updated") from None
        return {"id": estimate_id, "version": version, "estimate_left": not left}

    def versions(self, estimate_id):
        n = self._newest(_check_id(estimate_id), self._head(estimate_id))
        if n == 0:
            raise EstimateError("no saved estimate has that id")
        out = []
        for v in range(1, n + 1):
            try:
                out.append(_row(self._read(estimate_id, v), self._approval_doc(estimate_id, v)))
            except EstimateError:
                continue   # a damaged version never hides the others
        if not out:
            raise EstimateError("no saved estimate has that id")
        return out

    def get(self, estimate_id, version=None):
        _check_id(estimate_id)
        if version is not None and (isinstance(version, bool) or not isinstance(version, int) or version < 1):
            raise EstimateError("that estimate has no such version")
        n = self._newest(estimate_id, self._head(estimate_id))
        if n == 0:
            raise EstimateError("no saved estimate has that id")
        if version is not None:
            if version > n:
                raise EstimateError("that estimate has no such version")
            return _with_approval(self._read(estimate_id, version), self._approval_doc(estimate_id, version))
        for v in range(n, 0, -1):
            try:
                rec = self._read(estimate_id, v)
            except EstimateError:
                continue   # a damaged newest version never hides the estimate
            return _with_approval(rec, self._approval_doc(estimate_id, v))
        raise EstimateError("a saved estimate could not be read")

    def list(self, limit=100):
        """Newest first, from the list rows (one query, `limit` documents)."""
        limit = _limit(limit)
        try:
            snaps = self.col.order_by("saved_at", direction="DESCENDING").limit(limit).stream()
            rows = [s.to_dict() for s in snaps]
        except Exception:  # noqa: BLE001
            raise EstimateError("the saved estimates could not be read") from None
        keep = ("name", "prepared_for", "url", "date", "valid_until", "tiers", "category")
        out = []
        for r in rows:
            if (not isinstance(r, dict) or not isinstance(r.get("id"), str) or not ID_RE.fullmatch(r["id"])
                    or not isinstance(r.get("saved_at"), str) or not isinstance(r.get("version"), int)):
                continue
            row = {"id": r["id"], "version": r["version"], "saved_at": r["saved_at"],
                   "saved_by": _text(r.get("saved_by"))}
            for k in keep:
                v = r.get(k)
                if k == "tiers":
                    row[k] = [x for x in (v if isinstance(v, list) else [])
                              if isinstance(x, (int, float)) and not isinstance(x, bool) and x == x
                              and abs(x) != float("inf")][:10]
                else:
                    row[k] = _text(v)
            row["client"] = client_id({"id": r.get("client")})   # round 838
            approved = r.get("approved_version") == r["version"] and isinstance(r.get("approved_by"), str) and r["approved_by"].strip()
            row.update(_approval_fields({"approved_by": r.get("approved_by"), "approved_at": r.get("approved_at")}
                                        if approved else None))
            out.append(row)
        out.sort(key=lambda r: (r["saved_at"], r["id"]), reverse=True)
        return out[:limit]
