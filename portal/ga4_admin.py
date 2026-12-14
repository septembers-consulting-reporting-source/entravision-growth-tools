"""GA4 key event counting, read and (with a person's approval) changed
(round 142, part 6).

GA4 key event counting and Google Ads conversion-action counting are separate
settings. The Ads API restricts writes on imported actions; this module only
changes the GA4 key event and does not confirm Ads one-per-click counting:

  read      properties.keyEvents.list: each key event's counting method
            (ONCE_PER_EVENT or ONCE_PER_SESSION). Works with the read only
            scope the portal already holds.
  change    properties.keyEvents.patch with updateMask counting_method, only
            the counting method, then read back. GA4 has no validate only
            step, so the preview a person approves is ours. It needs the
            analytics.edit scope and an Editor role on the property; without
            either, the answer names what is missing and links to the screen.

  scope     properties.attributionSettings (v1alpha, read only scope): which
            channels this property shares with Google Ads. Google's help says
            that with "Paid and organic channels" an imported action's count
            setting is managed in Google Analytics; with "Google paid
            channels" it stays a Google Ads setting. T03 names which (round
            142c). Google Ads accepts no count change for an imported action
            from outside Google Ads, so that change is a person's, there.

Once per session is not one per click and not one per person across
sessions; the copy says so. Nothing here runs without a person's approval,
and every change goes on the client's change timeline as a measurement
definition change (ads_routes).
"""
from __future__ import annotations

import html
import re
import time

ADMIN = "https://analyticsadmin.googleapis.com/v1beta"
ADMIN_ALPHA = "https://analyticsadmin.googleapis.com/v1alpha"   # attributionSettings is v1alpha only
EXPORT_SCOPES = ("PAID_AND_ORGANIC_CHANNELS", "GOOGLE_PAID_CHANNELS", "NOT_SELECTED_YET")
METHODS = {"ONCE_PER_EVENT": "every time the event happens", "ONCE_PER_SESSION": "once per session"}
# Round 270: the short names the Configure key events drawer, its preview, its
# result and its timeline mark all use, so one method has one name there.
LABELS = {"ONCE_PER_EVENT": "once per event", "ONCE_PER_SESSION": "once per session"}
EDIT_SCOPE = "https://www.googleapis.com/auth/analytics.edit"
_PROP = re.compile(r"(?:properties/)?([0-9]{1,20})")
_EVENT = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_VALUE = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,2})?")
VALUE_MAX = 1_000_000_000
TIMEOUT = 20
ONCE_PER_SESSION_SAYS = ("Once per session counts one conversion per visit. It is not one per click, and a person "
                         "who comes back in a new session and converts again is counted again.")


def prop_id(value) -> str:
    m = _PROP.fullmatch(str(value or "").strip())
    return m.group(1) if m else ""


def screen(prop: str) -> str:
    """The exact GA4 screen where a person can change it by hand."""
    p = prop_id(prop)
    return f"https://analytics.google.com/analytics/web/#/p{p}/admin/key-events" if p else ""


def _reason(r) -> str:
    try:
        err = (r.json() or {}).get("error") or {}
    except ValueError:
        err = {}
    status = str(err.get("status") or "")
    msg = str(err.get("message") or "")
    details = " ".join(str(d.get("reason") or "") for d in err.get("details") or [] if isinstance(d, dict))
    if r.status_code == 403 and ("SCOPE" in details.upper() or "scope" in msg.lower()):
        return "no_scope"
    if r.status_code == 403 or status == "PERMISSION_DENIED":
        return "no_role"
    if r.status_code == 404:
        return "not_found"
    return "failed"


