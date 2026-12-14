"""Gate for area.py (round 642). Run: python3 tests/check_area.py
Exits 1 on any failure. No network, no files: places rows and the postal table
are small fixtures here."""
import os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import area as A  # noqa: E402
import push  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

def message(fn):
    try:
        fn()
    except A.AreaError as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001
        return f"OTHER {type(exc).__name__}"
    return ""

ROWS = [{"criteria_id": "21176", "name": "Texas", "canonical_name": "Texas,United States", "type": "State", "state": "Texas"},
        {"criteria_id": "1027036", "name": "Travis County", "canonical_name": "Travis County,Texas,United States",
         "type": "County", "state": "Texas"},
        {"criteria_id": "1026201", "name": "Austin", "canonical_name": "Austin,Texas,United States", "type": "City", "state": "Texas"}]
POSTAL = {"90012": "9031927", "90013": "9031928", "78701": "9052001"}

# parse_zips
check("zips: spaces, commas, semicolons and lines; ZIP+4 keeps 5 digits; each once, in order",
      A.parse_zips(" 90012, 90013;90012\n78701-1234 ") == ["90012", "90013", "78701"])
check("zips: a typo is refused by name, never left out", "9001" in message(lambda: A.parse_zips("90012 9001")))
check("zips: letters, other scripts and too many are refused",
      message(lambda: A.parse_zips("9001a")) != "" and message(lambda: A.parse_zips("٩٠٠١٢")) != ""
      and "At most" in message(lambda: A.parse_zips(" ".join(f"{i:05d}" for i in range(A.MAX_ZIPS + 1))))
      and message(lambda: A.parse_zips(None)) != "")
check("zips: empty text is no ZIP codes", A.parse_zips("  ") == [])

# build
a = A.build([{"kind": "place", "id": "21176"}, {"kind": "zips", "zips": ["90012", "90013", "99999"]},
             {"kind": "radius", "zips": ["90013", "78701"], "label": "5 miles around 90012"},
             {"kind": "place", "id": "1027036"}], ROWS, POSTAL)
check("build: places keep their own ids, ZIP codes become postal ids, in line order",
      a["location_ids"] == ["21176", "9031927", "9031928", "9052001", "1027036"], a["location_ids"])
check("build: a ZIP Google does not list is pending, listed on its line, never dropped",
      a["pending_postal_codes"] == ["99999"] and a["lines"][1]["pending"] == ["99999"] and a["lines"][1]["count"] == 3)
check("build: a ZIP in two lines is counted once, in the first, and said so",
      a["lines"][2]["count"] == 1 and a["lines"][2]["ids"] == ["9052001"] and any("counted once" in x for x in a["notices"]), a)
check("build: each line shows how it reads", [x["label"] for x in a["lines"]]
      == ["Texas (state)", "ZIP codes", "5 miles around 90012", "Travis County, Texas (county)"])
b = A.build([{"kind": "place", "id": "21176"}, {"kind": "place", "id": "21176"}], ROWS, POSTAL)
check("build: the same place twice is one location", b["location_ids"] == ["21176"] and b["lines"][1]["ids"] == []
      and "counted once" in b["notices"][0])
d = A.build([{"kind": "zips", "zips": ["90012", "90099"]}], ROWS, dict(POSTAL, **{"90099": "9031927"}))
check("build: two ZIP codes with one Google id are one location", d["location_ids"] == ["9031927"], d["location_ids"])
c = A.build([{"kind": "zips", "zips": ["90012"]}], ROWS, None)
check("build: with no postal file every ZIP is pending", c["location_ids"] == [] and c["pending_postal_codes"] == ["90012"])
for what, lines in [("no lines", []), ("not a list", "x"), ("an unknown kind", [{"kind": "dma", "id": "1"}]),
                    ("a place not in the file", [{"kind": "place", "id": "999"}]), ("a place with no id", [{"kind": "place"}]),
                    ("a ZIP that is not 5 digits", [{"kind": "zips", "zips": ["9001"]}]), ("ZIP codes as text", [{"kind": "zips", "zips": "90012"}]),
                    ("too many lines", [{"kind": "place", "id": "21176"}] * (A.MAX_LINES + 1)),
                    ("too many ZIP codes", [{"kind": "zips", "zips": [f"{i:05d}" for i in range(A.MAX_ZIPS + 1)]}]),
                    ("a line that is not a dict", ["x"])]:
    msg = message(lambda l=lines: A.build(l, ROWS, POSTAL))
    check(f"build: {what} is refused in plain words", msg != "" and not msg.startswith("OTHER"), msg)
