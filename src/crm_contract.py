"""CRM contract (round 454, survey round A, risk R2): one contract for the
CRM connectors, HubSpot and GoHighLevel now, Salesforce later.

What it is: pure functions with no network, no secrets and no storage.
  * PLATFORMS and their labels.
  * Error classes a person can read (CrmError and its three kinds) and
    classify(), which turns a vendor's HTTP status into one of them.
  * secret_name(): the one place that names a client's CRM sign in secret.
  * hubspot_daily() and gohighlevel_daily(): vendor records to rows in the
    exact crm_conversions shape transform.shopify_daily returns.
  * stage_events(): vendor records to hashed stage events (email hash only).
  * writer_refusal(): the one writer rule for crm_conversions.

NOTHING CALLS THIS YET. There is no job, no route, no registry entry and no
metering line for any CRM. The survey's later rounds wire it: C (HubSpot
connect), D (HubSpot nightly read into crm_conversions), E (HubSpot stages
into the collector), F (GoHighLevel connect), G (GoHighLevel nightly read).

Every vendor field name below (HubSpot deal properties, GoHighLevel
opportunity keys, status values, time formats) is hand built from the survey
and is TO VERIFY AGAINST THE VENDOR'S OWN DOCS before round D or G reads a
real account.

Which deals count as a lead is an open question for Jefe (survey question
4), so no function here picks a rule by default: `rule` is a required
keyword argument, one of COUNT_RULES.

Notes for the rounds that wire this (review of round 454):
  * R454-5: round C sets client["crm_writer"] only on an explicit choice, or
    when the client has no CSV rows in crm_conversions. One rule per
    publication: a client's rows come from "created" or from "won", never a
    mix. The "created" rule writes value 0, which a later round must not
    read as revenue. Jefe's question 4 decides the rule.
  * R454-9: times without an offset are read as UTC here, while
    scripts/import_crm_records.py reads them in the client's zone. If the
    vendor sends local times, round D passes the client's tz and this
    reading is revisited. A value that is exactly YYYY-MM-DD is taken as
    that local day with no zone conversion.
  * Python 3.10's fromisoformat does not read "+0000" offsets or fractions
    other than 3 or 6 digits. _parse_time normalizes both ("+0000" to
    "+00:00", any fraction to 6 digits) so 3.10 and 3.13 agree; a time it
    still cannot read is skipped as unreadable_time.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PLATFORMS = ("hubspot", "gohighlevel")
LABELS = {"hubspot": "HubSpot", "gohighlevel": "GoHighLevel"}

# Sources that may write crm_conversions, with the label a person reads.
_WRITER_LABELS = {**LABELS, "shopify": "Shopify", "csv": "the CSV import",
                  "webhook": "the webhook"}

COUNT_RULES = ("created", "won")

DAILY_LABELS = {
    ("hubspot", "created"): "HubSpot deals created",
    ("hubspot", "won"): "HubSpot deals won",
    ("gohighlevel", "created"): "GoHighLevel opportunities created",
    ("gohighlevel", "won"): "GoHighLevel opportunities won",
}

_DETAIL_CAP = 200
# Codex C454-1: the mask runs on at most this much of the body, and each side
# of an email is at most 200 characters, so a huge body without "@" is
# masked in bounded time (round 452's TikTok error cleaning does the same).
_PRECAP = 2000
# Anything shaped like an email, masked in CrmError.detail before the cap.
_EMAILISH = re.compile(r"[^\s@\"'<>(),;:\[\]]{1,200}@[^\s@\"'<>(),;:\[\]]{1,200}")
_EMAIL_TAIL = re.compile(r"[^\s@\"'<>(),;:\[\]]{0,2000}\[email\][^\s@\"'<>(),;:\[\]]{0,2000}")


def _label(platform: str) -> str:
    if platform not in LABELS:
        raise ValueError(f"unknown CRM platform: {platform!r}")
    return LABELS[platform]


# ---------------------------------------------------------------- errors

class CrmError(Exception):
    """A CRM read that failed. `words` is one plain sentence a person reads
    and never holds the vendor's response body (it may hold data); the body,
    capped at 200 characters, is kept only in `detail` for logs."""

    def __init__(self, platform: str, words: str = "", detail: str = ""):
        self.platform = platform
        self.words = words or self.default_words(platform)
        masked = _EMAILISH.sub("[email]", str(detail or "")[:_PRECAP])
        # Review R460-4: a side longer than 200 characters leaves no tail.
        if "[email]" in masked:
            masked = _EMAIL_TAIL.sub("[email]", masked)
        self.detail = masked[:_DETAIL_CAP]
        super().__init__(self.words)

    @staticmethod
    def default_words(platform: str) -> str:
        return f"{LABELS.get(platform, 'The CRM')} could not complete the read."


class CrmAuthError(CrmError):
    """The sign in failed or was revoked."""

    @staticmethod
    def default_words(platform: str) -> str:
        return f"Reconnect {LABELS.get(platform, 'the CRM')} on Connections."


class CrmSetupError(CrmError):
    """The app or its read permissions are missing; the agency owner fixes it."""

    @staticmethod
    def default_words(platform: str) -> str:
        return (f"The {LABELS.get(platform, 'CRM')} app or its read permissions "
                "are missing, and the agency owner needs to fix this.")


class CrmUnavailable(CrmError):
    """The vendor did not answer; read again later."""

    @staticmethod
    def default_words(platform: str) -> str:
        # Round 454 gate (test_round120): no product name in a sentence a
        # white label agency's people read.
        return (f"{LABELS.get(platform, 'The CRM')} did not answer. "
                "It will be read again later.")


def classify(platform: str, status_code, body_text="") -> CrmError:
    """The error for a vendor HTTP status: 401 sign in, 403 setup, 429 and
    5xx unavailable, anything else a plain CrmError. The body goes only into
    `detail`, never into `words`."""
    _label(platform)
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        code = 0
    detail = "" if body_text is None else str(body_text)
    if code == 401:
        cls = CrmAuthError
    elif code == 403:
        cls = CrmSetupError
    elif code == 429 or 500 <= code <= 599:
        cls = CrmUnavailable
    else:
        cls = CrmError
    return cls(platform, detail=detail)


# ---------------------------------------------------------------- secrets

_SLUG = re.compile(r"[a-z0-9-]{1,60}")


def secret_name(platform: str, client_slug: str) -> str:
    """The Secret Manager name of one client's CRM sign in.

    Copied from src/msads_api.py client_secret_name ("msads-refresh-<slug>"),
    itself the style of config.gads_client_secret_name and
    meta_client_secret_name: "<platform>-refresh-<slug>"."""
    _label(platform)
    if not isinstance(client_slug, str) or not _SLUG.fullmatch(client_slug):
        raise ValueError("client slug must be lowercase letters, digits and "
                         "hyphens, up to 60 characters")
    return f"{platform}-refresh-{client_slug}"


# ---------------------------------------------------------------- times and money

def _parse_time(v) -> _dt.datetime | None:
    """An aware UTC datetime from epoch milliseconds (int, float or digit
    string) or an ISO 8601 string (Z or an offset; no offset is read as UTC,
    to verify). None for anything unreadable. Never raises."""
    if v is None or isinstance(v, bool):
        return None
    try:
        if isinstance(v, (int, float)):
            return _dt.datetime.fromtimestamp(v / 1000.0, tz=_dt.timezone.utc)
        s = str(v).strip()
        if not s:
            return None
        if re.fullmatch(r"-?\d+", s):
            return _dt.datetime.fromtimestamp(int(s) / 1000.0, tz=_dt.timezone.utc)
        t = _dt.datetime.fromisoformat(_normal_iso(s))
    except (ValueError, OverflowError, OSError, TypeError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=_dt.timezone.utc)
    return t.astimezone(_dt.timezone.utc)


_ISO = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[Tt ](\d{2}:\d{2})(:\d{2})?(?:[.,](\d+))?"
                  r"\s*(Z|z|[+-]\d{2}(?::?\d{2})?)?)?")


def _normal_iso(s: str) -> str:
    """One ISO form Python 3.10 and 3.13 both read: seconds always, a
    6 digit fraction, offsets as +HH:MM. Raises ValueError when not ISO."""
    m = _ISO.fullmatch(s)
    if not m:
        raise ValueError("not an ISO 8601 time")
    day, hm, sec, frac, off = m.groups()
    if hm is None:
        return day
    out = f"{day}T{hm}{sec or ':00'}"
    if frac:
        out += "." + frac[:6].ljust(6, "0")
    if off:
        if off in ("Z", "z"):
            off = "+00:00"
        else:
            digits = off[1:].replace(":", "")
            off = f"{off[0]}{digits[:2]}:{digits[2:4] or '00'}"
        out += off
    return out


_DAY_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _local_day(v, zone) -> str | None:
    """The local date (YYYY-MM-DD) of a vendor time in `zone`. A value that
    is exactly YYYY-MM-DD is that local day, with no zone conversion."""
    if isinstance(v, str) and _DAY_ONLY.fullmatch(v.strip()):
        try:
            return _dt.date.fromisoformat(v.strip()).isoformat()
        except ValueError:
            return None
    when = _parse_time(v)
    return None if when is None else when.astimezone(zone).date().isoformat()


_AMOUNT_CAP = Decimal("1e15")
_CENT = Decimal("0.01")


def _amount(v) -> Decimal | None:
    """A vendor amount as Decimal rounded to cents, or None when unreadable,
    not finite, 1e15 or more in absolute value, or not roundable. Never
    raises."""
    try:
        d = Decimal(str(v).strip().replace(",", ""))
        if not d.is_finite() or abs(d) >= _AMOUNT_CAP:
            return None
        return d.quantize(_CENT, ROUND_HALF_UP)
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _missing(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _zone(tz) -> _dt.tzinfo:
    if isinstance(tz, _dt.tzinfo):
        return tz
    try:
        return ZoneInfo(str(tz))
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"unknown time zone: {tz!r}") from e


def _check_range(covers_from, covers_to) -> None:
    for d in (covers_from, covers_to):
        ok = False
        if isinstance(d, str):
            try:
                ok = _dt.date.fromisoformat(d).isoformat() == d
            except ValueError:
                ok = False
        if not ok:
            raise ValueError(f"covers dates must be YYYY-MM-DD strings, got {d!r}")
    if covers_from > covers_to:
        raise ValueError("covers_from is after covers_to")


def _rid(v) -> str:
    """A record id as a string, or "" when missing or not a plain value."""
    if isinstance(v, bool) or not isinstance(v, (str, int)):
        return ""
    return str(v).strip()


def _truthy(v) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() == "true")


# ---------------------------------------------------------------- daily rows

def _hubspot_view(deal) -> dict | None:
    if not isinstance(deal, dict):
        return None
    p = deal.get("properties") if isinstance(deal.get("properties"), dict) else {}
    won = _truthy(p.get("hs_is_closed_won"))
    return {"id": deal.get("id"), "created": p.get("createdate"),
            "won": won, "won_at": p.get("closedate"), "amount": p.get("amount"),
            "stage": p.get("dealstage"),
            "stage_at": p.get("closedate") if won else p.get("createdate")}


def _ghl_view(opp) -> dict | None:
    if not isinstance(opp, dict):
        return None
    changed = opp.get("lastStatusChangeAt")
    return {"id": opp.get("id"), "created": opp.get("createdAt"),
            "won": str(opp.get("status") or "").strip().lower() == "won",
            "won_at": changed, "amount": opp.get("monetaryValue"),
            "stage": opp.get("pipelineStageId"),
            "stage_at": changed if _parse_time(changed) else opp.get("createdAt")}


_VIEWS = {"hubspot": _hubspot_view, "gohighlevel": _ghl_view}


def _daily(platform, records, slug, covers_from, covers_to, run_id, rule, tz):
    if rule not in COUNT_RULES:
        raise ValueError(f"rule must be one of {COUNT_RULES}")
    _check_range(covers_from, covers_to)
    zone = _zone(tz)
    view = _VIEWS[platform]
    skipped: dict[str, int] = {}
    seen: set[str] = set()
    days: dict[str, dict] = {}

    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    for rec in records or []:
        v = view(rec)
        if v is None:
            skip("not_a_record")
            continue
        rid = _rid(v["id"])
        if not rid:
            skip("no_id")
            continue
        if rid in seen:
            skip("duplicate")
            continue
        seen.add(rid)
        if rule == "won" and not v["won"]:
            continue  # not won: not a row under this rule, not a skip
        day = _local_day(v["created"] if rule == "created" else v["won_at"], zone)
        if day is None:
            skip("unreadable_time")
            continue
        if day < covers_from or day > covers_to:
            skip("out_of_range")
            continue
        held = days.setdefault(day, {"count": 0, "value": Decimal(0)})
        held["count"] += 1
        if rule == "won":
            # Both reasons below still count the record, with value 0.
            if _missing(v["amount"]):
                skip("no_amount")
                continue
            amt = _amount(v["amount"])
            if amt is None:
                skip("unreadable_amount")
            else:
                held["value"] += amt

    source = platform
    imported = _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None).isoformat() + "Z"
    rows = [{"date": d, "client_slug": slug, "count": float(h["count"]),
             "value": float(h["value"].quantize(Decimal("0.01"), ROUND_HALF_UP)),
             "campaign_name": "", "campaign_id": "", "source": source,
             "label": DAILY_LABELS[(platform, rule)], "imported_at": imported,
             "covers_from": covers_from, "covers_to": covers_to,
             "file_hash": f"{source}-{run_id}"[:64]}
            for d, h in sorted(days.items())]
    return rows, skipped


def hubspot_daily(deals, slug, covers_from, covers_to, run_id, *, rule, tz):
    """HubSpot deals to crm_conversions rows: (rows, skipped).

    rule "created": one per deal by createdate's local date in tz, value 0.
    rule "won": deals with hs_is_closed_won true, by closedate's local date,
    value the sum of amount. Duplicate ids count once; a deal with no
    readable time is skipped and counted. Field names to verify."""
    return _daily("hubspot", deals, slug, covers_from, covers_to, run_id, rule, tz)


def gohighlevel_daily(opportunities, slug, covers_from, covers_to, run_id, *, rule, tz):
    """GoHighLevel opportunities to crm_conversions rows: (rows, skipped).

    rule "created": one per opportunity by createdAt's local date, value 0.
    rule "won": status "won", by lastStatusChangeAt's local date, value the
    sum of monetaryValue. Field names and status values to verify."""
    return _daily("gohighlevel", opportunities, slug, covers_from, covers_to,
                  run_id, rule, tz)


# ---------------------------------------------------------------- stage events

def _looks_like_email(s: str) -> bool:
    if s.count("@") != 1:
        return False
    local, domain = s.split("@")
    return bool(local) and "." in domain and not domain.startswith(".") \
        and not domain.endswith(".")


def stage_events(platform, records, emails_by_id, mapping):
    """Vendor records to hashed stage events: (events, unmapped).

    Each event is exactly {email_sha256, stage, at, source, record_id}.
    The stage is the client's key from mapping[vendor stage id]; a vendor
    stage with no mapping is counted in `unmapped` and never guessed. No
    event without an email that looks like one. Nothing else about a person
    is read. Stage time: HubSpot closedate when won else createdate;
    GoHighLevel lastStatusChangeAt else createdAt (to verify)."""
    _label(platform)
    view = _VIEWS[platform]
    emails_by_id = emails_by_id or {}
    mapping = mapping or {}
    events: list[dict] = []
    unmapped: dict[str, int] = {}
    seen: set[str] = set()
    for rec in records or []:
        v = view(rec)
        if v is None:
            continue
        rid = _rid(v["id"])
        if not rid or rid in seen:
            continue
        seen.add(rid)
        vendor_stage = "" if v["stage"] is None else str(v["stage"])
        stage = mapping.get(vendor_stage)
        if not stage:
            unmapped[vendor_stage] = unmapped.get(vendor_stage, 0) + 1
            continue
        raw = emails_by_id.get(rid)
        if raw is None and isinstance(v["id"], int):
            raw = emails_by_id.get(v["id"])
        email = str(raw or "").strip().lower()
        if not _looks_like_email(email):
            continue
        when = _parse_time(v["stage_at"])
        if when is None:
            continue
        events.append({
            "email_sha256": hashlib.sha256(email.encode("utf-8")).hexdigest(),
            "stage": str(stage),
            "at": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": platform,
            "record_id": rid,
        })
    return events, unmapped


# ---------------------------------------------------------------- one writer rule

def writer_refusal(client, source) -> str:
    """"" when `source` may write this client's crm_conversions, else one
    plain sentence saying why not.

    load_bq.replace_date_range replaces every source for the client and date
    range, so only one automatic writer per client.

    Reads the pipeline's flat client shape. The writer is client["crm_writer"]
    (a string, unset today), else client["crm"]["writer"] when crm is a
    dict. Shopify is connected when client["shopify_shop"] is a non empty
    string, or client["shopify"] is a dict whose "shop" is a non empty
    string (an empty shop is not connected). When the writer is unset, a
    connected Shopify is the writer; when it is unset and there is no
    Shopify, any source may write, and the first CRM connection becomes the
    writer when round C or F saves it (see R454-5 in the module notes)."""
    if not isinstance(source, str) or source not in _WRITER_LABELS:
        raise ValueError(f"unknown CRM writer source: {source!r}")
    client = client if isinstance(client, dict) else {}
    writer = _text(client.get("crm_writer"))
    if not writer and isinstance(client.get("crm"), dict):
        writer = _text(client["crm"].get("writer"))
    shopify = client.get("shopify")
    has_shopify = bool(_text(client.get("shopify_shop"))) or (
        isinstance(shopify, dict) and bool(_text(shopify.get("shop"))))
    if writer:
        if writer == source:
            return ""
        return _refusal(_WRITER_LABELS.get(writer, "another source"), source)
    if has_shopify and source != "shopify":
        return _refusal("Shopify", source, already=True)
    return ""


def _text(v) -> str:
    return v.strip() if isinstance(v, str) else ""


def _refusal(writer_label: str, source: str, already: bool = False) -> str:
    return (f"{_cap(writer_label)} {'already ' if already else ''}fills this "
            f"client's CRM numbers, so {_WRITER_LABELS[source]} cannot, because "
            "only one source fills them. Ask the agency owner to change which "
            "source fills them.")


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]
