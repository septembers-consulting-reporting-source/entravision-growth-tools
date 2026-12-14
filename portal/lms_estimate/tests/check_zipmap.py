"""Round 651: the ZIP boundary map of an area (zipmap.py). No network: a fake
opener answers like the Census TIGERweb query service."""
import io, json, math, os, re, sys, urllib.error, urllib.parse
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import zipmap as M  # noqa: E402
import ziplocal as L  # noqa: E402

M.time.sleep = lambda s: None   # retries wait a second; not in a check
fails = []


def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got!r})"))
    if not ok:
        fails.append(name)


def err(fn):
    try:
        fn()
    except M.MapError as exc:
        return exc.code, str(exc)
    return None, None


def square(lng, lat, half):
    return [[lng - half, lat - half], [lng + half, lat - half], [lng + half, lat + half],
            [lng - half, lat + half], [lng - half, lat - half]]


def pts_of(dd):
    out, x, y = [], 0.0, 0.0
    for c, a1, b1 in re.findall(r"([Ml])(-?[0-9.]+) (-?[0-9.]+)", dd):
        x, y = (float(a1), float(b1)) if c == "M" else (x + float(a1), y + float(b1))
        out.append((x, y))
    return out


# Made up shapes near Los Angeles; 90013 has an island, 90014 comes as two features.
SHAPES = {"90012": [square(-118.24, 34.06, 0.01)],
          "90013": [square(-118.24, 34.04, 0.008), square(-118.20, 34.04, 0.002)],
          "90015": [square(-118.26, 34.04, 0.009)]}
TWO = {"90014": [square(-118.22, 34.05, 0.004), square(-118.22, 34.03, 0.004)]}


