"""Area picker checks. Run: python3 tests/check_geo.py
Builds a small city file with tools/build_geo.py from made up downloads in
the two public formats (criteria ids 9000001 and up are fixture ids, not
Google's), then checks the loader, the radius rule and the package geo block.
A real city file in data/geo/ is checked when present and skipped cleanly
when not. No network."""
import csv, io, json, math, os, subprocess, sys, tempfile

# Round 622: every temporary folder this file makes lives under one folder of
# its own, removed when the file exits, so a run leaves nothing behind.
import atexit as _atexit, shutil as _shutil  # noqa: E401,E402
tempfile.tempdir = tempfile.mkdtemp(prefix="lms-check-")
_atexit.register(_shutil.rmtree, tempfile.tempdir, True)
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import geo  # noqa: E402
import build_geo  # noqa: E402
import forecast  # noqa: E402
import push  # noqa: E402

fails, skipped = [], []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

def raises(fn, exc=geo.GeoError):
    try:
        fn()
    except exc:
        return True
    return False

# name, state, census name, lat, lng (Census style internal points, rounded)
PLACES = [
    ("Los Angeles", "California", "Los Angeles city", 34.0194, -118.4108),
    ("Glendale", "California", "Glendale city", 34.1814, -118.2458),
    ("Pasadena", "California", "Pasadena city", 34.1597, -118.1390),
    ("Burbank", "California", "Burbank city", 34.1890, -118.3249),
    ("Santa Monica", "California", "Santa Monica city", 34.0232, -118.4813),
    ("Long Beach", "California", "Long Beach city", 33.8092, -118.1553),
    ("Torrance", "California", "Torrance city", 33.8350, -118.3414),
    ("Altadena", "California", "Altadena CDP", 34.1928, -118.1346),
    ("Malibu", "California", "Malibu city", 34.0369, -118.7781),
    ("Irvine", "California", "Irvine city", 33.6772, -117.7738),
    ("Riverside", "California", "Riverside city", 33.9381, -117.3932),
    ("San Diego", "California", "San Diego city", 32.8153, -117.1350),
    ("Glendale", "Arizona", "Glendale city", 33.5331, -112.1899),
]
tmp = tempfile.mkdtemp()
gt = os.path.join(tmp, "geotargets.csv")
with open(gt, "w", newline="", encoding="utf-8") as fh:
    w = csv.writer(fh)
    w.writerow(["Criteria ID", "Name", "Canonical Name", "Parent ID", "Country Code", "Target Type", "Status"])
    for i, (n, st, *_r) in enumerate(PLACES, 9000001):
        w.writerow([i, n, f"{n},{st},United States", 21137, "US", "City", "Active"])
    w.writerow([9000100, "Nowhere Town", "Nowhere Town,California,United States", 21137, "US", "City", "Active"])
    w.writerow([9000101, "Old City", "Old City,California,United States", 21137, "US", "City", "Removal Planned"])
    w.writerow([9000102, "California", "California,United States", 2840, "US", "State", "Active"])
    w.writerow([9000103, "Toronto", "Toronto,Ontario,Canada", 2124, "CA", "City", "Active"])
gz = os.path.join(tmp, "places.txt")
with open(gz, "w", encoding="latin-1") as fh:
    fh.write("USPS\tGEOID\tANSICODE\tNAME\tLSAD\tFUNCSTAT\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI\tINTPTLAT\tINTPTLONG         \n")
    for n, st, cen, lat, lng in PLACES:
        fh.write(f"{build_geo.STATES[st]}\t0\t0\t{cen}\t25\tA\t0\t0\t0\t0\t{lat}\t{lng}\n")
    fh.write("CA\t0\t0\tPasadena CDP\t57\tS\t0\t0\t0\t0\t10.0\t10.0\n")   # the incorporated city must win
out = os.path.join(tmp, "geo")
buf = io.StringIO()
with redirect_stdout(buf):
    build_geo.main([gt, gz, "--out", out, "--date", "2026-10-13"])
check("build_geo reports matches and misses", "13 cities with a center, 1 active US cities had no Census match" in buf.getvalue(), buf.getvalue())
built = os.path.join(out, "cities_us_2026-10-13.csv")
check("build_geo writes the dated file", os.path.isfile(built))
cities = geo.load(out)
check("loads the folder", len(cities) == 13, len(cities))
check("state, removed, other country rows are left out", cities.get(9000101) is None and cities.get(9000102) is None and cities.get(9000103) is None)
pas = cities.get(9000003)
check("an incorporated city beats a CDP of the same name", pas and abs(pas["lat"] - 34.1597) < 1e-6, pas)
check("same name in two states keeps both", cities.get(9000002)["state"] == "CA" and cities.get(9000013)["state"] == "AZ")
check("search by name start", [r["name"] for r in cities.search("glen")] == ["Glendale", "Glendale"])
check("search by state in the canonical name", len(cities.search("arizona")) == 1)
check("search on nothing", cities.search("  ") == [])

