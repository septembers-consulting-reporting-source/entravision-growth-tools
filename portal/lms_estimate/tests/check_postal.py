"""Postal code id checks (round 574). Run: python3 tests/check_postal.py
postal.py reads Google location ids for ZIP codes from data/geo/postal_<cc>_<date>.csv
(built by tools/build_postal.py from Google's public geo targets list). Fixture
ids are made up. No network."""
import csv
import io
import os
import sys
import tempfile

# Round 622: every temporary folder this file makes lives under one folder of
# its own, removed when the file exits, so a run leaves nothing behind.
import atexit as _atexit, shutil as _shutil  # noqa: E401,E402
tempfile.tempdir = tempfile.mkdtemp(prefix="lms-check-")
_atexit.register(_shutil.rmtree, tempfile.tempdir, True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tools")]
import postal as P  # noqa: E402
import push as PU  # noqa: E402
import zipradius as Z  # noqa: E402
import build_postal as B  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)


def folder(files):
    d = tempfile.mkdtemp()
    for name, text in files.items():
        with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
            fh.write(text)
    return d


os.environ.pop(P.ENV_SOURCE, None)
GOOD = "zip,criteria_id\n90012,9031942\n90013,9031943\n"

# ---- loading
d = folder({"postal_us_2026-10-01.csv": "zip,criteria_id\n90012,1\n", "postal_us_2026-10-27.csv": GOOD, "notes.txt": "x"})
check("newest file by date", P.resolve_source(d).endswith("postal_us_2026-10-27.csv"))
check("load", P.load(d) == {"90012": "9031942", "90013": "9031943"})
check("an empty folder is None", P.load(tempfile.mkdtemp()) is None)
try:
    P.load(os.path.join(tempfile.mkdtemp(), "missing.csv"))
    check("a missing named file refused", False)
except P.PostalError:
    check("a missing named file refused", True)
for label, text, words in (
        ("wrong columns", "zipcode,id\n90012,1\n", "must start with the columns"),
        ("a 4 digit zip", "zip,criteria_id\n9001,9031942\n", "row 2: zip must be 5 digits"),
        ("an id of 0", "zip,criteria_id\n90012,0\n", "row 2: criteria_id"),
        ("a leading zero id", "zip,criteria_id\n90012,0123\n", "row 2: criteria_id"),
        ("letters in an id", "zip,criteria_id\n90012,12a\n", "row 2: criteria_id"),
        ("a repeated zip", GOOD + "90012,9031944\n", "row 4: zip 90012 appears twice")):
    dd = folder({"postal_us_2026-10-27.csv": text})
    try:
        P.load(dd)
        check(f"refused: {label}", False)
    except P.PostalError as e:
        check(f"refused: {label}", words in str(e), str(e))
dd = folder({"postal_us_2026-10-27.csv": GOOD})
old = P.MAX_BYTES
P.MAX_BYTES = 10
try:
    P.load(dd)
    check("refused: too large", False)
except P.PostalError as e:
    check("refused: too large", "larger than 10 MB" in str(e))
P.MAX_BYTES = old
bad = folder({"postal_us_2026-10-27.csv": ""})
with open(os.path.join(bad, "postal_us_2026-10-27.csv"), "wb") as fh:
    fh.write(b"zip,criteria_id\n\xff\xfe,1\n")
try:
    P.load(bad)
    check("refused: not UTF-8, as a PostalError", False)
except P.PostalError as e:
    check("refused: not UTF-8, as a PostalError", "could not be read" in str(e))
os.environ[P.ENV_SOURCE] = d
check("the setting picks the folder", P.load() == {"90012": "9031942", "90013": "9031943"})
os.environ.pop(P.ENV_SOURCE)

# ---- the cache
P._CACHE.update(key=None, table=None)
a = P.cached(dd)
b = P.cached(dd)
check("cached: parsed once", a is b)
path = os.path.join(dd, "postal_us_2026-10-27.csv")
with open(path, "a", encoding="utf-8") as fh:
    fh.write("90031,9031950\n")
c = P.cached(dd)
check("cached: a changed file is read again", c is not a and c.get("90031") == "9031950")
check("cached: no file is None", P.cached(tempfile.mkdtemp()) is None)

# ---- ids_for and the push
table = {"90012": "9031942", "90013": "9031943"}
check("ids_for: only listed ZIPs", P.ids_for(["90012", "90031", None, 5], table) == {"90012": "9031942"})
check("ids_for: no table", P.ids_for(["90012"], None) == {})
res = {"location": {"lat": 34.06, "lng": -118.24, "matched_address": "x", "geocoder": None}, "method_applied": "boundary",
       "zips": [{"zip": z, "distance_mi": i} for i, z in enumerate(("90012", "90013", "90031"))], "notices": [], "data_version": "v"}
g = Z.package_geo(res, 5, google_ids=P.ids_for(["90012", "90013", "90031"], table))
found, pending = PU.zip_targets(g)
check("push: two found, the unlisted one pending", found == [("90012", "9031942"), ("90013", "9031943")] and pending == ["90031"])

