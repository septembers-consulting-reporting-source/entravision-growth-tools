"""Round 656: outlines of an area's place lines (placemap.py) and drawing them
with zipmap.draw / svg. No network: a fake opener answers like the Census
TIGERweb layer list and query service."""
import io, json, os, re, sys, urllib.error, urllib.parse
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import placemap as P  # noqa: E402
import zipmap as M  # noqa: E402

P.time.sleep = lambda s: None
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


LAYERS = [{"id": 80, "name": "States"}, {"id": 81, "name": "States Labels"}, {"id": 82, "name": "Counties"},
          {"id": 28, "name": "Incorporated Places"}, {"id": 30, "name": "Census Designated Places"}]
# (layer id, where) -> features. Made up shapes near Los Angeles.
ANSWERS = {
    (82, "NAME='Los Angeles County' AND STATE='06'"): [("06037", [square(-118.2, 34.3, 0.4), square(-118.5, 33.4, 0.05)])],
    (28, "BASENAME='Pasadena' AND STATE='06'"): [("0656000", [square(-118.13, 34.15, 0.05)])],
    (28, "BASENAME='East Los Angeles' AND STATE='06'"): [],
    (30, "BASENAME='East Los Angeles' AND STATE='06'"): [("0620802", [square(-118.17, 34.03, 0.03)])],
    (28, "BASENAME='Springfield' AND STATE='06'"): [("0600001", [square(-120, 36, 0.01)]), ("0600002", [square(-121, 37, 0.01)])],
    (82, "NAME='Prince George''s County' AND STATE='24'"): [("24033", [square(-76.8, 38.8, 0.2)])],
    (80, "STATE='06'"): [("06", [square(-119.5, 37.0, 4.0)])],
}


