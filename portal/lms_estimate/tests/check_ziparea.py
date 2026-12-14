"""ZIP radius area checks (round 571). Run: python3 tests/check_ziparea.py
The estimate's geo block for a ZIP radius area (zipradius.package_geo), the
push (postal code locations only for ZIPs with a Google id, the rest listed
as pending and the send blocked, never a proximity circle), the dry run text
and the printable estimate's ZIP lines. No network: the lookup result is
built here in the contract shape. ZIP rows and ids are made up."""
import copy
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import zipradius as Z  # noqa: E402
import push as P  # noqa: E402
import render as R  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)


def result(n=256, method="boundary", matched="200 N Spring St, Los Angeles, CA 90012"):
    zips = [{"zip": f"9{i:04d}", "distance_mi": round(i * 0.07, 2), "centroid_in_radius": bool(i % 9),
             "county": "Los Angeles County", "state": "CA", "dma": "Los Angeles", "source": "census-zcta",
             "zip_type": "standard"} for i in range(n)]
    return {"location": {"lat": 34.0614, "lng": -118.2385, "matched_address": matched, "geocoder": "census"},
            "method_applied": method, "count": n, "zips": zips,
            "notices": ["Some ZIPs may not be targetable on every ad platform."], "data_version": "2026-10-16"}


with open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8") as fh:
    FORD = json.load(fh)


def pkg_with(geo):
    p = copy.deepcopy(FORD)
    p["geo"] = geo
    return p


# ---- configured(): presence only
check("configured: no key", Z.configured({}) is False)
check("configured: blank key", Z.configured({Z.ENV_KEY: "   "}) is False)
check("configured: a key", Z.configured({Z.ENV_KEY: "abc"}) is True)

# ---- package_geo
g = Z.package_geo(result(), 20)
check("geo: area kind", g["area"] == "zip_radius")
check("geo: center from the lookup", g["center"] == [34.0614, -118.2385])
check("geo: radius kept for the drawing", g["radius_mi"] == 20)
check("geo: label names the matched address", g["label"] == "20 miles around 200 N Spring St, Los Angeles, CA 90012", g["label"])
check("geo: 256 ZIPs kept", g["zip_radius"]["count"] == 256 and len(g["zip_radius"]["zips"]) == 256)
check("geo: method", g["zip_radius"]["method"] == "boundary")
check("geo: matched address", g["zip_radius"]["matched_address"].startswith("200 N Spring"))
check("geo: notices and data version", g["zip_radius"]["notices"] and g["zip_radius"]["data_version"] == "2026-10-16")
check("geo: no Google ids yet", g["zip_radius"]["google_ids"] == {})
check("geo: no location_ids or cities (never a city list)", "location_ids" not in g and "cities" not in g)
r0 = result()
g2 = Z.package_geo(r0, 20)
g2["zip_radius"]["zips"][0]["zip"] = "00000"
check("geo: zips are copies", r0["zips"][0]["zip"] == "90000")
g3 = Z.package_geo(result(matched=None), 7.5)
check("geo: no matched address", g3["label"] == "7.5 miles around the center" and g3["zip_radius"]["matched_address"] is None, g3["label"])
g4 = Z.package_geo(result(3), 5, google_ids={"90000": "9031942", "90001": 9031943, "90002": "12x", "bad": "1"})
check("geo: only digit ids for real ZIPs kept", g4["zip_radius"]["google_ids"] == {"90000": "9031942", "90001": "9031943"},
      g4["zip_radius"]["google_ids"])
for bad in (None, {}, {"zips": "x"}):
    try:
        Z.package_geo(bad, 5)
        check(f"geo: refuses {bad!r}", False)
    except Z.ZipRadiusError as e:
        check(f"geo: refuses {bad!r}", e.code == "unavailable")
try:
    Z.package_geo(result(1), "x")
    check("geo: refuses a bad radius", False)
except Z.ZipRadiusError as e:
    check("geo: refuses a bad radius", e.code == "invalid_input")

# ---- push.zip_targets
found, pending = P.zip_targets(g4)
check("targets: two with ids", found == [("90000", "9031942"), ("90001", "9031943")], found)
check("targets: one pending, listed not dropped", pending == ["90002"], pending)
check("targets: not a ZIP area", P.zip_targets({"center": [1, 2], "radius_mi": 5}) == ([], []))
check("targets: None", P.zip_targets(None) == ([], []))
zero = Z.package_geo(result(2), 5, google_ids={"90000": "0", "90001": "0123"})
check("geo: id 0 and leading zeros refused (review N571-3)", zero["zip_radius"]["google_ids"] == {})
zero["zip_radius"]["google_ids"] = {"90000": "0", "90001": "007"}
check("targets: id 0 is pending, never geoTargetConstants/0", P.zip_targets(zero) == ([], ["90000", "90001"]))
bool_ids = Z.package_geo(result(1), 5)
bool_ids["zip_radius"]["google_ids"] = {"90000": True}
check("targets: a boolean is not an id", P.zip_targets(bool_ids) == ([], ["90000"]))

