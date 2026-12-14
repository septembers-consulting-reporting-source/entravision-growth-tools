"""CallRail (API v3): connector round A0 (round 503, risk R2). The read
side's contract, written before anything speaks to CallRail.

Pure code. No secret values, no storage, no job, no route, no registry entry,
no client block, no metering change. The HTTP getter is passed in, so this
module never opens a connection by itself; tests pass fakes.

  * calls_url(), calls_params(), companies_url(): the requests, built from
    checked ids (account and company ids are CallRail's own ids, never free
    text in a URL).
  * headers(key): the Authorization header. The key is only passed through.
  * classify(status, body): CallRail's answer to data or one of
    CallRailAuthError (401, 403: the key is wrong or lost access; a reconnect
    fixes it), CallRailRateLimited (429) or CallRailError (anything else).
  * call_row(raw), company_rows(body): CallRail's objects to our rows. A row
    never holds the caller's phone number or name (survey Oct 19 section 3:
    no caller identity is stored); gclid is kept only as gclid_present.
  * read_calls(get, ...): relative pagination (Listing All Calls), at most
    max_pages pages, a bounded wait on 429, next_page followed only on
    CallRail's own host.

Facts checked against CallRail's v3 docs (apidocs.callrail.com) on Oct 23
2026: base https://api.callrail.com/v3, header `Authorization: Token
token="KEY"`, GET /v3/a/{account_id}/calls.json with company_id, start_date,
end_date (ISO 8601) and fields; relative_pagination=true gives next_page (a
URL not to be changed) and has_next_page; per_page up to 250; 1,000 requests
an hour and 10,000 a day by default; 429 when the limit is passed. Call
fields: id (string), answered (boolean), direction (inbound or outbound),
duration (seconds), start_time (ISO 8601 with offset), first_call, source,
source_name, medium, campaign, gclid, lead_status (good_lead, not_a_lead,
previously_marked_good_lead or null), value, tags (array), company_id,
tracking_phone_number. Companies: GET /v3/a/{account_id}/companies.json.

Round 520 (CallRail round A; Jefe answered the six on Oct 24 2026): one key
per agency, a lead is an answered inbound call of 60 seconds or more not
marked "not a lead" (is_lead), poll daily. Round 520 adds accounts_url,
account_rows and read_list for the key form and the company picker; the
run (src/main.py run_callrail) and the routes (portal/app.py) use them.
"""
from __future__ import annotations

import datetime as _dt
import math
import re
import time as _time
import urllib.parse

PLATFORM = "callrail"
LABEL = "CallRail"
HOST = "api.callrail.com"
BASE_URL = f"https://{HOST}/v3"
PER_PAGE = 250
MAX_PAGES = 200
MAX_WAITS = 3
WAIT_S = 30
# The non default fields a row needs (requires field selection).
FIELDS = ("company_id", "first_call", "source", "medium", "campaign", "gclid", "lead_status", "value", "tags")
LEAD_STATUSES = ("good_lead", "not_a_lead", "previously_marked_good_lead")
# Columns of a row, in order. Never the caller's number or name.
COLUMNS = ("date", "call_id", "company_id", "start_time", "duration_s", "answered", "first_call", "direction",
           "source", "source_name", "medium", "campaign", "gclid_present", "tracking_number", "lead_status",
           "value", "tags")
_NEVER = ("customer_phone_number", "customer_name", "customer_city", "customer_state", "customer_country",
          "formatted_customer_phone_number", "formatted_customer_name", "recording", "recording_player",
          "transcription", "caller_hash")

_ACCOUNT = re.compile(r"[A-Za-z0-9]{1,40}")
_COMPANY = re.compile(r"[A-Za-z0-9]{1,40}")
_CALL = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class CallRailError(RuntimeError):
    """CallRail answered with an error that is this read's, not the key's."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class CallRailAuthError(CallRailError):
    """The key is wrong, removed, or lost access: a reconnect fixes it."""


class CallRailRateLimited(CallRailError):
    """CallRail's hourly or daily request limit was passed (429)."""


def _ok(rx, value, what: str) -> str:
    v = str(value if value is not None else "")
    if not rx.fullmatch(v):
        raise ValueError(f"bad {what}")
    if rx is _DATE:
        _dt.date.fromisoformat(v)     # review R503-7: a real date, not just its shape
    return v