def list_events(http, token: str, prop: str) -> dict:
    """{event name: {"name": resource name, "method": counting method}}.
    Raises on a failed read (unread is never an empty property)."""
    p = prop_id(prop)
    if not p:
        raise ValueError("No GA4 property.")
    out, page = {}, None
    for _ in range(10):
        params = {"pageSize": 200}
        if page:
            params["pageToken"] = page
        r = http.get(f"{ADMIN}/properties/{p}/keyEvents", headers={"Authorization": f"Bearer {token}"},
                     params=params, timeout=TIMEOUT)
        if r.status_code >= 400:
            raise RuntimeError(_reason(r))
        body = r.json() or {}
        for k in body.get("keyEvents") or []:
            if k.get("eventName"):
                out[k["eventName"]] = {"name": k.get("name") or "", "method": k.get("countingMethod") or ""}
        page = body.get("nextPageToken")
        if not page:
            return out
    raise RuntimeError("failed")


def read_export_scope(http, token: str, prop: str) -> str:
    """The property's Google Ads export scope (EXPORT_SCOPES), or "" when the
    answer names none of them. Raises on a failed read (unread is never a
    guess)."""
    p = prop_id(prop)
    if not p:
        raise ValueError("No GA4 property.")
    r = http.get(f"{ADMIN_ALPHA}/properties/{p}/attributionSettings",
                 headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT)
    if r.status_code >= 400:
        raise RuntimeError(_reason(r))
    got = str((r.json() or {}).get("adsWebConversionDataExportScope") or "")
    return got if got in EXPORT_SCOPES else ""


def reader(client: dict, *, http=None, token=None):
    """A function property -> {event: {method, name}} for ads_store.run,
    or None when this client has no GA4 connection. The token is fetched
    only when an imported action asks, and a failure reads as unread."""
    if not str((client or {}).get("ga4_property_id") or "").strip():
        return None

    def read(prop):
        try:
            import requests as _rq
            h = http or _rq
            tok = token() if callable(token) else token
            if tok is None:
                from src import auth
                tok = auth.ga4_access_token(client)
            # Round 142b: the resource name travels with the method, so a
            # pending approval can be reconciled on the exact resource.
            return {e: {"method": v["method"], "name": v["name"]} for e, v in list_events(h, tok, prop).items()}
        except Exception:  # noqa: BLE001 - unread, and T03 says so
            return None

    def scope(prop):
        """Round 142c: the export scope, or None when it could not be read."""
        try:
            import requests as _rq
            h = http or _rq
            tok = token() if callable(token) else token
            if tok is None:
                from src import auth
                tok = auth.ga4_access_token(client)
            return read_export_scope(h, tok, prop) or None
        except Exception:  # noqa: BLE001 - unread, and T03 says so
            return None
    read.scope = scope
    return read


def preview(current: dict, prop: str, event: str, method: str = "ONCE_PER_SESSION", names: dict | None = None) -> dict:
    """What a person approves: the one field, before and after, said
    plainly. `current` is list_events' answer for the property. `names`
    words the methods (METHODS by default; round 270 passes LABELS)."""
    words = names or METHODS
    if method not in METHODS:
        raise ValueError("Unknown counting method.")
    if not _EVENT.fullmatch(str(event or "")):
        raise ValueError("That is not a GA4 event name.")
    got = (current or {}).get(event)
    if not got:
        raise ValueError(f"{event} is not a key event in GA4 property {prop_id(prop)}.")
    return {"property": prop_id(prop), "event": event, "resource": got["name"], "before": got["method"],
            "after": method, "noop": got["method"] == method,
            "says": (f"{event} in GA4 property {prop_id(prop)} counts {words.get(got['method'], got['method'])} "
                     f"today; after the change it counts {words[method]}. " +
                     (ONCE_PER_SESSION_SAYS if method == "ONCE_PER_SESSION" else "") +
                     " This changes this key event across GA4 traffic, not only Google Ads. "
                     "Future reported counts may change; historical data is not rewritten. The timeline marks it as a "
                     "measurement change, not a result.").strip()}


