"""ZIP radius from the ZIP reference file, inside this package (round 620).

The same lookup as Entravision's ZIP Radius Lookup service (its
server/zip-radius.js, findZipsInRadius), run here from the service's own
reference file, so a ZIP radius needs no key and no hosted service:

  data/zip/zip_reference_<YYYY-MM-DD>.json   the service's
      server/data/zip-reference.json, renamed with the date in its
      generatedAt; fields zip, lat, lng, zcta, type, parent, state, county, dma

The newest file by the date in its name is read; LMS_ZIP_REFERENCE points at
another file or folder (a file named directly must follow the same name).
No file means this source is off (`available()` is False).

Matching, exactly as the service does it:
  boundary  every 2020 Census ZCTA whose shape touches the circle, from the
            public Census TIGERweb service (no key). If TIGERweb does not
            answer, centroid matching is used and a notice says so.
  centroid  every ZCTA whose internal point is inside the circle.
  Then every vendor ZIP with a delivery area but no ZCTA (type boundary,
  zcta 0) whose reference point is inside. PO box and unique ZIPs (type
  point) only with include_point_zips: their point inside, or their parent
  ZIP already matched. Sorted by distance, then ZIP.
Centers: a 5 digit ZIP (or ZIP+4) starts from that ZIP's reference point
with no network; (lat, lng) is used as given; any other text is a street
address placed by the public Census geocoder (no key).

Contract: the same as zipradius.lookup (round 569), so the host and push
read one shape. State is the two letter USPS code (the file holds the full
name; zipradius.state_code). Errors raise zipradius.ZipRadiusError: not_configured (no file),
invalid_input, not_found (a ZIP not in the file, an address the geocoder
cannot place), unavailable (the file or the geocoder).

Stdlib only.
"""
import http.client
import json
import math
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

try:
    from . import zipradius as _zr
except ImportError:   # run as a plain module from this folder
    import zipradius as _zr

ZipRadiusError = _zr.ZipRadiusError

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIR = os.path.join(HERE, "data", "zip")
ENV_SOURCE = "LMS_ZIP_REFERENCE"
FILE_RE = re.compile(r"^zip_reference_(\d{4}-\d{2}-\d{2})\.json\Z")
FIELDS = ("zip", "lat", "lng", "zcta", "type", "parent", "state", "county", "dma")
MAX_BYTES = 20_000_000
MAX_ROWS = 100_000
EARTH_MI = 3958.8          # the service's own value, so distances match to the cent
ZIP_RE = re.compile(r"^\d{5}$")
ZIP_CENTER_RE = re.compile(r"^(\d{5})(?:-\d{4})?$")

GEOCODER_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
TIGER_URL = ("https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/"
             "PUMA_TAD_TAZ_UGA_ZCTA/MapServer/4/query")
GEOCODER_TIMEOUT = 10
TIGER_TIMEOUT = 15
MAX_REPLY = 20_000_000
BOUNDARY_DOWN = "Boundary service unavailable; results use centroid matching instead."
# Review R620-B1: a cut reply (IncompleteRead) or deeply nested JSON is "not answering" too.
BOUNDARY_ERRORS = (OSError, ValueError, RecursionError, urllib.error.URLError, http.client.HTTPException)

state_code = _zr.state_code


# ---------------------------------------------------------------- the file

def reference_files(folder=DEFAULT_DIR):
    """[(date, path)] newest first, for zip_reference_<date>.json files in a folder."""
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return sorted(((m.group(1), os.path.join(folder, n)) for n in names for m in [FILE_RE.match(n)] if m),
                  reverse=True)


def resolve_source(source=None):
    """The file to read, or None. A file named directly must follow the name rule."""
    source = source if source is not None else (os.environ.get(ENV_SOURCE) or "").strip() or DEFAULT_DIR
    if os.path.isdir(source):
        found = reference_files(source)
        return found[0][1] if found else None
    if os.path.isfile(source) and FILE_RE.match(os.path.basename(source)):
        return source
    return None