# review R322-2: long Census names Google shortens, and names two places share
REAL = [("Ventura", "California", "Ventura (San Buenaventura) city"), ("Boise", "Idaho", "Boise City city"),
        ("Nashville", "Tennessee", "Nashville-Davidson metropolitan government (balance)"),
        ("Honolulu", "Hawaii", "Urban Honolulu CDP"), ("Louisville", "Kentucky", "Louisville/Jefferson County metro government (balance)"),
        ("Indianapolis", "Indiana", "Indianapolis city (balance)"), ("Lexington", "Kentucky", "Lexington-Fayette urban county"),
        ("Augusta", "Georgia", "Augusta-Richmond County consolidated government (balance)"),
        ("Athens", "Georgia", "Athens-Clarke County unified government (balance)"), ("St. Louis", "Missouri", "St. Louis city"),
        ("Saint Paul", "Minnesota", "St. Paul city"), ("Winston-Salem", "North Carolina", "Winston-Salem city"),
        ("Oak Grove", "California", "Oak Grove CDP")]
gt2, gz2 = os.path.join(tmp, "gt2.csv"), os.path.join(tmp, "gz2.txt")
with open(gt2, "w", newline="", encoding="utf-8") as fh:
    w = csv.writer(fh)
    w.writerow(["Criteria ID", "Name", "Canonical Name", "Parent ID", "Country Code", "Target Type", "Status"])
    for i, (n, st, _c) in enumerate(REAL, 9100001):
        w.writerow([i, n, f"{n},{st},United States", 0, "US", "City", "Active"])
with open(gz2, "w", encoding="latin-1") as fh:
    fh.write("USPS\tGEOID\tNAME\tINTPTLAT\tINTPTLONG\n")
    for k, (n, st, cen) in enumerate(REAL):
        fh.write(f"{build_geo.STATES[st]}\t0\t{cen}\t{30 + k / 10}\t{-90 - k / 10}\n")
    fh.write("CA\t0\tOak Grove CDP\t1.0\t1.0\n")   # a second Oak Grove CDP in the same state
out2 = os.path.join(tmp, "geo2")
buf = io.StringIO()
with redirect_stdout(buf):
    build_geo.main([gt2, gz2, "--out", out2, "--date", "2026-10-13"])
got = {r["name"] for r in geo.load(out2).rows}
check("R322-2 consolidated, balance, urban and parenthesized Census names match",
      got == {n for n, _s, _c in REAL} - {"Oak Grove"}, sorted({n for n, _s, _c in REAL} - got))
check("R322-3 a name two places share at the same rank is left out and counted",
      "Oak Grove" not in got and "1 Census names shared by two places were left out" in buf.getvalue(), buf.getvalue())

# distance
d = geo.miles_between((34.0522, -118.2437), (32.7157, -117.1611))
check("Los Angeles to San Diego is about 111 miles", 110 < d < 113, d)
check("distance to itself is 0", geo.miles_between((34, -118), (34, -118)) == 0)

# the radius rule
CENTER = (34.060734, -118.239740)   # 90012, the Ford fixture's center
inside = geo.cities_within(cities, CENTER, 20)
names = [r["name"] for r in inside]
expect = {n for n, st, _c, lat, lng in PLACES if geo.miles_between(CENTER, (lat, lng)) <= 20}
check("20 miles around 90012 keeps the cities whose center is inside", set(names) == expect and len(names) == 8, names)
check("Malibu, Irvine, Riverside, San Diego and Glendale AZ are outside",
      not {"Malibu", "Irvine", "Riverside", "San Diego"} & set(names) and 9000013 not in [r["criteria_id"] for r in inside])
check("nearest first with miles", [r["miles"] for r in inside] == sorted(r["miles"] for r in inside) and inside[0]["miles"] < 10)
check("km radius", len(geo.cities_within(cities, CENTER, 32.18688, unit="km")) == 8)
edge = geo.miles_between(CENTER, (34.0194, -118.4108))
check("a city exactly on the edge counts", any(r["name"] == "Los Angeles" for r in geo.cities_within(cities, CENTER, edge)))
for bad in ((CENTER, 0), (CENTER, -1), (CENTER, 501), (CENTER, float("nan")), (CENTER, "abc"), ((91, 0), 5),
            ((0, 181), 5), (("x", 1), 5), ((), 5), (CENTER, float("inf"))):
    check(f"area {bad} is refused", raises(lambda b=bad: geo.cities_within(cities, b[0], b[1])))
check("an unknown unit is refused", raises(lambda: geo.cities_within(cities, CENTER, 5, unit="ft")))
old = geo.MAX_LOCATIONS
geo.MAX_LOCATIONS = 3
check("more cities than the limit is refused, never cut", raises(lambda: geo.cities_within(cities, CENTER, 20)))
geo.MAX_LOCATIONS = old