def apply(http, token: str, plan: dict) -> dict:
    """Write the counting method only, then read it back.
    {state: applied | unchanged | no_scope | no_role | not_found | failed |
    unknown, before, after, read}. A write whose answer was lost is
    unknown, and the read back decides it."""
    res = str(plan.get("resource") or "")
    if not re.fullmatch(r"properties/[0-9]{1,20}/keyEvents/[0-9A-Za-z_-]{1,64}", res):
        return {"state": "failed", "why": "No key event to change."}
    if not res.startswith(f"properties/{prop_id(plan.get('property'))}/keyEvents/") or plan.get("after") not in METHODS:
        return {"state": "failed", "why": "The approved property or counting method does not match."}
    if plan.get("noop"):
        return {"state": "unchanged", "before": plan.get("before"), "after": plan.get("before")}
    wrote = None
    try:
        r = http.patch(f"{ADMIN}/{res}", headers={"Authorization": f"Bearer {token}"},
                       params={"updateMask": "counting_method"}, json={"countingMethod": plan["after"]},
                       timeout=TIMEOUT)
        if 400 <= r.status_code < 500 and r.status_code not in (408, 429):
            return {"state": _reason(r), "before": plan.get("before"), "screen": screen(plan.get("property"))}
        # A timeout, throttled response or server failure may follow a commit.
        # Read back; never retry the mutation automatically.
        wrote = True if r.status_code < 400 else None
    except Exception:  # noqa: BLE001 - the answer was lost: read back
        wrote = None
    try:
        now = list_events(http, token, plan["property"]).get(plan["event"]) or {}
    except Exception:  # noqa: BLE001
        return {"state": "unknown" if wrote is None else "applied_unread", "before": plan.get("before"),
                "after": plan["after"], "read": None}
    ok = now.get("name") == res and now.get("method") == plan["after"]
    return {"state": "applied" if ok else ("unknown" if wrote is None else "applied_unread"), "before": plan.get("before"),
            "after": plan["after"], "read": now.get("method")}


# Round 268 (R2, reads only): the Configure key events drawer. GA4's
# configuration limits (https://support.google.com/analytics/answer/12229528):
# a standard property may mark 30 custom key events, a 360 property 50.
CUSTOM_KEY_EVENT_LIMITS = {"GOOGLE_ANALYTICS_360": 50, "GOOGLE_ANALYTICS_STANDARD": 30}
CONFIG_DEADLINE = 25   # seconds across every page and the property read


def _bool_or_none(v):
    return v if isinstance(v, bool) else None


def read_config(http, token: str, prop: str, *, clock=None) -> dict:
    """Each key event's settings and the property's custom key event limit.
    {"events": [{event, name, method, value, currency, deletable, custom}],
     "limit": int | None, "custom_used": int}. Raises on a failed key event
    read (unread is never an empty property); the limit is None when the
    property itself could not be read."""
    p = prop_id(prop)
    if not p:
        raise ValueError("No GA4 property.")
    clock = clock or time.monotonic
    end = clock() + CONFIG_DEADLINE

    def left():
        rem = end - clock()
        if rem <= 0:
            raise RuntimeError("failed")
        return min(TIMEOUT, rem)
    events, page = [], None
    for _ in range(10):
        params = {"pageSize": 200}
        if page:
            params["pageToken"] = page
        r = http.get(f"{ADMIN}/properties/{p}/keyEvents", headers={"Authorization": f"Bearer {token}"},
                     params=params, timeout=left())
        if r.status_code >= 400:
            raise RuntimeError(_reason(r))
        body = r.json() or {}
        for k in body.get("keyEvents") or []:
            if not isinstance(k, dict) or not k.get("eventName"):
                continue
            dv = k.get("defaultValue") if isinstance(k.get("defaultValue"), dict) else {}
            try:
                if isinstance(k.get("defaultValue"), dict) and "numericValue" not in dv:
                    value = 0.0   # round 271: proto3 JSON leaves a zero out
                else:
                    value = float(dv["numericValue"]) if dv.get("numericValue") is not None else None
            except (TypeError, ValueError):
                value = None
            events.append({"event": str(k["eventName"]), "name": str(k.get("name") or ""),
                           "method": str(k.get("countingMethod") or ""), "value": value,
                           "currency": str(dv.get("currencyCode") or ""),
                           "deletable": _bool_or_none(k.get("deletable")),
                           "custom": _bool_or_none(k.get("custom"))})
        page = body.get("nextPageToken")
        if not page:
            break
    else:
        raise RuntimeError("failed")
    wait = left()   # past the deadline after the key events: the whole read failed
    limit, currency = None, ""
    try:
        r = http.get(f"{ADMIN}/properties/{p}", headers={"Authorization": f"Bearer {token}"}, timeout=wait)
        if r.status_code < 400:
            got = r.json() or {}
            limit = CUSTOM_KEY_EVENT_LIMITS.get(str(got.get("serviceLevel") or ""))
            # Round 271: the property's own currency, for the default value form.
            cur = str(got.get("currencyCode") or "")
            currency = cur if _CURRENCY.fullmatch(cur) else ""
    except Exception:  # noqa: BLE001 - the limit is said as unread
        limit, currency = None, ""
    events.sort(key=lambda e: (e["event"].lower(), e["event"]))
    return {"events": events, "limit": limit, "custom_used": sum(1 for e in events if e["custom"] is True),
            "currency": currency}


