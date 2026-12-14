"""TikTok Ads (TikTok for Business Marketing API v1.3): connector round A
(round 452, risk R2). The read side's contract, written before anything
speaks to TikTok.

What it is: pure code with no network, no secret values and no storage.
  * The secret NAMES a TikTok connection uses (the agency's developer app and
    its sign ins, per agency org, and a client's own sign in). Values live in
    Secret Manager and are never read here.
  * Error classes a person can read (TiktokError, TiktokSetupError) and
    classify() / unwrap(), which turn TikTok's answer envelope
    {"code", "message", "request_id", "data"} into data or one of them.
  * setup_alert_text() and alert_setup(): the agency's own channel is told,
    once a day, when TikTok refuses the app itself (no client is at fault).
  * The flat client record: clients(), resolve_identity(), advertiser_ids().
  * Parsers: report_rows() for the synchronous integrated report,
    objects() for the campaign, ad group and ad lists, advertisers() for the
    advertisers a sign in may read, next_page(), windows() (TikTok reads at
    most 30 days a call), money(), count(), account_today().

At first (round 452) nothing called this: no job, route, registry entry,
client block or metering change. (Round 535, round B: the portal's agency
sign in and advertiser chooser now use the secret names, unwrap() and
advertisers(), and the client's tiktok block is flattened by store._flatten.)
Round 536, round C: read_report() and read_objects() page through the
report and the object lists with a `get` the caller passes in (this module
still imports no network library); src/extract.py tiktok_read and src/main.py
run_tiktok read each picked advertiser into tiktok_campaigns and tiktok_ads.
Round 537 (round D1) shows tiktok_campaigns on the agency's
Overview (portal/tiktok_pages.py). The survey's
later rounds wire it (claude/september-reporting-tiktok-connector-survey-
2026-10-21.md): B (sign in, advertiser chooser, the tiktok client block), C
(nightly extract into tiktok_campaigns and tiktok_ads with receipts), D
(Overview and Performance pages on the social sisters' layout), E (fatigue
and creative through a TikTok adapter).

Every TikTok path, field name, metric name, status value and error code
below is written from the survey and is TO VERIFY AGAINST TIKTOK'S OWN DOCS
(the Marketing API reference, once the developer app exists) before round B
reads a real account. The template is src/msads_api.py: the same secret
naming rule, the same error kinds, the same refusal to guess an identity.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import time as _time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PLATFORM = "tiktok"            # the metering and tenancy key (portal/metering.py METERED)
LABEL = "TikTok Ads"
API_VERSION = "v1.3"
BASE_URL = "https://business-api.tiktok.com/open_api/v1.3"
# Paths under BASE_URL (to verify). Constants only: nothing here calls them.
PATHS = {"token": "/oauth2/access_token/", "advertisers": "/oauth2/advertiser/get/",
         "advertiser_info": "/advertiser/info/", "report": "/report/integrated/get/",
         "campaigns": "/campaign/get/", "adgroups": "/adgroup/get/", "ads": "/ad/get/"}
MAX_WINDOW_DAYS = 30           # one integrated report call covers at most this many days (to verify)
PAGE_SIZE = 1000

LEVELS = ("campaign", "adgroup", "ad")
DATA_LEVEL = {"campaign": "AUCTION_CAMPAIGN", "adgroup": "AUCTION_ADGROUP", "ad": "AUCTION_AD"}
MONEY_METRICS = ("spend", "cpc", "cpm", "cost_per_conversion")
COUNT_METRICS = ("impressions", "clicks", "conversion", "video_play_actions", "video_watched_2s",
                 "video_watched_6s")
METRICS = MONEY_METRICS + COUNT_METRICS

# ------------------------------------------------------------------ secrets
# Names only; values live in Secret Manager. Named the way Microsoft's are
# (src/msads_api.py): one developer app per agency, its sign in, and a
# client's own sign in.
SECRET_APP_ID = "tiktok-app-id"
SECRET_APP_SECRET = "tiktok-app-secret"
SECRET_AGENCY_TOKEN = "tiktok-agency-token"

_SLUG = re.compile(r"[a-z0-9-]{1,60}")


def _org_suffixed(base: str, agency_org) -> str:
    """msads_api.agency_secret_name's rule: the default org (no org,
    "default" or "__agency__") uses the base name; another agency's is
    suffixed with its org id, so two agencies never share one secret."""
    org = re.sub(r"[^A-Za-z0-9_-]", "", str(agency_org or ""))
    return base if not org or org in ("default", "__agency__") else f"{base}-{org}"


def app_secret_names(agency_org=None) -> tuple[str, str]:
    """(app id name, app secret name) of an agency's TikTok developer app."""
    return _org_suffixed(SECRET_APP_ID, agency_org), _org_suffixed(SECRET_APP_SECRET, agency_org)


