"""Build the postal code id file for postal.py from Google's public geo targets list. Run offline:

  python3 tools/build_postal.py GEOTARGETS.csv [--country US] [--out data/geo]

GEOTARGETS.csv: Google Ads geo targets, the CSV linked from
  https://developers.google.com/google-ads/api/data/geotargets
  (columns Criteria ID, Name, Canonical Name, Parent ID, Country Code, Target Type, Status).

It keeps active rows of Target Type "Postal Code" in the country whose name is
a 5 digit ZIP, and writes data/geo/postal_<cc>_<today>.csv with the columns
zip, criteria_id. Rows that are not active, not 5 digits or repeated are left
out and counted, never guessed. The file is public; nobody signs in anywhere.
"""
import argparse
import csv
import datetime
import os
import re
import sys

ZIP = re.compile(r"^\d{5}$")
ID = re.compile(r"^[1-9]\d{0,11}$")


def build(rows, country="US"):
    """(sorted [(zip, id)], counts) from geo target rows (dicts with Google's column names)."""
    out, seen = {}, set()
    counts = {"kept": 0, "not_active": 0, "not_5_digits": 0, "repeated": 0, "bad_id": 0}
    for r in rows:
        if (r.get("Target Type") or "").strip() != "Postal Code" or (r.get("Country Code") or "").strip() != country:
            continue
        if (r.get("Status") or "").strip() != "Active":
            counts["not_active"] += 1
            continue
        z, cid = (r.get("Name") or "").strip(), (r.get("Criteria ID") or "").strip()
        if not ZIP.match(z):
            counts["not_5_digits"] += 1
            continue
        if z in seen:
            # Two rows for one ZIP, even if one id is malformed: neither is
            # trusted, and every later row for it is counted too (review N574-4).
            counts["repeated"] += 1
            out.pop(z, None)
            continue
        seen.add(z)
        if not ID.match(cid):
            counts["bad_id"] += 1
            continue
        out[z] = cid
    counts["kept"] = len(out)
    return sorted(out.items()), counts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("geotargets")
    ap.add_argument("--country", default="US", help="US only: postal.py reads US ZIP codes")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "geo"))
    a = ap.parse_args(argv)
    if a.country.upper() != "US":   # review B574-1: a ZIP is a US code
        print("Only US ZIP codes are supported (--country US).", file=sys.stderr)
        return 2
    with open(a.geotargets, encoding="utf-8-sig", newline="") as fh:
        pairs, counts = build(csv.DictReader(fh), a.country.upper())
    if not pairs:
        print("No active postal codes found; nothing written.", file=sys.stderr)
        return 1
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"postal_us_{datetime.date.today().isoformat()}.csv")
    # Review B574-2: write beside it, then swap in whole, so a reader never sees half a file.
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(["zip", "criteria_id"])
        w.writerows(pairs)
    os.replace(tmp, path)
    print(f"Wrote {path}: {counts['kept']:,} ZIP codes; left out {counts['not_active']:,} not active, "
          f"{counts['not_5_digits']:,} not 5 digits, {counts['bad_id']:,} bad ids, {counts['repeated']:,} repeated.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
