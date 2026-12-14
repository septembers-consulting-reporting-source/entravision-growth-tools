"""A ZIP boundary map of an estimate's area (round 651; the owner's decision
Oct 29 item 11: "a ZIP boundary map of the area and Census ACS figures for it
... like Entravision's ZIP Code Mapping app, on screen and in the printable
estimate. Public Census data only; speed first (the map loads after the
result, never blocks it)"). This slice is the map in the package; the screen
and the printable estimate come next.

Source: the 2020 ZIP code tabulation area (ZCTA) shapes from the public Census
TIGERweb service, the same layer ziplocal.py already asks for "any part
inside" (TIGER_URL). No key. The service generalizes each shape on its side
(maxAllowableOffset), so a reply stays small.

  shapes(zips, *, opener=None) ->
    {"shapes": {zip: [ring, ...]}, "missing": [zip], "notices": [text]}
    a ring is [(lng, lat), ...]; a ZIP with no ZCTA (a PO box or a ZIP newer
    than the 2020 Census) is in missing, never drawn from a guess.

  peek(zips, *, opener=None) -> the same answer shapes would give when every
    ZIP code's shape (or that the Census has none) is already in the cache,
    else None. Round 684: it never makes a request (opener is taken only so the
    arguments match), so the host's print never waits on the Census. Bad input
    raises the same invalid_input MapError as shapes, before any lookup.

  draw(shapes, *, circle=None, width=640) ->
    {"width", "height", "paths": [{"zip", "d"}], "labels": [{"zip", "x", "y"}],
     "ring": d or None, "center": [x, y] or None}
    plain numbers in pixels, for the screen's script (it builds the SVG with
    createElementNS, never from markup) and for svg() below.

  svg(drawing, *, label) -> one <svg> element as text, for print and the
    no script page. Built only from numbers and 5 digit ZIP codes.

  area_circle(geo) -> (lat, lng, miles) for a ZIP radius area, else None.

Why it is drawn this way:
* No map tiles and no map library: the outlines are the map. Nothing loads
  from a third party, the drawing is a few hundred kilobytes at most, and it
  prints the same as it shows. Speed first.
* The projection is equirectangular scaled by the cosine of the middle
  latitude, which is true to within a few percent across any area an estimate
  covers (at most a few hundred miles), and needs no library.
* Points closer than TOLERANCE pixels to the last kept point are dropped, so a
  large area does not draw more points than the screen can show. If the
  drawing is still over MAX_DRAW characters, it is drawn again with twice the
  tolerance (at most 4 times).
* Up to LABEL_MAX ZIP codes are labeled, each at the middle of its largest
  piece, and only when that piece is wide enough for the label.

Speed: ZCTAs go BATCH to a request; each ZCTA's shape (or that the Census has
none) is cached for the life of the process (the 2020 shapes do not change),
and only ZCTAs not read yet are asked. TIMEOUT seconds a request, BUDGET for
one map; a 429 or 5xx is retried once after a second, a 400 never. Errors
raise MapError with `code` invalid_input, unavailable or (from draw)
too_detailed; a failed request is
never cached and never turned into a part drawn map.

Stdlib only.
"""
import http.client
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from . import ziplocal as _ziplocal
except ImportError:  # run as a script
    import ziplocal as _ziplocal

TIGER_URL = _ziplocal.TIGER_URL   # 2020 ZCTAs (GEOID is the 5 digit ZCTA)
BATCH = 40                 # ZCTAs in one request
MAX_ZIPS = 2000            # ZIP codes one map draws; a larger area shows the list instead
OFFSET = 0.0005            # degrees (about 50 m): the service's own generalization
OFFSET_LARGE = 0.002       # for areas over LARGE ZIP codes
LARGE = 300
PRECISION = 4              # decimals in the reply (about 10 m)
TIMEOUT = 15
BUDGET = 40
MAX_REPLY = 20_000_000
CACHE_MAX = 8000
MAX_RINGS = 200            # pieces a ZIP may have (islands and holes); more is refused
MAX_POINTS = 50_000        # points a ZIP may have before drawing; more is refused
TOLERANCE = 0.8            # pixels
MAX_DRAW = 400_000         # characters in all paths together
LABEL_MAX = 40
LABEL_MIN_W = 34           # pixels a piece must span to carry its label
PAD = 8
ZIP_RE = re.compile(r"[0-9]{5}")
SOURCE = "U.S. Census Bureau, TIGERweb, 2020 ZIP code tabulation areas"
EARTH_MI = 3958.8