# ---- the builder
rows = [
    {"Criteria ID": "9031942", "Name": "90012", "Country Code": "US", "Target Type": "Postal Code", "Status": "Active"},
    {"Criteria ID": "9031943", "Name": "90013", "Country Code": "US", "Target Type": "Postal Code", "Status": "Active"},
    {"Criteria ID": "9031999", "Name": "90099", "Country Code": "US", "Target Type": "Postal Code", "Status": "Removal Planned"},
    {"Criteria ID": "9032000", "Name": "9001", "Country Code": "US", "Target Type": "Postal Code", "Status": "Active"},
    {"Criteria ID": "1013962", "Name": "Los Angeles", "Country Code": "US", "Target Type": "City", "Status": "Active"},
    {"Criteria ID": "9047000", "Name": "10115", "Country Code": "DE", "Target Type": "Postal Code", "Status": "Active"},
    {"Criteria ID": "9031960", "Name": "90031", "Country Code": "US", "Target Type": "Postal Code", "Status": "Active"},
    {"Criteria ID": "9031961", "Name": "90031", "Country Code": "US", "Target Type": "Postal Code", "Status": "Active"},
    {"Criteria ID": "0123", "Name": "90040", "Country Code": "US", "Target Type": "Postal Code", "Status": "Active"},
]
pairs, counts = B.build(rows)
check("build: active US 5 digit postal codes only", pairs == [("90012", "9031942"), ("90013", "9031943")], pairs)
check("build: a ZIP with two ids is dropped, never guessed", "90031" not in dict(pairs) and counts["repeated"] == 1)
check("build: counts", counts == {"kept": 2, "not_active": 1, "not_5_digits": 1, "repeated": 1, "bad_id": 1}, counts)
out = tempfile.mkdtemp()
src = os.path.join(out, "geotargets.csv")
with open(src, "w", encoding="utf-8-sig", newline="") as fh:
    w = csv.DictWriter(fh, ["Criteria ID", "Name", "Canonical Name", "Parent ID", "Country Code", "Target Type", "Status"])
    w.writeheader()
    for r in rows:
        w.writerow(dict(r, **{"Canonical Name": r["Name"], "Parent ID": ""}))
rc = B.main([src, "--out", out])
written = P.load(out)
check("build: main writes a file postal.py reads", rc == 0 and written == {"90012": "9031942", "90013": "9031943"}, written)
empty = os.path.join(out, "none.csv")
with open(empty, "w", encoding="utf-8") as fh:
    fh.write("Criteria ID,Name,Canonical Name,Parent ID,Country Code,Target Type,Status\n")
check("build: nothing found writes nothing", B.main([empty, "--out", tempfile.mkdtemp()]) == 1)

# ---- review 574
mixed = folder({"postal_us_2026-10-01.csv": GOOD, "postal_de_2026-10-27.csv": "zip,criteria_id\n10115,9062000\n"})
check("B574-1: another country's newer file is never read", P.resolve_source(mixed).endswith("postal_us_2026-10-01.csv")
      and P.load(mixed) == {"90012": "9031942", "90013": "9031943"})
check("B574-1: the builder refuses another country", B.main([src, "--country", "DE", "--out", tempfile.mkdtemp()]) == 2)
cut = folder({"postal_us_2026-10-27.csv": "zip,criteria_id\n90012,9031942\n90013,90"})
try:
    P.load(cut)
    check("B574-2: a file cut off mid line is refused", False)
except P.PostalError as e:
    check("B574-2: a file cut off mid line is refused", "cut off" in str(e))
outdir = tempfile.mkdtemp()
B.main([src, "--out", outdir])
check("B574-2: the builder leaves no part file and ends with a line break",
      not [n for n in os.listdir(outdir) if n.endswith(".part")]
      and open(P.resolve_source(outdir), encoding="utf-8").read().endswith("90013,9031943\n"))
bom = folder({"postal_us_2026-10-27.csv": "\ufeff" + GOOD})
try:
    P.load(bom)
    check("a byte order mark is refused (the builder never writes one)", False)
except P.PostalError:
    check("a byte order mark is refused (the builder never writes one)", True)
old_rows = P.MAX_ROWS
P.MAX_ROWS = 1
try:
    P.load(folder({"postal_us_2026-10-27.csv": GOOD}))
    check("the row limit", False)
except P.PostalError as e:
    check("the row limit", "more than 1 rows" in str(e))
P.MAX_ROWS = old_rows
broken = folder({"postal_us_2026-10-27.csv": "zip,criteria_id\n90012,0\n"})
P._CACHE.update(key=None, table=None, error=None)
calls = []
real_load = P.load
P.load = lambda *a, **k: (calls.append(1), real_load(*a, **k))[1]
for _ in range(3):
    try:
        P.cached(broken)
    except P.PostalError:
        pass