# ---- build_operations: ZIPs pending, no proximity circle
res = P.build_operations(pkg_with(g), 5000, "123-456-7890")
crit = [op["campaign_criterion_operation"]["create"] for op in res["operations"] if "campaign_criterion_operation" in op]
check("push: no proximity for a ZIP area", not any("proximity" in c for c in crit))
check("push: no location sent while ids are pending", not any("location" in c for c in crit))
check("push: 256 pending", len(res["pending_postal_codes"]) == 256 and res["pending_postal_codes"][0] == "90000")
check("push: location count 0", res["summary"]["counts"]["location_criteria"] == 0)
fs = P.preflight(pkg_with(g), res)
codes = [f["code"] for f in fs if f["level"] == "block"]
check("preflight: postal_ids_pending blocks", "postal_ids_pending" in codes, codes)
check("preflight: the pending block replaces no_location_target", "no_location_target" not in codes, codes)
msg = next(f["message"] for f in fs if f["code"] == "postal_ids_pending")
check("preflight: the message counts and says pending", msg.startswith("256 ZIP codes have no Google location id yet (Google ids pending)"), msg)
txt = P.dry_run_text(res, fs)
check("dry run: pending line", "ZIP codes with Google ids pending (not sent): 256" in txt)
check("dry run: pending ZIPs listed", "90000 90001" in txt and "90255" in txt)
check("dry run: not ready", "Not ready: fix the blocking checks first." in txt)

# with ids: postal code locations, one per ZIP with an id, the rest pending
res4 = P.build_operations(pkg_with(g4), 5000, "123-456-7890")
locs = [op["campaign_criterion_operation"]["create"]["location"]["geo_target_constant"]
        for op in res4["operations"] if "location" in op.get("campaign_criterion_operation", {}).get("create", {})]
check("push: ZIPs with ids become locations", locs == ["geoTargetConstants/9031942", "geoTargetConstants/9031943"], locs)
check("push: location count 2", res4["summary"]["counts"]["location_criteria"] == 2)
check("push: the third is pending", res4["pending_postal_codes"] == ["90002"])
fs4 = P.preflight(pkg_with(g4), res4)
check("preflight: one pending still blocks", any(f["code"] == "postal_ids_pending" and f["message"].startswith("1 ZIP code has")
                                                 for f in fs4), [f["message"] for f in fs4 if f["code"] == "postal_ids_pending"])
all_ids = Z.package_geo(result(3), 5, google_ids={"90000": "1", "90001": "2", "90002": "3"})
res_all = P.build_operations(pkg_with(all_ids), 5000, "123-456-7890")
fs_all = P.preflight(pkg_with(all_ids), res_all)
check("preflight: every id known, no location block",
      not any(f["code"] in ("postal_ids_pending", "no_location_target") for f in fs_all), [f["code"] for f in fs_all if f["level"] == "block"])
check("push: no pending list when every id is known", res_all["pending_postal_codes"] == [])

# the Ford proximity push is unchanged
ford = P.build_operations(copy.deepcopy(FORD), 5000, "123-456-7890")
check("push: Ford keeps one proximity target", ford["summary"]["counts"]["location_criteria"] == 1
      and any("proximity" in op.get("campaign_criterion_operation", {}).get("create", {}) for op in ford["operations"]))
check("push: Ford has no pending ZIPs", ford["pending_postal_codes"] == [])
check("dry run: Ford has no ZIP line", "ZIP codes with Google ids" not in P.dry_run_text(ford, P.preflight(FORD, ford)))

# ---- printable estimate
p = pkg_with(g)
html, _f = R.build(p)
check("render: ZIP line under the drawing", "256 ZIP codes (any part inside) · 200 N Spring St, Los Angeles, CA 90012" in html)
check("render: label", "20 miles around 200 N Spring St" in html)
check("render: no locations page without the option", "ZIP codes <span class=\"mut\">" not in html)
p2 = pkg_with(g)
p2["print_options"] = {"all_locations": True}
html2, _f = R.build(p2)
check("render: the ZIP page with the option", "256 ZIP codes <span class=\"mut\">" in html2)
check("render: 120 listed, the rest counted", html2.count("Los Angeles County</li>") == 120 and "and 136 more" in html2)
g5 = Z.package_geo(result(2, method="centroid", matched="<b>x</b>"), 3)
html5, _f = R.build(pkg_with(g5))
check("render: centroid wording", "2 ZIP codes (center inside)" in html5)
check("render: matched address escaped", "<b>x</b>" not in html5 and "&lt;b&gt;x&lt;/b&gt;" in html5)
check("render: Ford has no ZIP line", "ZIP code" not in R.build(copy.deepcopy(FORD))[0])

# ---- house style
for fn in ("zipradius.py", "push.py", "render.py"):
    src = open(os.path.join(ROOT, fn), encoding="utf-8").read()
    check(f"house style: no em dash in {fn}", "—" not in src)

print()
print(f"{len(fails)} failed" if fails else "ALL GREEN")
sys.exit(1 if fails else 0)