# the package geo block works with the forecast and the push
with open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8") as fh:
    pkg = json.load(fh)
g = geo.package_geo(cities, CENTER, 20, label="20 miles around 90012 (Downtown Los Angeles)")
check("package geo keeps center and radius", g["center"] == list(CENTER) and g["radius_mi"] == 20.0)
check("package geo lists the location ids and cities", len(g["location_ids"]) == 8 and g["cities"][0]["id"] == g["location_ids"][0])
pkg2 = dict(pkg, geo=g)
f = forecast.plan(pkg2)
check("the forecast is unchanged by the city list", json.dumps(f["tiers"], sort_keys=True, default=str) == json.dumps(forecast.plan(pkg)["tiers"], sort_keys=True, default=str))
res = push.build_operations(pkg2, 5000, "123-456-7890")
check("the push still sends one proximity target by default", res["summary"]["counts"]["location_criteria"] == 1)
g_list = {k: v for k, v in g.items() if k not in ("center", "radius_mi")}
res2 = push.build_operations(dict(pkg, geo=g_list), 5000, "123-456-7890")
check("a city list push sends one location per city", res2["summary"]["counts"]["location_criteria"] == 8, res2["summary"])
check("the city list push has no blocking finding",
      not [x for x in push.preflight(dict(pkg, geo=g_list), res2) if x["level"] == "block"])

# loader refusals
def bad_file(text):
    p = os.path.join(tempfile.mkdtemp(), "cities_us_2026-10-13.csv")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(text)
    return raises(lambda: geo.load(p))
H = "criteria_id,name,canonical_name,state,lat,lng\n"
check("wrong columns are refused", bad_file("id,name\n1,x\n"))
check("a non digit id is refused", bad_file(H + "abc,X,X,CA,34,-118\n"))
check("R322-7 a full width digit id is refused", bad_file(H + "\uff11\uff12,X,X,CA,34,-118\n"))
check("R322-7 a field too large for csv is a GeoError", bad_file(H + "1,X," + "y" * 200000 + ",CA,34,-118\n"))
p_bad = os.path.join(tempfile.mkdtemp(), "cities_us_2026-10-13.csv")
with open(p_bad, "wb") as fh:
    fh.write(H.encode() + b"1,\xff\xfe,X,CA,34,-118\n")
check("R322-7 bad UTF-8 is a GeoError", raises(lambda: geo.load(p_bad)))
check("R322-6 801 km is refused like the push", raises(lambda: geo.cities_within(cities, CENTER, 801, unit="km")))
check("R322-6 800 km is allowed", isinstance(geo.cities_within(cities, CENTER, 800, unit="km"), list))
check("a repeated id is refused", bad_file(H + "1,X,X,CA,34,-118\n1,Y,Y,CA,34,-118\n"))
check("a latitude out of range is refused", bad_file(H + "1,X,X,CA,95,-118\n"))
check("a text longitude is refused", bad_file(H + "1,X,X,CA,34,west\n"))
check("an empty name is refused", bad_file(H + "1,,X,CA,34,-118\n"))
check("no file yet gives None", geo.load(tempfile.mkdtemp()) is None)
os.environ[geo.ENV_SOURCE] = "/nonexistent/cities.csv"
check("a configured file that is missing is an error", raises(lambda: geo.load()))
del os.environ[geo.ENV_SOURCE]
os.environ[geo.ENV_SOURCE] = out
check("config override from the environment", len(geo.load()) == 13)
del os.environ[geo.ENV_SOURCE]
os.utime(built, (4e9, 4e9))
older = os.path.join(out, "cities_us_2026-01-01.csv")
with open(older, "w") as fh:
    fh.write(H + "1,Old,Old,CA,34,-118\n")
os.utime(older, (5e9, 5e9))
check("newest is the date in the name", geo.resolve_source(out) == built)

# the real city file, when present
real = geo.load()
if real is None:
    print("SKIP real city file check (none in data/geo yet)")
    skipped.append("real city file")
else:
    la = geo.cities_within(real, CENTER, 20)
    print(f"real city file {real.label}: {len(real):,} cities, {len(la)} within 20 miles of 90012 (Matchcraft: 94)")
    check("the real file gives a city list around 90012", len(la) > 0)

src = open(os.path.join(ROOT, "geo.py"), encoding="utf-8").read() + open(os.path.join(ROOT, "tools", "build_geo.py"), encoding="utf-8").read()
check("no em dash in geo.py or build_geo.py", "—" not in src)

tail = f" ({len(skipped)} skipped: no real city file yet)" if skipped else ""
print(("\nALL GREEN" + tail) if not fails else f"\n{len(fails)} FAILED: {', '.join(fails)}")
sys.exit(1 if fails else 0)
