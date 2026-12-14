"""Gate for places.py and tools/build_places.py (round 641). Run: python3 tests/check_places.py
Exits 1 on any failure. No network; reads the shipped places file when it is
there, and skips those checks cleanly when it is not."""
import os, shutil, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import places as P  # noqa: E402
import build_places as B  # noqa: E402

TMP = tempfile.mkdtemp()
fails, skipped = [], []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

def raises(fn, exc=P.PlacesError):
    try:
        fn()
    except exc:
        return True
    except Exception:  # noqa: BLE001
        return False
    return False

def G(cid, name, canon, kind, status="Active", cc="US"):
    return {"Criteria ID": cid, "Name": name, "Canonical Name": canon, "Parent ID": "1", "Country Code": cc,
            "Target Type": kind, "Status": status}

SRC = [G("21176", "Texas", "Texas,United States", "State"),
       G("1026201", "Austin", "Austin,Texas,United States", "City"),
       G("1027036", "Travis County", "Travis County,Texas,United States", "County"),
       G("1026999", "Austin County", "Austin County,Texas,United States", "County"),
       G("1013962", "Los Angeles", "Los Angeles,California,United States", "City"),
       G("21137", "California", "California,United States", "State"),
       G("9112901", "California's 34th Congressional District", "California's 34th Congressional District,California,United States", "Congressional District"),
       G("1013000", "Austin", "Austin,Minnesota,United States", "City"),
       G("9000001", "90012", "90012,California,United States", "Postal Code"),
       G("2000803", "Los Angeles CA", "Los Angeles CA,California,United States", "DMA Region"),
       G("1011111", "Old Town", "Old Town,Texas,United States", "City", status="Removal Planned"),
       G("1012222", "Berlin", "Berlin,Germany", "City", cc="DE"),
       G("0123", "Bad", "Bad,Texas,United States", "City"),
       G("1013333", "Twice", "Twice,Texas,United States", "City"), G("1013333", "Twice", "Twice,Texas,United States", "City"),
       G("1014444", "Nowhere", "Nowhere", "City")]
rows, counts = B.build(SRC)
check("build: keeps active US states, counties, cities and congressional districts only",
      sorted(r["criteria_id"] for r in rows) == sorted(["21176", "1026201", "1027036", "1026999", "1013962", "21137", "9112901", "1013000"]), rows)
check("build: counts what it leaves out, never guesses", counts == {"kept": 8, "not_active": 1, "bad_id": 1, "repeated": 1, "no_state": 1}, counts)
check("build: the state comes from the canonical name, a state is its own",
      {r["criteria_id"]: r["state"] for r in rows if r["criteria_id"] in ("1026201", "21176", "1013000")}
      == {"1026201": "Texas", "21176": "Texas", "1013000": "Minnesota"}, rows)
check("build: states first, then counties, cities and districts", [r["type"] for r in rows][:2] == ["State", "State"]
      and [r["type"] for r in rows][-1] == "Congressional District")

path = os.path.join(TMP, "places_us_2026-10-30.csv")
check("tool: writes a dated file that loads back", B.main([os.devnull, "--out", TMP]) == 1)   # no rows: nothing written
import csv  # noqa: E402
src_csv = os.path.join(TMP, "geo.csv")
with open(src_csv, "w", encoding="utf-8", newline="") as fh:
    w = csv.DictWriter(fh, fieldnames=list(SRC[0]))
    w.writeheader()
    w.writerows(SRC)
check("tool: builds the file from a geo targets CSV", B.main([src_csv, "--out", TMP]) == 0)
written = P.places_files(TMP)
check("tool: one dated places file", len(written) == 1 and P.FILE_RE.match(os.path.basename(written[0][1])), written)
loaded = P.load(TMP)
check("load: the file reads back as built", loaded == rows, loaded[:2])