many = {f"{i:05d}": str(9000000 + i) for i in range(A.MAX_ZIPS)}
old = A.MAX_LOCATIONS
A.MAX_LOCATIONS = 10
check("build: more locations than fit in one send is refused", "fit in one send" in message(
    lambda: A.build([{"kind": "zips", "zips": [f"{i:05d}" for i in range(11)]}], ROWS, many)))
A.MAX_LOCATIONS = old

# package_geo and the push
g = A.package_geo(a)
check("geo: the locations and the lines, with a short label", g["location_ids"] == a["location_ids"]
      and g["area"]["pending_postal_codes"] == ["99999"] and g["label"].startswith("Texas (state), ZIP codes, 5 miles")
      and g["label"].endswith("and 1 more"))
check("geo: an unbuilt area is refused", message(lambda: A.package_geo({})) != "")
import json  # noqa: E402
pkg = json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8"))
pkg["geo"] = A.package_geo(A.build([{"kind": "place", "id": "21176"}, {"kind": "zips", "zips": ["90012"]}], ROWS, POSTAL))
r = push.build_operations(pkg, 5000, "123-456-7890")
locs = [op["campaign_criterion_operation"]["create"]["location"]["geo_target_constant"] for op in r["operations"]
        if "campaign_criterion_operation" in op and "location" in op["campaign_criterion_operation"]["create"]]
check("push: the area's locations are what the campaign targets, no radius",
      locs == ["geoTargetConstants/21176", "geoTargetConstants/9031927"]
      and not any("proximity" in op.get("campaign_criterion_operation", {}).get("create", {}) for op in r["operations"]), locs)

pkg["geo"] = A.package_geo(A.build([{"kind": "place", "id": "21176"}, {"kind": "zips", "zips": ["90012", "99999"]}], ROWS, POSTAL))
r2 = push.build_operations(pkg, 5000, "123-456-7890")
check("push: a ZIP of the area with no Google id is pending and blocks the send",
      r2["pending_postal_codes"] == ["99999"] and "postal_ids_pending" in {f["code"] for f in push.preflight(pkg, r2) if f["level"] == "block"})
check("push: a clean area does not block on postal ids", "postal_ids_pending" not in {f["code"] for f in push.preflight(
    dict(pkg, geo=A.package_geo(A.build([{"kind": "place", "id": "21176"}], ROWS, POSTAL))),
    push.build_operations(dict(pkg, geo=A.package_geo(A.build([{"kind": "place", "id": "21176"}], ROWS, POSTAL))), 5000, "123-456-7890"))})
allp = A.package_geo(A.build([{"kind": "zips", "zips": ["99998", "99999"]}], ROWS, POSTAL))
r3 = push.build_operations(dict(pkg, geo=allp), 5000, "123-456-7890")
check("push: an area whose ZIP codes are all pending lists them and blocks on them (review R642-2)",
      r3["pending_postal_codes"] == ["99998", "99999"] and "postal_ids_pending" in {f["code"] for f in push.preflight(dict(pkg, geo=allp), r3)})
def raises_value(fn):
    try:
        fn()
    except ValueError:
        return True
    return False
mixed = dict(A.package_geo(A.build([{"kind": "place", "id": "21176"}], ROWS, POSTAL)), center=[34.0, -118.0], radius_mi=20)
check("push: an area mixed with a radius never builds (review R642-1)", raises_value(lambda: push.build_operations(dict(pkg, geo=mixed), 5000, "123-456-7890"))
      and raises_value(lambda: push.build_operations(dict(pkg, geo=dict(mixed, center=None, zip_radius={"zips": []})), 5000, "123-456-7890")))
check("push: a loose location id never builds (review R642-3)",
      all(raises_value(lambda b=b: push.build_operations(dict(pkg, geo={"location_ids": [b]}), 5000, "123-456-7890"))
          for b in ("9\u0660\u0661", "21176\n", " 21176 ", "1_000", "0123", True)))