_CACHE = {}
_LOCK = threading.Lock()


class MapError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError("redirect refused")


def clear_cache():
    with _LOCK:
        _CACHE.clear()


def _zips(zips):
    if not isinstance(zips, (list, tuple)):
        raise MapError("invalid_input", "The ZIP codes must be a list.")
    bad = [z for z in zips if not (isinstance(z, str) and ZIP_RE.fullmatch(z))]
    if bad:
        shown = ", ".join(b[:12] if isinstance(b, str) else "(not text)" for b in bad[:5])
        raise MapError("invalid_input", f"These are not 5 digit ZIP codes: {shown}.")
    out = list(dict.fromkeys(zips))
    if not out:
        raise MapError("invalid_input", "There are no ZIP codes to draw.")
    if len(out) > MAX_ZIPS:
        raise MapError("invalid_input", f"The map draws at most {MAX_ZIPS:,} ZIP codes; this area has {len(out):,}.")
    return out


def _num(v, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) and lo <= v <= hi else None


def _rings(geom):
    """The rings of one TIGERweb polygon as tuples of (lng, lat), each with 3 or
    more good points; None when the geometry cannot be read or has no ring."""
    rings = geom.get("rings") if isinstance(geom, dict) else None
    if not isinstance(rings, list):
        return None
    out = []
    for ring in rings:
        if not isinstance(ring, list):
            return None
        pts = []
        for p in ring:
            if not (isinstance(p, list) and len(p) >= 2):
                return None
            x, y = _num(p[0], -180, 180), _num(p[1], -90, 90)
            if x is None or y is None:
                return None
            pts.append((x, y))
        if len(pts) >= 3:
            out.append(tuple(pts))
    return out or None


def _request(batch, offset, opener, timeout):
    where = "GEOID IN (" + ",".join(f"'{z}'" for z in batch) + ")"   # 5 digit ZIP codes only, checked above
    q = {"where": where, "outFields": "GEOID", "returnGeometry": "true", "outSR": "4326",
         "geometryPrecision": str(PRECISION), "maxAllowableOffset": str(offset), "f": "json"}
    req = urllib.request.Request(TIGER_URL, data=urllib.parse.urlencode(q).encode("ascii"),
                                 headers={"Accept": "application/json", "User-Agent": "lms-estimate",
                                          "Content-Type": "application/x-www-form-urlencoded"})
    with (opener or urllib.request.build_opener(_NoRedirect)).open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        data = resp.read(MAX_REPLY + 1)
    if len(data) > MAX_REPLY:
        raise ValueError("reply too large")
    doc = json.loads(data.decode("utf-8"))
    if status != 200 or not isinstance(doc, dict) or doc.get("error") or doc.get("exceededTransferLimit") \
            or not isinstance(doc.get("features"), list):
        raise ValueError("an error or a cut result")
    got, points = {}, {}
    for f in doc["features"]:
        if not isinstance(f, dict):
            raise ValueError("not a feature")
        a = f.get("attributes")   # review R651-1: attributes that are not a dict is a cut reply too
        if not isinstance(a, dict):
            raise ValueError("a feature without attributes")
        g = a.get("GEOID")
        g = str(g) if isinstance(g, (str, int)) and not isinstance(g, bool) else ""
        if g not in batch:
            continue
        rings = _rings(f.get("geometry"))
        if rings is None:   # review R651-5: a feature with no usable ring is never cached as "no shape"
            raise ValueError("a shape that cannot be read")
        got.setdefault(g, []).extend(rings)   # a ZCTA may come as more than one feature
        points[g] = points.get(g, 0) + sum(len(r) for r in rings)
        if len(got[g]) > MAX_RINGS or points[g] > MAX_POINTS:   # review R651-4: the caps are per ZIP
            raise ValueError("a shape larger than a ZIP code's")
    return {z: tuple(r) for z, r in got.items()}   # review R651-6: the cache holds tuples