def available(source=None):
    """True when a reference file is there to read (its contents are checked on load)."""
    try:
        return resolve_source(source) is not None
    except Exception:  # noqa: BLE001 - a broken check never breaks the screen
        return False


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def parse(doc, label="the ZIP reference file"):
    """{version, records, by_zip} from the file's JSON, or ValueError."""
    if not isinstance(doc, dict) or not isinstance(doc.get("fields"), list) or not isinstance(doc.get("rows"), list):
        raise ValueError(f"{label} is not a ZIP reference file")
    fields = doc["fields"]
    missing = [f for f in FIELDS if f not in fields]
    if missing:
        raise ValueError(f"{label} has no {', '.join(missing)} field")
    if len(doc["rows"]) > MAX_ROWS:
        raise ValueError(f"{label} has more than {MAX_ROWS:,} rows")
    at = {f: fields.index(f) for f in FIELDS}
    records, by_zip = [], {}
    for n, row in enumerate(doc["rows"]):
        if not isinstance(row, list) or len(row) < len(fields):
            raise ValueError(f"{label} row {n + 1} is short")
        z, lat, lng = row[at["zip"]], row[at["lat"]], row[at["lng"]]
        if not isinstance(z, str) or not ZIP_RE.match(z):
            raise ValueError(f"{label} row {n + 1} has no 5 digit ZIP")
        if not (_num(lat) and _num(lng) and -90 <= lat <= 90 and -180 <= lng <= 180):
            raise ValueError(f"{label} row {n + 1} has no usable point")
        if z in by_zip:
            raise ValueError(f"{label} lists ZIP {z} twice")
        typ = row[at["type"]] if row[at["type"]] in ("boundary", "point") else None
        parent = row[at["parent"]] if isinstance(row[at["parent"]], str) and ZIP_RE.match(row[at["parent"]]) else None
        text = lambda v: v[:120] if isinstance(v, str) and v.strip() else None  # noqa: E731
        zc = row[at["zcta"]]
        rec = {"zip": z, "lat": float(lat), "lng": float(lng),
               "zcta": zc == 1 and not isinstance(zc, bool),   # the service's row[zcta] === 1: true is not 1
               "type": typ,
               "parent": parent, "state": text(row[at["state"]]), "county": text(row[at["county"]]),
               "dma": text(row[at["dma"]])}
        records.append(rec)
        by_zip[z] = rec
    if not records:
        raise ValueError(f"{label} has no rows")
    version = doc.get("generatedAt") if isinstance(doc.get("generatedAt"), str) else None
    return {"version": (version or "")[:60] or None, "records": records, "by_zip": by_zip}


_LOCK = threading.Lock()
_CACHE = {"key": None, "ref": None}


def load(source=None):
    """The reference, cached by path, size and time. Raises ZipRadiusError."""
    path = resolve_source(source)
    if path is None:
        raise ZipRadiusError("not_configured", "The ZIP radius has no ZIP reference file yet.")
    try:
        st = os.stat(path)
        key = (path, st.st_size, st.st_mtime_ns)
        with _LOCK:
            if _CACHE["key"] == key:
                return _CACHE["ref"]
        if st.st_size > MAX_BYTES:
            raise ValueError("the ZIP reference file is too large")
        with open(path, "rb") as fh:
            doc = json.loads(fh.read(MAX_BYTES + 1).decode("utf-8"))
        ref = parse(doc, os.path.basename(path))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        raise ZipRadiusError("unavailable", "The ZIP reference file could not be read.") from None
    with _LOCK:
        _CACHE.update(key=key, ref=ref)
    return ref


def clear_cache():
    with _LOCK:
        _CACHE.update(key=None, ref=None)


# ---------------------------------------------------------------- the public Census services

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError("redirect refused")


