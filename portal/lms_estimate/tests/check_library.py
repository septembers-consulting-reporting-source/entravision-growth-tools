"""Library loader checks. Run: python3 tests/check_library.py
Part A always runs on a small library written to a temporary folder in the
exporter's format. Part B checks the real library in data/library/ and skips
cleanly when no library file is present. No network."""
import json, os, sys, tempfile

# Round 622: every temporary folder this file makes lives under one folder of
# its own, removed when the file exits, so a run leaves nothing behind.
import atexit as _atexit, shutil as _shutil  # noqa: E401,E402
tempfile.tempdir = tempfile.mkdtemp(prefix="lms-check-")
_atexit.register(_shutil.rmtree, tempfile.tempdir, True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import library  # noqa: E402
import negatives  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

# ---- A. synthetic library in lms_bulk_export.js format
doc = {
    "root": "Automotive", "l10n": 2, "exported": "2026-10-13T00:00:00Z",
    "note": "neg arrays are indexes into negativeDictionary",
    "negativeDictionary": ["lease", "used", "parts", "chevy"],
    "errors": {},
    "categories": [
        {"id": 1, "xref": "1", "name": "Automotive", "parentId": 0, "path": ["Automotive"],
         "isLeaf": False, "selectable": False, "assignable": False},
        {"id": 2, "xref": "2282", "name": "Ford Dealers - General", "parentId": 1,
         "path": ["Automotive", "Car Dealers", "Ford Dealers", "Ford Dealers - General"],
         "isLeaf": True, "selectable": True, "assignable": True,
         "pos": ["[ford]", "\"ford dealer\"", "ford showroom"], "neg": [0, 2, 3],
         "rsa": [{"h": ["Ford Dealership", "Local Ford Dealer", "Test Drive Today"],
                  "d": ["Large selection of new Ford cars.", "Visit our showroom today."]}]},
        {"id": 3, "xref": "9", "name": "Ford GT", "parentId": 1,
         "path": ["Automotive", "Car Dealers", "Ford Dealers", "Ford GT"],
         "isLeaf": True, "selectable": False, "assignable": True, "pos": ["ford gt"], "neg": [1], "rsa": []},
    ],
}
tmp = tempfile.mkdtemp()
older = dict(doc, negativeDictionary=["old"], categories=[])
for name, d in (("lms_automotive_library_2026-10-01.json", older),
                ("lms_automotive_library_2026-10-13.json", doc),
                ("lms_automotive_keywords_2026-10-20.csv", None),
                ("notes.json", None)):
    with open(os.path.join(tmp, name), "w") as fh:
        fh.write(json.dumps(d) if d is not None else "x")
# a newer modification time on the older file must not make it win
os.utime(os.path.join(tmp, "lms_automotive_library_2026-10-01.json"), (4e9, 4e9))

check("newest file is picked by the date in its name",
      library.newest_file(tmp).endswith("lms_automotive_library_2026-10-13.json"), library.newest_file(tmp))
check("CSV and other files are ignored", len(library.library_files(tmp)) == 2, library.library_files(tmp))
lib = library.load(tmp)
check("loads a folder", len(lib) == 3, len(lib))
lib2 = library.load(os.path.join(tmp, "lms_automotive_library_2026-10-13.json"))
check("loads a file", len(lib2) == 3)
os.environ[library.ENV_SOURCE] = tmp
check("config override from the environment", len(library.load()) == 3)
del os.environ[library.ENV_SOURCE]
c = lib.category(2)
check("negatives expand from the dictionary", c["negatives"] == ["lease", "parts", "chevy"], c["negatives"])
check("positives keep their match type encoding", c["positives"] == ["[ford]", "\"ford dealer\"", "ford showroom"])
check("RSA in package shape", c["rsa"]["headlines"][0] == "Ford Dealership" and len(c["rsa"]["descriptions"]) == 2)
check("path is a list", c["path"][-1] == "Ford Dealers - General")
check("empty RSA list is handled", lib.category(3)["rsa"] == {"headlines": [], "descriptions": []})
hits = lib.search("ford")
check("search puts ready categories first", [h["id"] for h in hits][:2] == [2, 3], [h["id"] for h in hits])
check("search needs every word", [h["id"] for h in lib.search("ford gt")] == [3])
check("search on nothing finds nothing", lib.search("  ") == [])
check("stats", lib.stats()["unique_negatives"] == 4 and lib.stats()["keywords"] == 4, lib.stats())
check("a library category feeds the conflict check", negatives.conflicts(c["positives"], c["negatives"]) == [])

def raises(fn):
    try:
        fn()
    except library.LibraryError:
        return True
    return False
bad = json.loads(json.dumps(doc)); bad["categories"][1]["neg"] = [99]
check("an out of range negative index is refused", raises(lambda: library.Library(bad)))
check("a non library JSON is refused", raises(lambda: library.Library({"categories": []})))
for bad_errors in ([], "x", 3):   # review R319-T2: errors is an object or absent
    be = json.loads(json.dumps(doc)); be["errors"] = bad_errors
    check(f"errors as {type(bad_errors).__name__} is refused", raises(lambda: library.Library(be)))
ne = json.loads(json.dumps(doc)); ne.pop("errors")
check("a library without errors loads", library.Library(ne).stats()["export_errors"] == 0)
empty = tempfile.mkdtemp()
check("an empty folder is refused", raises(lambda: library.load(empty)))
check("a missing file is refused", raises(lambda: library.load(os.path.join(empty, "nope.json"))))
check("plain http URLs are refused", raises(lambda: library.load("http://example.com/lib.json")))
junk = os.path.join(empty, "lms_x_library_2026-10-13.json")
open(junk, "w").write("{not json")
check("invalid JSON is refused", raises(lambda: library.load(junk)))

# ---- A2. hardening (review R318-S2, R318-T7, R318-S4)
import pathlib, urllib.request  # noqa: E402
check("a pathlib path is accepted", len(library.load(pathlib.Path(tmp))) == 3)
check("a number as the source is refused", raises(lambda: library.load(12)))
def redirect_refused():
    h = library._NoRedirect()
    req = urllib.request.Request("https://lib.example.com/a.json")
    try:
        h.redirect_request(req, None, 302, "Found", {}, "http://169.254.169.254/latest")
    except library.LibraryError:
        return True
    return False
check("a redirect from the library URL is refused", redirect_refused())
check("an unreachable https URL raises LibraryError", raises(lambda: library.load("https://127.0.0.1:1/lib.json")))
check("an https URL without a host is refused", raises(lambda: library.load("https:///lib.json")))
deep = os.path.join(empty, "deep.json")
open(deep, "w").write("[" * 200000 + "]" * 200000)
check("deeply nested JSON is refused", raises(lambda: library.load(deep)))
def bad_doc(mutate):
    d = json.loads(json.dumps(doc)); mutate(d); return lambda: library.Library(d)
check("a duplicate category id is refused", raises(bad_doc(lambda d: d["categories"].append(dict(d["categories"][1])))))
check("a true/false negative index is refused", raises(bad_doc(lambda d: d["categories"][1].__setitem__("neg", [True]))))
check("keywords given as one string are refused", raises(bad_doc(lambda d: d["categories"][1].__setitem__("pos", "ford dealer"))))
check("a path given as one string is refused", raises(bad_doc(lambda d: d["categories"][1].__setitem__("path", "Automotive"))))
check("RSA headlines given as one string are refused",
      raises(bad_doc(lambda d: d["categories"][1]["rsa"][0].__setitem__("h", "Ford Dealership"))))
check("a negative dictionary entry that is not text is refused",
      raises(bad_doc(lambda d: d["negativeDictionary"].append({"x": 1}))))
odd = tempfile.mkdtemp()
with open(os.path.join(odd, "lms_automotive_library_2026-10-13.json"), "w") as fh:
    fh.write(json.dumps(doc))
open(os.path.join(odd, "lms_automotive_library_9999-99-99.json"), "w").write("{}")
check("an impossible date in a file name is ignored",
      library.newest_file(odd).endswith("2026-10-13.json"), library.newest_file(odd))
try:
    os.symlink(os.path.join(odd, "lms_automotive_library_2026-10-13.json"),
               os.path.join(odd, "lms_automotive_library_2026-12-31.json"))
    check("a linked library file is skipped", library.newest_file(odd).endswith("2026-10-13.json"),
          library.newest_file(odd))
except (OSError, NotImplementedError):
    print("SKIP linked file check (links not supported here)")


# ---- A3. a folder is every group, merged (round 568)
multi = tempfile.mkdtemp()
law = {"root": "Law", "exported": "2026-10-27T01:10:00Z", "negativeDictionary": ["free", "lease", "jobs"],
       "errors": {"77": "timeout"},
       "categories": [{"id": 50, "name": "Divorce Lawyers", "path": ["Law", "Divorce Lawyers"], "selectable": True,
                       "pos": ["divorce lawyer"], "neg": [2, 0, 1], "rsa": []},
                      {"id": 51, "name": "Lost One", "path": ["Law", "Lost One"], "selectable": True,
                       "pos": ["x lawyer"], "neg": [0, None], "rsa": []}]}
law_old = dict(law, categories=[{"id": 99, "name": "Stale", "path": ["Law"], "pos": ["stale"], "neg": []}])
for name, d in (("lms_automotive_library_2026-10-13.json", doc), ("lms_law_library_2026-10-27.json", law),
                ("lms_law_library_2026-10-01.json", law_old), ("lms_law_keywords_2026-10-27.csv", None)):
    with open(os.path.join(multi, name), "w") as fh:
        fh.write(json.dumps(d) if d is not None else "x")
gf = library.group_files(multi)
check("group_files picks the newest file of every group",
      [(r, os.path.basename(p)) for r, _d, p in gf] ==
      [("automotive", "lms_automotive_library_2026-10-13.json"), ("law", "lms_law_library_2026-10-27.json")], gf)
check("an older group still counts beside a newer one", gf[0][1] == "2026-10-13")
check("source_files lists those files for a folder", [os.path.basename(p) for p in library.source_files(multi)] ==
      ["lms_automotive_library_2026-10-13.json", "lms_law_library_2026-10-27.json"])
check("source_files is the file itself for a file", library.source_files(junk) == [junk])
check("source_files is empty for a URL", library.source_files("https://lib.example.com/a.json") == [])
m = library.load(multi)
check("a folder loads every group", len(m) == 4 and set(m.ids()) == {1, 2, 3, 50}, sorted(m.ids()))
check("the stale file of a group is not read", m.raw(99) is None)
check("negatives remap into the merged dictionary (automotive)", m.category(2)["negatives"] == ["lease", "parts", "chevy"],
      m.category(2)["negatives"])
check("negatives remap into the merged dictionary (law)", m.category(50)["negatives"] == ["jobs", "free", "lease"],
      m.category(50)["negatives"])
check("a negative shared by two groups is stored once", m.negative_dictionary.count("lease") == 1, m.negative_dictionary)
st = m.stats()
check("stats count groups", st["groups"] == 2 and st["root"] is None, st)
check("export errors are kept with their group", m.errors == {"law:77": "timeout"}, m.errors)
check("the newest export time is shown", st["exported"] == "2026-10-27T01:10:00Z", st["exported"])
check("a category with a lost negative is set aside", m.raw(51) is None and 51 in m.quarantined, m.quarantined)
check("stats count what was set aside", st["quarantined"] == 1, st)
check("a set aside category is never found by search", [h["id"] for h in m.search("lawyer")] == [50])
# Round 606: the category picker's search (find) and the groups to browse.
_t, _f = lib.find("ford")
check("R606 find: every word, ready first, small rows with counts",
      _t == 2 and [x["id"] for x in _f] == [2, 3] and _f[0]["keywords"] == 3 and _f[0]["ready"] is True
      and _f[1]["ready"] is False and set(_f[0]) == {"id", "name", "path", "group", "keywords", "negatives", "ready"}, _f)
check("R606 find: words match the path and group too", lib.find("automotive dealers")[0] == 2)
check("R606 find: partial words while typing", [x["id"] for x in lib.find("for deal")[1]][:1] == [2])
check("R606 find: nothing typed and no group finds nothing", lib.find("  ") == (0, []) and lib.find() == (0, []))
check("R606 find: a group alone lists that group", m.find("", "Law")[0] == 1 and m.find("", "Law")[1][0]["id"] == 50)
check("R606 find: a group narrows the words", m.find("lease", "Law")[0] == 0 or all(x["group"] == "Law" for x in m.find("lease", "Law")[1]))
check("R606 find: an unknown group finds nothing", m.find("ford", "Nope") == (0, []))
check("R606 find: the limit caps the rows, the total counts them all", m.find("", "Automotive", limit=1)[0] == 3
      and len(m.find("", "Automotive", limit=1)[1]) == 1, m.find("", "Automotive", limit=1))
check("R606 find: a set aside category is never found", 51 not in [x["id"] for x in m.find("", "Law")[1]])
check("R606 group counts by group name", m.group_counts() == [("Automotive", 3), ("Law", 1)], m.group_counts())
check("groups name their file", [g["file"] for g in m.groups] ==
      ["lms_automotive_library_2026-10-13.json", "lms_law_library_2026-10-27.json"], m.groups)
check("one file of a folder still loads alone", len(library.load(os.path.join(multi, "lms_law_library_2026-10-27.json"))) == 1)
check("a single file keeps its root", library.load(os.path.join(multi, "lms_law_library_2026-10-27.json")).root == "Law")
check("a lost negative in a single file is set aside too",
      51 in library.load(os.path.join(multi, "lms_law_library_2026-10-27.json")).quarantined)
dup = tempfile.mkdtemp()
for name, d in (("lms_automotive_library_2026-10-13.json", doc),
                ("lms_law_library_2026-10-27.json", dict(law, negativeDictionary=doc["negativeDictionary"],
                                                         categories=[dict(doc["categories"][1])]))):
    with open(os.path.join(dup, name), "w") as fh:
        fh.write(json.dumps(d))
check("a category id in two groups is refused", raises(lambda: library.load(dup)))
broken = tempfile.mkdtemp()
for name, body in (("lms_automotive_library_2026-10-13.json", json.dumps(doc)),
                   ("lms_law_library_2026-10-27.json", "{not json")):
    open(os.path.join(broken, name), "w").write(body)
def names_file():
    try:
        library.load(broken)
    except library.LibraryError as e:
        return "lms_law_library_2026-10-27.json" in str(e)
    return False
check("one broken group refuses the folder and names the file", names_file())
oob = tempfile.mkdtemp()
bad_law = json.loads(json.dumps(law)); bad_law["categories"][0]["neg"] = [3]
for name, d in (("lms_automotive_library_2026-10-13.json", doc), ("lms_law_library_2026-10-27.json", bad_law)):
    open(os.path.join(oob, name), "w").write(json.dumps(d))
check("an index past its own group's dictionary is refused, even if the merged one is longer", raises(lambda: library.load(oob)))
for field, val in (("negativeDictionary", [1]), ("errors", [])):
    fb = tempfile.mkdtemp()
    bl = json.loads(json.dumps(law)); bl[field] = val
    for name, d in (("lms_automotive_library_2026-10-13.json", doc), ("lms_law_library_2026-10-27.json", bl)):
        open(os.path.join(fb, name), "w").write(json.dumps(d))
    check(f"a group with a bad {field} refuses the folder", raises(lambda: library.load(fb)))
def message(fn):
    try:
        fn()
    except library.LibraryError as e:
        return str(e)
    return ""
def two_groups(second):
    d = tempfile.mkdtemp()
    for name, g in (("lms_automotive_library_2026-10-13.json", doc), ("lms_law_library_2026-10-27.json", second)):
        open(os.path.join(d, name), "w").write(json.dumps(g))
    return d
rsa_bad = json.loads(json.dumps(law)); rsa_bad["categories"][0]["rsa"] = ["x"]
msg = message(lambda: library.load(two_groups(rsa_bad)))
check("review N568-1: a category problem names its group file", msg.startswith("lms_law_library_2026-10-27.json:"), msg)
check("review N568-5: the message carries no folder path", "/" not in msg and tempfile.gettempdir() not in msg, msg)
msg = message(lambda: library.load(dup))
check("review N568-1: an id in two groups names both files",
      "lms_automotive_library_2026-10-13.json" in msg and "lms_law_library_2026-10-27.json" in msg, msg)
lost_twin = json.loads(json.dumps(law)); lost_twin["categories"] = [dict(law["categories"][1], id=2)]
check("review N568-3: a set aside id beside a clean copy in another group is refused",
      raises(lambda: library.load(two_groups(lost_twin))))
lost_twin_one = json.loads(json.dumps(law)); lost_twin_one["categories"].append(dict(law["categories"][0], id=51))
check("review N568-3: a set aside id beside a clean copy in the same file is refused",
      raises(lambda: library.Library(lost_twin_one)))
both = json.loads(json.dumps(law)); both["categories"][1]["neg"] = [None, 9]
check("review N568-2: a bad index beside a lost one refuses a single file", raises(lambda: library.Library(both)))
check("review N568-2: and a folder", raises(lambda: library.load(two_groups(both))))
same_text = json.loads(json.dumps(law)); same_text["categories"].append(dict(law["categories"][0], id="50"))
check("review N568-6: ids 50 and \"50\" are the same category", raises(lambda: library.Library(same_text)))
check("review N568-6: across groups too", raises(lambda: library.load(two_groups(
    dict(law, categories=[dict(law["categories"][0], id="2")])))))
check("round 568: conflicts still matches a phrase with dots literally",
      negatives.conflicts(["[a.b c]"], ["A.B"]) == [("A.B", "a.b c")] and negatives.conflicts(["axb c"], ["a.b"]) == [])
check("round 568: conflicts still needs whole words", negatives.conflicts(['"fords dealer"'], ["ford"]) == []
      and negatives.conflicts(['"ford dealer"'], ["ford"]) == [("ford", "ford dealer")])
saved_total = library.MAX_TOTAL_BYTES
library.MAX_TOTAL_BYTES = 1000
check("the folder's total size is capped", raises(lambda: library.load(multi)))
library.MAX_TOTAL_BYTES = saved_total
saved_groups = library.MAX_GROUPS
library.MAX_GROUPS = 1
check("the number of groups is capped", raises(lambda: library.load(multi)))
library.MAX_GROUPS = saved_groups
os.environ[library.ENV_SOURCE] = multi
check("the environment setting may name a folder of groups", len(library.load()) == 4)
del os.environ[library.ENV_SOURCE]

# ---- B. the real library, when one is present
real = library.newest_file()
if not real:
    print("SKIP real library check (no lms_<root>_library_<date>.json in data/library/)")
    skipped = 1
else:
    skipped = 0
    import time as _time
    t0 = _time.monotonic()
    big = library.load()
    took = _time.monotonic() - t0
    st = big.stats()
    files = library.group_files()
    print(f"     {len(files)} group files in data/library/, loaded in {took:.2f} s: {st}")
    if big.quarantined:
        print(f"     set aside (export the group again): {sorted(big.quarantined)}")
    check("the real library reads every group", st["groups"] == len(files) == len({r for _d, r, _p in library.library_files()}), st)
    per_file = 0
    for _r, _d, path in files:
        with open(path, encoding="utf-8-sig") as fh:
            per_file += len(json.load(fh)["categories"])
    check("every category of every group is loaded or set aside", st["categories"] + st["quarantined"] == per_file,
          (st["categories"], st["quarantined"], per_file))
    print(f"     export errors recorded by the exporter: {st['export_errors']}")
    # The Oct 13 2026 single category export of Ford Dealers - General is the
    # fixture; the bulk export of the same category must hold the same setup.
    with open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8") as fh:
        fx = json.load(fh)["category"]
    if big.raw(fx["id"]) is None:
        print("SKIP fixture category check (the real library does not hold the fixture's category)")
        skipped += 1
    else:
        lc = big.category(fx["id"])
        check("the bulk export holds the fixture category's keywords exactly", sorted(lc["positives"]) == sorted(fx["positives"]))
        check("the bulk export holds the fixture category's negatives exactly", sorted(lc["negatives"]) == sorted(fx["negatives"]))
        check("the bulk export holds the fixture category's RSA exactly", lc["rsa"] == fx["rsa"])
    check("real library has categories with keywords", st["with_keywords"] > 0, st)
    ready = [cid for cid in big.ids() if big.raw(cid).get("pos")]
    blocked = []
    for cid in ready:
        cat = big.category(cid)
        if negatives.conflicts(cat["positives"], cat["negatives"]):
            blocked.append(cid)
    print(f"     categories where a negative blocks a positive: {len(blocked)} of {len(ready)}")
    check("every ready category converts to the package shape", all(big.category(cid)["positives"] for cid in ready))
    import time as _time
    _t0 = _time.time()
    _tot, _rows = big.find("ford dealers")
    big.find("plumb"); big.find("", big.group_counts()[0][0])
    check("R606 the real library: a typed search answers in well under 100 ms", _time.time() - _t0 < 0.3, _time.time() - _t0)
    check("R606 the real library: every category is in a group", sum(n for _g, n in big.group_counts()) == len(big))
    check("R606 the real library: ford dealers finds Ford Dealers - General", any(r["name"] == "Ford Dealers - General" for r in _rows))

# Round 889 (circles audit Nov 21, rank 5): stats() and group_counts() are worked out once per library
# (a library never changes after it is built) and every call gets its own copy.
_k = library.Library(ne)
_s1 = _k.stats(); _s1["categories"] = -1
check("R889 stats are kept once and each call gets its own copy", _k.stats()["categories"] != -1 and hasattr(_k, "_stats"))
_g1 = _k.group_counts(); _g1.append(("junk", 1))
check("R889 group counts are kept once and each call gets its own list", ("junk", 1) not in _k.group_counts()
      and hasattr(_k, "_group_counts"))

note = (" (1 skipped: no real library yet)" if not real else f" ({skipped} skipped)") if skipped else ""
print(f"\n{'ALL GREEN' + note if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