def _fetch(need, offset, opener, started):
    got = {}
    for i in range(0, len(need), BATCH):
        batch = need[i:i + BATCH]
        for attempt in (1, 2):
            left = BUDGET - (time.monotonic() - started)
            if left <= 0:
                raise MapError("unavailable", "The Census boundary service took too long to answer.")
            failed = None
            try:
                got.update(_request(batch, offset, opener, max(1.0, min(TIMEOUT, left))))
            except urllib.error.HTTPError as exc:
                failed = exc.code
                exc.close()
            except (OSError, ValueError, TypeError, AttributeError, RecursionError, urllib.error.URLError,
                    http.client.HTTPException):   # review R651-1: the backstop for an odd reply
                failed = "no answer"
            if failed is None:
                break
            if attempt == 1 and failed in (429, 500, 502, 503, 504, "no answer"):
                time.sleep(1)
                continue
            if failed == "no answer":
                raise MapError("unavailable", "The Census boundary service did not answer.")
            raise MapError("unavailable", f"The Census boundary service answered with an error ({failed}).")
    return got


def _offset(zips):
    return OFFSET_LARGE if len(zips) > LARGE else OFFSET


def peek(zips, *, opener=None):
    """Round 684: shapes' answer from the cache alone, or None when any ZIP code is
    not cached yet (see the module doc). Never a request."""
    zips = _zips(zips)
    offset = _offset(zips)
    with _LOCK:
        if any((offset, z) not in _CACHE for z in zips):
            return None
        known = {z: _CACHE[(offset, z)] for z in zips}
    return _answer(zips, known)


def shapes(zips, *, opener=None):
    """The ZCTA shapes of the area's ZIP codes (see the module doc)."""
    zips = _zips(zips)
    offset = _offset(zips)
    with _LOCK:
        known = {z: _CACHE[(offset, z)] for z in zips if (offset, z) in _CACHE}
    need = [z for z in zips if z not in known]
    if need:
        fresh = _fetch(need, offset, opener, time.monotonic())
        with _LOCK:
            for z in need:
                if len(_CACHE) >= CACHE_MAX:
                    _CACHE.pop(next(iter(_CACHE)))
                _CACHE[(offset, z)] = fresh.get(z) or None   # None: the Census has no ZCTA for it
        known.update({z: fresh.get(z) or None for z in need})
    return _answer(zips, known)


def _answer(zips, known):
    """The reply from {zip: rings or None} for every ZIP code asked."""
    found = {z: known[z] for z in zips if known.get(z)}
    missing = [z for z in zips if z not in found]
    notices = []
    if missing:
        n = len(missing)
        notices.append(f"{n:,} ZIP code{'' if n == 1 else 's'} {'has' if n == 1 else 'have'} no Census shape "
                       "(a PO box or a ZIP code newer than the 2020 Census), so "
                       f"{'it is' if n == 1 else 'they are'} not on the map.")
    return {"shapes": found, "missing": missing, "notices": notices, "source": SOURCE}


# ---------------------------------------------------------------- drawing

def circle_points(lat, lng, miles, n=72):
    """n points on the circle of `miles` around (lat, lng), as (lng, lat)."""
    d = miles / EARTH_MI
    la, lo = math.radians(lat), math.radians(lng)
    out = []
    for i in range(n):
        b = 2 * math.pi * i / n
        la2 = math.asin(math.sin(la) * math.cos(d) + math.cos(la) * math.sin(d) * math.cos(b))
        lo2 = lo + math.atan2(math.sin(b) * math.sin(d) * math.cos(la), math.cos(d) - math.sin(la) * math.sin(la2))
        out.append((math.degrees(lo2), math.degrees(la2)))
    return out


