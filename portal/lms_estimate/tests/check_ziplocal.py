"""ZIP radius from the ZIP reference file (round 620). Run: python3 tests/check_ziplocal.py
No network: a made up reference file, fake Census services and a fake opener.
The checks on the real file (data/zip/zip_reference_<date>.json) skip when it
is not there. Parity with Entravision's own server/zip-radius.js was checked
with node on Oct 29 2026 (HANDOFF.md section 7.10); these checks hold the
same rules to the code."""
import email.message
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.pop("LMS_ZIP_REFERENCE", None)   # a developer's shell setting never turns this red
import ziplocal as L  # noqa: E402
import zipradius as Z  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)


def raises(fn, code=None, exc=Z.ZipRadiusError):
    try:
        fn()
    except exc as e:
        return code is None or getattr(e, "code", None) == code
    except Exception:  # noqa: BLE001
        return False
    return False


FIELDS = ["zip", "lat", "lng", "zcta", "type", "parent", "state", "county", "dma"]
# A small made up town at (40, -100): one degree of latitude is about 69.1 miles.
ROWS = [
    ["10001", 40.0, -100.0, 1, "boundary", "10001", "Nebraska", "Lincoln County", "North Platte, NE"],
    ["10002", 40.05, -100.0, 1, "boundary", "10002", "Nebraska", "Lincoln County", "North Platte, NE"],   # 3.45 mi
    ["10003", 40.2, -100.0, 1, "", "", "", "", ""],                                                     # 13.8 mi, no XREF row
    ["10004", 40.0, -100.0 + 0.0001, 1, "boundary", "10004", "Nebraska", "Lincoln County", "North Platte, NE"],
    ["10005", 40.03, -100.0, 0, "boundary", "10005", "Nebraska", "Lincoln County", "North Platte, NE"],   # vendor only, 2.07 mi
    ["10006", 40.6, -100.0, 0, "boundary", "10006", "Nebraska", "Lincoln County", "North Platte, NE"],    # vendor only, 41 mi
    ["10007", 40.02, -100.0, 0, "point", "10001", "Nebraska", "Lincoln County", "North Platte, NE"],      # PO box inside
    ["10008", 40.9, -100.0, 0, "point", "10002", "Nebraska", "Lincoln County", "North Platte, NE"],       # PO box far, parent inside
    ["10009", 41.5, -100.0, 0, "point", "10003", "Nebraska", "Lincoln County", "North Platte, NE"],       # parent 10003 outside 5 mi
    ["00901", 18.46, -66.1, 1, "", "", "", "", ""],
    ["10010", 40.01, -100.0, 0, "", "", "Nebraska", "", ""],          # no ZCTA and no type: never matched (the service's type checks)
    ["10012", 40.01, -100.0, True, "boundary", "10012", "Nebraska", "", ""],   # true is not 1: a vendor ZIP, as in the service
    ["10000", 40.0, -100.0 + 0.0001, 1, "boundary", "10000", "Nebraska", "Lincoln County", "North Platte, NE"],   # 10004's point, listed last
]


def ref_doc(rows=None, **over):
    d = {"generatedAt": "2026-10-16T15:45:15.828Z", "fields": FIELDS, "rows": rows if rows is not None else ROWS}
    d.update(over)
    return d