def headers(key: str) -> dict:
    """The request headers. The key is passed through, never kept or shown."""
    key = str(key or "")
    if not key or any(ch in key for ch in '"\r\n'):
        raise CallRailAuthError("No usable CallRail key is saved for this connection.")
    return {"Authorization": f'Token token="{key}"', "Accept": "application/json"}


def calls_url(account_id) -> str:
    return f"{BASE_URL}/a/{_ok(_ACCOUNT, account_id, 'account id')}/calls.json"


def companies_url(account_id) -> str:
    return f"{BASE_URL}/a/{_ok(_ACCOUNT, account_id, 'account id')}/companies.json"


def accounts_url() -> str:
    """Round 520: the accounts a key can read (GET /v3/a.json)."""
    return f"{BASE_URL}/a.json"


def account_rows(body) -> list[dict]:
    """Round 520: the accounts a key can read, as id and name. A malformed
    answer, or one CallRail says has more pages, is an error (never a
    silent cut), like company_rows."""
    raw = (body or {}).get("accounts") if isinstance(body, dict) else None
    if not isinstance(raw, list):
        raise CallRailError("CallRail answered in a shape we do not read.")
    total = _whole(body.get("total_pages"))
    if total is not None and total > 1:
        raise CallRailError("This key reads more CallRail accounts than one page holds; ask us to raise the limit.")
    out, seen = [], set()
    for a in raw:
        if not isinstance(a, dict):
            continue
        i = _s(a.get("id"), 40)
        if not _ACCOUNT.fullmatch(i) or i in seen:
            continue
        seen.add(i)
        out.append({"id": i, "name": _s(a.get("name"), 120) or i})
    if raw and not out:
        raise CallRailError("CallRail answered in a shape we do not read.")
    return sorted(out, key=lambda r: (r["name"].casefold(), r["id"]))


def read_list(get, url: str, *, key: str, parse) -> list[dict]:
    """Round 520: one page of a small list (accounts or companies) read with
    a key, at most PER_PAGE rows. get(url, headers=, params=, timeout=). The
    key never appears in an error."""
    try:
        r = get(url, headers=headers(key), params={"per_page": str(PER_PAGE)}, timeout=30)
    except CallRailError:
        raise
    except Exception as exc:  # noqa: BLE001 - never echo a header
        raise CallRailError(f"CallRail could not be reached ({type(exc).__name__}).") from None
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        body = None
    return parse(classify(getattr(r, "status_code", None), body))


# Round 533 (CallRail round B): is_lead as one SQL condition over a row of
# callrail_calls, for the Leads by type read. Constant text, never input; a
# test checks it agrees with is_lead on a table of cases.
LEAD_SQL = ("answered AND direction = 'inbound' AND duration_s >= 60 "
            "AND IFNULL(lead_status, '') != 'not_a_lead'")


def is_lead(row) -> bool:
    """Jefe, Oct 24 2026 (the CallRail six, answer 2): a lead is an answered
    inbound call of 60 seconds or more that CallRail does not mark "not a
    lead". Round B counts with it; round A only defines it."""
    r = row or {}
    dur = r.get("duration_s")
    return (r.get("answered") is True and r.get("direction") == "inbound"
            and isinstance(dur, int) and not isinstance(dur, bool) and dur >= 60
            and r.get("lead_status") != "not_a_lead")


def calls_params(company_id, start: str, end: str) -> dict:
    """The first page's query: one company, a date window, our fields,
    relative pagination at the largest page CallRail allows."""
    s, e = _ok(_DATE, start, "start date"), _ok(_DATE, end, "end date")
    if s > e:
        raise ValueError("the start date is after the end date")
    return {"company_id": _ok(_COMPANY, company_id, "company id"), "start_date": s, "end_date": e,
            "fields": ",".join(FIELDS), "relative_pagination": "true", "per_page": str(PER_PAGE)}


