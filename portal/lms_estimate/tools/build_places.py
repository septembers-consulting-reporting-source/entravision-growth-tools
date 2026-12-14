"""Build the places file for places.py from Google's public geo targets list. Run offline:

  python3 tools/build_places.py GEOTARGETS.csv [--out data/geo]

GEOTARGETS.csv: Google Ads geo targets, the CSV linked from
  https://developers.google.com/google-ads/api/data/geotargets
  (columns Criteria ID, Name, Canonical Name, Parent ID, Country Code, Target Type, Status).

It keeps active US rows whose Target Type is State, County, City or
Congressional District and writes data/geo/places_us_<today>.csv with the
columns criteria_id, name, canonical_name, type, state. The state is the second
part of the canonical name ("Austin,Texas,United States"), or the name itself
for a state. Rows that are not active, have a malformed id, repeat an id or have
no state are left out and counted, never guessed. The file is public; nobody
signs in anywhere.
"""
import argparse
import csv
import datetime
import os
import re
import sys

TYPES = ("State", "County", "City", "Congressional District")
ID = re.compile(r"^[1-9]\d{0,11}$")


def build(rows, country="US"):
    """(rows sorted by type then state then name, counts) from geo target rows."""
    out, seen = {}, set()
    counts = {"kept": 0, "not_active": 0, "bad_id": 0, "repeated": 0, "no_state": 0}
    for r in rows:
        kind = (r.get("Target Type") or "").strip()
        if kind not in TYPES or (r.get("Country Code") or "").strip() != country:
            continue
        if (r.get("Status") or "").strip() != "Active":
            counts["not_active"] += 1
            continue
        cid = (r.get("Criteria ID") or "").strip()
        name = (r.get("Name") or "").strip()
        canon = (r.get("Canonical Name") or "").strip()
        if not ID.match(cid):
            counts["bad_id"] += 1
            continue
        if cid in seen:   # two rows for one id: neither is trusted
            counts["repeated"] += 1
            out.pop(cid, None)
            continue
        seen.add(cid)
        parts = [p.strip() for p in canon.split(",")]
        state = name if kind == "State" else (parts[-2] if len(parts) >= 3 else "")
        if not name or not state:
            counts["no_state"] += 1
            continue
        out[cid] = {"criteria_id": cid, "name": name, "canonical_name": canon, "type": kind, "state": state}
    counts["kept"] = len(out)
    return sorted(out.values(), key=lambda x: (TYPES.index(x["type"]), x["state"], x["name"], int(x["criteria_id"]))), counts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("geotargets")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "geo"))
    a = ap.parse_args(argv)
    with open(a.geotargets, encoding="utf-8", newline="") as fh:
        rows, counts = build(csv.DictReader(fh))
    if not rows:
        print("no places found; nothing written", file=sys.stderr)
        return 1
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"places_us_{datetime.date.today().isoformat()}.csv")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["criteria_id", "name", "canonical_name", "type", "state"], lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {path}: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