def agency_secret_name(agency_org=None) -> str:
    """An agency's own TikTok sign in (a Business Center's advertisers)."""
    return _org_suffixed(SECRET_AGENCY_TOKEN, agency_org)


def client_secret_name(slug) -> str:
    """One client's own TikTok sign in."""
    if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
        raise ValueError("client slug must be lowercase letters, digits and hyphens, up to 60 characters")
    return f"tiktok-token-{slug}"


# ------------------------------------------------------------------ errors
# TikTok answers HTTP 200 with a non zero "code" when a call fails. The code
# tables are to verify against TikTok's own list of return codes.
AUTH_CODES = (40001, 40102, 40104, 40105)     # no permission, token expired, empty or revoked
SETUP_CODES = (40101, 40103)                  # the app's own id or secret refused
RATE_CODES = (40100,)                         # too many requests
UNAVAILABLE_CODES = (50000, 50002)            # TikTok's own failure

WORDS = {
    "auth": "Reconnect TikTok Ads on Connections.",
    "setup": "The TikTok Ads app or its read permissions are missing, and the agency owner needs to fix this.",
    "rate": "TikTok Ads did not answer. It will be read again later.",
    "unavailable": "TikTok Ads did not answer. It will be read again later.",
    "error": "TikTok Ads could not complete the read.",
}

_DETAIL_CAP = 200
_PRECAP = 2000       # review R452-1: the masks below run on at most this much text
_EMAILISH = re.compile(r"[^\s@\"'<>(),;:\[\]]{1,200}@[^\s@\"'<>(),;:\[\]]{1,200}")
# Review R452-4: anything that may be a credential is masked before a log
# line can carry it: a keyword and its value, and any long unbroken run.
_SECRETISH = re.compile(r"(?i)(?<![A-Za-z0-9])(?:[a-z]+_)?(access[_ ]?token|refresh[_ ]?token|token|secret|"
                        r"password|authorization|app[_ ]?id|auth[_ ]?code)(?:_[a-z]+)?\b(\"?\s*[=:]\s*\"?\s*(bearer\s+)?\S+"
                        r"|\s+[A-Za-z0-9_\-+/=.]{12,})|\bbearer\s+[A-Za-z0-9_\-+/=.]{8,}")