check("places: ASCII digits only in ids (review R642-3)", not A._places.ID_RE.match("9\u0661") and not A._places.ID_RE.match("21176\n"))
check("build: odd places rows or lines are refused plainly (review R642-4)",
      message(lambda: A.build([{"kind": "place", "id": "1"}], "abc", POSTAL)) == "The places file could not be read."
      and message(lambda: A.build([{"kind": "place", "id": "1"}], [{"criteria_id": "1"}], POSTAL)) == "The places file could not be read."
      and message(lambda: A.package_geo({"location_ids": [], "lines": ["x"]})) == "The area is not built.")

# Round 644: the area as a rep types it
ROWS2 = ROWS + [
    {"criteria_id": "21180", "name": "Washington", "canonical_name": "Washington,United States", "type": "State", "state": "Washington"},
    {"criteria_id": "1014895", "name": "Washington", "canonical_name": "Washington,District of Columbia,United States",
     "type": "City", "state": "District of Columbia"},
    {"criteria_id": "1013962", "name": "Los Angeles", "canonical_name": "Los Angeles,California,United States", "type": "City",
     "state": "California"},
    {"criteria_id": "9057137", "name": "Los Angeles County", "canonical_name": "Los Angeles County,California,United States",
     "type": "County", "state": "California"}]
ln, shown = A.parse_lines("Texas\n\n Travis County, TX \r\nAustin, Texas (city)\n90012, 90013 78701-1234", ROWS2)
check("R644 lines: a state, a county by USPS code, a city as the screen writes it, and a ZIP list",
      ln == [{"kind": "place", "id": "21176"}, {"kind": "place", "id": "1027036"}, {"kind": "place", "id": "1026201"},
             {"kind": "zips", "zips": ["90012", "90013", "78701"]}], ln)
check("R644 lines: the text comes back with each place written as shown, blank lines dropped",
      shown == "Texas (state)\nTravis County, Texas (county)\nAustin, Texas (city)\n90012, 90013, 78701", shown)
check("R644 lines: the shown text reads back to the same lines", A.parse_lines(shown, ROWS2)[0] == ln)
amb = message(lambda: A.parse_lines("Washington", ROWS2))
check("R644 lines: a name that fits several places is refused with the choices, never guessed",
      amb.startswith("Line 1: ") and "fits 2 places" in amb and "Washington (state)" in amb
      and "Washington, District of Columbia (city)" in amb, amb)
check("R644 lines: the type in brackets or the state settles it",
      A.parse_lines("Washington (state)", ROWS2)[0] == [{"kind": "place", "id": "21180"}]
      and A.parse_lines("Washington, DC", ROWS2)[0] == [{"kind": "place", "id": "1014895"}]
      and A.parse_lines("washington, d.c. (CITY)", ROWS2)[0] == [{"kind": "place", "id": "1014895"}])
check("R644 lines: only an exact name, never a name that only starts the same",
      message(lambda: A.parse_lines("Los Angeles Co", ROWS2)).startswith("Line 1: no place named")
      and A.parse_lines("Los Angeles, CA", ROWS2)[0] == [{"kind": "place", "id": "1013962"}])
check("R644 lines: every refusal names its line",
      message(lambda: A.parse_lines("Texas\n90012 9001", ROWS2)) == "Line 2: these are not ZIP codes: 9001."
      and message(lambda: A.parse_lines("Texas\nNowhere, TX", ROWS2)).startswith("Line 2: no place named"))
check("R644 lines: an empty area, too many lines, too long, not text",
      "at least one" in message(lambda: A.parse_lines(" \n ", ROWS2))
      and "At most 50 lines" in message(lambda: A.parse_lines("\n".join(["90012"] * 51), ROWS2))
      and "longer than" in message(lambda: A.parse_lines("9" * (A.MAX_TEXT + 1), ROWS2))
      and message(lambda: A.parse_lines(None, ROWS2)) == "Type the area as text.")
check("R644 lines: with no places file ZIP codes still work and a name says why it cannot",
      A.parse_lines("90012", None)[0] == [{"kind": "zips", "zips": ["90012"]}]
      and "places file" in message(lambda: A.parse_lines("Texas", None)))
check("R644 lines: a line of commas, dashes or semicolons only is refused, never an empty ZIP list",
      message(lambda: A.parse_lines(" , - ;", ROWS2)).startswith("Line 1: ") and "no ZIP code" in message(lambda: A.parse_lines(" , ;", ROWS2)))