s = lambda q, **k: [r["criteria_id"] for r in P.search(loaded, q, **k)]  # noqa: E731
check("search: a city by name in every state, exact names before longer ones", s("austin") == ["1013000", "1026201", "1026999"], s("austin"))
check("search: among longer names, by type then name", s("A")[:1] == ["1026999"] and s("Calif") == ["21137", "9112901"], (s("A"), s("Calif")))
check("search: a USPS code names the state", s("Austin, TX") == ["1026201", "1026999"], s("Austin, TX"))
check("search: a full state name too, case and spacing ignored", s("  austin ,  texas ") == ["1026201", "1026999"])
check("search: a state", s("Texas") == ["21176"] and s("calif")[0] == "21137", s("calif"))
check("search: types limit it", s("Austin", types=["County"]) == ["1026999"] and s("Austin", types=["Nope"]) == [])
check("search: a district", s("California's 34") == ["9112901"])
check("search: dots are ignored", s("Los. Angeles") == ["1013962"])
check("search: no match, empty, a lone comma, odd input and no rows give nothing",
      s("zzz") == [] and s("") == [] and s(",") == [] and P.search(loaded, None) == [] and P.search(None, "Austin") == []
      and P.search(loaded, 5) == [])
check("search: limit is kept and capped", len(P.search(loaded, "A", limit=1)) == 1
      and len(P.search(loaded * 0 + [dict(r, criteria_id=str(10**6 + i)) for i, r in enumerate(loaded * 10)], "A", limit=999)) <= P.SEARCH_MAX
      and len(P.search(loaded, "A", limit=True)) == len(P.search(loaded, "A")))
check("search: a long query is cut, never slow", P.search(loaded, "A" * 10_000) == [])
check("search: returned rows are copies", (lambda r: (r.update(name="x"), P.search(loaded, "Texas")[0]["name"])[1])(P.search(loaded, "Texas")[0]) == "Texas")
check("search: a part that names no state stays in the name (review R641-2)",
      P.search([{"criteria_id": "1", "name": "Missouri's 1st District October 6, 2026 districts", "canonical_name": "x",
                 "type": "Congressional District", "state": "Missouri"}], "Missouri's 1st District October 6, 2026") != [])
check("search: D.C. and DC name the same state (review R641-1)", all(
      [r["criteria_id"] for r in P.search([{"criteria_id": "7", "name": "Washington", "canonical_name": "x", "type": "City",
                                            "state": "District of Columbia"}], q)] == ["7"] for q in ("Washington, D.C.", "Washington, DC", "washington, d c")))
check("search: one type as text, odd types refused plainly (review R641-4)", s("Austin", types="County") == ["1026999"]
      and raises(lambda: P.search(loaded, "Austin", types=5.5)))
check("by_ids: one id as text is one id; odd ids refused plainly (review R641-4)",
      list(P.by_ids(loaded, "1026201")[0]) == ["1026201"] and raises(lambda: P.by_ids(loaded, 5.5)))
f, miss = P.by_ids(loaded, ["1026201", " 21176 ", "999", 1013962])
check("by_ids: found and missing, never guessed", list(f) == ["1026201", "21176", "1013962"] and miss == ["999"], (f, miss))
check("label: how a place is shown", P.label(f["1026201"]) == "Austin, Texas (city)" and P.label(f["21176"]) == "Texas (state)")

good = open(written[0][1], encoding="utf-8").read()
for what, text in [("cut off", good[:-1]), ("wrong columns", good.replace("criteria_id,", "id,", 1)),
                   ("a bad id", good.replace("1026201", "0126201")), ("an id twice", good + good.splitlines()[1] + "\n"),
                   ("an unknown type", good.replace(",City,", ",Neighborhood,", 1)),
                   ("a row with no state", good.replace(",City,Texas", ",City,", 1))]:
    check(f"parse: {what} is refused", raises(lambda t=text: P.parse(t)))
bad = os.path.join(TMP, "other.csv")
open(bad, "w").write(good)
check("resolve: a file named directly must be places_us_<date>.csv", raises(lambda: P.load(bad)))
check("resolve: a path that is not there is refused plainly", raises(lambda: P.load(os.path.join(TMP, "none"))))
empty = os.path.join(TMP, "empty")
os.makedirs(empty)
check("resolve: an empty folder means no places yet", P.load(empty) is None)
os.environ[P.ENV_SOURCE] = written[0][1]
check("resolve: LMS_PLACES_SOURCE names the file", P.load() == rows)
del os.environ[P.ENV_SOURCE]
check("cached: parsed once per file version, shared as a tuple (review R641-5)", P.cached(written[0][1]) is P.cached(written[0][1])
      and isinstance(P.cached(written[0][1]), tuple))