def _area(pts):
    return sum(pts[i][0] * pts[i - 1][1] - pts[i - 1][0] * pts[i][1] for i in range(len(pts))) / 2


def _centroid(pts):
    """The middle of a ring (the polygon centroid; the mean point for a ring with no area)."""
    a = cx = cy = 0.0
    for i in range(len(pts)):
        x0, y0 = pts[i - 1]
        x1, y1 = pts[i]
        f = x0 * y1 - x1 * y0
        a += f
        cx += (x0 + x1) * f
        cy += (y0 + y1) * f
    if abs(a) < 1e-9:
        return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
    return cx / (3 * a), cy / (3 * a)


def _inside(x, y, pts):
    """Ray cast: is (x, y) inside the ring?"""
    n, ins = len(pts), False
    for i in range(n):
        (x0, y0), (x1, y1) = pts[i - 1], pts[i]
        if (y0 > y) != (y1 > y) and x < (x1 - x0) * (y - y0) / (y1 - y0) + x0:
            ins = not ins
    return ins


def _label_at(pts):
    """Review R651-9: the centroid, or for a piece it falls outside of (a C shape),
    the middle of the widest inside stretch across the piece's middle row."""
    cx, cy = _centroid(pts)
    if _inside(cx, cy, pts):
        return cx, cy
    ys = [p[1] for p in pts]
    y = (min(ys) + max(ys)) / 2 + 1e-6
    xs = sorted((x1 - x0) * (y - y0) / (y1 - y0) + x0 for (x0, y0), (x1, y1) in zip(pts[-1:] + pts[:-1], pts)
                if (y0 > y) != (y1 > y))
    spans = [(xs[i + 1] - xs[i], (xs[i] + xs[i + 1]) / 2) for i in range(0, len(xs) - 1, 2)]
    return (max(spans)[1], y) if spans else (cx, cy)


def _thin(pts, tol):
    """Drop points closer than tol to the last kept one. Review R651-2: a long thin
    piece (a sliver one pixel wide) keeps its extreme points instead of vanishing;
    None only when the whole piece is smaller than tol both ways."""
    out = [pts[0]]
    for p in pts[1:]:
        if abs(p[0] - out[-1][0]) >= tol or abs(p[1] - out[-1][1]) >= tol:
            out.append(p)
    if len(out) > 3 and abs(out[-1][0] - out[0][0]) < tol and abs(out[-1][1] - out[0][1]) < tol:
        out.pop()   # the closing point repeats the first; z closes the ring
    if len(out) >= 3:
        return out
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    if max(xs) - min(xs) < tol and max(ys) - min(ys) < tol:
        return None
    idx = sorted({xs.index(min(xs)), xs.index(max(xs)), ys.index(min(ys)), ys.index(max(ys))})
    keep = [pts[i] for i in idx]
    if len(keep) < 3:   # the extremes are two points: a line one pixel wide
        a, b = keep[0], keep[-1]
        keep = [a, b, (b[0] + .5, b[1] + .5), (a[0] + .5, a[1] + .5)]
    return keep


def _d(rings):
    parts = []
    for pts in rings:
        x0, y0 = round(pts[0][0], 1), round(pts[0][1], 1)
        seg = [f"M{x0:g} {y0:g}"]
        px, py = x0, y0
        for x, y in pts[1:]:
            x, y = round(x, 1), round(y, 1)
            seg.append(f"l{round(x - px, 1):g} {round(y - py, 1):g}")
            px, py = x, y
        parts.append("".join(seg) + "z")
    return "".join(parts)