def _get_json(url, timeout, opener=None):
    """GET a fixed Census https address; the parsed JSON, or OSError/ValueError."""
    opener = opener or urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with opener.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        data = resp.read(MAX_REPLY + 1)
    if len(data) > MAX_REPLY:
        raise ValueError("reply too large")
    return status, json.loads(data.decode("utf-8"))


def census_geocode(address, opener=None):
    """(lat, lng, matched address) from the public Census geocoder, None when it
    has no match. Raises ZipRadiusError("unavailable") when it does not answer."""
    url = GEOCODER_URL + "?" + urllib.parse.urlencode(
        {"address": address, "benchmark": "Public_AR_Current", "format": "json"})
    try:
        status, doc = _get_json(url, GEOCODER_TIMEOUT, opener)
    except urllib.error.HTTPError as e:
        code = e.code
        e.close()
        if 400 <= code < 500:   # the service: the geocoder answers 400 for text it cannot parse
            return None
        raise ZipRadiusError("unavailable", "The address lookup is not answering right now. Try a ZIP code.") from None
    except (urllib.error.URLError, OSError, ValueError, RecursionError, http.client.HTTPException):   # review R620-B1
        raise ZipRadiusError("unavailable", "The address lookup is not answering right now. Try a ZIP code.") from None
    matches = (doc.get("result") or {}).get("addressMatches") if isinstance(doc, dict) else None
    if not isinstance(matches, list):
        raise ZipRadiusError("unavailable", "The address lookup sent a reply that could not be read.")
    if not matches:
        return None
    best = matches[0] if isinstance(matches[0], dict) else {}
    c = best.get("coordinates") or {}
    try:
        lat, lng = float(c.get("y")), float(c.get("x"))
    except (TypeError, ValueError):
        raise ZipRadiusError("unavailable", "The address lookup sent a reply that could not be read.") from None
    if not (math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180):
        raise ZipRadiusError("unavailable", "The address lookup sent a reply that could not be read.")
    matched = best.get("matchedAddress")
    return lat, lng, (matched[:300] if isinstance(matched, str) else "")


def tiger_boundary(lat, lng, radius_mi, opener=None):
    """The set of 2020 ZCTA ids whose shape touches the circle, from TIGERweb.
    Raises OSError or ValueError when it does not answer or the answer is cut."""
    url = TIGER_URL + "?" + urllib.parse.urlencode({
        "geometry": f"{lng},{lat}", "geometryType": "esriGeometryPoint", "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects", "distance": str(radius_mi),
        "units": "esriSRUnit_StatuteMile", "outFields": "GEOID", "returnGeometry": "false", "f": "json"})
    status, doc = _get_json(url, TIGER_TIMEOUT, opener)
    if status != 200 or not isinstance(doc, dict) or doc.get("error") or doc.get("exceededTransferLimit") \
            or not isinstance(doc.get("features"), list):
        raise ValueError("TIGERweb returned an error or a cut result")
    out = set()
    for f in doc["features"]:
        g = (f.get("attributes") or {}).get("GEOID") if isinstance(f, dict) else None
        if isinstance(g, (str, int)) and not isinstance(g, bool):
            out.add(str(g))
    return out


# ---------------------------------------------------------------- the lookup

def miles(lat1, lng1, lat2, lng2):
    r = math.radians
    a = math.sin(r(lat2 - lat1) / 2) ** 2 + math.cos(r(lat1)) * math.cos(r(lat2)) * math.sin(r(lng2 - lng1) / 2) ** 2
    return 2 * EARTH_MI * math.asin(math.sqrt(a))


def _js_round2(x):
    """Math.round(x * 100) / 100, the service's rounding (half up), never Python's."""
    return math.floor(x * 100 + 0.5) / 100


