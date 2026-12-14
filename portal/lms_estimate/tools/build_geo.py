"""Build the city file for geo.py from two public downloads. Run offline:

  python3 tools/build_geo.py GEOTARGETS.csv GAZETTEER_PLACES.txt [--out data/geo]

GEOTARGETS.csv: Google Ads geo targets, the CSV linked from
  https://developers.google.com/google-ads/api/data/geotargets
  (columns Criteria ID, Name, Canonical Name, Parent ID, Country Code, Target Type, Status).
GAZETTEER_PLACES.txt: the US Census national places gazetteer, tab separated
  (columns USPS, GEOID, ..., NAME, ..., INTPTLAT, INTPTLONG), from
  https://www.census.gov/geographies/reference-files/time-series/geo/gazetteer-files.html

It keeps active US City targets and gives each the center of the Census place
with the same name in the same state ("Los Angeles city" in CA for
"Los Angeles,California,United States"). Cities with no Census match are
left out and counted, never guessed. Writes data/geo/cities_us_<today>.csv and
prints how many matched. Both files are public; nobody signs in anywhere.
"""
import argparse
import csv
import datetime
import os
import re
import sys

STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
    "Connecticut": "CT", "Delaware": "DE", "District of Columbia": "DC", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS",
    "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA",
    "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS", "Missouri": "MO", "Montana": "MT",
    "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM",
    "New York": "NY", "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK",
    "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD",
    "Tennessee": "TN", "Texas": "TX", "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA",
    "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY", "Puerto Rico": "PR",
}
# Census place names end in their legal type ("Los Angeles city", "Bel Air CDP");
# consolidated ones also end in "(balance)".
BALANCE = re.compile(r"\s*\(balance\)$", re.I)
SUFFIX = re.compile(r"\s+(city and borough|consolidated government|metropolitan government|metro government|"
                    r"unified government|urban county|municipality|borough|village|town|city|CDP|comunidad|"
                    r"zona urbana)$", re.I)
# Incorporated places win over a census designated place of the same name;
# an alias (a shorter form of a longer name) only fills a name nothing else has.
RANK = {"city": 0, "town": 1, "village": 1, "borough": 1, "municipality": 1, "city and borough": 0,
        "consolidated government": 0, "metropolitan government": 0, "metro government": 0,
        "unified government": 0, "urban county": 0}
ALIAS = 10


def norm(name):
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", name.lower().replace("saint ", "st ").replace("st. ", "st ")).split())


def aliases(base):
    """Shorter forms Google may use for a long Census name, review R322-2:
    "Ventura (San Buenaventura)" gives Ventura, "Nashville-Davidson" gives
    Nashville, "Urban Honolulu" gives Honolulu, "Boise City" gives Boise."""
    out = []
    if "(" in base:
        out.append(base.split("(", 1)[0])
    for sep in ("-", "/"):
        if sep in base:
            out.append(base.split(sep, 1)[0])
    if base.lower().startswith("urban "):
        out.append(base[6:])
    if base.lower().endswith(" city"):
        out.append(base[:-5])
    return [a.strip() for a in out if a.strip()]


def gazetteer(path):
    """{(state, name): (lat, lng)}; a name two places share at the same rank is left out (never guessed)."""
    best, tied = {}, set()

    def put(key, rank, lat, lng):
        cur = best.get(key)
        if cur is None or rank < cur[0]:
            best[key] = (rank, lat, lng)
            tied.discard(key)
        elif rank == cur[0] and (lat, lng) != cur[1:]:
            tied.add(key)

    with open(path, encoding="latin-1", newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        head = [h.strip() for h in next(reader)]
        ix = {h: i for i, h in enumerate(head)}
        for need in ("USPS", "NAME", "INTPTLAT", "INTPTLONG"):
            if need not in ix:
                raise SystemExit(f"the gazetteer has no {need} column")
        for row in reader:
            if len(row) < len(head):
                continue
            full = BALANCE.sub("", row[ix["NAME"]].strip())
            m = SUFFIX.search(full)
            kind = (m.group(1).lower() if m else "")
            base = SUFFIX.sub("", full)
            st = row[ix["USPS"]].strip()
            rank = RANK.get(kind, 2)
            try:
                lat, lng = float(row[ix["INTPTLAT"]]), float(row[ix["INTPTLONG"]])
            except ValueError:
                continue
            put((st, norm(base)), rank, lat, lng)
            for a in aliases(base):
                put((st, norm(a)), ALIAS + rank, lat, lng)
    gazetteer.tied = len(tied)
    return {k: (v[1], v[2]) for k, v in best.items() if k not in tied}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("geotargets")
    ap.add_argument("gazetteer")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "geo"))
    ap.add_argument("--date", default=datetime.date.today().isoformat())
    a = ap.parse_args(argv)
    places = gazetteer(a.gazetteer)
    rows, missed = [], 0
    with open(a.geotargets, encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            if r.get("Country Code") != "US" or r.get("Target Type") != "City" or r.get("Status") != "Active":
                continue
            parts = [p.strip() for p in (r.get("Canonical Name") or "").split(",")]
            state = STATES.get(parts[1]) if len(parts) >= 3 else None
            hit = places.get((state, norm(r.get("Name") or ""))) if state else None
            if not hit:
                missed += 1
                continue
            rows.append([r["Criteria ID"], r["Name"], r["Canonical Name"], state, f"{hit[0]:.6f}", f"{hit[1]:.6f}"])
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"cities_us_{a.date}.csv")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["criteria_id", "name", "canonical_name", "state", "lat", "lng"])
        w.writerows(sorted(rows, key=lambda x: int(x[0])))
    print(f"wrote {path}: {len(rows):,} cities with a center, {missed:,} active US cities had no Census match "
          f"({getattr(gazetteer, 'tied', 0):,} Census names shared by two places were left out)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
