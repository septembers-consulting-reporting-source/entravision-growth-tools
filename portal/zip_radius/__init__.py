"""September's own ZIP radius, from public data only (round 570).

The ZIP codes within a radius of a ZIP code, a point or an address, from the US Census
Gazetteer ZCTA national file (public domain). It is September's own module:
it does not import, copy or call anything from the LMS estimate package,
any vendor's ZIP service or its key, and it stays when the LMS tool leaves.

Contract (the same shape as the LMS package's ZIP radius client):
  lookup(center, radius_mi, method="boundary") ->
    {location: {lat, lng, matched_address, geocoder}, method_applied, count,
     zips: [{zip, distance_mi, centroid_in_radius, county, state, dma,
             source, zip_type}],
     notices: [text], data_version}
Errors raise ZipRadiusError with a code: not_configured (no Gazetteer file),
invalid_input, not_found (a ZIP that is not in the file, or an address the
Census geocoder could not place), unavailable.

Methods:
  centroid  the ZIP's center (the Census internal point) is inside the radius.
  boundary  approximate: each ZIP is treated as a circle with its land area,
            and it counts when that circle reaches the radius. Labeled
            approximate in the result's notices. Exact shapes are a later option.
Centers: a 5 digit ZIP uses its Gazetteer point (no network); a point is
(lat, lng); any other text is an address, placed by the public US Census
geocoder (geocode.py, loaded only when an address is given). The Gazetteer
has no county, state or DMA. Round 580: county and state come from the
Census ZCTA to county relationship file when it sits beside the Gazetteer
file (county.py); without it they are None. DMA is always None (Nielsen DMAs
are not public data).

Stdlib only.
"""
import math
import os
import re
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIR = os.path.join(HERE, "data")
ENV_SOURCE = "ZIP_RADIUS_GAZETTEER"
FILE_RE = re.compile(r"^(\d{4})_Gaz_zcta_national\.txt$")
MAX_BYTES = 40_000_000
EARTH_MI = 3958.7613
METHODS = ("boundary", "centroid")
MIN_RADIUS, MAX_RADIUS = 0.1, 100.0
ZIP_RE = re.compile(r"^\d{5}$")
ZIP4_RE = re.compile(r"^\d{5}-\d{4}$")
POINT_RE = re.compile(r"^(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)$")
NEEDED = ("GEOID", "ALAND_SQMI", "INTPTLAT", "INTPTLONG")
APPROX = "Boundary is approximate: each ZIP counts as a circle with its land area."

MESSAGES = {
    "not_configured": "The ZIP radius tool has no Census Gazetteer file yet.",
    "invalid_input": "Check the ZIP code, point or address and the radius.",
    "not_found": "That ZIP code is not in the Census Gazetteer file.",
    "unavailable": "The Census Gazetteer file could not be read.",
}


class ZipRadiusError(Exception):
    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or MESSAGES[code])


def gazetteer_files(folder=None):
    """Gazetteer files in a folder, newest year first: [(year, path)]."""
    folder = folder or DEFAULT_DIR
    try:
        names = os.listdir(folder)
    except (FileNotFoundError, NotADirectoryError):
        return []
    out = []
    for n in names:
        m = FILE_RE.match(n)
        p = os.path.join(folder, n)
        if m and os.path.isfile(p) and not os.path.islink(p):
            out.append((m.group(1), p))
    return sorted(out, reverse=True)


def resolve_source():
    env = os.environ.get(ENV_SOURCE, "").strip()
    if env:
        if os.path.isdir(env):
            files = gazetteer_files(env)
            return files[0][1] if files else None
        return env
    files = gazetteer_files()
    return files[0][1] if files else None


SEPARATORS = ("\t", "|")


def _separator(header):
    """Tab or pipe: the first whose split header holds every needed column (tab when neither does)."""
    for sep in SEPARATORS:
        cols = [h.strip() for h in header.split(sep)]
        if all(c in cols for c in NEEDED):
            return sep
    return "\t"