def match(ref, lat, lng, radius_mi, method="boundary", include_point_zips=False, boundary=None):
    """(method applied, zips, notices): findZipsInRadius on the loaded reference.
    `boundary(lat, lng, radius)` returns the ZCTA ids touching the circle."""
    notices, zcta_ids = [], None
    if method == "boundary":
        try:
            zcta_ids = (boundary or tiger_boundary)(lat, lng, radius_mi)
        except BOUNDARY_ERRORS:
            method = "centroid"
            notices.append(BOUNDARY_DOWN)
    found = {}

    def add(rec, by, dist):
        if rec["zip"] not in found:
            found[rec["zip"]] = (rec, by, dist)

    records = ref["records"]
    if zcta_ids is not None:   # pass 1, boundary: every ZCTA TIGERweb named that the file has
        for z in zcta_ids:
            rec = ref["by_zip"].get(z)
            if rec:
                add(rec, "boundary", miles(lat, lng, rec["lat"], rec["lng"]))
    else:                      # pass 1, centroid
        for rec in records:
            if rec["zcta"]:
                d = miles(lat, lng, rec["lat"], rec["lng"])
                if d <= radius_mi:
                    add(rec, "centroid", d)
    for rec in records:        # pass 2: vendor delivery ZIPs with no ZCTA
        if not rec["zcta"] and rec["type"] == "boundary":
            d = miles(lat, lng, rec["lat"], rec["lng"])
            if d <= radius_mi:
                add(rec, "reference-point", d)
    if include_point_zips:     # pass 3: PO box and unique ZIPs
        for rec in records:
            if not rec["zcta"] and rec["type"] == "point":
                d = miles(lat, lng, rec["lat"], rec["lng"])
                if d <= radius_mi:
                    add(rec, "reference-point", d)
                elif rec["parent"] and rec["parent"] in found:
                    add(rec, "parent-zip", d)
    rows = sorted(found.values(), key=lambda t: (t[2], t[0]["zip"]))
    zips = [{"zip": rec["zip"], "distance_mi": _js_round2(d), "centroid_in_radius": d <= radius_mi,
             "matched_by": by, "county": rec["county"], "state": state_code(rec["state"]), "dma": rec["dma"],
             "source": "census-zcta" if rec["zcta"] else "vendor-xref",
             "zip_type": "po-box-or-unique" if rec["type"] == "point" else "standard"} for rec, by, d in rows]
    return method, zips, notices


def lookup(center, radius_mi, method="boundary", *, include_point_zips=False, source=None,
           geocoder=None, boundary=None):
    """ZIPs within the radius, in the zipradius contract shape. Raises ZipRadiusError.

    geocoder(address) -> (lat, lng, matched) or None; boundary(lat, lng, radius)
    -> set of ZCTA ids. Both default to the public Census services."""
    params, _ckey = _zr.normalize(center, radius_mi, method)   # the same input rules as the service client
    radius, method = float(params["radius"]), params["method"]
    ref = load(source)
    if "lat" in params:
        lat, lng, matched, how = float(params["lat"]), float(params["lng"]), None, None
    else:
        text = params["address"]
        m = ZIP_CENTER_RE.match(text)
        if m:
            rec = ref["by_zip"].get(m.group(1))
            if rec is None:
                raise ZipRadiusError("not_found", f"ZIP code {m.group(1)} is not in the ZIP reference file.")
            lat, lng, matched, how = rec["lat"], rec["lng"], f"ZIP {rec['zip']}", "zip-center"
        else:
            hit = (geocoder or census_geocode)(text)
            if not hit:
                raise ZipRadiusError("not_found")
            lat, lng, matched = hit
            how = "census"
    applied, zips, notices = match(ref, lat, lng, radius, method, include_point_zips, boundary)
    return {
        "location": {"lat": lat, "lng": lng, "matched_address": matched, "geocoder": how},
        "method_applied": applied,
        "count": len(zips),
        "zips": zips,
        "notices": notices,
        "data_version": ref["version"],
    }