# The shipped file, when present.
shipped = P.resolve_source()
if shipped is None:
    print("SKIP the shipped places file (none in data/geo yet)")
    skipped.append("shipped")
else:
    real = P.cached()
    kinds = {k: sum(1 for r in real if r["type"] == k) for k in P.TYPES}
    check("shipped: every state and DC, thousands of counties and cities",
          kinds["State"] == 51 and kinds["County"] > 3000 and kinds["City"] > 19000 and kinds["Congressional District"] > 400, kinds)
    check("shipped: Austin, TX is one city", [r["name"] for r in P.search(real, "Austin, TX", types=["City"])] == ["Austin"])
    check("shipped: Los Angeles County, California is found",
          any(r["type"] == "County" for r in P.search(real, "Los Angeles County, CA")))
    import time  # noqa: E402
    t0 = time.perf_counter()
    for q in ("A", "Austin, TX", "San", "New York", "Cook County", "Texas") * 50:
        P.search(real, q)
    took = (time.perf_counter() - t0) / 300
    check(f"shipped: a search takes under 10 ms ({took * 1000:.1f} ms each)", took < 0.010, took)

    # Round 646: the bisection index gives exactly what reading every row gives
    def brute(rows, query, types=None, limit=20):
        q, stn = query.strip()[:P.MAX_QUERY], None
        if "," in q:
            head, st = q.rsplit(",", 1)
            named = P._norm(P.STATE_CODES.get("".join(st.replace(".", " ").split()).upper(), st))
            if named in P._STATES:
                q, stn = head, named
        qn = P._norm(q)
        want = set(types) & set(P.TYPES) if types else set(P.TYPES)
        hits = [(P._norm(r["name"]) != qn, P.TYPES.index(r["type"]), P._norm(r["name"]), r["criteria_id"], r) for r in rows
                if r["type"] in want and P._norm(r["name"]).startswith(qn) and (stn is None or P._norm(r["state"]) == stn)]
        hits.sort(key=lambda h: h[:4])
        return [dict(h[4]) for h in hits[:max(1, min(limit, P.SEARCH_MAX))]]
    qs = ["A", "a", "Austin", "Austin, TX", "Austin, Texas", "San", "san jose", "New York", "Cook County", "Texas", "St. Louis",
          "st louis", "Washington, D.C.", "Greenfield, CA", "Z", "zz", "Los Angeles County, CA", "Lake", "Mc", "O'"]
    same = [q for q in qs for t in (None, ["City"], ["County", "State"]) for n in (1, 20, 50)
            if P.search(real, q, types=t, limit=n) != brute(real, q, types=t, limit=n)]
    check("R646 shipped: the indexed search equals reading every row (20 queries, 3 type filters, 3 limits)", not same, same)
    edge = [dict(real[0], criteria_id=str(9900001 + i), name=n) for i, n in enumerate(["Az", "Aztec", "A\u00f1asco", "Ab", "B"])]
    check("R646 every name that starts with the query, even one with a letter after z",
          sorted(r["name"] for r in P.search(edge, "A", limit=50)) == sorted(["Az", "Aztec", "A\u00f1asco", "Ab"]))
    odd = [dict(real[0], criteria_id="9900011", name="Ab\U0010ffffx"), dict(real[0], criteria_id="9900012", name="Abc")]
    check("R646 review: a name with the highest character right after the query is still found",
          sorted(r["criteria_id"] for r in P.search(odd, "ab")) == ["9900011", "9900012"])
    some = real[:100]
    check("R646 a new rows list gets its own index", P.search(some, "Austin") == brute(some, "Austin")
          and P.search(real, "Austin, TX", types=["City"]) == brute(real, "Austin, TX", types=["City"]))

src = open(os.path.join(ROOT, "places.py"), encoding="utf-8").read()
check("places.py: stdlib only, no network, no em dash", "import requests" not in src and "urllib" not in src
      and "socket" not in src and chr(0x2014) not in src)

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{'ALL GREEN' if not fails else str(len(fails)) + ' FAILED'}"
      + (f" ({len(skipped)} skipped: no shipped places file yet)" if skipped else ""))
sys.exit(1 if fails else 0)