def parse(text, label="the Gazetteer file"):
    """{zip: (lat, lng, land_sqmi)} from the Gazetteer's text.

    Round 586: the Census switched the Gazetteer from tabs (2024 and before) to
    pipes (2026, with a new GEOIDFQ column). The separator is the one whose
    header names every needed column; columns are always found by name.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")   # review N570-4: line breaks only
    # Round 589 (N586-1): a byte order mark is not part of the first column's
    # name, for a caller that read the bytes itself (load() already drops it).
    lines[0] = lines[0].lstrip("\ufeff")
    if not lines or not lines[0].strip():
        raise ZipRadiusError("unavailable", f"{label} is empty.")
    sep = _separator(lines[0])
    head = [h.strip() for h in lines[0].split(sep)]
    if any(c not in head for c in NEEDED):
        raise ZipRadiusError("unavailable", f"{label} is missing a column ({', '.join(NEEDED)} are needed).")
    ix = {c: head.index(c) for c in NEEDED}
    out = {}
    for n, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        cells = [c.strip() for c in line.split(sep)]
        try:
            z = cells[ix["GEOID"]]
            lat, lng, area = (float(cells[ix["INTPTLAT"]]), float(cells[ix["INTPTLONG"]]), float(cells[ix["ALAND_SQMI"]]))
        except (IndexError, ValueError):
            raise ZipRadiusError("unavailable", f"{label}, line {n}: a value could not be read.") from None
        if not ZIP_RE.match(z) or not (-90 <= lat <= 90 and -180 <= lng <= 180) \
                or not all(math.isfinite(v) for v in (lat, lng, area)) or area < 0:
            raise ZipRadiusError("unavailable", f"{label}, line {n}: a value is out of range.")
        if z in out:
            raise ZipRadiusError("unavailable", f"{label}, line {n}: ZIP {z} appears twice.")
        out[z] = (lat, lng, area)
    if not out:
        raise ZipRadiusError("unavailable", f"{label} has no ZIP rows.")
    return out


_LOCK = threading.Lock()
_CACHE = {"key": None, "zips": None, "version": None}


def load(path=None):
    """(zips, data_version), parsed once per file version."""
    path = path or resolve_source()
    if not path:
        raise ZipRadiusError("not_configured")
    try:
        st = os.stat(path)
    except OSError:
        raise ZipRadiusError("not_configured", "The Census Gazetteer file set for the ZIP radius was not found.") from None
    key = (path, st.st_mtime_ns, st.st_size)
    with _LOCK:
        if _CACHE["key"] == key:
            return _CACHE["zips"], _CACHE["version"]
        if st.st_size > MAX_BYTES:
            raise ZipRadiusError("unavailable", "The Census Gazetteer file is larger than 40 MB.")
        try:   # review B570-1: a folder, a refused read or bad bytes is a plain error
            with open(path, encoding="utf-8-sig", errors="strict", newline="") as fh:
                text = fh.read()
        except UnicodeDecodeError:
            raise ZipRadiusError("unavailable", "The Census Gazetteer file is not text.") from None
        except OSError:
            raise ZipRadiusError("unavailable") from None
        name = os.path.basename(path)
        zips = parse(text, name)
        m = FILE_RE.match(name)
        version = f"Census Gazetteer ZCTA {m.group(1)}" if m else f"Census Gazetteer ZCTA ({name})"
        _CACHE.update(key=key, zips=zips, version=version)
        return zips, version


def miles(lat1, lng1, lat2, lng2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_MI * math.asin(min(1.0, math.sqrt(h)))


def _number(v, what):
    if isinstance(v, bool):
        raise ZipRadiusError("invalid_input", f"The {what} must be a number.")
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):   # review N570-2
        raise ZipRadiusError("invalid_input", f"The {what} must be a number.") from None
    if not math.isfinite(f):
        raise ZipRadiusError("invalid_input", f"The {what} must be a number.")
    return f


def _geocoded(center, geocoder):
    """(lat, lng, matched_address) for an address, through the Census geocoder."""
    if geocoder is None:
        from . import geocode as _geocode   # loaded only when an address is given
        geocoder = _geocode.geocode
    found = geocoder(center)
    try:
        lat, lng = float(found["lat"]), float(found["lng"])
        matched = found["matched_address"]
    except (TypeError, KeyError, ValueError, OverflowError):
        raise ZipRadiusError("unavailable", "The Census geocoder sent a reply that could not be read.") from None
    if isinstance(found["lat"], bool) or isinstance(found["lng"], bool) or not isinstance(matched, str) \
            or not (math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180):
        raise ZipRadiusError("unavailable", "The Census geocoder sent a reply that could not be read.")
    return lat, lng, matched


def lookup(center, radius_mi, method="boundary", *, path=None, geocoder=None):
    radius = _number(radius_mi, "radius")
    if not MIN_RADIUS <= radius <= MAX_RADIUS:
        raise ZipRadiusError("invalid_input", "The radius must be between 0.1 and 100 miles.")
    method = method.strip().lower() if isinstance(method, str) else method
    if method not in METHODS:
        raise ZipRadiusError("invalid_input", "The method must be boundary or centroid.")
    if isinstance(center, dict):
        center = (center.get("lat"), center.get("lng"))
    zips, version = None, None
    source = None
    if isinstance(center, str):
        # Review N572-1: a point typed as text is a point, and a ZIP+4 is its
        # 5 digit ZIP; neither goes to the geocoder.
        t = " ".join(center.split())
        m = POINT_RE.match(t)
        if m:
            center = (float(m.group(1)), float(m.group(2)))
        elif ZIP4_RE.match(t):
            center = t[:5]
    if isinstance(center, str) and ZIP_RE.match(center.strip()):
        text = center.strip()
        zips, version = load(path)
        if text not in zips:
            raise ZipRadiusError("not_found")
        lat, lng, _ = zips[text]
        matched = f"ZIP {text} (Census center)"
    elif isinstance(center, str):
        zips, version = load(path)   # no geocoder call when the Gazetteer is missing
        lat, lng, matched = _geocoded(center, geocoder)
        source = "census"
    elif isinstance(center, (tuple, list)) and len(center) == 2:
        lat, lng = _number(center[0], "latitude"), _number(center[1], "longitude")
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise ZipRadiusError("invalid_input", "The latitude or longitude is out of range.")
        matched = f"{lat:.5f}, {lng:.5f}"
    else:
        raise ZipRadiusError("invalid_input", "Enter a 5 digit ZIP code, a point or an address.")
    if zips is None:
        zips, version = load(path)
    from . import county as _county
    counties, cversion, cnotice = _county.load(path or resolve_source())
    rows = []
    for z, (zlat, zlng, area) in zips.items():
        d = miles(lat, lng, zlat, zlng)
        inside = d <= radius
        if method == "centroid":
            keep = inside
        else:
            keep = d - math.sqrt(area / math.pi) <= radius
        if keep:
            c = counties.get(z) if counties else None
            rows.append({"zip": z, "distance_mi": round(d, 2), "centroid_in_radius": inside,
                         "county": c["county"] if c else None, "state": c["state"] if c else None,
                         "dma": None, "source": "census-gazetteer", "zip_type": None})
    rows.sort(key=lambda r: (r["distance_mi"], r["zip"]))
    return {"location": {"lat": lat, "lng": lng, "matched_address": matched, "geocoder": source},
            "method_applied": method, "count": len(rows), "zips": rows,
            "notices": ([APPROX] if method == "boundary" else []) + ([cnotice] if cnotice else []),
            "data_version": f"{version}; {cversion}" if cversion else version}


def _cell(v):
    """A CSV cell that a spreadsheet will not run as a formula."""
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def to_csv(result):
    """The ZIP list as CSV text for the staff tool's download."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    # Round 580: county and state columns only when a source gave them, so a
    # download without the county file keeps its earlier shape.
    extra = any(r.get("county") or r.get("state") for r in result["zips"])
    w.writerow(["zip", "distance_miles", "center_in_radius"] + (["county", "state"] if extra else []))
    for r in result["zips"]:
        row = [r["zip"], f"{r['distance_mi']:.2f}", "yes" if r["centroid_in_radius"] else "no"]
        w.writerow(row + ([_cell(r.get("county")), _cell(r.get("state"))] if extra else []))
    return buf.getvalue()
