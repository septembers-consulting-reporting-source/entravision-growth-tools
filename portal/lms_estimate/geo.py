"""Area picker: a radius turned into Google city locations, as Matchcraft does.

Matchcraft turns "20 miles around 90012" into the Google city locations whose
center falls inside the circle (94 cities for that example) and sends them
all to Google's keyword forecast. This module does the same from a city file
kept in the package, so the forecast and the push can use the same list.

The city file is data/geo/cities_<cc>_<YYYY-MM-DD>.csv (cc = country code,
lowercase) with the columns
    criteria_id, name, canonical_name, state, lat, lng
one row per active Google Ads city location, with its center. It is made
offline by tools/build_geo.py from two public downloads (Google's geo target
list and the US Census place gazetteer); see HANDOFF.md section 7.6. Where it
is read from, first match wins: the `source` argument, the LMS_GEO_SOURCE
setting (a file or a folder), the newest file in data/geo/.

Stdlib only. No network.
"""
import csv
import datetime
import math
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIR = os.path.join(HERE, "data", "geo")
ENV_SOURCE = "LMS_GEO_SOURCE"
FILE_RE = re.compile(r"^cities_([a-z]{2})_(\d{4}-\d{2}-\d{2})\.csv$")
COLUMNS = ("criteria_id", "name", "canonical_name", "state", "lat", "lng")
MAX_BYTES = 20_000_000
EARTH_MI = 3958.7613            # mean earth radius in miles (IUGG)
KM_PER_MI = 1.609344
MAX_RADIUS_MI = 500             # the same limits the push preflight uses
MAX_RADIUS_KM = 800
MAX_LOCATIONS = 1000            # one forecast or campaign; more is refused, never cut silently


class GeoError(Exception):
    """The city file could not be found, read or trusted, or the area is not valid."""


def geo_files(folder=DEFAULT_DIR):
    """City files in a folder, newest first: [(date, cc, path)]."""
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    out = []
    for n in names:
        m = FILE_RE.match(n)
        path = os.path.join(folder, n)
        if not m or os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            datetime.date.fromisoformat(m.group(2))
        except ValueError:
            continue
        out.append((m.group(2), m.group(1), path))
    out.sort(key=lambda r: (r[0], r[1]), reverse=True)
    return out


def resolve_source(source=None):
    src = source or os.environ.get(ENV_SOURCE) or DEFAULT_DIR
    if os.path.isdir(src):
        files = geo_files(src)
        return files[0][2] if files else None
    return src if os.path.isfile(src) else None


def _num(v, what, lo, hi, row):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise GeoError(f"row {row}: {what} must be a number") from None
    if not math.isfinite(x) or not lo <= x <= hi:
        raise GeoError(f"row {row}: {what} out of range")
    return x


class Cities:
    def __init__(self, rows, label=""):
        self.label = label
        self.rows = rows
        self._by_id = {r["criteria_id"]: r for r in rows}

    def __len__(self):
        return len(self.rows)

    def get(self, criteria_id):
        return self._by_id.get(str(criteria_id))

    def search(self, text, limit=20):
        """Cities whose name starts with the text, then those whose canonical name holds it."""
        t = " ".join(str(text or "").lower().split())
        if not t:
            return []
        first = [r for r in self.rows if r["name"].lower().startswith(t)]
        rest = [r for r in self.rows if t in r["canonical_name"].lower() and r not in first]
        return (first + rest)[:max(0, int(limit))]


def load(source=None):
    """Cities from the city file; None when there is no file yet."""
    path = resolve_source(source)
    if path is None:
        given = source or os.environ.get(ENV_SOURCE)
        if given and not os.path.isdir(given):
            raise GeoError("the city file was not found")
        return None   # a folder with no city file yet
    if os.path.getsize(path) > MAX_BYTES:
        raise GeoError("the city file is larger than 20 MB")
    try:
        return _read(path)
    except (csv.Error, UnicodeDecodeError) as exc:   # review R322-7: every failure is a GeoError
        raise GeoError(f"the city file could not be read ({type(exc).__name__})") from None


