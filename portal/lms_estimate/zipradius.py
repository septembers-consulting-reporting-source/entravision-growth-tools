"""ZIP radius lookup: the ZIP codes within a radius of an address, a ZIP or a point.

Calls Entravision's ZIP Radius Lookup service on its documented keyed route
only (GET /api/v1/zips/radius with the X-API-Key header), never the keyless
internal route. The key comes from the ZIP_API_KEY environment setting (or
the `key` argument), is sent only in that header to that one https host, and
never appears in a URL, a log line, an error message, a page or a test.

Contract (shared with any other ZIP radius source, round 569):
  lookup(center, radius_mi, method="boundary") ->
    {location: {lat, lng, matched_address, geocoder}, method_applied, count,
     zips: [{zip, distance_mi, centroid_in_radius, county, state, dma,
             source, zip_type}],
     notices: [text], data_version}
  center is an address (5 to 200 characters), a 5 digit ZIP, or (lat, lng).
  method is "boundary" (any overlap, the default) or "centroid" (center
  inside the radius). radius_mi is 0.1 to 100 miles.
Errors raise ZipRadiusError with a `code`:
  not_configured  no key is set (the screen says so and keeps working)
  invalid_input   the request was refused as invalid (400), or failed our checks
  unauthorized    the key was refused (401 or 403)
  not_found       the address could not be placed (404)
  unavailable     rate limited, server error, timeout or a reply we cannot read

Retries: 429 (honoring Retry-After, at most 30 seconds), 500 and 503, at most
3 tries in all, so at most two waits: 1 then 2 seconds (the guide's 4 second
step would only come before a fourth try); 400, 401, 403 and 404 are never
retried. 30 seconds per request, and no retry starts once 60 seconds have
passed since the first try, counting the wait (review N569-5). Successful results are cached per (center,
radius, method) for a day, so repeats do not spend the service's 60 a minute.

Round 571: `package_geo(result, radius_mi)` turns a lookup into the
estimate's geo block (the area picker's ZIP radius option), and
`configured()` says whether a key is set (by name only, the value is never
read into a page). ZIPs reach a push as Google postal code locations only
once each has its Google location id (`google_ids`); until then push.py
lists them as pending and keeps the send off. No id is ever guessed.

Stdlib only.
"""
import collections
import http.client
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "https://evc-zip-code-mapping.replit.app"
ROUTE = "/api/v1/zips/radius"
ENV_KEY = "ZIP_API_KEY"
METHODS = ("boundary", "centroid")
MIN_RADIUS, MAX_RADIUS = 0.1, 100.0
TIMEOUT = 30            # seconds per request
TRIES = 3               # in all, first try included
BACKOFF = (1, 2)        # seconds before the second and third try
BUDGET = 60             # no retry starts after this many seconds
MAX_RETRY_AFTER = 30    # a longer Retry-After is capped
MAX_BODY = 5_000_000    # a 100 mile reply is far smaller
CACHE_TTL = 86_400      # one day
CACHE_SIZE = 256
RETRY_STATUS = (429, 500, 503)
ZIP_RE = re.compile(r"^\d{5}$")

MESSAGES = {
    "not_configured": "The ZIP radius lookup is not set up: its key is not configured.",
    "invalid_input": "The ZIP radius lookup refused the request. Check the address and the radius.",
    "unauthorized": "The ZIP radius lookup refused the key. Ask an admin to check it.",
    "not_found": "That address could not be found. Try a fuller address or a ZIP code.",
    "unavailable": "The ZIP radius lookup is not answering right now. Try again in a minute.",
}


class ZipRadiusError(Exception):
    """A lookup that did not produce a ZIP list. `code` is one of MESSAGES."""

    def __init__(self, code, message=None, status=None):
        self.code = code
        self.status = status
        super().__init__(message or MESSAGES[code])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the key's request elsewhere: refuse every one."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ZipRadiusError("unavailable", "The ZIP radius lookup answered with a redirect, which is refused.", code)


HOST = urllib.parse.urlsplit(BASE_URL).hostname


def _opener():
    return urllib.request.build_opener(_NoRedirect)


def _base_ok(base_url):
    """Review N569-3: the key goes to the service's own host on https only."""
    try:
        parts = urllib.parse.urlsplit(base_url)
        port = parts.port
    except (ValueError, TypeError, AttributeError):
        return False
    return (parts.scheme == "https" and parts.hostname == HOST and port in (None, 443)
            and not parts.username and not parts.password and parts.path in ("", "/")
            and not parts.query and not parts.fragment)


_CACHE = collections.OrderedDict()
_CACHE_LOCK = threading.Lock()


def clear_cache():
    with _CACHE_LOCK:
        _CACHE.clear()


def _number(v, what):
    if isinstance(v, bool):
        raise ZipRadiusError("invalid_input", f"The {what} must be a number.")
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ZipRadiusError("invalid_input", f"The {what} must be a number.") from None
    if not math.isfinite(f):
        raise ZipRadiusError("invalid_input", f"The {what} must be a number.")
    return f