check("R644 lines: an unknown word in brackets stays part of the name",
      message(lambda: A.parse_lines("Texas (the state)", ROWS2)).startswith("Line 1: no place named"))
check("R644 lines: a place name over 100 characters is refused", "at most 100" in message(lambda: A.parse_lines("A" * 101, ROWS2)))
ROWS3 = ROWS2 + [{"criteria_id": "1013828", "name": "Greenfield", "canonical_name": "Greenfield,California,United States",
                  "type": "City", "state": "California"},
                 {"criteria_id": "9263283", "name": "Greenfield", "canonical_name": "Greenfield,California,United States",
                  "type": "City", "state": "California"}]
two = message(lambda: A.parse_lines("Greenfield, CA", ROWS3))
check("R644 lines: two places with the same name, state and type are offered with their Google ids",
      "Greenfield, California (city 1013828); Greenfield, California (city 9263283)" in two, two)
check("R644 lines: the id in brackets picks one, and the written text keeps it so it reads back",
      A.parse_lines("Greenfield, California (city 9263283)", ROWS3) == ([{"kind": "place", "id": "9263283"}],
                                                                       "Greenfield, California (city 9263283)")
      and A.parse_lines("Austin, TX", ROWS3)[1] == "Austin, Texas (city)")
check("R644 lines: an id that is not that place is refused, never used",
      message(lambda: A.parse_lines("Austin, Texas (city 9263283)", ROWS3)).startswith("Line 1: no place named"))
_g = A.package_geo(A.build(*[A.parse_lines("Texas\n90012, 99999", ROWS2)[0]], ROWS2, POSTAL))
check("R644 lines: parse then build gives the push its locations and pending ZIP codes",
      _g["location_ids"] == ["21176", "9031927"] and _g["area"]["pending_postal_codes"] == ["99999"], _g)
# Round 645: a radius as one line
rl, rs = A.parse_lines("Texas\n20 mi around 90012\n5 Miles from 200 N Spring St,  Los Angeles\n2.5 mi of 34.06, -118.24", ROWS2)
check("R645 radius lines: miles and a center (ZIP, address or point), with the line number for the host",
      rl[1:] == [{"kind": "radius_request", "radius_mi": 20.0, "center": "90012", "line": 2},
                 {"kind": "radius_request", "radius_mi": 5.0, "center": "200 N Spring St, Los Angeles", "line": 3},
                 {"kind": "radius_request", "radius_mi": 2.5, "center": "34.06, -118.24", "line": 4}], rl)
check("R645 radius lines: written back the one way, and read back the same",
      rs.split("\n")[1:] == ["20 mi around 90012", "5 mi around 200 N Spring St, Los Angeles", "2.5 mi around 34.06, -118.24"]
      and A.parse_lines(rs, ROWS2)[0] == rl)
check("R645 radius lines: at most 5, and a long center is refused",
      "at most 5 radius lines" in message(lambda: A.parse_lines("\n".join(["1 mi around 90012"] * 6), ROWS2))
      and "at most 100" in message(lambda: A.parse_lines("1 mi around " + "a" * 101, ROWS2)))
check("R645 radius lines: build never takes one the host has not looked up",
      "not a place" in message(lambda: A.build([{"kind": "radius_request", "radius_mi": 1.0, "center": "90012"}], ROWS2, POSTAL)))
check("R645 radius lines: a name that only looks like one stays a place name",
      message(lambda: A.parse_lines("Miles City, MT", ROWS2)).startswith("Line 1: no place named"))
# Round 649: each line keeps its ZIP codes, each once in the area, for the area's Census figures
_b = A.build([{"kind": "zips", "zips": ["90012", "90013"]}, {"kind": "radius", "zips": ["90013", "99999"], "label": "r"},
              {"kind": "place", "id": "21176"}], ROWS2, POSTAL)
check("R649 lines keep their ZIP codes, each once in the area (pending ones too)",
      [x.get("zips") for x in _b["lines"]] == [["90012", "90013"], ["99999"], None], [x.get("zips") for x in _b["lines"]])
src = open(os.path.join(ROOT, "area.py"), encoding="utf-8").read()
check("area.py: stdlib only, no network, no em dash", "urllib" not in src and "socket" not in src and chr(0x2014) not in src)

print(f"\n{'ALL GREEN' if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