def window(days: int, today: _dt.date | None = None) -> tuple[str, str]:
    """(start, end) for the last `days` days ending today. Review R503-8:
    the caller passes `today` in the company's own time zone; the server's
    date is only the fallback (the read cadence is Jefe's open question)."""
    days = int(days)
    if not 1 <= days <= 760:
        raise ValueError("days must be 1 to 760 (CallRail keeps 25 months)")
    today = today or _dt.date.today()
    return (today - _dt.timedelta(days=days - 1)).isoformat(), today.isoformat()


def _words(body) -> str:
    if isinstance(body, dict):
        for k in ("error", "errors", "message"):
            v = body.get(k)
            if isinstance(v, str) and v.strip():
                return " ".join(v.split())[:300]
            if isinstance(v, list) and v and isinstance(v[0], str):
                return " ".join(str(v[0]).split())[:300]
    return ""


def classify(status, body) -> dict:
    """The answer's data, or raise the error a person can read."""
    if status in (401, 403):
        raise CallRailAuthError(
            "CallRail did not accept the saved key" + (f": {_words(body)}" if _words(body) else "")
            + ". Reconnect CallRail.", status)
    if status == 429:
        raise CallRailRateLimited("CallRail's request limit was reached; the read waits and tries again.", status)
    if not isinstance(status, int) or not 200 <= status < 300:
        raise CallRailError(f"CallRail answered HTTP {status}" + (f": {_words(body)}" if _words(body) else "") + ".",
                            status if isinstance(status, int) else None)
    if not isinstance(body, dict):
        raise CallRailError("CallRail answered in a shape we do not read.", status)
    return body


def _s(v, n=200) -> str:
    return " ".join(str(v if v is not None else "").split())[:n]


def _bool(v):
    return v if isinstance(v, bool) else None