def draw(found, *, circle=None, width=640, max_height=None, places=None, names=None):
    """Pixel paths for the ZIP shapes (see the module doc). `found` is shapes()'s
    "shapes"; `circle` is (lat, lng, miles) or None. Round 654: `max_height` caps
    the height (the printed page has a fixed slot); the map is fitted inside it.
    Round 656: `places` is placemap.shapes()'s "shapes" ({criteria id: rings}),
    drawn under the ZIP codes as {"id", "name", "d"} in "places"; `names` gives
    each its label (plain text; svg() and the screen never treat it as markup)."""
    found = found if isinstance(found, dict) else {}
    places = places if isinstance(places, dict) else {}
    names = names if isinstance(names, dict) else {}
    if not found and not places:
        raise MapError("invalid_input", "There are no shapes to draw.")
    width = int(min(1200, max(240, width)))
    ring = circle_points(*circle) if circle else []
    every = list(found.values()) + list(places.values())
    allx = [p[0] for rs in every for r in rs for p in r] + [p[0] for p in ring]
    if max(allx) - min(allx) > 180:   # review R651-8: an area across the antimeridian (the Aleutians)
        found = {z: [[(x + 360 if x < 0 else x, y) for x, y in r] for r in rs] for z, rs in found.items()}
        places = {z: [[(x + 360 if x < 0 else x, y) for x, y in r] for r in rs] for z, rs in places.items()}
        ring = [(x + 360 if x < 0 else x, y) for x, y in ring]
        if circle:
            circle = (circle[0], circle[1] + 360 if circle[1] < 0 else circle[1], circle[2])
        every = list(found.values()) + list(places.values())
    lats = [p[1] for rs in every for r in rs for p in r] + [p[1] for p in ring]
    lngs = [p[0] for rs in every for r in rs for p in r] + [p[0] for p in ring]
    k = math.cos(math.radians((min(lats) + max(lats)) / 2))
    bw = max((max(lngs) - min(lngs)) * k, 1e-6)
    bh = max(max(lats) - min(lats), 1e-6)
    height = int(min(width * 1.1, max(width * 0.45, width * bh / bw)))
    if max_height:
        height = int(min(height, max(120, max_height)))
    s = min((width - 2 * PAD) / bw, (height - 2 * PAD) / bh)
    ox = (width - bw * s) / 2 - min(lngs) * k * s
    oy = (height - bh * s) / 2 + max(lats) * s

    def px(p):
        return p[0] * k * s + ox, oy - p[1] * s

    tol = TOLERANCE
    for _try in range(5):
        paths, labels, size, outlines = [], [], 0, []
        for cid in sorted(places):
            pieces = [t for t in (_thin([px(p) for p in r], tol) for r in places[cid]) if t]
            if not pieces:
                x, y = px(places[cid][0][0])
                pieces = [[(x - .5, y - .5), (x + .5, y - .5), (x + .5, y + .5)]]
            d = _d(pieces)
            size += len(d)
            outlines.append({"id": str(cid), "name": str(names.get(cid) or "")[:120], "d": d})
        for z in sorted(found):
            pieces = [t for t in (_thin([px(p) for p in r], tol) for r in found[z]) if t]
            if not pieces:   # smaller than a pixel: keep it as a dot sized square so it is not lost
                x, y = px(found[z][0][0])
                pieces = [[(x - .5, y - .5), (x + .5, y - .5), (x + .5, y + .5)]]
            d = _d(pieces)
            size += len(d)
            paths.append({"zip": z, "d": d})
            if len(found) <= LABEL_MAX:
                big = max(pieces, key=lambda t: abs(_area(t)))
                xs = [p[0] for p in big]
                if max(xs) - min(xs) >= LABEL_MIN_W:
                    cx, cy = _label_at(big)
                    labels.append({"zip": z, "x": round(cx, 1), "y": round(cy, 1)})
        if size <= MAX_DRAW:
            break
        tol *= 2
    else:
        raise MapError("too_detailed", "The area is too detailed to draw.")   # review R652-4: its own code
    out = {"width": width, "height": height, "paths": paths, "labels": labels, "ring": None, "center": None,
           "places": outlines}
    if circle:
        out["ring"] = _d([[px(p) for p in ring]])
        cx, cy = px((circle[1], circle[0]))
        out["center"] = [round(cx, 1), round(cy, 1)]
    return out


def _attr_num(v):
    return f"{float(v):g}" if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else "0"


D_RE = re.compile(r"[Mlz0-9 .\-e]*")


