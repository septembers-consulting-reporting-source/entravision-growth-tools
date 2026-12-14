"""Address to a point through the public US Census geocoder (round 572).

geocode(address) -> {"lat", "lng", "matched_address", "geocoder": "census"}

The Census geocoder is free, public and needs no key. It is called server
side, on its own https host only, with redirects refused. A reply that does
not place the address is not_found; anything else that goes wrong is
unavailable. Error messages are plain fixed text: they never carry the
address or the library's own error text, and nothing here writes a log.

Limits:
  address   5 to 200 characters after tidying spaces, no control characters.
  timeout   15 seconds per request.
  retries   429, 500, 502, 503 and 504, at most 3 tries in all, waiting 1 then
            2 seconds (a 429 Retry-After is honored up to 30 seconds), and no
            retry once 60 seconds would have passed since the first try.
            Timeouts and dropped connections are not retried.
  reply     at most 1 MB of JSON.
  cache     successful results for one day, at most 256 addresses.

Stdlib only.
"""
import http.client
import json
import math
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

from . import ZipRadiusError

BASE_URL = "https://geocoding.geo.census.gov"
ROUTE = "/geocoder/locations/onelineaddress"
BENCHMARK = "Public_AR_Current"
HOST = "geocoding.geo.census.gov"
TIMEOUT = 15
TRIES = 3
BACKOFF = (1, 2)
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER = 30
BUDGET = 60
MAX_BODY = 1_000_000
MIN_LEN, MAX_LEN = 5, 200
MATCHED_MAX = 200
CACHE_TTL = 86_400
CACHE_SIZE = 256

NOT_FOUND = "The Census geocoder could not place that address."
BAD_INPUT = "Enter a street address of 5 to 200 characters."
UNAVAILABLE = "The Census geocoder is not available right now."
UNREADABLE = "The Census geocoder sent a reply that could not be read."
REDIRECT = "The Census geocoder answered with a redirect, which is refused."
NOT_PINNED = "The Census geocoder address is not its own https host."


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Only the Census host is called: refuse every redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ZipRadiusError("unavailable", REDIRECT)


def _opener():
    return urllib.request.build_opener(_NoRedirect)


def _url_ok(url):
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except (ValueError, TypeError, AttributeError):
        return False
    return (parts.scheme == "https" and parts.hostname == HOST and port in (None, 443)
            and not parts.username and not parts.password)


def tidy(address):
    """The address with its spaces tidied, or ZipRadiusError("invalid_input")."""
    if not isinstance(address, str):
        raise ZipRadiusError("invalid_input", BAD_INPUT)
    if any(unicodedata.category(ch) == "Cc" for ch in address):
        raise ZipRadiusError("invalid_input", BAD_INPUT)
    text = " ".join(address.split())
    if not MIN_LEN <= len(text) <= MAX_LEN:
        raise ZipRadiusError("invalid_input", BAD_INPUT)
    return text


_CACHE_LOCK = threading.Lock()
_CACHE = OrderedDict()


def clear_cache():
    with _CACHE_LOCK:
        _CACHE.clear()


def _retry_wait(status, headers, attempt):
    wait = BACKOFF[min(attempt, len(BACKOFF) - 1)]
    if status == 429:
        raw = headers.get("Retry-After") if headers is not None else None
        try:
            secs = float(raw)
        except (TypeError, ValueError):
            secs = None
        if secs is not None and math.isfinite(secs) and secs >= 0:
            wait = min(secs, MAX_RETRY_AFTER)
    return wait


def _read(resp):
    data = resp.read(MAX_BODY + 1)
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_BODY:
        raise ZipRadiusError("unavailable", UNREADABLE)
    return bytes(data)


def _coord(v, low, high):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ZipRadiusError("unavailable", UNREADABLE)
    f = float(v)
    if not math.isfinite(f) or not low <= f <= high:
        raise ZipRadiusError("unavailable", UNREADABLE)
    return f


def parse(raw):
    """The first address match from the reply bytes."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ZipRadiusError("unavailable", UNREADABLE) from None
    result = doc.get("result") if isinstance(doc, dict) else None
    matches = result.get("addressMatches") if isinstance(result, dict) else None
    if not isinstance(matches, list):
        raise ZipRadiusError("unavailable", UNREADABLE)
    if not matches:
        raise ZipRadiusError("not_found", NOT_FOUND)
    first = matches[0]
    coords = first.get("coordinates") if isinstance(first, dict) else None
    if not isinstance(coords, dict):
        raise ZipRadiusError("unavailable", UNREADABLE)
    lng = _coord(coords.get("x"), -180, 180)
    lat = _coord(coords.get("y"), -90, 90)
    matched = first.get("matchedAddress")
    if not isinstance(matched, str):
        raise ZipRadiusError("unavailable", UNREADABLE)
    # Review N572-3: control and format characters (bidi overrides) are dropped.
    matched = " ".join("".join(ch for ch in matched if unicodedata.category(ch) not in ("Cc", "Cf")).split())[:MATCHED_MAX]
    return {"lat": lat, "lng": lng, "matched_address": matched, "geocoder": "census"}


def geocode(address, *, opener=None, sleep=time.sleep, clock=time.monotonic):
    """The point for an address. Raises ZipRadiusError."""
    text = tidy(address)
    key = text.lower()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            if clock() - hit[0] < CACHE_TTL:
                _CACHE.move_to_end(key)
                return dict(hit[1])
            del _CACHE[key]
    url = BASE_URL + ROUTE + "?" + urllib.parse.urlencode(
        {"address": text, "benchmark": BENCHMARK, "format": "json"})
    if not _url_ok(url):
        raise ZipRadiusError("unavailable", NOT_PINNED)
    opener = opener or _opener()
    started = clock()
    raw = None
    for attempt in range(TRIES):
        req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
        headers = None
        try:
            with opener.open(req, timeout=TIMEOUT) as resp:
                status = getattr(resp, "status", 200)
                headers = getattr(resp, "headers", None)
                if status == 200:
                    raw = _read(resp)
        except urllib.error.HTTPError as e:
            status, headers = e.code, e.headers
            try:
                e.close()
            except Exception:
                pass
        except ZipRadiusError:
            raise
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
            # A timeout or a dropped connection: one plain message, never retried.
            raise ZipRadiusError("unavailable", UNAVAILABLE) from None
        if status == 200:
            break
        if status in RETRY_STATUS and attempt + 1 < TRIES:
            wait = _retry_wait(status, headers, attempt)
            if clock() - started + wait < BUDGET:
                sleep(wait)
                continue
        raise ZipRadiusError("unavailable", UNAVAILABLE)
    result = parse(raw)
    with _CACHE_LOCK:
        _CACHE[key] = (clock(), dict(result))
        _CACHE.move_to_end(key)
        while len(_CACHE) > CACHE_SIZE:
            _CACHE.popitem(last=False)
    return dict(result)