class Resp:
    def __init__(self, status, body):
        self.status, self._b = status, body

    def read(self, n=-1):
        return self._b if n < 0 else self._b[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Opener:
    """Answers like TIGERweb's query; records each request's form; `codes` are HTTP
    errors to raise first, in order."""
    def __init__(self, codes=(), raise_=None, body=None, shapes=None):
        self.forms, self.urls, self.timeouts = [], [], []
        self.codes, self.raise_, self.body = list(codes), raise_, body
        self.shapes = SHAPES if shapes is None else shapes

    def open(self, req, timeout=None):
        self.urls.append(req.full_url)
        self.timeouts.append(timeout)
        form = urllib.parse.parse_qs(req.data.decode("ascii"))
        self.forms.append(form)
        if self.raise_:
            raise self.raise_
        if self.codes:
            raise urllib.error.HTTPError(req.full_url, self.codes.pop(0), "x", {}, io.BytesIO(b""))
        if self.body is not None:
            return Resp(200, self.body)
        asked = re.findall(r"'([0-9]{5})'", form["where"][0])
        feats = []
        for z in asked:
            if z in self.shapes:
                feats.append({"attributes": {"GEOID": z}, "geometry": {"rings": self.shapes[z]}})
            if z in TWO:
                for r in TWO[z]:
                    feats.append({"attributes": {"GEOID": z}, "geometry": {"rings": [r]}})
        return Resp(200, json.dumps({"features": feats}).encode())


M.clear_cache()
o = Opener()
r = M.shapes(["90012", "90013", "90014", "99999"], opener=o)
check("shapes: every ZIP with a shape, in the order asked", list(r["shapes"]) == ["90012", "90013", "90014"], list(r["shapes"]))
check("shapes: the island is kept as a second ring", len(r["shapes"]["90013"]) == 2)
check("shapes: a ZCTA sent as two features keeps both pieces", len(r["shapes"]["90014"]) == 2)
check("shapes: a ZIP with no shape is missing, never drawn", r["missing"] == ["99999"], r["missing"])
check("shapes: the missing ZIP is said in plain words",
      r["notices"] == ["1 ZIP code has no Census shape (a PO box or a ZIP code newer than the 2020 Census), so it is not on the map."],
      r["notices"])
check("shapes: points are (lng, lat) floats",
      all(abs(a - b) < 1e-9 for a, b in zip(r["shapes"]["90012"][0][0], (-118.25, 34.05))), r["shapes"]["90012"][0][0])
check("shapes: the source line names the Census and the 2020 ZCTAs", r["source"] == M.SOURCE and "2020" in M.SOURCE)
f = o.forms[0]
check("request: the same TIGERweb ZCTA layer as ziplocal", o.urls == [L.TIGER_URL] and M.TIGER_URL == L.TIGER_URL, o.urls)
check("request: shapes in degrees, generalized by the service, small precision",
      f["outSR"] == ["4326"] and f["returnGeometry"] == ["true"] and f["maxAllowableOffset"] == [str(M.OFFSET)]
      and f["geometryPrecision"] == ["4"] and f["outFields"] == ["GEOID"] and f["f"] == ["json"], f)
check("request: the ZIP codes as a GEOID list", f["where"] == ["GEOID IN ('90012','90013','90014','99999')"], f["where"])
check("request: posted (a long list never makes a long address)", o.forms and "?" not in o.urls[0])
check("request: 15 seconds at most", o.timeouts[0] <= M.TIMEOUT)

# The cache: nothing is asked twice, the missing ZIP included.
o2 = Opener()
r2 = M.shapes(["90013", "99999", "90015"], opener=o2)
check("cache: only the ZIP not read yet is asked", [re.findall(r"[0-9]{5}", x["where"][0]) for x in o2.forms] == [["90015"]],
      [x["where"] for x in o2.forms])
check("cache: the cached missing ZIP stays missing", r2["missing"] == ["99999"])
o3 = Opener()
M.shapes(["90012", "90013"], opener=o3)
check("cache: a repeat area costs no request", o3.forms == [])

# Batches and the coarser shapes for large areas.
M.clear_cache()
many = [f"{80000 + i:05d}" for i in range(M.LARGE + 1)]
o4 = Opener(shapes={})
r4 = M.shapes(many, opener=o4)
check("batches: BATCH ZIP codes a request", len(o4.forms) == math.ceil(len(many) / M.BATCH)
      and all(len(re.findall(r"'[0-9]{5}'", x["where"][0])) <= M.BATCH for x in o4.forms), len(o4.forms))
check("batches: a large area asks for coarser shapes", o4.forms[0]["maxAllowableOffset"] == [str(M.OFFSET_LARGE)])
check("batches: all missing says so with the count", r4["shapes"] == {} and "301 ZIP codes have no Census shape" in r4["notices"][0],
      r4["notices"])

# Failures: never cached, never a part drawn map.
for label, op, code_want in (
        ("a 500 then an answer is retried once", Opener(codes=[500]), None),
        ("a 429 then an answer is retried once", Opener(codes=[429]), None),
        ("two 503s are unavailable", Opener(codes=[503, 503]), "unavailable"),
        ("attributes that are not a dict are unavailable (R651-1)",
         Opener(body=json.dumps({"features": [{"attributes": [1], "geometry": {"rings": SHAPES["90012"]}}]}).encode()), "unavailable"),
        ("a feature with no ring is unavailable, not \"no shape\" (R651-5)",
         Opener(body=json.dumps({"features": [{"attributes": {"GEOID": "90012"}, "geometry": {"rings": []}}]}).encode()), "unavailable"),
        ("too many pieces for one ZIP across features is unavailable (R651-4)",
         Opener(body=json.dumps({"features": [{"attributes": {"GEOID": "90012"}, "geometry": {"rings": [square(-118, 34, .001)] * 60}}] * 5}).encode()),
         "unavailable"),
        ("NaN in a reply is unavailable", Opener(body=b'{"features":[{"attributes":{"GEOID":"90012"},"geometry":{"rings":[[[NaN,1],[1,1],[1,2]]]}}]}'),
         "unavailable"),
        ("deep nesting is unavailable", Opener(body=b"[" * 100000), "unavailable"),
        ("a 400 is never retried", Opener(codes=[400, 400]), "unavailable"),
        ("no answer twice is unavailable", Opener(raise_=OSError("down")), "unavailable"),
        ("a service error is unavailable", Opener(body=b'{"error":{"code":400}}'), "unavailable"),
        ("a cut result is unavailable", Opener(body=b'{"features":[],"exceededTransferLimit":true}'), "unavailable"),
        ("a reply that is not JSON is unavailable", Opener(body=b"<html>"), "unavailable"),
        ("a shape that cannot be read is unavailable",
         Opener(body=json.dumps({"features": [{"attributes": {"GEOID": "90012"}, "geometry": {"rings": [[["x", 1]]]}}]}).encode()), "unavailable"),
        ("a point out of range is unavailable",
         Opener(body=json.dumps({"features": [{"attributes": {"GEOID": "90012"}, "geometry": {"rings": [[[500, 1], [1, 1], [1, 2]]]}}]}).encode()), "unavailable"),
):
    M.clear_cache()
    code, _msg = err(lambda op=op: M.shapes(["90012"], opener=op))
    check(f"failure: {label}", code == code_want, code)
M.clear_cache()
o5 = Opener(codes=[400, 400])
err(lambda: M.shapes(["90012"], opener=o5))
check("failure: a 400 is asked once only", len(o5.forms) == 1, len(o5.forms))
check("failure: nothing was cached", M._CACHE == {}, len(M._CACHE))
M.clear_cache()
o503 = Opener(codes=[503, 503])
err(lambda: M.shapes(["90012"], opener=o503))
check("failure: two 503s are asked exactly twice", len(o503.forms) == 2, len(o503.forms))


class SecondBatchFails(Opener):
    def open(self, req, timeout=None):
        if len(self.forms) >= 1:
            self.forms.append({})
            raise urllib.error.HTTPError(req.full_url, 400, "x", {}, io.BytesIO(b""))
        return super().open(req, timeout)


M.clear_cache()
code_sb, _ = err(lambda: M.shapes(["90012"] + [f"{80000 + i:05d}" for i in range(M.BATCH)], opener=SecondBatchFails()))
check("failure: the first batch's shapes are not cached when a later batch fails", code_sb == "unavailable" and M._CACHE == {},
      (code_sb, len(M._CACHE)))
M.clear_cache()
_cached = M.shapes(["90012"], opener=Opener())["shapes"]["90012"]
check("cache: the shapes handed out cannot change the cache (R651-6)", isinstance(_cached, tuple) and isinstance(_cached[0], tuple))
M.clear_cache()
o6 = Opener(body=json.dumps({"features": [{"attributes": {"GEOID": "77777"}, "geometry": {"rings": SHAPES["90012"]}}]}).encode())
check("a feature for a ZIP not asked for is ignored", M.shapes(["90012"], opener=o6)["missing"] == ["90012"])
_slow = {"t": 0.0}
M.time.monotonic, _real = (lambda: _slow.__setitem__("t", _slow["t"] + 100) or _slow["t"]), M.time.monotonic
M.clear_cache()
check("failure: past the time budget, unavailable", err(lambda: M.shapes(["90012"], opener=Opener()))[0] == "unavailable")
M.time.monotonic = _real

# Inputs.
check("input: not a list", err(lambda: M.shapes("90012"))[0] == "invalid_input")
check("input: an odd ZIP is named", err(lambda: M.shapes(["90012", "9001x"]))[1] == "These are not 5 digit ZIP codes: 9001x.")
check("input: other digits are refused", err(lambda: M.shapes(["٩" * 5]))[0] == "invalid_input")
check("input: none", err(lambda: M.shapes([]))[0] == "invalid_input")
check("input: over the map's limit says so",
      err(lambda: M.shapes([f"{i:05d}" for i in range(M.MAX_ZIPS + 1)]))[1]
      == f"The map draws at most {M.MAX_ZIPS:,} ZIP codes; this area has {M.MAX_ZIPS + 1:,}.")
check("input: an item that is not text", err(lambda: M.shapes([1]))[1] == "These are not 5 digit ZIP codes: (not text).")

# Drawing.
M.clear_cache()
found = M.shapes(["90012", "90013", "90014", "90015"], opener=Opener())["shapes"]
d = M.draw(found, width=640)
check("draw: one path per ZIP, sorted", [p["zip"] for p in d["paths"]] == ["90012", "90013", "90014", "90015"])
check("draw: the width asked and a height from the area's shape", d["width"] == 640 and 288 <= d["height"] <= 704, d["height"])
nums = [float(x) for p in d["paths"] for x in re.findall(r"-?[0-9.]+", p["d"].split("l")[0][1:])]
xy = []
for p in d["paths"]:
    for part in p["d"].split("z"):
        if not part:
            continue
        cmds = re.findall(r"([Ml])(-?[0-9.]+) (-?[0-9.]+)", part)
        x = y = 0.0
        for c, a, b in cmds:
            x, y = (float(a), float(b)) if c == "M" else (x + float(a), y + float(b))
            xy.append((x, y))
check("draw: every point is inside the picture",
      all(-0.5 <= x <= d["width"] + 0.5 and -0.5 <= y <= d["height"] + 0.5 for x, y in xy), (min(xy), max(xy)))
check("draw: the picture is filled to its padding on one axis and centered on the other",
      (abs(min(x for x, _ in xy) - M.PAD) < 1 and abs(max(x for x, _ in xy) - (d["width"] - M.PAD)) < 1)
      or (abs(min(y for _, y in xy) - M.PAD) < 1 and abs(max(y for _, y in xy) - (d["height"] - M.PAD)) < 1), (min(xy), max(xy)))
check("draw: every point is inside on both axes",
      min(x for x, _ in xy) >= M.PAD - 1 and min(y for _, y in xy) >= M.PAD - 1
      and max(x for x, _ in xy) <= d["width"] - M.PAD + 1 and max(y for _, y in xy) <= d["height"] - M.PAD + 1)
n12 = [p for p in d["paths"] if p["zip"] == "90012"][0]["d"]
check("draw: north is up (the northern ZIP is drawn higher)",
      float(n12.split()[1].split("l")[0]) < float([p for p in d["paths"] if p["zip"] == "90013"][0]["d"].split()[1].split("l")[0]))
check("draw: the island is its own piece", [p for p in d["paths"] if p["zip"] == "90013"][0]["d"].count("M") == 2)
check("draw: a label per ZIP wide enough to hold it", {x["zip"] for x in d["labels"]} >= {"90012", "90015"}, d["labels"])
lab = [x for x in d["labels"] if x["zip"] == "90012"][0]
_p12 = pts_of([p for p in d["paths"] if p["zip"] == "90012"][0]["d"])
check("draw: the label sits in the middle of its ZIP",
      abs(lab["x"] - (min(x for x, _ in _p12) + max(x for x, _ in _p12)) / 2) < 1
      and abs(lab["y"] - (min(y for _, y in _p12) + max(y for _, y in _p12)) / 2) < 1, (lab, min(_p12), max(_p12)))
check("draw: no circle without a ZIP radius", d["ring"] is None and d["center"] is None)
dc = M.draw(found, circle=(34.05, -118.24, 3), width=640)
check("draw: a ZIP radius area gets its circle and center", dc["ring"].startswith("M") and dc["ring"].endswith("z")
      and dc["center"] is not None)
_rp = pts_of(dc["ring"])
_ratio = (max(p[0] for p in _rp) - min(p[0] for p in _rp)) / (max(p[1] for p in _rp) - min(p[1] for p in _rp))
check("draw: the circle is round on the page (width and height within 3%)", abs(_ratio - 1) < .03, _ratio)
_c = dc["center"]
check("draw: the center sits in the middle of its circle",
      abs((max(p[0] for p in _rp) + min(p[0] for p in _rp)) / 2 - _c[0]) < 1.5 and abs((max(p[1] for p in _rp) + min(p[1] for p in _rp)) / 2 - _c[1]) < 1.5)
check("draw: the circle makes the picture larger, not the ZIPs smaller than the circle",
      dc["center"][0] > 0 and dc["center"][1] > 0)
check("circle_points: every point is the radius away (within 0.1%)",
      all(abs(L.miles(34.05, -118.24, la, lo) - 3) < .003 for lo, la in M.circle_points(34.05, -118.24, 3)))
tiny = {"90012": [[(-118.24, 34.05), (-118.239999, 34.05), (-118.239999, 34.050001)]],
        "90013": [square(-118.10, 34.20, 0.2)]}
dt = M.draw(tiny)
check("draw: a ZIP under a pixel still shows as a dot", [p for p in dt["paths"] if p["zip"] == "90012"][0]["d"].count("l") == 2)
sliver = {"90012": [[(-118.30, 34.05), (-118.25, 34.05), (-118.25, 34.05003), (-118.30, 34.05003), (-118.30, 34.05)]],
          "90013": [square(-118.27, 34.10, 0.03)]}
ds = M.draw(sliver)
_sp = pts_of([p for p in ds["paths"] if p["zip"] == "90012"][0]["d"])
check("draw: a long thin sliver keeps its length, never a dot (R651-2)", max(x for x, _ in _sp) - min(x for x, _ in _sp) > 50,
      [p for p in ds["paths"] if p["zip"] == "90012"][0]["d"])
island = {"90012": [square(-118.24, 34.06, 0.02), [(-118.30, 34.10), (-118.26, 34.10), (-118.26, 34.10002), (-118.30, 34.10002)]]}
check("draw: a sliver island is kept as its own piece (R651-2)", M.draw(island)["paths"][0]["d"].count("M") == 2)
aleut = {"99546": [square(179.8, 51.8, 0.05)], "99547": [square(-179.8, 51.8, 0.05)]}
da = M.draw(aleut)
_ap = [pts_of(p["d"]) for p in da["paths"]]
check("draw: an area across the antimeridian is drawn as one area, not two dots at the edges (R651-8)",
      all(max(x for x, _ in pp) - min(x for x, _ in pp) > 50 for pp in _ap), [p["d"][:40] for p in da["paths"]])
cshape = {"90012": [[(-118.30, 34.00), (-118.20, 34.00), (-118.20, 34.02), (-118.28, 34.02), (-118.28, 34.08),
                     (-118.20, 34.08), (-118.20, 34.10), (-118.30, 34.10)]]}
dcs = M.draw(cshape)
_lab = dcs["labels"][0]
check("draw: a C shaped ZIP is labeled inside its own shape (R651-9)",
      M._inside(_lab["x"], _lab["y"], pts_of(dcs["paths"][0]["d"])), _lab)
check("_thin: a ring that thins to 3 points keeps them, the last one too (R651-2)",
      M._thin([(0, 0), (100, 0), (100, .5), (0, .5), (0, 0)], .8) == [(0, 0), (100, 0), (0, .5)])
check("_thin: a piece smaller than the tolerance both ways is dropped", M._thin([(0, 0), (.3, 0), (.3, .3)], .8) is None)
_ex = M._thin([(0, 0), (.2, 0), (100, .1), (99.9, .2)], 50)
check("_thin: past the tolerance, a long piece keeps its extreme points (R651-2)",
      _ex is not None and len(_ex) >= 3 and max(x for x, _ in _ex) - min(x for x, _ in _ex) >= 99, _ex)
_tall = {"90012": [[(-118.24, 34.0), (-118.23, 34.0), (-118.23, 34.3), (-118.24, 34.3)]]}
check("draw: max_height caps the height and the map fits inside it (R654)",
      (lambda dd: dd["height"] <= 200 and all(0 <= y <= dd["height"] + .5 for _, y in pts_of(dd["paths"][0]["d"])))(
          M.draw(_tall, width=260, max_height=200)))
check("draw: no shapes is refused", err(lambda: M.draw({}))[0] == "invalid_input")
# Over the size limit, drawn again with a larger tolerance.
wig = {f"{91000 + i:05d}": [[(-118 + i * .01 + .004 * math.cos(t / 400 * 2 * math.pi), 34 + .004 * math.sin(t / 400 * 2 * math.pi))
                             for t in range(400)]] for i in range(60)}
_max = M.MAX_DRAW
M.MAX_DRAW = 20000
dw = M.draw(wig, width=1200)
check("draw: over the size limit it is drawn again, coarser, under the limit",
      sum(len(p["d"]) for p in dw["paths"]) <= M.MAX_DRAW, sum(len(p["d"]) for p in dw["paths"]))
check("draw: more than LABEL_MAX ZIP codes are not labeled", dw["labels"] == [])
M.MAX_DRAW = 50
check("draw: an area that cannot get under the limit is refused with its own code (R652-4)", err(lambda: M.draw(wig))[0] == "too_detailed")
M.MAX_DRAW = _max

# The SVG text.
s = M.svg(dc, label="Map of 4 ZIP codes")
root = ET.fromstring(s)
check("svg: well formed, one path per ZIP plus the circle", len(root.findall(".//{http://www.w3.org/2000/svg}path")) == 5)
check("svg: a picture with a name for screen readers", root.get("role") == "img" and root.get("aria-label") == "Map of 4 ZIP codes")
check("svg: each ZIP names itself on hover", "<title>ZIP 90012</title>" in s)
check("svg: themed by the page's tokens, with fallbacks", "var(--map-fill," in s and "var(--map-ring," in s)
check("svg: labels", "<text " in s and ">90012</text>" in s)
check("svg: a quote in the label cannot end the attribute (R651-3)",
      ET.fromstring(M.svg(d, label="Map of St. Mary's area")).get("aria-label") == "Map of St. Marys area")
check("svg: a label that is not plain text is cleaned", "<" not in M.svg(d, label="<b>x</b>").split("aria-label='")[1].split("'")[0])
for name, bad in (("a ZIP that is not a ZIP", {**d, "paths": [{"zip": "<x>", "d": "M1 1z"}]}),
                  ("a path that is not numbers", {**d, "paths": [{"zip": "90012", "d": "M1 1'><script>"}]}),
                  ("a circle that is not numbers", {**d, "ring": "M1 1'/><script>"}),
                  ("not a drawing", None)):
    check(f"svg: refuses {name}", err(lambda bad=bad: M.svg(bad))[0] == "invalid_input")
check("svg: an odd label or center number is drawn as 0, never as text",
      "x='0'" in M.svg({**d, "labels": [{"zip": "90012", "x": "1' onload='x", "y": 2}]}))

# area_circle.
check("area_circle: a ZIP radius area", M.area_circle({"zip_radius": {}, "center": [34.05, -118.24], "radius_mi": 20}) == (34.05, -118.24, 20.0))
check("area_circle: none for lines, a city radius or an odd block",
      all(M.area_circle(g) is None for g in (None, {}, {"area": {}}, {"center": [1, 2], "radius_mi": 5},
                                              {"zip_radius": {}, "center": [None, 2], "radius_mi": 5},
                                              {"zip_radius": {}, "center": [1, 2], "radius_mi": True})))

# Round 684: peek, shapes' answer from the cache alone, never a request.
_real_request = M._request
_asked = []


def _no_request(*a, **k):
    _asked.append(a)
    raise AssertionError("peek made a request")


M.clear_cache()
M._request = _no_request
check("peek: nothing cached is None, with no request", M.peek(["90012", "90013"]) is None and _asked == [], _asked)
M._request = _real_request
_full = M.shapes(["90012", "90013", "99999"], opener=Opener())
M._request = _no_request
check("peek: every ZIP cached gives shapes' answer exactly", M.peek(["90012", "90013", "99999"]) == _full and _asked == [],
      M.peek(["90012", "90013", "99999"]))
check("peek: a ZIP with no shape counts as cached (it is known to be missing)",
      M.peek(["99999"]) == {"shapes": {}, "missing": ["99999"], "notices": _full["notices"], "source": M.SOURCE})
check("peek: one ZIP not cached yet is None", M.peek(["90012", "90015"]) is None and _asked == [])
# Review R684-4: a large area is cached under the coarser offset, and peek must look there.
_big = ["90012"] + [f"{90100 + i:05d}" for i in range(M.LARGE)]
M._request = _real_request
_big_full = M.shapes(_big, opener=Opener())
M._request = _no_request
check("peek: a large area looks under its own coarser offset",
      M.peek(_big) is not None and M.peek(_big) == _big_full and _asked == [], M.peek(_big))
M.clear_cache()
with M._LOCK:
    for _z in _big:
        M._CACHE[(M.OFFSET, _z)] = None
check("peek: a large area cached only under the fine offset is not cached", M.peek(_big) is None and _asked == [])
M.clear_cache()
M._request = _real_request
M.shapes(["90012", "90013", "99999"], opener=Opener())
M._request = _no_request
check("peek: the opener is taken and never used", M.peek(["90012"], opener=Opener(raise_=OSError("x"))) is not None and _asked == [])
check("peek: bad input raises the same error as shapes", err(lambda: M.peek(["9001x"])) == err(lambda: M.shapes(["9001x"]))
      and err(lambda: M.peek([]))[0] == "invalid_input" and err(lambda: M.peek("90012"))[0] == "invalid_input")
M._request = _real_request
M.clear_cache()

src = open(os.path.join(ROOT, "zipmap.py"), encoding="utf-8").read()
check("zipmap.py: no em dash, stdlib only", chr(0x2014) not in src and not re.search(r"^\s*import (requests|numpy|shapely)", src, re.M))
check("zipmap.py: calls only the Census TIGERweb host (the address it uses, and no other in the file)",
      urllib.parse.urlsplit(M.TIGER_URL).netloc == "tigerweb.geo.census.gov" and M.TIGER_URL.startswith("https://")
      and "https://" not in src, M.TIGER_URL)
try:
    M._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.example/")
    _redir = False
except urllib.error.URLError:
    _redir = True
check("a redirect is refused", _redir)

print(f"\n{'ALL GREEN' if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