def normalize(center, radius_mi, method="boundary"):
    """(query params without the key, cache key) or ZipRadiusError("invalid_input")."""
    radius = _number(radius_mi, "radius")
    if not MIN_RADIUS <= radius <= MAX_RADIUS:
        raise ZipRadiusError("invalid_input", "The radius must be between 0.1 and 100 miles.")
    radius = round(radius, 2)
    method = (method or "boundary").strip().lower() if isinstance(method, str) else method
    if method not in METHODS:
        raise ZipRadiusError("invalid_input", "The method must be boundary or centroid.")
    if isinstance(center, dict):
        center = (center.get("lat"), center.get("lng"))
    if isinstance(center, (tuple, list)):
        if len(center) != 2:
            raise ZipRadiusError("invalid_input", "A point needs a latitude and a longitude.")
        lat, lng = _number(center[0], "latitude"), _number(center[1], "longitude")
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise ZipRadiusError("invalid_input", "The latitude or longitude is out of range.")
        lat, lng = round(lat, 6), round(lng, 6)
        params = {"lat": f"{lat}", "lng": f"{lng}"}
        ckey = ("point", lat, lng)
    elif isinstance(center, str):
        text = " ".join(center.split())
        if not (ZIP_RE.match(text) or 5 <= len(text) <= 200):
            raise ZipRadiusError("invalid_input", "The address must be 5 to 200 characters, or a 5 digit ZIP code.")
        if any(ord(ch) < 32 for ch in text):
            raise ZipRadiusError("invalid_input", "The address has characters that cannot be sent.")
        params = {"address": text}
        ckey = ("address", text.lower())
    else:
        raise ZipRadiusError("invalid_input", "The center must be an address, a ZIP code or a point.")
    params.update(radius=f"{radius:g}", method=method, includePointZips="false", format="full")
    return params, ckey + (radius, method)


STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
    "Connecticut": "CT", "Delaware": "DE", "District of Columbia": "DC", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS",
    "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA",
    "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS", "Missouri": "MO", "Montana": "MT",
    "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM",
    "New York": "NY", "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK",
    "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD",
    "Tennessee": "TN", "Texas": "TX", "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA",
    "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY", "Puerto Rico": "PR", "Guam": "GU",
    "Virgin Islands": "VI", "American Samoa": "AS", "Northern Mariana Islands": "MP",
}
STATE_CODES = frozenset(STATES.values())


def state_code(v):
    """Round 620: the two letter USPS code for a state name ("Nevada") or code
    ("nv"), else None. The service sends full names; round 569 cut them to
    their first two letters ("Ne"), which this replaces."""
    if not isinstance(v, str):
        return None
    v = " ".join(v.split())
    if len(v) == 2 and v.upper() in STATE_CODES:
        return v.upper()
    return STATES.get(v)


def _text(v, limit=200):
    return v[:limit] if isinstance(v, str) else None


def parse(doc):
    """The contract shape from the service's full reply, or ZipRadiusError("unavailable")."""
    bad = ZipRadiusError("unavailable", "The ZIP radius lookup sent a reply that could not be read.")
    if not isinstance(doc, dict) or not isinstance(doc.get("zips"), list) or not isinstance(doc.get("location"), dict):
        raise bad
    loc = doc["location"]
    try:
        lat, lng = _number(loc.get("lat"), "latitude"), _number(loc.get("lng"), "longitude")
    except ZipRadiusError:
        raise bad from None
    zips, seen = [], set()
    for z in doc["zips"]:
        if not isinstance(z, dict) or not isinstance(z.get("zip"), str) or not ZIP_RE.match(z["zip"]):
            raise bad
        if z["zip"] in seen:
            continue   # one row per ZIP, the first (nearest) kept
        seen.add(z["zip"])
        d = z.get("distanceMiles")
        try:
            dist = None if d is None else round(_number(d, "distance"), 2)
        except ZipRadiusError:
            raise bad from None
        zips.append({
            "zip": z["zip"],
            "distance_mi": dist,
            "centroid_in_radius": z.get("centroidInRadius") is True,   # review N569-6: "false" is not true
            "county": _text(z.get("county")),
            "state": state_code(z.get("state")),   # round 620: "Nevada" is NV, never "Ne"
            "dma": _text(z.get("dma")),
            "source": _text(z.get("source"), 40),
            "zip_type": _text(z.get("zipType"), 40),
        })
    notices = [n[:300] for n in (doc.get("notices") or []) if isinstance(n, str)] \
        if isinstance(doc.get("notices"), list) else []
    return {
        "location": {"lat": lat, "lng": lng, "matched_address": _text(loc.get("matchedAddress"), 300),
                     "geocoder": _text(loc.get("geocoder"), 60)},
        "method_applied": _text(doc.get("methodApplied"), 20),
        "count": len(zips),
        "zips": zips,
        "notices": notices,
        "data_version": _text(doc.get("dataVersion"), 60),
    }


def _retry_after(headers, attempt):
    raw = headers.get("Retry-After") if headers is not None else None
    try:
        secs = float(raw)
    except (TypeError, ValueError):
        secs = None
    if secs is None or not math.isfinite(secs) or secs < 0:
        secs = BACKOFF[min(attempt, len(BACKOFF) - 1)]
    return min(secs, MAX_RETRY_AFTER)