_COUNTING = {"ONCE_PER_EVENT": "Once per event", "ONCE_PER_SESSION": "Once per session",
             "COUNTING_METHOD_UNSPECIFIED": "Not set"}
_CONFIG_ERRORS = {
    "no_scope": "The portal's Google sign in for this client does not include Analytics read access, so the key "
                "event settings could not be read.",
    "no_role": "The connected Google user has no access to this GA4 property, so the key event settings could not "
               "be read.",
    "not_found": "GA4 does not know this property, so the key event settings could not be read.",
}


def _money(v) -> str:
    if v is None:
        return "None set"
    if float(v).is_integer():
        return f"{int(v):,}"
    return f"{v:,.2f}"


def change_href(base: str, event: str, method: str) -> str:
    """Round 270: the counting preview for one key event and method. `base`
    is the preview route, with or without a query of its own."""
    from urllib.parse import urlencode
    return base + ("&" if "?" in base else "?") + urlencode({"event": event, "method": method})


_OTHER_METHOD = {"ONCE_PER_EVENT": ("ONCE_PER_SESSION", "Change to " + LABELS["ONCE_PER_SESSION"]),
                 "ONCE_PER_SESSION": ("ONCE_PER_EVENT", "Change to " + LABELS["ONCE_PER_EVENT"])}


def value_href(base: str, event: str) -> str:
    """Round 271: the default value preview for one key event."""
    from urllib.parse import urlencode
    return base + ("&" if "?" in base else "?") + urlencode({"event": event})