P.load = real_load
check("N574-2: a broken file is read once per version, then remembered", len(calls) == 1, len(calls))
three = [dict(rows[0]), dict(rows[0], **{"Criteria ID": "9031950"}), dict(rows[0], **{"Criteria ID": "9031951"})]
p3, c3 = B.build(three)
check("N574-4: a ZIP listed three times is dropped and counted twice", p3 == [] and c3["repeated"] == 2, (p3, c3))
p4, c4 = B.build([dict(rows[0], **{"Criteria ID": "0123"}), dict(rows[0])])
check("N574-4: a repeat with a bad id still drops the ZIP", p4 == [], p4)

# ---- Codex C574-1 (round 575): a file named directly follows the US only rule too
de = folder({"postal_de_2026-10-27.csv": "zip,criteria_id\n10115,9062000\n",
             "postal_us_2026-10-27.csv": GOOD, "ids.csv": GOOD})
de_file = os.path.join(de, "postal_de_2026-10-27.csv")
for label, call in (("load", lambda: P.load(de_file)), ("cached", lambda: P.cached(de_file)),
                    ("resolve_source", lambda: P.resolve_source(de_file))):
    try:
        got = call()
        check(f"C574-1: {label} refuses a foreign file named directly", False, got)
    except P.PostalError as e:
        check(f"C574-1: {label} refuses a foreign file named directly", "postal_us_<date>.csv" in str(e), str(e))
us_table = P.cached(os.path.join(de, "postal_us_2026-10-27.csv"))   # a real US table in the cache first
us_key = P._CACHE["key"]
os.environ[P.ENV_SOURCE] = de_file
for label, call in (("load", P.load), ("cached", P.cached)):
    try:
        got = call()
        check(f"C574-1: {label} refuses a foreign file in the setting", False, got)
    except P.PostalError as e:
        check(f"C574-1: {label} refuses a foreign file in the setting", "US file" in str(e), str(e))
check("C574-1: nothing foreign was cached (review N575-3)",
      P._CACHE["key"] == us_key and P._CACHE["table"] is us_table and "10115" not in (P._CACHE["table"] or {}))
nl = os.path.join(de, "postal_us_2026-10-29.csv\n")
try:
    with open(nl, "w", encoding="utf-8") as fh:
        fh.write("zip,criteria_id\n10115,9062000\n")
    made = True
except OSError:
    made = False
if made:
    try:
        P.load(nl)
        check("N575-1: a name ending in a line break is refused", False)
    except P.PostalError:
        check("N575-1: a name ending in a line break is refused", True)
    check("N575-1: a folder scan skips a name ending in a line break",
          P.resolve_source(de).endswith("postal_us_2026-10-27.csv"))
check("N575-1: the name rule is a whole match", P.FILE_RE.match("postal_us_2026-10-27.csv\n") is None)
os.environ[P.ENV_SOURCE] = os.path.join(de, "ids.csv")
try:
    P.load()
    check("C574-1: a file with no country in its name is refused", False)
except P.PostalError:
    check("C574-1: a file with no country in its name is refused", True)
os.environ[P.ENV_SOURCE] = os.path.join(de, "postal_us_2026-10-27.csv")
P._CACHE.update(key=None, table=None, error=None)
check("C574-1: a US file named directly still loads", P.load() == {"90012": "9031942", "90013": "9031943"})
check("C574-1: a US file named directly still caches", P.cached() == {"90012": "9031942", "90013": "9031943"})
os.environ.pop(P.ENV_SOURCE)
P._CACHE.update(key=None, table=None, error=None)
check("C574-1: a missing file named directly is still not found",
      P.resolve_source(os.path.join(de, "postal_de_2026-11-01.csv")) is None)

# ---- round 628: the shipped postal file (built from Google's geo targets file of Oct 6 2026)
P._CACHE.update(key=None, table=None, error=None)
os.environ.pop(P.ENV_SOURCE, None)
_shipped = P.postal_files(P.DEFAULT_DIR)
if _shipped:
    _real = P.load(None)
    _tbl = _real[0] if isinstance(_real, tuple) else _real
    check("R628 the shipped postal file loads", isinstance(_tbl, dict) and len(_tbl) > 30000, type(_tbl))
    check("R628 known ZIPs map to Google's ids (90012, 10001, 60601)",
          isinstance(_tbl, dict) and _tbl.get("90012") == "9030938" and _tbl.get("10001") == "9004056" and _tbl.get("60601") == "9021706")
    check("R628 every row is a 5 digit ZIP and a numeric id",
          isinstance(_tbl, dict) and all(len(z) == 5 and z.isdigit() and i.isdigit() for z, i in _tbl.items()))
else:
    print("SKIP shipped postal file check (none in data/geo)")
P._CACHE.update(key=None, table=None, error=None)

# ---- house style and lift out
for fn in ("postal.py", os.path.join("tools", "build_postal.py")):
    src_text = open(os.path.join(ROOT, fn), encoding="utf-8").read()
    check(f"house style: no em dash in {fn}", "—" not in src_text)
    check(f"no network in {fn}", "urllib" not in src_text and "socket" not in src_text and "http" not in src_text.replace("https://developers.google.com", ""))

print()
print(f"{len(fails)} failed" if fails else "ALL GREEN")
sys.exit(1 if fails else 0)