def _read(path):
    rows, seen = [], set()
    with open(path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if tuple(reader.fieldnames or ()) [:6] != COLUMNS:
            raise GeoError("the city file must start with the columns " + ", ".join(COLUMNS))
        for n, r in enumerate(reader, 2):
            cid = str(r.get("criteria_id") or "").strip()
            if not re.fullmatch(r"[0-9]{1,12}", cid):
                raise GeoError(f"row {n}: criteria_id must be digits")
            if cid in seen:
                raise GeoError(f"row {n}: criteria_id {cid} appears twice")
            seen.add(cid)
            name = str(r.get("name") or "").strip()
            if not name:
                raise GeoError(f"row {n}: name is empty")
            rows.append({"criteria_id": cid, "name": name,
                         "canonical_name": str(r.get("canonical_name") or name).strip(),
                         "state": str(r.get("state") or "").strip(),
                         "lat": _num(r.get("lat"), "lat", -90, 90, n),
                         "lng": _num(r.get("lng"), "lng", -180, 180, n)})
    return Cities(rows, os.path.basename(path))


def miles_between(a, b):
    """Great circle distance in miles between (lat, lng) pairs (haversine)."""
    lat1, lng1, lat2, lng2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 2 * EARTH_MI * math.asin(min(1.0, math.sqrt(h)))


def check_area(center, radius, unit="mi"):
    """((lat, lng), radius in miles) or GeoError."""
    try:
        lat, lng = float(center[0]), float(center[1])
        r = float(radius)
    except (TypeError, ValueError, IndexError):
        raise GeoError("the center needs a latitude and a longitude, and the radius a number") from None
    if not all(math.isfinite(x) for x in (lat, lng, r)):
        raise GeoError("the center and the radius must be numbers")
    if not -90 <= lat <= 90 or not -180 <= lng <= 180:
        raise GeoError("the center is not a place on the map")
    if unit not in ("mi", "km"):
        raise GeoError("the radius unit is mi or km")
    if not 0 < r <= (MAX_RADIUS_KM if unit == "km" else MAX_RADIUS_MI):   # review R322-6
        raise GeoError("the radius must be above 0 and at most 500 miles (800 km)")
    miles = r / KM_PER_MI if unit == "km" else r
    return (lat, lng), miles


def cities_within(cities, center, radius, unit="mi"):
    """Cities whose center is inside the circle (on the edge counts), nearest first.

    Each item is the city row plus "miles" (rounded to 0.1). More than
    MAX_LOCATIONS raises GeoError rather than cutting the list."""
    c, miles = check_area(center, radius, unit)
    hits = []
    for r in cities.rows:
        d = miles_between(c, (r["lat"], r["lng"]))
        if d <= miles + 1e-9:
            hits.append((d, r["name"].lower(), r))
    hits.sort(key=lambda h: (h[0], h[1]))
    if len(hits) > MAX_LOCATIONS:
        raise GeoError(f"{len(hits):,} cities are inside that radius; the limit is {MAX_LOCATIONS:,}. Use a smaller radius.")
    return [dict(h[2], miles=round(h[0], 1)) for h in hits]


def package_geo(cities, center, radius, unit="mi", label=None):
    """The estimate package's geo block for a radius, with the city list Matchcraft would use.

    Keeps center and radius (the push sends a proximity target by default) and
    adds location_ids and the cities, for the forecast and for a city list push."""
    c, miles = check_area(center, radius, unit)
    inside = cities_within(cities, c, radius, unit)
    r_txt = f"{float(radius):g} {'miles' if unit == 'mi' else 'km'}"
    geo = {"label": label or f"{r_txt} around {c[0]:.4f}, {c[1]:.4f}", "center": [c[0], c[1]],
           "location_ids": [x["criteria_id"] for x in inside],
           "cities": [{"id": x["criteria_id"], "name": x["name"], "miles": x["miles"]} for x in inside]}
    geo["radius_mi" if unit == "mi" else "radius_km"] = float(radius)
    return geo
