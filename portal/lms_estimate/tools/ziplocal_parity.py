"""Check ziplocal against Entravision's own ZIP radius code (round 620).

Runs the service's server/zip-radius.js (findZipsInRadius) under node and
ziplocal.match on the same reference file, for random centers and radii,
centroid and boundary (TIGERweb replaced by the same made up ZCTA list on
both sides, and sometimes made to fail), with and without PO box ZIPs, and
prints how many rows differ. No network.

  python3 tools/ziplocal_parity.py --js <zipcode-mapping>/server/zip-radius.js [--ref FILE] [--cases 50]

Needs node 18 or newer. Prints "0 differ" when the two agree. Oct 29 2026:
50 cases, 5,591 ZIP rows, 0 differ.
"""
import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import ziplocal as L  # noqa: E402

RUNNER = r"""
import { loadZipReference, findZipsInRadius } from "./zip-radius.mjs";
const ref = loadZipReference(process.argv[2]);
const cases = JSON.parse(await new Promise(r => { let s = ""; process.stdin.on("data", d => s += d); process.stdin.on("end", () => r(s)); }));
const out = [];
for (const c of cases) {
  globalThis.fetch = async () => { if (c.fail) throw new Error("down");
    return { ok: true, status: 200, json: async () => ({ features: c.ids.map(g => ({ attributes: { GEOID: g } })) }) }; };
  const r = await findZipsInRadius({ lat: c.lat, lng: c.lng, radiusMiles: c.r, method: c.method, includePointZips: c.p }, ref);
  out.push({ m: r.method, n: r.notices, z: r.zips.map(z => [z.zip, z.distanceMiles, z.centroidInRadius, z.matchedBy, z.source, z.zipType, z.county, z.dma, z.state]) });
}
console.log(JSON.stringify(out));
"""


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--js", required=True, help="the service's server/zip-radius.js")
    ap.add_argument("--ref", default=None, help="a zip_reference_<date>.json (default: the newest in data/zip)")
    ap.add_argument("--cases", type=int, default=50)
    ap.add_argument("--seed", type=int, default=620)
    a = ap.parse_args(argv)
    path = a.ref or L.resolve_source(L.DEFAULT_DIR)
    if not path:
        print("no ZIP reference file")
        return 2
    ref = L.load(path)
    rnd = random.Random(a.seed)
    zctas = [r for r in ref["records"] if r["zcta"]]
    cases = []
    for i in range(a.cases):
        rec = rnd.choice(ref["records"])
        lat, lng = rec["lat"] + rnd.uniform(-.2, .2), rec["lng"] + rnd.uniform(-.2, .2)
        r = round(rnd.uniform(0.1, 60), 2)
        method = "boundary" if i % 2 else "centroid"
        ids = [z["zip"] for z in zctas if L.miles(lat, lng, z["lat"], z["lng"]) <= r * 1.25] if method == "boundary" else []
        rnd.shuffle(ids)
        cases.append({"lat": lat, "lng": lng, "r": r, "method": method, "p": rnd.random() < .5, "ids": ids,
                      "fail": method == "boundary" and i % 7 == 3})
    tmp = tempfile.mkdtemp()
    try:
        shutil.copy(a.js, os.path.join(tmp, "zip-radius.mjs"))
        with open(os.path.join(tmp, "run.mjs"), "w") as fh:
            fh.write(RUNNER)
        js = json.loads(subprocess.run(["node", os.path.join(tmp, "run.mjs"), path], input=json.dumps(cases),
                                       capture_output=True, text=True, check=True).stdout)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    bad = rows = 0
    for c, j in zip(cases, js):
        def boundary(lat, lng, r, c=c):
            if c["fail"]:
                raise OSError("down")
            return set(c["ids"])
        m, zips, notes = L.match(ref, c["lat"], c["lng"], c["r"], c["method"], c["p"], boundary)
        py = [[z["zip"], z["distance_mi"], z["centroid_in_radius"], z["matched_by"], z["source"], z["zip_type"],
               z["county"], z["dma"]] for z in zips]
        jj = [row[:8] for row in j["z"]]
        states = all(L.state_code(row[8]) == z["state"] for row, z in zip(j["z"], zips))
        rows += len(py)
        if py != jj or m != j["m"] or notes != j["n"] or not states:
            bad += 1
            print("DIFF", json.dumps(c)[:200])
    print(f"{len(cases)} cases, {rows:,} ZIP rows, {bad} differ")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