def config_card(result, prop: str, error: str = "", *, can_change: bool = False, base: str = "",
                value_base: str = "") -> str:
    """Round 268: the Configure key events drawer's card. Round 270: with
    can_change and the preview route's base url, each key event offers the
    other counting method, which opens a preview a person approves."""
    e = html.escape
    link = screen(prop)
    ga4 = (f" <a href='{e(link, quote=True)}' target='_blank' rel='noopener'>Open key events in GA4</a>"
           if link else "")
    head = "<div class='card ke-config-card'><h3>Configure key events</h3>"
    if error or not isinstance(result, dict):
        msg = _CONFIG_ERRORS.get(error, "The key event settings could not be read just now. Reload to try again.")
        return f"{head}<p class='muted'>{e(msg)}{ga4}</p></div>"
    events = result.get("events") or []
    out = head
    if not events:
        out += "<p class='muted'>This GA4 property has no key events yet.</p>"
    else:
        rows = []
        for k in events:
            m = str(k.get("method") or "")
            counting = _COUNTING.get(m) or (e(m) if m else "Not read")
            other = _OTHER_METHOD.get(m)
            if can_change and base and other and _EVENT.fullmatch(str(k.get("event") or "")):
                href = change_href(base, str(k.get("event")), other[0])
                counting += (f" <a class='ke-change' href='{e(href, quote=True)}' data-turbo-frame='_top'>"
                             f"{e(other[1])}</a>")
            val = _money(k.get("value"))
            if k.get("value") is not None and k.get("currency"):
                val += " " + str(k.get("currency"))
            val = e(val)
            if can_change and value_base and _EVENT.fullmatch(str(k.get("event") or "")):
                href = value_href(value_base, str(k.get("event")))
                word = "Set" if k.get("value") is None else "Change"
                val += (f" <a class='ke-value' href='{e(href, quote=True)}' data-turbo-frame='_top'>"
                        f"{word}</a>")
            d = k.get("deletable")
            unmark = ("Allowed" if d is True else "Google does not allow this one to be unmarked" if d is False
                      else "Not stated by Google")
            c = k.get("custom")
            kind = "Custom" if c is True else "Set by Google" if c is False else "Not stated"
            rows.append(f"<tr><td>{e(str(k.get('event') or ''))}</td><td>{counting}</td><td>{val}</td>"
                        f"<td>{e(unmark)}</td><td>{e(kind)}</td></tr>")
        out += ("<div style='overflow-x:auto'><table class='pages ke-config-table'><thead><tr><th>Key event</th>"
                "<th>Counting</th><th>Default value</th><th>Unmark</th><th>Kind</th></tr></thead><tbody>"
                + "".join(rows) + "</tbody></table></div>")
    out += (f"<p class='muted'>Once per event suits purchases; once per session suits leads. "
            f"{e(ONCE_PER_SESSION_SAYS)}</p>")
    used = int(result.get("custom_used") or 0)
    limit = result.get("limit")
    if isinstance(limit, int):
        out += f"<p>{used} of {limit} custom key events used.</p>"
        if used >= limit:
            out += (f"<p class='ke-short'>This property has reached its limit of {limit} custom key events, so a new "
                    f"one cannot be marked until one is unmarked.</p>")
    else:
        noun = "custom key event" if used == 1 else "custom key events"
        out += f"<p>{used} {noun}. The property's limit could not be read.</p>"
    out += ("<p class='muted'>Mark and unmark come next, each with your approval. Until then, change them in "
            f"GA4.{ga4}</p></div>")
    return out


# Round 271 (R3): a key event's default value, the second write from the
# Configure key events drawer. properties.keyEvents.patch with updateMask
# default_value, then read back, exactly as the counting method is.

def parse_value(value):
    """A default value as a float: finite, 0 to 1,000,000,000, at most two
    decimals. Raises ValueError for anything else."""
    import math
    from decimal import Decimal, InvalidOperation
    if isinstance(value, bool):
        raise ValueError("That is not a default value.")
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError("That is not a default value.")
        try:
            d = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
        except InvalidOperation:
            raise ValueError("That is not a default value.") from None
        if d < 0 or d > VALUE_MAX or d.as_tuple().exponent < -2:
            raise ValueError("A default value is a number from 0 to 1,000,000,000 with at most two decimals.")
        return float(d)
    text = str(value if value is not None else "").strip()
    if not _VALUE.fullmatch(text) or Decimal(text) > VALUE_MAX:
        raise ValueError("A default value is a number from 0 to 1,000,000,000 with at most two decimals.")
    return float(Decimal(text))


def parse_currency(value) -> str:
    text = str(value or "").strip().upper()
    if not _CURRENCY.fullmatch(text):
        raise ValueError("A currency is three capital letters, such as USD.")
    return text


VALUE_TOLERANCE = 1e-9


def value_key(value, currency) -> str:
    """One string for a default value, which the form carries and the
    approval compares: "none" or "12.345 USD". Exact, never rounded."""
    if value is None:
        return "none"
    return f"{float(value)!r} {currency or ''}".strip()


def value_same(a, ac, b, bc) -> bool:
    """Exact (within a float's own noise) value and the same currency."""
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= VALUE_TOLERANCE and str(ac or "") == str(bc or "")


def _exact(v) -> str:
    v = float(v)
    if round(v, 2) == v:
        return _money(v)
    return f"{v:,}"   # GA4 may hold more decimals than we write; shown as held


def value_words(value, currency) -> str:
    if value is None:
        return "no default value"
    return f"{_exact(value)} {currency}".strip()