tmp = tempfile.mkdtemp()
try:
    path = os.path.join(tmp, "zip_reference_2026-10-16.json")
    with open(path, "w") as fh:
        json.dump(ref_doc(), fh)
    with open(os.path.join(tmp, "zip_reference_2025-01-01.json"), "w") as fh:
        fh.write("not json")
    with open(os.path.join(tmp, "zip-reference.json"), "w") as fh:
        json.dump(ref_doc(), fh)
    # ------------------------------------------------ the file
    check("the newest dated file in a folder is read", L.resolve_source(tmp) == path, L.resolve_source(tmp))
    check("only zip_reference_<date>.json names count", [os.path.basename(p) for _d, p in L.reference_files(tmp)]
          == ["zip_reference_2026-10-16.json", "zip_reference_2025-01-01.json"])
    check("a file named directly must follow the name", L.resolve_source(os.path.join(tmp, "zip-reference.json")) is None)
    check("a name with a line break is no match", L.FILE_RE.match("zip_reference_2026-10-16.json\n") is None)
    check("a file named directly that follows the name is read", L.resolve_source(path) == path)
    empty = tempfile.mkdtemp()
    check("no file: not available", L.available(empty) is False)
    check("a file: available", L.available(tmp) is True)
    check("no file: not_configured", raises(lambda: L.lookup("10001", 5, "centroid", source=empty), "not_configured"))
    os.environ[L.ENV_SOURCE] = empty
    check("LMS_ZIP_REFERENCE points elsewhere", L.available() is False)
    os.environ.pop(L.ENV_SOURCE)
    bad = tempfile.mkdtemp()
    with open(os.path.join(bad, "zip_reference_2026-10-16.json"), "w") as fh:
        fh.write("{nope")
    check("an unreadable file is unavailable, never a traceback", raises(lambda: L.load(bad), "unavailable"))
    shutil.rmtree(bad)
    shutil.rmtree(empty)
    for name, doc in (("no fields", {"rows": []}), ("a missing field", ref_doc(fields=FIELDS[:-1])),
                      ("a bad ZIP", ref_doc([["1001", 40, -100, 1, "", "", "", "", ""]])),
                      ("a point out of range", ref_doc([["10001", 91, -100, 1, "", "", "", "", ""]])),
                      ("a point that is not a number", ref_doc([["10001", "40", -100, 1, "", "", "", "", ""]])),
                      ("a true for a number", ref_doc([["10001", True, -100, 1, "", "", "", "", ""]])),
                      ("a short row", ref_doc([["10001", 40, -100]])),
                      ("a ZIP twice", ref_doc([ROWS[0], ROWS[0]])),
                      ("no rows", ref_doc([]))):
        check(f"parse refuses {name}", raises(lambda d=doc: L.parse(d), exc=ValueError))
    old = L.MAX_ROWS
    L.MAX_ROWS = 3
    check("parse refuses more rows than the cap", raises(lambda: L.parse(ref_doc()), exc=ValueError))
    L.MAX_ROWS = old
    ref = L.load(tmp)
    check("the file's version is its generatedAt", ref["version"] == "2026-10-16T15:45:15.828Z", ref["version"])
    check("the load is cached", L.load(tmp) is ref)
    st = os.stat(path)
    with open(path, "w") as fh:
        json.dump(ref_doc(generatedAt="2026-10-16T15:45:15.829Z"), fh)   # the same size, a new time
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    check("a changed file is read again", L.load(tmp)["version"] == "2026-10-16T15:45:15.829Z")
    with open(path, "w") as fh:
        json.dump(ref_doc(), fh)
    ref = L.load(tmp)
    check("a parent that is not a ZIP is dropped", L.parse(ref_doc([["10001", 40, -100, 0, "point", "x", "", "", ""]]))
          ["records"][0]["parent"] is None)

    # ------------------------------------------------ matching
    def zips(r):
        return [z["zip"] for z in r["zips"]]

    r = L.lookup("10001", 5, "centroid", source=tmp)
    check("centroid: ZCTAs inside, then vendor delivery ZIPs, nearest first, ties by ZIP",
          zips(r) == ["10001", "10000", "10004", "10012", "10005", "10002"], zips(r))
    check("centroid: the ZIP center needs no network", r["location"] == {"lat": 40.0, "lng": -100.0,
          "matched_address": "ZIP 10001", "geocoder": "zip-center"}, r["location"])
    check("a ZIP+4 starts from its ZIP", zips(L.lookup("10001-1234", 5, "centroid", source=tmp)) == zips(r))
    check("PO boxes stay out unless asked", "10007" not in zips(r))
    rp = L.lookup("10001", 5, "centroid", include_point_zips=True, source=tmp)
    check("with PO boxes: inside by point, or by a parent that matched",
          zips(rp) == ["10001", "10000", "10004", "10012", "10007", "10005", "10002", "10008"], zips(rp))
    by = {z["zip"]: z for z in rp["zips"]}
    check("a parent match is marked parent-zip and not in the radius",
          by["10008"]["matched_by"] == "parent-zip" and by["10008"]["centroid_in_radius"] is False, by["10008"])
    check("a PO box whose parent is outside stays out", "10009" not in by)
    check("a PO box is po-box-or-unique from the vendor file",
          by["10007"]["zip_type"] == "po-box-or-unique" and by["10007"]["source"] == "vendor-xref")
    check("a ZCTA is census-zcta and standard", by["10001"]["source"] == "census-zcta" and by["10001"]["zip_type"] == "standard")
    check("a vendor delivery ZIP is matched by its reference point", by["10005"]["matched_by"] == "reference-point")
    check("a row with no ZCTA and no type is never matched", "10010" not in by)
    check("a zcta of true is not 1: matched as a vendor ZIP", by["10012"]["source"] == "vendor-xref"
          and by["10012"]["matched_by"] == "reference-point", by["10012"])
    check("two ZIPs at the same point are in ZIP order, whatever the file's order", zips(r).index("10000") < zips(r).index("10004"))
    sentinel = []
    real_round = L._js_round2
    L._js_round2 = lambda x: sentinel.append(x) or real_round(x)
    L.match(ref, 40.0, -100.0, 5, "centroid")
    L._js_round2 = real_round
    check("every distance goes through the service's rounding", len(sentinel) == 6, len(sentinel))
    check("the service's rounding is half up, not Python's half even", L._js_round2(0.125) == 0.13 and L._js_round2(2.675 + 1e-9) == 2.68)
    check("state is the USPS code, county and DMA from the file",
          (by["10001"]["state"], by["10001"]["county"], by["10001"]["dma"]) == ("NE", "Lincoln County", "North Platte, NE"))
    check("a ZIP the vendor file does not list has no state, county or DMA",
          [L.lookup("10003", 0.5, "centroid", source=tmp)["zips"][0][k] for k in ("state", "county", "dma")] == [None] * 3)
    check("distance is rounded half up to the cent", L._js_round2(1.005 + 1e-12) == 1.01 and L._js_round2(3.444) == 3.44)
    check("the count matches the list", rp["count"] == len(rp["zips"]))
    check("data_version is the file's", r["data_version"] == ref["version"])
    check("the shape is the zipradius contract", set(r) == {"location", "method_applied", "count", "zips", "notices", "data_version"}
          and set(r["zips"][0]) >= {"zip", "distance_mi", "centroid_in_radius", "county", "state", "dma", "source", "zip_type"})
    edge = L.miles(40, -100, 40.05, -100)
    check("a radius edge counts as inside", "10002" in [z["zip"] for z in L.match(ref, 40.0, -100.0, edge, "centroid")[1]])
    check("just short of the edge it is out", "10002" not in [z["zip"] for z in L.match(ref, 40.0, -100.0, edge - 1e-9, "centroid")[1]])

    seen = []
    def tiger(lat, lng, radius):
        seen.append((lat, lng, radius))
        return {"10003", "99999"}
    rb = L.lookup("10001", 5, "boundary", source=tmp, boundary=tiger)
    check("boundary: the ZCTAs TIGERweb names, then vendor delivery ZIPs", zips(rb) == ["10012", "10005", "10003"], zips(rb))
    check("boundary: an id the file lacks is left out", "99999" not in zips(rb))
    check("boundary: a ZCTA that only touches is outside by its point", {z["zip"]: z for z in rb["zips"]}["10003"]
          ["centroid_in_radius"] is False)
    check("boundary: TIGERweb is asked once with the center and radius", seen == [(40.0, -100.0, 5.0)], seen)
    check("boundary applied with no notice", rb["method_applied"] == "boundary" and rb["notices"] == [])
    for err in (OSError("down"), ValueError("cut"), urllib.error.URLError("x"), http.client.IncompleteRead(b"x"),
                RecursionError("deep")):
        def down(lat, lng, radius, err=err):
            raise err
        rd = L.lookup("10001", 5, "boundary", source=tmp, boundary=down)
        check(f"boundary down ({type(err).__name__}): centroid with the service's notice",
              rd["method_applied"] == "centroid" and rd["notices"] == [L.BOUNDARY_DOWN] and zips(rd) == zips(r))

    # ------------------------------------------------ centers and inputs
    check("a point is used as given", L.lookup((40.0, -100.0), 5, "centroid", source=tmp)["location"]["geocoder"] is None)
    check("an unknown ZIP is not_found", raises(lambda: L.lookup("99999", 5, "centroid", source=tmp), "not_found"))
    asked = []
    def geo(text):
        asked.append(text)
        return (40.0, -100.0, "1 MAIN ST, TOWN, NE, 10001")
    ra = L.lookup("1 Main St, Town, NE", 5, "centroid", source=tmp, geocoder=geo)
    check("an address is placed by the geocoder", ra["location"]["geocoder"] == "census"
          and ra["location"]["matched_address"] == "1 MAIN ST, TOWN, NE, 10001" and asked == ["1 Main St, Town, NE"])
    check("an address the geocoder cannot place is not_found",
          raises(lambda: L.lookup("1 Nowhere Rd, Nowhere", 5, "centroid", source=tmp, geocoder=lambda t: None), "not_found"))
    for bad_in in ((("10001", 0, "centroid")), ("10001", 100.5, "centroid"), ("10001", 5, "square"),
                   ("10001", "five", "centroid"), ("abc", 5, "centroid"), ((91, 0), 5, "centroid"), (None, 5, "centroid")):
        check(f"refused before anything is read: {bad_in!r}",
              raises(lambda b=bad_in: L.lookup(*b, source=tmp, geocoder=geo, boundary=tiger), "invalid_input"))

    # ------------------------------------------------ the public Census services, through a fake opener
    class Resp(io.BytesIO):
        def __init__(self, body, status=200):
            super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
            self.status = status
        def __enter__(self):
            return self
        def __exit__(self, *a):
            self.close()

    class Opener:
        def __init__(self, answer):
            self.answer, self.urls = answer, []
        def open(self, req, timeout=None):
            self.urls.append((req.full_url, timeout))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    def http_error(code):
        return urllib.error.HTTPError("https://x", code, "x", email.message.Message(), io.BytesIO(b""))

    good = {"result": {"addressMatches": [{"matchedAddress": "500 S GRAND CENTRAL PKWY, LAS VEGAS, NV, 89106",
                                           "coordinates": {"x": -115.155267928665, "y": 36.166599082762}}]}}
    o = Opener(Resp(good))
    got = L.census_geocode("500 S Grand Central Pkwy, Las Vegas, NV 89106", opener=o)
    check("geocoder: the first match's point and address", got == (36.166599082762, -115.155267928665,
          "500 S GRAND CENTRAL PKWY, LAS VEGAS, NV, 89106"), got)
    check("geocoder: the Census address, the current benchmark, a 10 second wait",
          o.urls[0][0].startswith(L.GEOCODER_URL + "?") and "benchmark=Public_AR_Current" in o.urls[0][0] and o.urls[0][1] == 10)
    check("geocoder: no match is None", L.census_geocode("x y z w v", opener=Opener(Resp({"result": {"addressMatches": []}}))) is None)
    check("geocoder: a 400 is None (text it cannot parse)", L.census_geocode("x y z w v", opener=Opener(http_error(400))) is None)
    for name, ans in (("a cut reply", http.client.IncompleteRead(b"x")), ("deep JSON", Resp(b"[" * 200000)),
                      ("a 500", http_error(500)), ("no answer", urllib.error.URLError("x")), ("a timeout", TimeoutError()),
                      ("odd JSON", Resp({"result": {}})), ("not JSON", Resp(b"<html>")),
                      ("a point out of range", Resp({"result": {"addressMatches": [{"coordinates": {"x": 0, "y": 99}}]}}))):
        check(f"geocoder: {name} is unavailable", raises(lambda a=ans: L.census_geocode("x y z w v", opener=Opener(a)), "unavailable"))
    feats = {"features": [{"attributes": {"GEOID": "89106"}}, {"attributes": {"GEOID": 89101}}, {"bad": 1}]}
    o = Opener(Resp(feats))
    check("TIGERweb: every GEOID it names", L.tiger_boundary(36.16, -115.15, 5, opener=o) == {"89106", "89101"})
    u = o.urls[0][0]
    check("TIGERweb: the ZCTA layer, a point and statute miles, no shapes, 15 seconds",
          u.startswith(L.TIGER_URL + "?") and "esriSRUnit_StatuteMile" in u and "returnGeometry=false" in u
          and "geometry=-115.15%2C36.16" in u and o.urls[0][1] == 15, u)
    for name, ans in (("a cut answer", Resp({"features": [], "exceededTransferLimit": True})),
                      ("a status other than 200", Resp({"features": []}, status=204)),
                      ("a reply over the cap", Resp(b'{"features": []' + b" " * L.MAX_REPLY + b"}")),
                      ("an error", Resp({"error": {"code": 500}})), ("no features", Resp({}))):
        check(f"TIGERweb: {name} raises", raises(lambda a=ans: L.tiger_boundary(1, 1, 1, opener=Opener(a)), exc=ValueError))
    built = []
    real_build = urllib.request.build_opener
    urllib.request.build_opener = lambda *h: built.append(h) or Opener(Resp({"features": []}))
    try:
        L.tiger_boundary(1, 1, 1)
    finally:
        urllib.request.build_opener = real_build
    check("the default opener refuses redirects", built == [(L._NoRedirect,)], built)
    check("a redirect is refused", raises(lambda: L._NoRedirect().redirect_request(None, None, 302, "", {}, "https://elsewhere"),
                                          exc=urllib.error.URLError))
    src = open(os.path.join(ROOT, "ziplocal.py"), encoding="utf-8").read()
    hosts = sorted(set(__import__("re").findall(r"https://([a-z0-9.-]+)", src)))
    check("the module calls only the two public Census hosts", hosts == ["geocoding.geo.census.gov", "tigerweb.geo.census.gov"], hosts)
    check("no key is read or sent", "X-API-Key" not in src and "ZIP_API_KEY" not in src)

    # ------------------------------------------------ state codes, here and in the service client
    check("state_code: names, codes, unknowns",
          [Z.state_code(v) for v in ("Nevada", "District of Columbia", "nv", "Puerto Rico", "Nevadaa", "", None, 5)]
          == ["NV", "DC", "NV", "PR", None, None, None, None])
    doc = {"location": {"lat": 1, "lng": 1}, "zips": [{"zip": "89106", "state": "Nevada"}, {"zip": "89101", "state": "NV"}]}
    check("the service client keeps a full state name as its code (was cut to 'Ne')",
          [z["state"] for z in Z.parse(doc)["zips"]] == ["NV", "NV"])
finally:
    shutil.rmtree(tmp, ignore_errors=True)
    L.clear_cache()

# ------------------------------------------------ the real file, when it is there
real = L.resolve_source(L.DEFAULT_DIR)
if real is None:
    print("SKIP the real ZIP reference file is not in data/zip yet")
else:
    ref = L.load(real)
    check("the real file loads every row", len(ref["records"]) >= 40_000, len(ref["records"]))
    check("the real file's states all map to a code", all(r["state"] is None or Z.state_code(r["state"]) for r in ref["records"]))
    r = L.lookup("90012", 20, "centroid")
    check("90012 at 20 miles, centroid: 235 ZIPs, the owner's live count of Oct 26 2026", r["count"] == 235, r["count"])
    check("90012 is first and in Los Angeles, CA", r["zips"][0]["zip"] == "90012" and r["zips"][0]["state"] == "CA"
          and r["zips"][0]["dma"] == "Los Angeles, CA", r["zips"][0])
    L.clear_cache()

print("ALL GREEN" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