def _status_error(status):
    if status == 400:
        return ZipRadiusError("invalid_input", status=status)
    if status in (401, 403):
        return ZipRadiusError("unauthorized", status=status)
    if status == 404:
        return ZipRadiusError("not_found", status=status)
    return ZipRadiusError("unavailable", status=status)


def _read(resp):
    data = resp.read(MAX_BODY + 1)
    if len(data) > MAX_BODY:
        raise ZipRadiusError("unavailable", "The ZIP radius lookup sent a reply that is too large.")
    return data


def lookup(center, radius_mi, method="boundary", *, key=None, opener=None, sleep=time.sleep,
           clock=time.monotonic, base_url=BASE_URL, use_cache=True):
    """ZIPs within the radius, in the contract shape. Raises ZipRadiusError."""
    params, ckey = normalize(center, radius_mi, method)
    if use_cache:
        with _CACHE_LOCK:
            hit = _CACHE.get(ckey)
            if hit and clock() - hit[0] < CACHE_TTL:
                _CACHE.move_to_end(ckey)
                return json.loads(json.dumps(hit[1]))   # a copy: callers may change theirs
    key = key if key is not None else os.environ.get(ENV_KEY, "")
    key = key.strip() if isinstance(key, str) else ""
    if not key:
        raise ZipRadiusError("not_configured")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in key):
        raise ZipRadiusError("not_configured", "The ZIP radius lookup key is not usable: it has spaces or other characters.")
    if not _base_ok(base_url):
        raise ZipRadiusError("not_configured", "The ZIP radius lookup address must be the service's own https address.")
    url = base_url.rstrip("/") + ROUTE + "?" + urllib.parse.urlencode(params)
    opener = opener or _opener()
    started = clock()
    for attempt in range(TRIES):
        req = urllib.request.Request(url, method="GET",
                                     headers={"X-API-Key": key, "Accept": "application/json"})
        try:
            with opener.open(req, timeout=TIMEOUT) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise _status_error(status)
                raw = _read(resp)
        except urllib.error.HTTPError as e:
            status = e.code
            headers = e.headers
            e.close()
            wait = _retry_after(headers, attempt) if status == 429 else BACKOFF[min(attempt, len(BACKOFF) - 1)]
            if status in RETRY_STATUS and attempt + 1 < TRIES and clock() - started + wait < BUDGET:
                sleep(wait)
                continue
            raise _status_error(status) from None
        except ZipRadiusError:
            raise
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):   # review B569-1
            # A timeout or a dropped connection: one plain message, never the
            # library's text (which can carry the address) and never retried.
            raise ZipRadiusError("unavailable") from None
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ZipRadiusError("unavailable", "The ZIP radius lookup sent a reply that could not be read.") from None
        result = parse(doc)
        if use_cache:
            with _CACHE_LOCK:
                _CACHE[ckey] = (clock(), json.loads(json.dumps(result)))
                _CACHE.move_to_end(ckey)
                while len(_CACHE) > CACHE_SIZE:
                    _CACHE.popitem(last=False)
        return result
    raise ZipRadiusError("unavailable")   # not reached: the last try raises or returns


# ---------------------------------------------------------------- round 571: the estimate's area

ID_RE = re.compile(r"^[1-9]\d{0,11}$")   # review N571-3: never id 0


def configured(environ=None):
    """True when a key is set. Reads presence only; the value never leaves this module."""
    env = os.environ if environ is None else environ
    v = env.get(ENV_KEY, "")
    return isinstance(v, str) and bool(v.strip())


def package_geo(result, radius_mi, label=None, google_ids=None):
    """The estimate package's geo block for a ZIP radius area.

    Keeps `center` and `radius_mi` for the drawing and the label, and the
    lookup under `zip_radius`. push.py reads `zip_radius` first, so a ZIP area
    is pushed as postal code locations, never as a proximity circle.
    `google_ids` maps a ZIP to its Google location id; only digit ids are kept."""
    if not isinstance(result, dict) or not isinstance(result.get("zips"), list):
        raise ZipRadiusError("unavailable", "The ZIP radius lookup sent a reply that could not be read.")
    radius = round(_number(radius_mi, "radius"), 2)
    loc = result.get("location") or {}
    matched = loc.get("matched_address") or ""
    ids = {}
    for z, gid in (google_ids or {}).items():
        if isinstance(z, str) and ZIP_RE.match(z) and isinstance(gid, (str, int)) and ID_RE.match(str(gid)):
            ids[z] = str(gid)
    zips = [dict(z) for z in result["zips"]]
    return {
        "area": "zip_radius",
        "center": [loc.get("lat"), loc.get("lng")],
        "radius_mi": radius,
        "label": label or f"{radius:g} miles around {matched or 'the center'}",
        "zip_radius": {
            "matched_address": matched or None,
            "geocoder": loc.get("geocoder"),
            "method": result.get("method_applied"),
            "count": len(zips),
            "zips": zips,
            "notices": list(result.get("notices") or []),
            "data_version": result.get("data_version"),
            "google_ids": ids,
        },
    }