def preview_value(current_config_events, prop: str, event: str, value, currency) -> dict:
    """What a person approves for a default value. `current_config_events`
    is read_config's events (or its whole answer). Raises ValueError for a
    bad value, currency or event, or an event GA4 does not list."""
    if not _EVENT.fullmatch(str(event or "")):
        raise ValueError("That is not a GA4 event name.")
    v, c = parse_value(value), parse_currency(currency)
    events = current_config_events
    if isinstance(events, dict):
        events = events.get("events") or []
    got = next((k for k in events or [] if isinstance(k, dict) and k.get("event") == event), None)
    if not got:
        raise ValueError(f"{event} is not a key event in GA4 property {prop_id(prop)}.")
    bv = got.get("value")
    bc = str(got.get("currency") or "") if bv is not None else ""
    before, after = value_key(bv, bc), value_key(v, c)
    p = prop_id(prop)
    return {"kind": "default_value", "property": p, "event": event, "resource": str(got.get("name") or ""),
            "before": before, "after": after, "before_value": bv, "before_currency": bc,
            "after_value": v, "after_currency": c, "noop": value_same(bv, bc, v, c),
            "says": (f"{event} in GA4 property {p} has {value_words(bv, bc)} today; after the change its default "
                     f"value is {value_words(v, c)}. GA4 uses the default value when the event arrives without a "
                     "value of its own. This changes this key event across GA4 traffic, not only Google Ads. Future "
                     "reported values may change; historical data is not rewritten. The timeline marks it as a "
                     "measurement change, not a result.")}


def apply_value(http, token: str, plan: dict) -> dict:
    """Write the default value only, then read it back. The same states as
    apply. One PATCH, never retried; a lost answer is decided by the read."""
    res = str(plan.get("resource") or "")
    if not re.fullmatch(r"properties/[0-9]{1,20}/keyEvents/[0-9A-Za-z_-]{1,64}", res):
        return {"state": "failed", "why": "No key event to change."}
    try:
        v, c = parse_value(plan.get("after_value")), parse_currency(plan.get("after_currency"))
    except ValueError:
        return {"state": "failed", "why": "The approved default value does not match."}
    if (plan.get("kind") != "default_value" or not res.startswith(f"properties/{prop_id(plan.get('property'))}/keyEvents/")
            or plan.get("after") != value_key(v, c)):
        return {"state": "failed", "why": "The approved property or default value does not match."}
    if plan.get("noop"):
        return {"state": "unchanged", "before": plan.get("before"), "after": plan.get("before")}
    wrote = None
    try:
        r = http.patch(f"{ADMIN}/{res}", headers={"Authorization": f"Bearer {token}"},
                       params={"updateMask": "default_value"},
                       json={"defaultValue": {"numericValue": v, "currencyCode": c}}, timeout=TIMEOUT)
        if 400 <= r.status_code < 500 and r.status_code not in (408, 429):
            return {"state": _reason(r), "before": plan.get("before"), "screen": screen(plan.get("property"))}
        wrote = True if 200 <= r.status_code < 300 else None   # a 3xx is not a write: read back
    except Exception:  # noqa: BLE001 - the answer was lost: read back
        wrote = None
    try:
        events = read_config(http, token, plan["property"])["events"]
        now = next((k for k in events if k.get("event") == plan["event"]), None) or {}
    except Exception:  # noqa: BLE001
        return {"state": "unknown" if wrote is None else "applied_unread", "before": plan.get("before"),
                "after": plan["after"], "read": None}
    read = value_key(now.get("value"), now.get("currency")) if now else None
    ok = now.get("name") == res and value_same(now.get("value"), now.get("currency"), v, c)
    return {"state": "applied" if ok else ("unknown" if wrote is None else "applied_unread"),
            "before": plan.get("before"), "after": plan["after"], "read": read}


def value_matches(plan: dict, observed: dict) -> bool:
    """Round 271: for ga4_approval.reconcile, whether a later read shows
    the approved default value on the exact resource."""
    return (plan.get("kind") == "default_value" and observed.get("name") == plan.get("resource")
            and value_same(observed.get("value"), observed.get("currency"), plan.get("after_value"),
                           plan.get("after_currency")))