_LONG_RUN = re.compile(r"[A-Za-z0-9_\-+/=.]{24,}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _clean(detail) -> str:
    """TikTok's message as a log may carry it: control characters to spaces,
    emails and anything credential shaped masked, capped at 200 characters."""
    s = _CONTROL.sub(" ", str(detail or "")[:_PRECAP])
    s = _EMAILISH.sub("[email]", s)
    s = _SECRETISH.sub("[secret]", s)
    s = _LONG_RUN.sub("[redacted]", s)
    return s[:_DETAIL_CAP]


def _request_id(v) -> str:
    """A request id only when it is plain letters, digits, _ and - (review R452-4)."""
    return v if isinstance(v, str) and _REQUEST_ID.fullmatch(v) else ""


class TiktokError(RuntimeError):
    """One TikTok answer that is not data. `words` is the one sentence a
    person reads and never holds TikTok's text (it may hold data);
    TikTok's message, emails masked and capped at 200 characters, is kept in
    `detail`, and str() (for logs) carries the code, the HTTP status and it."""

    def __init__(self, detail="", *, code=None, status=None, request_id="", kind="error"):
        if kind not in WORDS:
            kind = "error"
        self.code, self.status, self.kind = code, status, kind
        self.request_id = _request_id(request_id)
        self.detail = _clean(detail)
        self.words = WORDS[kind]
        bits = [f"TikTok Ads error {code}" if code is not None else "TikTok Ads error"]
        if status is not None:
            bits.append(f"(HTTP {status})")
        text = " ".join(bits) + f": {self.detail or 'no readable answer'}"
        if self.request_id:
            text += f" (request {self.request_id})"
        super().__init__(text[:900])


class TiktokSetupError(TiktokError):
    """The agency's own developer app was refused, not a client's sign in:
    no client is marked signed out; the agency's channel is told once."""

    def __init__(self, detail="", **kw):
        kw["kind"] = "setup"
        super().__init__(detail, **kw)


def _body(body):
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        try:
            body = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(body, str):
        try:
            parsed = json.loads(body)
        except (ValueError, RecursionError):   # review R452-2: deep nesting is unreadable, not a crash
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _int(v):
    """An int from an int or a digit string; never a bool or a float."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and re.fullmatch(r"\s*-?[0-9]{1,18}\s*", v):   # review R452-3: ASCII, bounded
        return int(v)
    return None


def _http_kind(st) -> str:
    """The kind an HTTP status alone says. Review R452-9: a bare 403 (a
    gateway's refusal) is an ordinary error; only TikTok's own app codes say
    the agency's app was refused."""
    if st == 401:
        return "auth"
    if st == 429:
        return "rate"
    if st is not None and 500 <= st <= 599:
        return "unavailable"
    return "error"


def classify(status, body) -> TiktokError:
    """The TiktokError for one answer that is not data (pure, never raises).
    A non zero body code decides; with none, the HTTP status does."""
    st = _int(status)
    try:
        b = _body(body)
        code = _int(b.get("code")) if b else None
        message = b.get("message") if b else None
        rid = b.get("request_id") if b else ""
        kw = {"code": code if code else None, "status": st, "request_id": rid}
        detail = message if isinstance(message, str) else ""
        if code:
            if code in SETUP_CODES:
                return TiktokSetupError(detail, **kw)
            kind = ("auth" if code in AUTH_CODES else "rate" if code in RATE_CODES
                    else "unavailable" if code in UNAVAILABLE_CODES else "error")
            return TiktokError(detail, kind=kind, **kw)
        return TiktokError(detail or "no readable answer", kind=_http_kind(st), **kw)
    except Exception:  # noqa: BLE001 - classify never raises (review R452-2: the status still decides)
        return TiktokError("no readable answer", status=st, kind=_http_kind(st))


def unwrap(status, body) -> dict:
    """TikTok's `data` for a good answer (2xx, code 0, data a dict; a
    missing or null data is {}), else raises classify(status, body)."""
    st = status if isinstance(status, int) and not isinstance(status, bool) else None
    b = _body(body)
    if st is not None and 200 <= st <= 299 and b is not None:
        code = b.get("code")
        if isinstance(code, int) and not isinstance(code, bool) and code == 0:
            data = b.get("data")
            if data is None:
                return {}
            if isinstance(data, dict):
                return data
            raise TiktokError("the answer's data could not be read", status=st, request_id=b.get("request_id"))
    raise classify(status, body)


_SETUP_TOLD: set = set()


def setup_alert_text(exc: BaseException, org=None) -> str:
    """Names the secret of the org whose app was refused (review R452-8)."""
    return ("TikTok Ads: the agency's own developer app was refused by TikTok, so no client on TikTok Ads is "
            "being read. No client's sign in is at fault and none was marked signed out. Check the app's secret "
            f"and store it again as {app_secret_names(org)[1]}; reads resume on the next run.")


def alert_setup(exc: BaseException, *, day: str | None = None, org=None) -> bool:
    """Tell the agency's own channel, once per org and day per process, that
    its app was refused. Never raises; True when offered now. Round B
    routes it to that org's own channel (notify.offer's org)."""
    try:
        day = day or _dt.datetime.now(_dt.timezone.utc).date().isoformat()
        name = app_secret_names(org)[1]
        key = (name, day)
        if key in _SETUP_TOLD:
            return False
        from . import notify
        out = notify.offer("tiktok-setup-" + notify.event_id("tiktok", "app-credential", name, day),
                           setup_alert_text(exc, org), None)
        # Codex C452-1: only a finished offer stops the next one. A failed,
        # open or busy one is offered again with the same event id, and the
        # outbox never sends a destination the same event twice.
        if isinstance(out, dict) and out.get("state") in notify.FINAL:
            _SETUP_TOLD.add(key)
        return True
    except Exception:  # noqa: BLE001 - alerting never breaks a run
        return False


# ------------------------------------------------------------------ the client record

_TRUTHY = {"true", "yes", "y", "1"}


def digits(value) -> str:
    return re.sub(r"[^0-9]", "", str(value or ""))


# Plain digits, or short groups a person typed with spaces or hyphens
# ("123-456-7890"); two long runs side by side are two ids, never one.
_ID_TEXT = re.compile(r"[0-9]{1,30}|[0-9]{1,5}(?:[ -][0-9]{1,5}){1,8}")
_ID_MAX = 10 ** 30


def record_id(value) -> str:
    """An id as digits, or "" (review R452-7): a str of ASCII digits with
    optional spaces or hyphens between them, or a non negative int below
    10**30. Never a float, a bool, a list of ids or anything else, so a wrong
    id is never made up from one."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value) if 0 <= value < _ID_MAX else ""
    if isinstance(value, str):
        v = value.strip()
        return re.sub(r"[ -]", "", v) if _ID_TEXT.fullmatch(v) else ""
    return ""


def _on(v) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() in _TRUTHY)


def clients(rows) -> list[dict]:
    """The clients a TikTok run would read: tiktok_enabled and an advertiser."""
    return [c for c in rows or [] if isinstance(c, dict) and _on(c.get("tiktok_enabled"))
            and record_id(c.get("tiktok_advertiser_id"))]


class TiktokIdentityError(ValueError):
    """The client record does not say how TikTok is reached; never guessed."""


@dataclass
class Identity:
    secret_ref: str       # Secret Manager name of the sign in
    mode: str             # "client" or "agency"
    advertiser_id: str
    slug: str = ""
    org: str = ""


_VERSIONED = re.compile(r"(?P<base>[a-z0-9-]{1,80})(/versions/[0-9]{1,9})?")


def _who(slug: str) -> str:
    return f"Client {slug}" if slug else "A client"


def resolve_identity(client: dict) -> Identity:
    """WHICH sign in reads a client. Pure, and like msads_api.resolve_identity
    it refuses a record that does not say, by name. Review R452-5: a stored
    tiktok_secret_ref is honoured only when it is this client's own secret
    (optionally pinned to a version), never another client's or the agency's."""
    client = client if isinstance(client, dict) else {}
    slug = str(client.get("client_slug") or "")
    advertiser = record_id(client.get("tiktok_advertiser_id"))
    if not advertiser:
        raise TiktokIdentityError(f"{_who(slug)}: tiktok_advertiser_id is empty or unreadable; nothing to read.")
    mode = str(client.get("tiktok_mode") or "").strip().lower()
    if mode == "client":
        try:
            own = client_secret_name(slug)
        except ValueError as e:   # review R452-6
            raise TiktokIdentityError(f"{_who(slug)}: client_slug is not a readable slug, so no sign in "
                                      "was chosen.") from e
        ref = str(client.get("tiktok_secret_ref") or "").strip()
        if ref:
            m = _VERSIONED.fullmatch(ref)
            if not m or m.group("base") != own:
                raise TiktokIdentityError(f"{_who(slug)}: tiktok_secret_ref is not this client's own sign in, "
                                          "so it was not used.")
        return Identity(ref or own, "client", advertiser, slug)
    if mode in ("agency", "business_center", "bc"):
        org = str(client.get("tiktok_agency_org") or "").strip()
        return Identity(agency_secret_name(org), "agency", advertiser, slug, org)
    raise TiktokIdentityError(
        f"{_who(slug)}: tiktok_mode is {mode!r}; expected client, agency, business_center or bc. No sign in "
        "was chosen. Reconnecting TikTok Ads records the mode.")


def advertiser_ids(client) -> list[str]:
    """The main advertiser, then each extra one in tiktok_accounts."""
    client = client if isinstance(client, dict) else {}
    out = []
    raw = [client.get("tiktok_advertiser_id")]
    extra = client.get("tiktok_accounts")
    if isinstance(extra, (list, tuple)):
        raw += [x.get("advertiser_id") for x in extra if isinstance(x, dict)]
    for v in raw:
        d = record_id(v)
        if d and d not in out:
            out.append(d)
    return out


# ------------------------------------------------------------------ parsers

_CAP = Decimal("1e15")
_CENT = Decimal("0.01")


_PLACEHOLDER = ("", "-", "--")   # TikTok's "no value" (review R452-12)
_NUMBER = re.compile(r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?")


def _decimal(v) -> Decimal | None:
    """A finite Decimal from an int, a float or an ASCII number string
    (thousands commas allowed in their places only), else None."""
    if v is None or isinstance(v, bool):
        return None
    try:
        if isinstance(v, Decimal):
            d = v
        elif isinstance(v, (int, float)):
            d = Decimal(str(v)) if isinstance(v, float) else Decimal(v)
        elif isinstance(v, str):
            s = v.strip()
            if len(s) > 60 or not _NUMBER.fullmatch(s):
                return None
            d = Decimal(s.replace(",", ""))
        else:
            return None
    except (InvalidOperation, ValueError, ArithmeticError):
        return None
    return d if d.is_finite() else None


def money(v) -> Decimal | None:
    """TikTok sends money as a string in the account's currency (to verify)."""
    d = _decimal(v)
    if d is None:
        return None
    try:
        d = d.quantize(_CENT, ROUND_HALF_UP)
    except (InvalidOperation, ArithmeticError):
        return None
    if abs(d) >= _CAP:   # review R452-10: the cap is checked after rounding
        return None
    return d if d else Decimal("0.00")


def count(v) -> int | None:
    d = _decimal(v)
    if d is None or d < 0 or d >= _CAP or d != d.to_integral_value():
        return None
    return int(d)


def _level(level) -> str:
    if level not in LEVELS:
        raise ValueError(f"level must be one of {LEVELS}")
    return level


def _items(data) -> list:
    if not isinstance(data, dict):
        return []
    items = data.get("list")
    return items if isinstance(items, list) else []


def _day(v) -> str | None:
    if not isinstance(v, str) or len(v) < 10:
        return None
    head = v[:10]
    try:
        return head if _dt.date.fromisoformat(head).isoformat() == head else None
    except ValueError:
        return None


def report_rows(data, level):
    """Integrated report rows (data level by `level`, one row per id and
    day) to plain rows: (rows, skipped)."""
    key = _level(level) + "_id"
    skipped: dict[str, int] = {}
    seen: set = set()
    rows = []

    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    for item in _items(data):
        dims = item.get("dimensions") if isinstance(item, dict) else None
        mets = item.get("metrics") if isinstance(item, dict) else None
        if not isinstance(dims, dict) or not isinstance(mets, dict):
            skip("not_a_row")
            continue
        rid = record_id(dims.get(key))
        if not rid:
            skip("no_id")
            continue
        day = _day(dims.get("stat_time_day"))
        if day is None:
            skip("unreadable_date")
            continue
        if (day, rid) in seen:
            skip("duplicate")
            continue
        seen.add((day, rid))
        row = {"date": day, key: rid}
        for name in METRICS:
            if name not in mets:
                row[name] = None
                continue
            raw = mets[name]
            value = (money if name in MONEY_METRICS else count)(raw)
            if value is None and not (raw is None or (isinstance(raw, str) and raw.strip() in _PLACEHOLDER)):
                skip("unreadable_metric")
            row[name] = value
        rows.append(row)
    rows.sort(key=lambda r: (r["date"], r[key]))
    return rows, skipped


def next_page(data):
    """The next page number, or None when this was the last (or unreadable)."""
    info = data.get("page_info") if isinstance(data, dict) else None
    if not isinstance(info, dict):
        return None
    page, total = _int(info.get("page")), _int(info.get("total_page"))
    if page is None or total is None or page < 1:
        return None
    return page + 1 if page < total else None


def _strict_day(s):
    if not isinstance(s, str):
        raise ValueError(f"dates must be YYYY-MM-DD strings, got {s!r}")
    try:
        d = _dt.date.fromisoformat(s)
    except ValueError as e:
        raise ValueError(f"dates must be YYYY-MM-DD strings, got {s!r}") from e
    if d.isoformat() != s:
        raise ValueError(f"dates must be YYYY-MM-DD strings, got {s!r}")
    return d


def windows(start, end, max_days=MAX_WINDOW_DAYS):
    """start..end (inclusive) as (from, to) windows of at most max_days."""
    a, b = _strict_day(start), _strict_day(end)
    if isinstance(max_days, bool) or not isinstance(max_days, int) or max_days < 1:
        raise ValueError("max_days must be a whole number of at least 1")
    if a > b:
        raise ValueError("start is after end")
    out = []
    while True:   # review R452-11: never steps past the last date Python has
        stop = b if (b - a).days < max_days else a + _dt.timedelta(days=max_days - 1)
        out.append((a.isoformat(), stop.isoformat()))
        if stop == b:
            return out
        a = stop + _dt.timedelta(days=1)


def _text(v) -> str:
    return v if isinstance(v, str) else ""


def _id(v) -> str:
    return record_id(v)


def advertisers(data) -> list[dict]:
    """The advertisers a sign in may read (to verify: advertiser_id, advertiser_name)."""
    out, seen = [], set()
    for item in _items(data):
        if not isinstance(item, dict):
            continue
        aid = _id(item.get("advertiser_id"))
        if not aid or aid in seen:
            continue
        seen.add(aid)
        out.append({"advertiser_id": aid, "name": _text(item.get("advertiser_name"))})
    return out


def objects(data, level):
    """Campaign, ad group or ad lists to plain items: (items, skipped)."""
    _level(level)
    skipped: dict[str, int] = {}
    seen: set = set()
    out = []
    for item in _items(data):
        if not isinstance(item, dict):
            skipped["not_a_row"] = skipped.get("not_a_row", 0) + 1
            continue
        oid = _id(item.get(level + "_id"))
        if not oid:
            skipped["no_id"] = skipped.get("no_id", 0) + 1
            continue
        if oid in seen:
            skipped["duplicate"] = skipped.get("duplicate", 0) + 1
            continue
        seen.add(oid)
        obj = {"id": oid, "name": _text(item.get(level + "_name")), "status": _text(item.get("operation_status"))}
        if level == "campaign":
            obj.update(budget=money(item.get("budget")), goal=_text(item.get("objective_type")))
        elif level == "adgroup":
            obj.update(budget=money(item.get("budget")), goal=_text(item.get("optimization_goal")),
                       campaign_id=_id(item.get("campaign_id")))
        else:
            obj.update(adgroup_id=_id(item.get("adgroup_id")), campaign_id=_id(item.get("campaign_id")))
        out.append(obj)
    return out, skipped


def account_today(time_zone, now=None) -> _dt.date:
    """Today in the advertiser's own time zone (an IANA name)."""
    try:
        zone = ZoneInfo(str(time_zone))
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"unknown time zone: {time_zone!r}") from e
    now = now or _dt.datetime.now(_dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_dt.timezone.utc)
    return now.astimezone(zone).date()


# ------------------------------------------------------------------ reads (round 536, round C)
# The caller passes get(url, params=, headers=, timeout=), which returns an
# object with status_code and json() (requests.get in src/extract.py, a fake
# in tests). The token goes only into the Access-Token header and is never in
# an error, a log line or a row.

READ_METRICS = ("spend", "impressions", "clicks", "conversion", "video_play_actions", "video_watched_2s",
                "video_watched_6s")      # additive only: a ratio is never stored (it cannot be summed)
REPORT_LEVELS = ("campaign", "ad")       # the survey's tiktok_campaigns and tiktok_ads
MAX_PAGES = 200                          # per window and level, or per object list
WAIT_S = 30                              # a rate limit or TikTok's own failure waits 30, 60, then 90 s
MAX_WAITS = 3


def _get_data(get, path: str, params: dict, token: str, sleep, waits: list) -> dict:
    """One page: TikTok's data, waiting on a rate limit or TikTok's own
    failure (shared budget `waits` for the whole read), else raises."""
    while True:
        try:
            r = get(BASE_URL + path, params=params, headers={"Access-Token": token}, timeout=60)
        except Exception as exc:  # noqa: BLE001 - never echo a header or the address with its token
            raise TiktokError(f"TikTok Ads could not be reached ({type(exc).__name__})") from None
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = None
        try:
            return unwrap(getattr(r, "status_code", None), body)
        except TiktokError as exc:
            if exc.kind not in ("rate", "unavailable") or isinstance(exc, TiktokSetupError):
                raise
            waits[0] += 1
            if waits[0] > MAX_WAITS:
                raise
            sleep(WAIT_S * waits[0])


def report_params(advertiser_id: str, level: str, start: str, end: str, page: int) -> dict:
    """The integrated report's query (to verify): BASIC, one row per id and
    day, the additive metrics only."""
    key = _level(level) + "_id"
    return {"advertiser_id": advertiser_id, "report_type": "BASIC", "data_level": DATA_LEVEL[level],
            "dimensions": json.dumps([key, "stat_time_day"]), "metrics": json.dumps(list(READ_METRICS)),
            "start_date": start, "end_date": end, "page": page, "page_size": PAGE_SIZE}


def read_report(get, token: str, advertiser_id: str, level: str, start: str, end: str, *,
                max_pages: int = MAX_PAGES, sleep=_time.sleep, waits: list | None = None) -> dict:
    """Every row of one advertiser's integrated report at `level` over
    [start, end], in windows of at most MAX_WINDOW_DAYS days: {"rows",
    "skipped"}. Rows are report_rows() rows (ratios dropped) with no
    duplicate (day, id). More pages than max_pages is an error, never a
    silent cut. Raises TiktokError or TiktokSetupError."""
    adv = record_id(advertiser_id)
    if not adv:
        raise TiktokError("no advertiser to read")
    if level not in REPORT_LEVELS:
        raise ValueError(f"level must be one of {REPORT_LEVELS}")
    waits = waits if waits is not None else [0]
    key = level + "_id"
    rows, seen, skipped = [], set(), {}
    for a, b in windows(start, end):
        page, pages = 1, 0
        while page is not None:
            if pages >= max_pages:
                raise TiktokError(f"more than {max_pages} report pages; the read stopped and saved nothing")
            data = _get_data(get, PATHS["report"], report_params(adv, level, a, b, page), token, sleep, waits)
            got, sk = report_rows(data, level)
            for k, v in sk.items():
                skipped[k] = skipped.get(k, 0) + v
            for r in got:
                if not (a <= r["date"] <= b):
                    skipped["outside_window"] = skipped.get("outside_window", 0) + 1
                    continue
                if (r["date"], r[key]) in seen:
                    skipped["duplicate"] = skipped.get("duplicate", 0) + 1
                    continue
                seen.add((r["date"], r[key]))
                rows.append({k: v for k, v in r.items() if k in ("date", key) + READ_METRICS})
            pages += 1
            page = next_page(data)
    rows.sort(key=lambda r: (r["date"], r[key]))
    return {"rows": rows, "skipped": skipped}


def read_objects(get, token: str, advertiser_id: str, level: str, *, max_pages: int = MAX_PAGES,
                 sleep=_time.sleep, waits: list | None = None) -> dict:
    """{id: object} for every campaign, ad group or ad of the advertiser
    (objects()), for names, status and parents. Same paging and waits."""
    adv = record_id(advertiser_id)
    if not adv:
        raise TiktokError("no advertiser to read")
    _level(level)
    waits = waits if waits is not None else [0]
    path = PATHS[{"campaign": "campaigns", "adgroup": "adgroups", "ad": "ads"}[level]]
    out, page, pages = {}, 1, 0
    while page is not None:
        if pages >= max_pages:
            raise TiktokError(f"more than {max_pages} pages of {level}s; the read stopped and saved nothing")
        data = _get_data(get, path, {"advertiser_id": adv, "page": page, "page_size": PAGE_SIZE}, token, sleep,
                         waits)
        items, _sk = objects(data, level)
        for o in items:
            out.setdefault(o["id"], o)
        pages += 1
        page = next_page(data)
    return out


# ------------------------------------------------------------------ round 539 (TikTok round E1)
# The seven day ad bundle the fatigue policy reads (portal/fatigue.py
# evaluate), the TikTok side of Meta's meta_ads_7d (src/extract.py
# meta_ads_7d). Frequency and reach are deduplicated over the range, so daily
# rows cannot give them: one range read per period, by ad, with no day
# dimension. The metric names "reach" and "frequency" and the range report
# without stat_time_day are TO VERIFY against TikTok's own docs, like the
# rest of this module.
BUNDLE_METRICS = ("impressions", "clicks", "reach", "frequency", "spend", "video_play_actions",
                  "video_watched_2s", "video_watched_6s")
BUNDLE_COUNTS = ("impressions", "clicks", "reach", "video_play_actions", "video_watched_2s", "video_watched_6s")


def bundle_windows(today: _dt.date) -> dict:
    """The fatigue policy's periods for an account day: the seven complete
    days before it, and that ad's own days 8 to 30 before it (fatigue.evaluate
    refuses any other shape)."""
    return {"since": (today - _dt.timedelta(days=7)).isoformat(),
            "until": (today - _dt.timedelta(days=1)).isoformat(),
            "baseline_since": (today - _dt.timedelta(days=30)).isoformat(),
            "baseline_until": (today - _dt.timedelta(days=8)).isoformat()}


def bundle_params(advertiser_id: str, start: str, end: str, page: int) -> dict:
    """One range read by ad (to verify): BASIC, the ad id only (no day), so
    reach and frequency are TikTok's own figures for the whole range."""
    return {"advertiser_id": advertiser_id, "report_type": "BASIC", "data_level": DATA_LEVEL["ad"],
            "dimensions": json.dumps(["ad_id"]), "metrics": json.dumps(list(BUNDLE_METRICS)),
            "start_date": start, "end_date": end, "page": page, "page_size": PAGE_SIZE}


def bundle_rows(data) -> tuple[list, dict]:
    """A range report page to rows {ad_id, impressions, clicks, reach,
    frequency, spend, ...}: (rows, skipped). A value TikTok left empty stays
    None (missing evidence is not zero); a negative frequency is unreadable."""
    rows, skipped = [], {}

    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    for item in _items(data):
        dims = item.get("dimensions") if isinstance(item, dict) else None
        mets = item.get("metrics") if isinstance(item, dict) else None
        if not isinstance(dims, dict) or not isinstance(mets, dict):
            skip("not_a_row")
            continue
        rid = record_id(dims.get("ad_id"))
        if not rid:
            skip("no_id")
            continue
        row = {"ad_id": rid}
        for name in BUNDLE_METRICS:
            raw = mets.get(name)
            if name in BUNDLE_COUNTS:
                value = count(raw)
            elif name == "spend":
                value = money(raw)
            else:
                value = _decimal(raw)
                if value is not None and (value < 0 or value >= _CAP):
                    value = None
            if value is None and not (raw is None or (isinstance(raw, str) and raw.strip() in _PLACEHOLDER)):
                skip("unreadable_metric")
            row[name] = value
        rows.append(row)
    return rows, skipped


def read_bundle(get, token: str, advertiser_id: str, start: str, end: str, *, max_pages: int = MAX_PAGES,
                sleep=_time.sleep, waits: list | None = None) -> dict:
    """{"rows": {ad_id: row}, "skipped"} for one range of at most
    MAX_WINDOW_DAYS days. The same ad twice in one range read is an error
    (which figure is the range's own cannot be told), as is a range longer
    than one call covers or more pages than max_pages: nothing is published
    from a read that raised. Raises TiktokError or TiktokSetupError."""
    adv = record_id(advertiser_id)
    if not adv:
        raise TiktokError("no advertiser to read")
    if len(windows(start, end)) != 1:
        raise TiktokError("the range is longer than one TikTok report call covers")
    waits = waits if waits is not None else [0]
    rows, skipped, page, pages = {}, {}, 1, 0
    while page is not None:
        if pages >= max_pages:
            raise TiktokError(f"more than {max_pages} report pages; the read stopped and saved nothing")
        data = _get_data(get, PATHS["report"], bundle_params(adv, start, end, page), token, sleep, waits)
        got, sk = bundle_rows(data)
        for k, v in sk.items():
            skipped[k] = skipped.get(k, 0) + v
        for r in got:
            if r["ad_id"] in rows:
                raise TiktokError("the same ad came back twice in one range read; nothing was saved")
            rows[r["ad_id"]] = r
        pages += 1
        page = next_page(data)
    return {"rows": rows, "skipped": skipped}


def advertiser_zone(data, advertiser_id: str) -> str | None:
    """The advertiser's own time zone from the advertiser info answer (to
    verify: data.list[].advertiser_id and .timezone, an IANA name), or None
    when it is absent or not a zone Python knows. Review R539-B2: TikTok
    reports in this zone, so the bundle's days are counted in it."""
    want = record_id(advertiser_id)
    for item in _items(data):
        if not isinstance(item, dict) or record_id(item.get("advertiser_id")) != want:
            continue
        zone = _text(item.get("timezone"))
        if not zone or len(zone) > 64:
            return None
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError):
            return None
        return zone
    return None


def read_advertiser_zone(get, token: str, advertiser_id: str, *, sleep=_time.sleep, waits: list | None = None) -> str:
    """The advertiser's own time zone, read from TikTok (one call). Raises
    TiktokError when TikTok does not give one Python knows: a day is never
    counted in a guessed zone."""
    adv = record_id(advertiser_id)
    if not adv:
        raise TiktokError("no advertiser to read")
    waits = waits if waits is not None else [0]
    data = _get_data(get, PATHS["advertiser_info"], {"advertiser_ids": json.dumps([adv]),
                                                     "fields": json.dumps(["advertiser_id", "timezone"])},
                     token, sleep, waits)
    zone = advertiser_zone(data, adv)
    if zone is None:
        raise TiktokError("the advertiser's time zone could not be read; the seven day read was not made")
    return zone