def svg(drawing, *, label="Map of the area"):
    """One <svg> element for print and the no script page. Every value is a number,
    a 5 digit ZIP code or a path of numbers; anything else is refused."""
    if not isinstance(drawing, dict) or not isinstance(drawing.get("paths"), list):
        raise MapError("invalid_input", "Not a drawing.")
    for p in drawing["paths"]:
        if not (isinstance(p, dict) and isinstance(p.get("zip"), str) and ZIP_RE.fullmatch(p["zip"])
                and isinstance(p.get("d"), str) and D_RE.fullmatch(p["d"])):
            raise MapError("invalid_input", "Not a drawing.")
    ring = drawing.get("ring")
    if ring is not None and not (isinstance(ring, str) and D_RE.fullmatch(ring)):
        raise MapError("invalid_input", "Not a drawing.")
    outlines = drawing.get("places") or []   # round 656: place lines, drawn under the ZIP codes
    if not isinstance(outlines, list) or not all(isinstance(p, dict) and isinstance(p.get("d"), str)
                                                 and D_RE.fullmatch(p["d"]) for p in outlines):
        raise MapError("invalid_input", "Not a drawing.")
    w, h = _attr_num(drawing.get("width")), _attr_num(drawing.get("height"))
    safe_label = "".join(c for c in str(label) if c.isalnum() or c in " ,.()-")[:200]   # review R651-3: no quote
    out = [f"<svg xmlns='http://www.w3.org/2000/svg' class='lms-map' viewBox='0 0 {w} {h}' role='img' "
           f"aria-label='{safe_label}'><title>{safe_label}</title>"
           "<style>.lms-map .z{fill:var(--map-fill,#ece6ef);stroke:var(--map-line,#5f5a5f);stroke-width:.7;"
           "stroke-linejoin:round}.lms-map .r{fill:none;stroke:var(--map-ring,#910e95);stroke-width:1.6;"
           "stroke-dasharray:6 4}.lms-map .c{fill:var(--map-ring,#910e95)}.lms-map text{font:600 10px sans-serif;"
           "fill:var(--map-text,#372d37);text-anchor:middle;dominant-baseline:middle;paint-order:stroke;"
           "stroke:#fff;stroke-width:2.5px}.lms-map .p{fill:var(--map-place,rgba(145,14,149,.08));"
           "stroke:var(--map-ring,#910e95);stroke-width:1.2;stroke-linejoin:round}</style><g>"]
    for p in outlines:
        name = "".join(c for c in str(p.get("name") or "") if c.isalnum() or c in " ,.()-")[:120]
        out.append(f"<path class='p' d='{p['d']}'><title>{name}</title></path>")
    for p in drawing["paths"]:
        out.append(f"<path class='z' d='{p['d']}'><title>ZIP {p['zip']}</title></path>")
    out.append("</g>")
    if ring:
        out.append(f"<path class='r' d='{ring}'/>")
    c = drawing.get("center")
    if isinstance(c, list) and len(c) == 2:
        out.append(f"<circle class='c' cx='{_attr_num(c[0])}' cy='{_attr_num(c[1])}' r='3'/>")
    for lab in drawing.get("labels") or []:
        if isinstance(lab, dict) and isinstance(lab.get("zip"), str) and ZIP_RE.fullmatch(lab["zip"]):
            out.append(f"<text x='{_attr_num(lab.get('x'))}' y='{_attr_num(lab.get('y'))}'>{lab['zip']}</text>")
    out.append("</svg>")
    return "".join(out)


def area_circle(geo):
    """(lat, lng, miles) for a ZIP radius area, so the map draws its circle; else None."""
    g = geo if isinstance(geo, dict) else {}
    if not isinstance(g.get("zip_radius"), dict):
        return None
    c, mi = g.get("center"), g.get("radius_mi")
    if not (isinstance(c, list) and len(c) == 2):
        return None
    lat, lng, mi = _num(c[0], -90, 90), _num(c[1], -180, 180), _num(mi, 0.1, 500)
    return (lat, lng, mi) if None not in (lat, lng, mi) else None