def call_row(raw) -> dict | None:
    """One call as our row, or None for a call we cannot identify. Nothing
    about the caller is kept."""
    if not isinstance(raw, dict):
        return None
    cid = _s(raw.get("id"), 64)
    if not _CALL.fullmatch(cid):
        return None
    start = _s(raw.get("start_time"), 40)
    try:
        when = _dt.datetime.fromisoformat(start.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None          # review R503-4: without its offset the call's own date is a guess
    dur = _whole(raw.get("duration"))
    if dur is not None and dur < 0:
        dur = None
    value = raw.get("value")
    if isinstance(value, bool) or value in (None, ""):
        value = None
    else:
        try:
            value = float(value)
        except (TypeError, ValueError):
            value = None
        if value is not None and not math.isfinite(value):
            value = None
    status = _s(raw.get("lead_status"), 40)
    tags = raw.get("tags") if isinstance(raw.get("tags"), list) else []
    tags = [_s(t.get("name") if isinstance(t, dict) else t, 60) for t in tags][:20]
    direction = _s(raw.get("direction"), 20).lower()
    return {"date": when.date().isoformat(),     # the call's own local date, as CallRail gives the offset
            "call_id": cid,
            "company_id": _s(raw.get("company_id"), 40),
            "start_time": when.isoformat(),
            "duration_s": dur,
            "answered": _bool(raw.get("answered")),
            "first_call": _bool(raw.get("first_call")),
            "direction": direction if direction in ("inbound", "outbound") else "",
            "source": _s(raw.get("source"), 120),
            "source_name": _s(raw.get("source_name"), 120),
            "medium": _s(raw.get("medium"), 60),
            "campaign": _s(raw.get("campaign"), 200),
            "gclid_present": bool(_s(raw.get("gclid"))),
            "tracking_number": _s(raw.get("tracking_phone_number"), 20),
            "lead_status": status if status in LEAD_STATUSES else "",
            "value": value,
            "tags": [t for t in tags if t]}


def _whole(v):
    """Review R503-5: a whole number, never a boolean or a cut fraction."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and re.fullmatch(r"-?\d{1,9}", v.strip()):
        return int(v.strip())
    return None


def company_rows(body) -> list[dict]:
    """Companies a key can read: id, name, status. A malformed answer is an
    error, and so is a list CallRail says has more pages (review R503-9:
    never a silent cut; the picker asks for per_page 250)."""
    raw = (body or {}).get("companies") if isinstance(body, dict) else None
    if not isinstance(raw, list):
        raise CallRailError("CallRail answered in a shape we do not read.")
    total = _whole(body.get("total_pages"))
    if total is not None and total > 1:
        raise CallRailError("CallRail lists more companies than one page holds; ask us to raise the limit.")
    out, seen = [], set()
    for c in raw:
        if not isinstance(c, dict):
            continue
        i = _s(c.get("id"), 40)
        if not _COMPANY.fullmatch(i) or i in seen:
            continue
        seen.add(i)
        out.append({"id": i, "name": _s(c.get("name"), 120) or i, "status": _s(c.get("status"), 20).lower()})
    if raw and not out:
        raise CallRailError("CallRail answered in a shape we do not read.")
    return sorted(out, key=lambda r: (r["name"].casefold(), r["id"]))


def pick_company(rows, company_id) -> dict | None:
    """Only an id CallRail listed for this key is ever saved (never typed)."""
    want = _s(company_id, 40)
    return next((r for r in rows or [] if r.get("id") == want), None)


def _next(body, first_url: str) -> str:
    """next_page only when CallRail says there is one, on its own host, same path."""
    more = body.get("has_next_page")
    if more is False:
        return ""
    if more is not True:
        # Review R503-1: an answer without relative pagination (offset pages,
        # or an odd value) is read only when it is plainly the last page.
        total = _whole(body.get("total_pages"))
        if more is None and total is not None and total <= 1:
            return ""
        raise CallRailError("CallRail did not say whether more calls follow; the read stopped and saved nothing.")
    nxt = body.get("next_page")
    if not isinstance(nxt, str):
        raise CallRailError("CallRail said there is another page but gave no address for it.")
    try:
        u, f = urllib.parse.urlsplit(nxt), urllib.parse.urlsplit(first_url)
        port = u.port
    except ValueError:       # review R503-6; audit SRC01-5: urlsplit itself can raise, leaving u unbound
        raise CallRailError("CallRail's next page address is not on CallRail's own host.") from None
    if u.scheme != "https" or u.hostname != HOST or u.path != f.path or u.username or port not in (None, 443):
        raise CallRailError("CallRail's next page address is not on CallRail's own host.")
    return nxt


def read_calls(get, account_id, company_id, start: str, end: str, *, key: str, max_pages: int = MAX_PAGES,
               sleep=_time.sleep) -> dict:
    """Every call of one company in [start, end]: {"rows": [...], "dropped": n}
    (review R503-3: calls that could not be read are counted, never hidden).
    get(url, headers=, params=, timeout=) returns an object with status_code
    and json(). A 429 waits 30, 60 then 90 seconds, at most MAX_WAITS times in
    the whole read, then raises: the hourly limit is not cleared by waiting
    here, so the next scheduled read picks it up. More pages than max_pages
    is an error (never a silent cut). Rows are unique by call id. A call of
    another company is an error (review R503-2)."""
    url, params = calls_url(account_id), calls_params(company_id, start, end)
    hdr = headers(key)
    rows, seen, waits, pages, dropped = [], set(), 0, 0, 0
    want = params["company_id"]
    while url:
        if pages >= max_pages:
            raise CallRailError(f"More than {max_pages} pages of calls; the read stopped and saved nothing.")
        try:
            r = get(url, headers=hdr, params=params, timeout=60)
        except Exception as exc:  # noqa: BLE001 - never echo a header
            raise CallRailError(f"CallRail could not be reached ({type(exc).__name__}).") from None
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = None
        try:
            body = classify(getattr(r, "status_code", None), body)
        except CallRailRateLimited:
            waits += 1
            if waits > MAX_WAITS:
                raise
            sleep(WAIT_S * waits)
            continue
        calls = body.get("calls")
        if not isinstance(calls, list):
            raise CallRailError("CallRail answered in a shape we do not read.")
        for raw in calls:
            row = call_row(raw)
            if row is None:
                dropped += 1
                continue
            if row["company_id"] and row["company_id"] != want:
                raise CallRailError("CallRail returned calls of another company; the read stopped and saved nothing.")
            if row["call_id"] not in seen:
                seen.add(row["call_id"])
                rows.append(row)
        pages += 1
        url, params = _next(body, calls_url(account_id)), None
    return {"rows": rows, "dropped": dropped}