class Resp:
    def __init__(self, body, status=200):
        self._b, self.status = body, status

    def read(self, n=-1):
        return self._b if n < 0 else self._b[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Opener:
    def __init__(self, codes=(), layers=None, body=None, raise_=None):
        self.urls, self.forms, self.timeouts = [], [], []
        self.codes, self.layers, self.body, self.raise_ = list(codes), LAYERS if layers is None else layers, body, raise_

    def open(self, req, timeout=None):
        self.urls.append(req.full_url)
        self.timeouts.append(timeout)
        form = urllib.parse.parse_qs(req.data.decode("ascii")) if req.data else {}
        self.forms.append(form)
        if self.raise_:
            raise self.raise_
        if self.codes:
            raise urllib.error.HTTPError(req.full_url, self.codes.pop(0), "x", {}, io.BytesIO(b""))
        if req.full_url.endswith("MapServer?f=json"):
            return Resp(json.dumps({"layers": self.layers}).encode())
        if self.body is not None:
            return Resp(self.body)
        lid = int(re.search(r"/MapServer/([0-9]+)/query$", req.full_url).group(1))
        feats = [{"attributes": {"GEOID": x[0], **({"NAME": x[2]} if len(x) > 2 else {})}, "geometry": {"rings": x[1]}}
                 for x in ANSWERS.get((lid, form["where"][0]), [])]
        return Resp(json.dumps({"features": feats}).encode())


def row(cid, name, kind, state):
    return {"criteria_id": cid, "name": name, "type": kind, "state": state}


LA = row("1013962", "Los Angeles County", "County", "California")
PAS = row("1014044", "Pasadena", "City", "California")
ELA = row("1013934", "East Los Angeles", "City", "California")
SPR = row("1000001", "Springfield", "City", "California")
BAB = row("1000002", "Babylon", "City", "New York")
CD = row("9000001", "California's 34th Congressional District", "Congressional District", "California")
PG = row("1000003", "Prince George's County", "County", "Maryland")
CA = row("21137", "California", "State", "California")

P.clear_cache()
o = Opener()
r = P.shapes([LA, PAS, ELA], opener=o)
check("shapes: county, city and a census designated place found", list(r["shapes"]) == [LA["criteria_id"], PAS["criteria_id"], ELA["criteria_id"]], list(r["shapes"]))
check("shapes: the county's island is a second ring", len(r["shapes"][LA["criteria_id"]]) == 2)
check("shapes: points are (lng, lat)", abs(r["shapes"][PAS["criteria_id"]][0][0][0] - (-118.18)) < 1e-9)
check("shapes: names are the places' labels", r["names"][LA["criteria_id"]] == "Los Angeles County, California (county)", r["names"])
check("shapes: nothing missing, no notice", r["missing"] == [] and r["notices"] == [], r)
check("shapes: the source names the Census", r["source"] == P.SOURCE and "Census" in P.SOURCE)
check("layers: read once from the service's own list", sum(u.endswith("?f=json") for u in o.urls) == 1, o.urls)
q = [u for u in o.urls if u.endswith("/query")]
check("layers: the ids come from the list (county 82, places 28 then 30)",
      q == [f"{P.SERVICE_URL}/82/query", f"{P.SERVICE_URL}/28/query", f"{P.SERVICE_URL}/28/query", f"{P.SERVICE_URL}/30/query"], q)
qf = [f for f in o.forms if f]
check("request: a county by NAME in its state", qf[0]["where"] == ["NAME='Los Angeles County' AND STATE='06'"], qf[0]["where"])
check("request: a city by BASENAME in its state", qf[1]["where"] == ["BASENAME='Pasadena' AND STATE='06'"], qf[1]["where"])
check("request: degrees, generalized per type, GEOID only",
      qf[0]["outSR"] == ["4326"] and qf[0]["maxAllowableOffset"] == [str(P.OFFSETS["County"])]
      and qf[1]["maxAllowableOffset"] == [str(P.OFFSETS["City"])] and qf[0]["outFields"] == ["GEOID"], qf[0])
check("request: 15 seconds at most", all(t <= P.TIMEOUT for t in o.timeouts))
check("request: posted, so a name never sits in the address", all("?" not in u for u in q))

o2 = Opener()
P.shapes([LA, PAS], opener=o2)
check("cache: a repeat costs no request", o2.urls == [], o2.urls)

o7 = Opener()
r = P.shapes([SPR, BAB, CD, CA], opener=o7)
check("state: drawn by its Census code", CA["criteria_id"] in r["shapes"], r["missing"])
sf = [f for f in o7.forms if f and f["where"] == ["STATE='06'"]]
check("state: on the States layer with the coarser state offset", len(sf) == 1 and sf[0]["maxAllowableOffset"] == [str(P.OFFSETS["State"])]
      and any(u.endswith("/80/query") for u in o7.urls), sf)
check("ambiguous, unknown and undrawn types are missing", r["missing"] == [SPR["criteria_id"], BAB["criteria_id"], CD["criteria_id"]], r["missing"])
n = " ".join(r["notices"])
check("notice: the district says the map draws states, counties and cities",
      "California's 34th Congressional District, California (congressional district) is not drawn" in n, n)
check("notice: a New York town has no single Census outline", "Babylon, New York (city) has no single Census outline" in n, n)
check("notice: two places with one name is never guessed", "Springfield, California (city) has more than one Census place" in n, n)

o3 = Opener()
P.shapes([CD], opener=o3)
check("an undrawn type makes no request and is not cached as a Census answer", o3.urls == [] and all(k[0] != CD["criteria_id"] for k in P._CACHE))

P.clear_cache()
o4 = Opener()
r = P.shapes([PG], opener=o4)
check("quote: an apostrophe is doubled in the query", [f["where"] for f in o4.forms if f] == [["NAME='Prince George''s County' AND STATE='24'"]],
      [f.get("where") for f in o4.forms])
check("quote: and the place is found", PG["criteria_id"] in r["shapes"])
o5 = Opener()
bad = row("1000004", "X') OR 1=1 --;", "County", "California")
r = P.shapes([bad], opener=o5)
check("quote: a name with odd characters is never sent", [u for u in o5.urls if u.endswith("/query")] == [] and r["missing"] == [bad["criteria_id"]],
      o5.urls)
check("quote: the where builder refuses it", err(lambda: P._quote("a;b"))[0] == "invalid_input")

check("input: not a list", err(lambda: P.shapes("1013962"))[0] == "invalid_input")
check("input: a row without an id", err(lambda: P.shapes([{"name": "x"}]))[0] == "invalid_input")
check("input: an id that is not digits", err(lambda: P.shapes([row("12a", "x", "City", "California")]))[0] == "invalid_input")
many = [row(str(1000 + i), f"Town{i}", "City", "California") for i in range(P.MAX_PLACES + 1)]
check("input: more than MAX_PLACES is refused before any request", err(lambda: P.shapes(many, opener=Opener()))[0] == "invalid_input")
check("input: a repeated id is looked up once", list(P.shapes([LA, dict(LA)], opener=Opener())["shapes"]) == [LA["criteria_id"]])

# Failures: never cached, never a part drawn map.
for label, op, want in (
        ("a 500 then an answer is retried once", Opener(codes=[500]), None),
        ("two 503s are unavailable", Opener(codes=[503, 503]), "unavailable"),
        ("a 400 is not retried", Opener(codes=[400]), "unavailable"),
        ("no answer is unavailable", Opener(raise_=OSError("down")), "unavailable"),
        ("a layer list without the layers is unavailable", Opener(layers=[{"id": 1, "name": "Other"}]), "unavailable"),
        ("an error reply is unavailable", Opener(body=json.dumps({"error": {"code": 400}}).encode()), "unavailable"),
        ("a feature with no ring is unavailable", Opener(body=json.dumps({"features": [{"attributes": {"GEOID": "1"}, "geometry": {}}]}).encode()), "unavailable"),
        ("not JSON is unavailable", Opener(body=b"<html>"), "unavailable")):
    P.clear_cache()
    code, _msg = err(lambda: P.shapes([PAS], opener=op))
    check("failure: " + label, code == want, code)
    if want:
        check("failure: nothing cached after " + label, all(k[0] != PAS["criteria_id"] for k in P._CACHE))
# Review R656-3: a feature without a GEOID is never merged into one place.
P.clear_cache()
nog = json.dumps({"features": [{"attributes": {}, "geometry": {"rings": [square(0, 0, 1)]}},
                               {"attributes": {"GEOID": ""}, "geometry": {"rings": [square(1, 1, 1)]}}]}).encode()
check("failure: features without a GEOID are unavailable, never one merged place",
      err(lambda: P.shapes([PAS], opener=Opener(body=nog)))[0] == "unavailable")
# Review R656-4: an answer that would repeat is final: not retried, cached as not drawn.
for label, body in (("a shape over the caps", json.dumps({"features": [{"attributes": {"GEOID": "1"}, "geometry": {"rings": [square(0, 0, 1)] * (P.MAX_RINGS + 1)}}]}).encode()),
                    ("a cut result", json.dumps({"features": [], "exceededTransferLimit": True}).encode())):
    P.clear_cache()
    ob = Opener(body=body)
    r = P.shapes([PAS], opener=ob)
    check(f"final: {label} is not retried", sum(u.endswith("/query") for u in ob.urls) == 1, ob.urls)
    check(f"final: {label} is missing with a plain notice", r["missing"] == [PAS["criteria_id"]]
          and "an outline too large to draw here" in r["notices"][0], r["notices"])
    ob2 = Opener(body=body)
    P.shapes([PAS], opener=ob2)
    check(f"final: {label} is cached", ob2.urls == [], ob2.urls)

# A city with no incorporated match and two census designated places is never guessed.
P.clear_cache()
ANSWERS[(28, "BASENAME='Twin' AND STATE='06'")] = []
ANSWERS[(30, "BASENAME='Twin' AND STATE='06'")] = [("0601", [square(-120, 36, 0.01)]), ("0602", [square(-121, 36, 0.01)])]
TWIN = row("1000005", "Twin", "City", "California")
r = P.shapes([TWIN], opener=Opener())
check("many: two census designated places of one name are missing", r["missing"] == [TWIN["criteria_id"]]
      and "more than one Census place" in r["notices"][0], r["notices"])

# Review R656-2: answers expire after CACHE_S; the key is the row as looked up.
P.clear_cache()
o8 = Opener()
P.shapes([BAB], opener=o8)
check("cache: an empty answer is cached as no match", any(k[0] == BAB["criteria_id"] for k in P._CACHE))
real = P.time.monotonic
try:
    P.time.monotonic = lambda: real() + P.CACHE_S + 1
    o9 = Opener()
    P.shapes([BAB], opener=o9)
    check("cache: a day later the place and the layer list are read again",
          sum(u.endswith("/query") for u in o9.urls) == 4 and sum(u.endswith("?f=json") for u in o9.urls) == 1, o9.urls)
finally:
    P.time.monotonic = real
o10 = Opener()
P.shapes([dict(BAB, name="Babylon Village")], opener=o10)
check("cache: a corrected name in a newer places file is looked up again", any(u.endswith("/query") for u in o10.urls), o10.urls)
P.clear_cache()
P.shapes([PAS], opener=Opener())
P._CACHE.clear()
check("layers: kept after a good read", bool(P._LAYER_IDS))
err(lambda: P.shapes([PAS], opener=Opener(codes=[503, 503])))
check("layers: a failed request reads the list again next time", not P._LAYER_IDS)

# Review R656-1: the caller's time left is the budget.
P.clear_cache()
check("budget: nothing left is unavailable before any request",
      err(lambda: P.shapes([PAS], opener=Opener(), budget=0))[0] == "unavailable")
o11 = Opener()
P.shapes([PAS], opener=o11, budget=3)
check("budget: a request never waits longer than the time left", max(o11.timeouts) <= 3, o11.timeouts)
P.clear_cache()
o6 = Opener(codes=[302])
check("failure: a redirect answer is unavailable", err(lambda: P.shapes([PAS], opener=o6))[0] == "unavailable")

# Drawing: places under the ZIP codes, or places alone.
P.clear_cache()
got = P.shapes([LA, PAS], opener=Opener())
zips = {"90012": [tuple(map(tuple, square(-118.24, 34.06, 0.01)))]}
d = M.draw(zips, places=got["shapes"], names=got["names"], width=640)
check("draw: places are drawn as outlines with their names", [p["id"] for p in d["places"]] == sorted(got["shapes"])
      and d["places"][0]["name"] == got["names"][sorted(got["shapes"])[0]], d["places"][:1])
check("draw: the ZIP is still drawn", [p["zip"] for p in d["paths"]] == ["90012"])
check("draw: the frame covers the county, not just the ZIP", d["height"] > 300, d["height"])
d2 = M.draw({}, places=got["shapes"], names=got["names"], width=390)
check("draw: an area of place lines alone draws", d2["paths"] == [] and len(d2["places"]) == 2 and d2["width"] == 390)
check("draw: nothing at all is refused", err(lambda: M.draw({}, places={}))[0] == "invalid_input")
d0 = M.draw(zips, width=640)
check("draw: a ZIP only map has an empty places list", d0["places"] == [])
s = M.svg(d, label="Map of the area")
root = ET.fromstring(s)
ns = "{http://www.w3.org/2000/svg}"
cls = [p.get("class") for p in root.iter(ns + "path")]
check("svg: place outlines come first, under the ZIP codes", cls[:2] == ["p", "p"] and cls[2] == "z", cls)
check("svg: each outline carries its name as a title", "Los Angeles County, California (county)" in s)
evil = dict(d, places=[{"id": "1", "name": "<script>alert(1)</script>'\"", "d": d["places"][0]["d"]}])
s2 = M.svg(evil)
check("svg: a name is never markup", "<script" not in s2 and "'\"" not in s2 and ET.fromstring(s2) is not None)
check("svg: a place path that is not numbers is refused",
      err(lambda: M.svg(dict(d, places=[{"id": "1", "name": "x", "d": "M0 0'/><script>"}])))[0] == "invalid_input")
check("svg: places that are not a list are refused", err(lambda: M.svg(dict(d, places="x")))[0] == "invalid_input")

# Round 657: a city with no exact match gets one second look by a close name.
def close_where(name, fips, extra=""):
    q = name.replace("'", "''")
    return (f"(((BASENAME LIKE '{q}-%' OR BASENAME LIKE '{q}/%') AND (NAME LIKE '%(balance)%' OR NAME LIKE '% urban county%'))"
            f" OR NAME='{q} city (balance)' OR BASENAME='{q} (balance)' OR BASENAME='Urban {q}'{extra}) AND STATE='{fips}'")


NASH = row("1025954", "Nashville", "City", "Tennessee")
STP = row("1020757", "Saint Paul", "City", "Minnesota")
HNL = row("1015116", "Honolulu", "City", "Hawaii")
DUP = row("1000006", "Dup", "City", "California")
ANSWERS[(28, close_where("Nashville", "47"))] = [("4752006", [square(-86.78, 36.16, 0.2)], "Nashville-Davidson metropolitan government (balance)")]
ANSWERS[(28, close_where("Saint Paul", "27", " OR BASENAME='St. Paul'"))] = [("2758000", [square(-93.09, 44.95, 0.08)], "St. Paul city")]
ANSWERS[(30, close_where("Honolulu", "15"))] = [("1571550", [square(-157.85, 21.3, 0.08)], "Urban Honolulu CDP")]
ANSWERS[(28, close_where("Dup", "06"))] = [("0601", [square(-120, 36, 0.01)], "Dup-A city"), ("0602", [square(-121, 36, 0.01)], "Dup-B city")]
P.clear_cache()
oc = Opener()
r = P.shapes([NASH, STP, HNL, DUP, LA], opener=oc)
check("close: a consolidated city's balance is drawn", NASH["criteria_id"] in r["shapes"], r["missing"])
check("close: Saint is looked up as St.", STP["criteria_id"] in r["shapes"], r["missing"])
check("close: Urban Honolulu, a census designated place, is drawn", HNL["criteria_id"] in r["shapes"], r["missing"])
check("close: two close matches are never guessed", r["missing"] == [DUP["criteria_id"]]
      and any("Dup, California (city) has more than one Census place" in n for n in r["notices"]), r["notices"])
n = " ".join(r["notices"])
check("close: the notice names the Census place drawn",
      "Nashville, Tennessee (city) is drawn as the Census place \u201cNashville-Davidson metropolitan government (balance)\u201d." in n
      and "St. Paul city" in n and "Urban Honolulu CDP" in n, n)
cf = [f for f in oc.forms if f and "LIKE" in f["where"][0]]
check("close: the second look asks for the Census name too", cf and all(f["outFields"] == ["GEOID,NAME"] for f in cf), cf[:1])
check("close: the exact look still asks for GEOID only",
      all(f["outFields"] == ["GEOID"] for f in oc.forms if f and "LIKE" not in f["where"][0]))
check("close: a county never gets a second look", not any("Los Angeles County" in f["where"][0] and "LIKE" in f["where"][0] for f in oc.forms if f))
check("close: the pattern carries no wildcard from the name", P.NAME_RE.fullmatch("50%_off") is None)
P.clear_cache()
oe = Opener()
evil = row("1000007", "A' OR '1'='1", "City", "California")
P.shapes([evil], opener=oe)
check("close: a name that fails the character check gets no look at all", [u for u in oe.urls if u.endswith("/query")] == [], oe.urls)
P.clear_cache()
cname = json.dumps({"features": [{"attributes": {"GEOID": "4752006", "NAME": "<b>x</b>"}, "geometry": {"rings": [square(0, 0, 1)]}}]}).encode()


class CloseOnly(Opener):
    def open(self, req, timeout=None):
        if req.data:
            self.forms.append(urllib.parse.parse_qs(req.data.decode("ascii")))
        if req.data and b"LIKE" in req.data:
            return Resp(cname)
        if req.data:
            return Resp(json.dumps({"features": []}).encode())
        return super().open(req, timeout)
r = P.shapes([NASH], opener=CloseOnly())
P.clear_cache()
oc2 = CloseOnly()
r2 = P.shapes([NASH], opener=oc2, budget=P.CLOSE_MIN_S - 1)
check("close: no second look without time to spare (review R657-3)", r2["missing"] == [NASH["criteria_id"]]
      and len([f for f in oc2.forms if f]) == 2 and not any("LIKE" in f["where"][0] for f in oc2.forms if f), oc2.forms)
check("close: out of time says so and is never cached", "not been found in time" in r2["notices"][0]
      and all(k[0] != NASH["criteria_id"] for k in P._CACHE), (r2["notices"], list(P._CACHE)))
check("close: a plain X- prefix alone never counts (review R657-1)",
      "NAME LIKE '%(balance)%'" in P._close_where(NASH) and "BASENAME LIKE 'Nashville/%') AND" in P._close_where(NASH))
P.clear_cache()
check("close: an odd Census name is cleaned in the notice", "<b>" not in r["notices"][0] and "bx/b" in r["notices"][0], r["notices"])

# Round 684: peek, shapes' answer from the cache alone, never a request.
_real_open = P._open
_asked = []


def _no_open(*a, **k):
    _asked.append(a)
    raise AssertionError("peek made a request")


P.clear_cache()
P._open = _no_open
check("peek: nothing cached is None, with no request", P.peek([LA, PAS]) is None and _asked == [], _asked)
check("peek: a type the map does not draw needs no request, as shapes finds it",
      P.peek([CD]) == {"shapes": {}, "names": {}, "missing": [CD["criteria_id"]],
                       "notices": [P._places.label(CD) + " is not drawn: the map draws states, counties and cities."],
                       "source": P.SOURCE} and _asked == [], P.peek([CD]))
P._open = _real_open
_full = P.shapes([LA, PAS, CD, SPR], opener=Opener())
P._open = _no_open
check("peek: every row cached gives shapes' answer exactly", P.peek([LA, PAS, CD, SPR]) == _full and _asked == [],
      P.peek([LA, PAS, CD, SPR]))
check("peek: one row not cached yet is None", P.peek([LA, ELA]) is None and _asked == [])
check("peek: the opener and budget are taken and never used",
      P.peek([LA], opener=Opener(raise_=OSError("x")), budget=0) == P.peek([LA]) and P.peek([LA]) is not None and _asked == [])
with P._LOCK:
    for k in list(P._CACHE):
        if k[0] == LA["criteria_id"]:
            P._CACHE[k] = (P._CACHE[k][0] - P.CACHE_S, P._CACHE[k][1])
check("peek: an answer older than CACHE_S is not fresh, so None", P.peek([LA]) is None and P.peek([PAS]) is not None)
check("peek: a corrected name in a newer places file is not the cached row",
      P.peek([dict(PAS, name="Pasadena City")]) is None and _asked == [])
check("peek: bad input raises the same error as shapes", err(lambda: P.peek([{"name": "x"}])) == err(lambda: P.shapes([{"name": "x"}]))
      and err(lambda: P.peek("x"))[0] == "invalid_input"
      and err(lambda: P.peek([row(str(i), "x", "City", "California") for i in range(P.MAX_PLACES + 1)]))[0] == "invalid_input")
P._open = _real_open
P.clear_cache()

print()
print("ALL GREEN" if not fails else f"{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
