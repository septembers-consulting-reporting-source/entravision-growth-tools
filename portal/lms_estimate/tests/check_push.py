"""Gate for push to account (dry run builder). Run: python3 tests/check_push.py
Exits 1 on any failure. No network, no Google Ads client, nothing is sent."""
import collections, copy, json, os, subprocess, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import push  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

def raises(fn, exc=ValueError):
    try:
        fn()
    except exc:
        return True
    except Exception:  # noqa: BLE001
        return False
    return False

def creates(result, kind):
    return [op[kind]["create"] for op in result["operations"] if kind in op]

def blocks(findings, code=None):
    return [f for f in findings if f["level"] == "block" and (code is None or f["code"] == code)]

pkg = json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json")))
cat = pkg["category"]
CID = "123-456-7890"
r = push.build_operations(pkg, 5000, CID)
c = r["summary"]["counts"]
findings = push.preflight(pkg, r)

# 1. Shape and counts (MISSION acceptance: 1 campaign, 1 ad group, 26 keywords, 665 negatives, 1 RSA, all paused)
check("customer id digits only", r["customer_id"] == "1234567890", r["customer_id"])
unique_negs = len({n.strip().lower() for n in cat["negatives"]})
if unique_negs != 665:
    print(f"NOTE fixture negatives deduplicate to {unique_negs}")
expected = dict(campaigns=1, campaign_budgets=1, ad_groups=1, keywords=26, shared_sets=1, shared_negatives=unique_negs,
                campaign_shared_sets=1, rsas=3, campaign_negatives=0, location_criteria=1, language_criteria=1)
check("fixture negatives already unique (665)", unique_negs == 665, unique_negs)
for k, v in expected.items():
    check(f"count {k} = {v}", c.get(k) == v, c.get(k))
for k, n in [("campaign_operation", 1), ("campaign_budget_operation", 1), ("ad_group_operation", 1),
             ("shared_set_operation", 1), ("shared_criterion_operation", unique_negs),
             ("campaign_shared_set_operation", 1), ("ad_group_ad_operation", 3)]:   # Round 1047: three RSAs per ad group
    check(f"operations hold {n} {k}", len(creates(r, k)) == n, len(creates(r, k)))
kws = creates(r, "ad_group_criterion_operation")
check("26 keyword operations", len(kws) == 26, len(kws))

# 2. Statuses
camp = creates(r, "campaign_operation")[0]
ag = creates(r, "ad_group_operation")[0]
ad = creates(r, "ad_group_ad_operation")[0]
check("campaign, ad group and ad all PAUSED",
      [camp["status"], ag["status"], ad["status"]] == ["PAUSED"] * 3, [camp["status"], ag["status"], ad["status"]])
check("summary statuses only PAUSED", r["summary"]["statuses"] == ["PAUSED"], r["summary"]["statuses"])

# 3. Budget and campaign settings
budget = creates(r, "campaign_budget_operation")[0]
check("amount_micros 164,470,000", budget["amount_micros"] == 164_470_000 and isinstance(budget["amount_micros"], int),
      budget["amount_micros"])
check("budget STANDARD and not shared", budget["delivery_method"] == "STANDARD" and budget["explicitly_shared"] is False)
check("network flags: Google search only", camp["network_settings"] == {
    "target_google_search": True, "target_search_network": False,
    "target_content_network": False, "target_partner_search_network": False}, camp["network_settings"])
check("maximize clicks is target_spend", camp.get("target_spend") == {} and "manual_cpc" not in camp)
check("SEARCH channel", camp["advertising_channel_type"] == "SEARCH")
check("presence only", camp["geo_target_type_setting"] == {"positive_geo_target_type": "PRESENCE",
                                                          "negative_geo_target_type": "PRESENCE"})
check("EU political flag set", camp["contains_eu_political_advertising"] == "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING")
check("campaign name from estimate and tier", camp["name"] == "Ford Dealers, Los Angeles: $5,000 plan", camp["name"])
check("campaign points at the budget temp id", camp["campaign_budget"] == budget["resource_name"]
      and budget["resource_name"] == "customers/1234567890/campaignBudgets/-1", budget["resource_name"])
crit = creates(r, "campaign_criterion_operation")
prox = [x["proximity"] for x in crit if "proximity" in x]
check("proximity 20 miles in micro degrees", len(prox) == 1 and prox[0]["radius"] == 20 and prox[0]["radius_units"] == "MILES"
      and prox[0]["geo_point"] == {"latitude_in_micro_degrees": 34060734, "longitude_in_micro_degrees": -118239740}, prox)
check("English is languageConstants/1000",
      [x["language"]["language_constant"] for x in crit if "language" in x] == ["languageConstants/1000"])

# 4. Temp ids and dependency order
order = [next(iter(op)) for op in r["operations"]]
check("dependency order: budget, campaign, criteria, ad group first",
      order[:5] == ["campaign_budget_operation", "campaign_operation", "campaign_criterion_operation",
                    "campaign_criterion_operation", "ad_group_operation"], order[:5])
check("shared set before its criteria and link",
      order.index("shared_set_operation") < order.index("shared_criterion_operation") < order.index("campaign_shared_set_operation"))
rns = [b["resource_name"] for op in r["operations"] for b in [next(iter(op.values()))["create"]] if "resource_name" in b]
check("temp ids negative and unique", len(rns) == len(set(rns)) and all(int(x.rsplit("/", 1)[1]) < 0 for x in rns), rns)

# 5. Match types by encoding
want = collections.Counter("EXACT" if p.startswith("[") else "PHRASE" if p.startswith('"') else "BROAD" for p in cat["positives"])
got = collections.Counter(k["keyword"]["match_type"] for k in kws)
check(f"match types match encodings {dict(want)}", got == want, dict(got))
check("keyword text has no encoding characters", all(not set('[]"') & set(k["keyword"]["text"]) for k in kws))
check("keywords ENABLED inside the paused campaign", {k["status"] for k in kws} == {"ENABLED"})

# 6. RSA
rsa = ad["ad"]["responsive_search_ad"]
check("RSA final URL from estimate", ad["ad"]["final_urls"] == [pkg["estimate"]["url"]], ad["ad"]["final_urls"])
check("RSA 12 headlines and 4 descriptions as stored",
      [h["text"] for h in rsa["headlines"]] == cat["rsa"]["headlines"] and [d["text"] for d in rsa["descriptions"]] == cat["rsa"]["descriptions"])
check("paths letters and digits, 15 or fewer", all(len(rsa[p]) <= 15 and rsa[p].isalnum() or rsa[p] == "" for p in ("path1", "path2")),
      (rsa["path1"], rsa["path2"]))
alt = copy.deepcopy(pkg)
alt["category"]["rsa"] = [{"h": ["A one", "A two", "A three"], "d": ["Desc one.", "Desc two."]}, {"h": ["x"], "d": ["y"]}]
rsa_alt = creates(push.build_operations(alt, 5000, CID), "ad_group_ad_operation")[0]["ad"]["responsive_search_ad"]
check("list of {h,d} RSA shape uses the first ad", [h["text"] for h in rsa_alt["headlines"]] == ["A one", "A two", "A three"])

# 7. Preflight on Ford
check("zero block findings on Ford", not blocks(findings), blocks(findings))

# 8. Preflight catches bad input
def build_find(mut=None, **kw):
    p = copy.deepcopy(pkg)
    if mut:
        mut(p)
    res = push.build_operations(p, 5000, CID, **kw)
    return push.preflight(p, res)

def long_head(p): p["category"]["rsa"]["headlines"][0] = "X" * 31
def bang_head(p): p["category"]["rsa"]["headlines"][0] = "Buy A Ford Today!"
def bad_url(p): p["estimate"]["url"] = "ftp://ford.com"
def no_url(p): p["estimate"]["url"] = ""
def neg_conflict(p): p["category"]["negatives"].append("ford dealer")
check("blocks a 31 character headline", blocks(build_find(long_head), "headline_too_long"))
check("blocks a headline with !", blocks(build_find(bang_head), "headline_exclamation"))
check("blocks a non http final URL", blocks(build_find(bad_url), "bad_final_url"))
check("blocks an empty final URL", blocks(build_find(no_url), "bad_final_url"))
check("blocks a negative that conflicts with a positive", blocks(build_find(neg_conflict), "negative_blocks_keyword"))
check("blocks a conflicting estimate level negative",
      blocks(build_find(extra_negatives=("new ford",)), "negative_blocks_keyword"))
enabled = copy.deepcopy(r)
for op in enabled["operations"]:
    if "campaign_operation" in op:
        op["campaign_operation"]["create"]["status"] = "ENABLED"
check("blocks an ENABLED campaign", blocks(push.preflight(pkg, enabled), "not_paused"))
check("original result untouched by that copy", camp["status"] == "PAUSED")
def caps(p): p["category"]["rsa"]["descriptions"][0] = "HUGE Sale On Every Ford."
check("warns on all caps words", [f for f in build_find(caps) if f["code"] == "excessive_caps" and f["level"] == "warn"])
def dup(p): p["category"]["positives"].append('"ford dealer"')
check("warns on a duplicate keyword", [f for f in build_find(dup) if f["code"] == "duplicate_keyword" and f["level"] == "warn"])

# 9. Errors and options
check("bad customer id raises ValueError", raises(lambda: push.build_operations(pkg, 5000, "123-456-789")))
check("letters in customer id raise ValueError", raises(lambda: push.build_operations(pkg, 5000, "abc-def-ghij")))
manual = push.build_operations(pkg, 5000, CID, bid_strategy="MANUAL_CPC")
mc = creates(manual, "campaign_operation")[0]
check("MANUAL_CPC gives manual_cpc", mc.get("manual_cpc") == {} and "target_spend" not in mc)
check("TARGET_CPA raises ValueError", raises(lambda: push.build_operations(pkg, 5000, CID, bid_strategy="TARGET_CPA")))
def lang(p): p["estimate"]["language"] = "Klingon"
check("unknown language raises ValueError", raises(lambda: build_find(lang)))
def es(p): p["estimate"]["language"] = "Spanish"
p_es = copy.deepcopy(pkg); es(p_es)
check("Spanish is languageConstants/1003", any(x.get("language", {}).get("language_constant") == "languageConstants/1003"
      for x in creates(push.build_operations(p_es, 5000, CID), "campaign_criterion_operation")))
p_loc = copy.deepcopy(pkg); p_loc["geo"] = {"location_ids": [1013962, 1014221]}
loc = push.build_operations(p_loc, 5000, CID)
check("location_ids give one location criterion each", loc["summary"]["counts"]["location_criteria"] == 2
      and [x["location"]["geo_target_constant"] for x in creates(loc, "campaign_criterion_operation") if "location" in x]
      == ["geoTargetConstants/1013962", "geoTargetConstants/1014221"])
two = push.build_operations(pkg, 5000, CID, categories=[pkg["category"], dict(pkg["category"], name="Second")],
                            extra_negatives=["used", "Used", "cheap"])
check("two categories give two ad groups, lists and ads",
      [two["summary"]["counts"][k] for k in ("ad_groups", "shared_sets", "campaign_shared_sets", "rsas")] == [2, 2, 2, 6])   # Round 1047: three RSAs per ad group
check("estimate negatives deduplicated case insensitively", two["summary"]["counts"]["campaign_negatives"] == 2)

# R318 corrections, one or more checks per finding
def codes(fs, level="block"):
    return {f["code"] for f in fs if f["level"] == level}

# R318-T1 locations
def no_geo(p): p["geo"] = {}
check("R318-T1 blocks a campaign with no location target", "no_location_target" in codes(build_find(no_geo)))
check("R318-T1 Ford has its location target", "no_location_target" not in codes(findings))
for radius, ok in [(0, False), (-5, False), (500, True), (501, False)]:
    def rad(p, radius=radius): p["geo"]["radius_mi"] = radius
    check(f"R318-T1 radius {radius} miles {'allowed' if ok else 'blocked'}",
          ("radius_out_of_range" not in codes(build_find(rad))) == ok)
for radius, ok in [(800, True), (801, False)]:
    def radkm(p, radius=radius): p["geo"] = {"center": p["geo"]["center"], "radius_km": radius}
    fk = build_find(radkm)
    check(f"R318-T1 radius {radius} km {'allowed' if ok else 'blocked'}", ("radius_out_of_range" not in codes(fk)) == ok)
p_km = copy.deepcopy(pkg); p_km["geo"] = {"center": pkg["geo"]["center"], "radius_km": 30}
check("R318-T1 radius_km builds KILOMETERS", [x["proximity"]["radius_units"] for x in
      creates(push.build_operations(p_km, 5000, CID), "campaign_criterion_operation") if "proximity" in x] == ["KILOMETERS"])
def bad_lat(p): p["geo"]["center"] = [91.0, -118.2]
def bad_lng(p): p["geo"]["center"] = [34.0, -181.0]
check("R318-T1 blocks latitude outside plus or minus 90", "latitude_out_of_range" in codes(build_find(bad_lat)))
check("R318-T1 blocks longitude outside plus or minus 180", "longitude_out_of_range" in codes(build_find(bad_lng)))

# R318-T2 tier
for bad in (float("nan"), float("inf"), "-inf", "NaN", "abc", None, True, ""):
    check(f"R318-T2 tier {bad!r} raises ValueError", raises(lambda bad=bad: push.build_operations(pkg, bad, CID)))
def tier_codes(t, cap=None):
    p = copy.deepcopy(pkg)
    if cap is not None:
        p["max_budget_cap"] = cap
    return push.preflight(p, push.build_operations(p, t, CID))
check("R318-T2 blocks tier 499 (below 500)", "tier_out_of_range" in codes(tier_codes(499)))
check("R318-T2 allows tier 500 and 55,000", not {"tier_out_of_range"} & (codes(tier_codes(500)) | codes(tier_codes(55000))))
check("R318-T2 blocks tier 55,001 with the default cap", "tier_out_of_range" in codes(tier_codes(55001)))
check("R318-T2 package max_budget_cap raises the limit", "tier_out_of_range" not in codes(tier_codes(60000, cap=100000)))
check("R318-T2 still warns tier_not_in_estimate", "tier_not_in_estimate" in codes(tier_codes(7000), "warn"))

# R318-T3 text checks
def add_pos(text):
    def m(p): p["category"]["positives"].append(text)
    return m
def add_neg(text):
    def m(p): p["category"]["negatives"].append(text)
    return m
check("R318-T3 blocks an empty keyword", "bad_keyword_text" in codes(build_find(add_pos("[]"))))
check("R318-T3 blocks an empty negative", "bad_negative_text" in codes(build_find(add_neg("   "))))
check("R318-T3 blocks an empty campaign negative", "bad_negative_text" in codes(build_find(extra_negatives=("",))))
bad_chars = list("!@%,*()={};~`<>?\\|")
missed = [ch for ch in bad_chars if "bad_keyword_text" not in codes(build_find(add_pos(f'"zzq {ch} car"')))]
check(f"R318-T3 blocks each of {len(bad_chars)} disallowed characters in a keyword", not missed, missed)
missed = [ch for ch in bad_chars if "bad_negative_text" not in codes(build_find(add_neg(f"zzq{ch}x")))]
check("R318-T3 blocks each disallowed character in a negative", not missed, missed)
hidden = ["​", "‌", "‍", "‎", "‏", "⁠", "﻿", "\x07", "­"]
missed = [hex(ord(ch)) for ch in hidden if "bad_keyword_text" not in codes(build_find(add_pos(f'"zzq{ch}car"')))]
check("R318-T3 blocks zero width and control characters (Cc, Cf)", not missed, missed)
check("R318-T3 blocks a keyword starting with +", "bad_keyword_text" in codes(build_find(add_pos("+zzq car"))))
check("R318-T3 blocks a keyword starting with -", "bad_keyword_text" in codes(build_find(add_pos('"-zzq car"'))))
check("R318-T3 apostrophe, period and ampersand stay allowed (Ford negatives)",
      not codes(build_find(add_neg("zzq's car.com & co"))) & {"bad_negative_text"})
def empty_head(p): p["category"]["rsa"]["headlines"][1] = "  "
def dup_head(p): p["category"]["rsa"]["headlines"][1] = p["category"]["rsa"]["headlines"][0].upper()
def empty_desc(p): p["category"]["rsa"]["descriptions"][1] = ""
def dup_desc(p): p["category"]["rsa"]["descriptions"][1] = p["category"]["rsa"]["descriptions"][0].lower()
check("R318-T3 blocks an empty headline", "empty_headline" in codes(build_find(empty_head)))
check("R318-T3 blocks a duplicate headline (case ignored)", "duplicate_headline" in codes(build_find(dup_head)))
check("R318-T3 blocks an empty description", "empty_description" in codes(build_find(empty_desc)))
check("R318-T3 blocks a duplicate description (case ignored)", "duplicate_description" in codes(build_find(dup_desc)))
p2 = copy.deepcopy(r)
for op in p2["operations"]:
    if "ad_group_ad_operation" in op:
        op["ad_group_ad_operation"]["create"]["ad"]["responsive_search_ad"].update(path1="", path2="Dealer")
check("R318-T3 blocks path2 without path1", "path2_without_path1" in codes(push.preflight(pkg, p2)))
noname = push.build_operations(pkg, 5000, CID, categories=[dict(pkg["category"], name="& / -", positives=['"ford dealer"'])])
nrsa = creates(noname, "ad_group_ad_operation")[0]["ad"]["responsive_search_ad"]
check("R318-T3 builder moves path2 to path1 when the category name gives no path",
      (nrsa["path1"], nrsa["path2"]) == ("FordDealer", ""), (nrsa["path1"], nrsa["path2"]))

# R318-T4
ss = creates(r, "shared_set_operation")[0]
check("R318-T4 shared set create has no status field", "status" not in ss and ss["type"] == "NEGATIVE_KEYWORDS", ss)

# R318-T11 broad match conflicts
import negatives  # noqa: E402
check("R318-T11 phrase check alone misses 'dealer ford' (proves the broad check is doing the work)",
      not negatives.conflicts(['ford dealer'], ['dealer ford']))
check("R318-T11 broad logic blocks a broad negative 'dealer ford' against keyword 'ford dealer'",
      push.negative_hits(["ford dealer"], [("dealer ford", "BROAD")]) == [("dealer ford", "ford dealer")])

# Round 320: negatives are exact match (owner's decision, Oct 13 2026)
r320 = push.build_operations(pkg, 5000, CID)
mts = collections.Counter(c["keyword"]["match_type"] for c in creates(r320, "shared_criterion_operation"))
check("R320 every library negative is sent as EXACT", mts == collections.Counter({"EXACT": unique_negs}), mts)
camp = push.build_operations(pkg, 5000, CID, extra_negatives=["used ford", '"ford parts"', "[ford recall]"])
cm = [(c["keyword"]["text"], c["keyword"]["match_type"]) for c in creates(camp, "campaign_criterion_operation") if c.get("negative")]
check("R320 estimate negatives: bare is EXACT, encodings are kept",
      cm == [("used ford", "EXACT"), ("ford parts", "PHRASE"), ("ford recall", "EXACT")], cm)
check("R320 an exact negative blocks only the keyword with the same text",
      push.negative_hits(["new ford", "new ford coupe"], [("New Ford", "EXACT")]) == [("New Ford", "new ford")])
check("R320 an exact negative of other words does not block (dealer ford vs ford dealer)",
      "negative_blocks_keyword" not in codes(build_find(add_neg("Dealer Ford"))))
check("R320 a phrase negative blocks a keyword holding its words in a row",
      push.negative_hits(["new ford coupe"], [("ford coupe", "PHRASE")]) == [("ford coupe", "new ford coupe")])
check("R320 same text in two match types is kept twice", len(push._dedupe_negatives(["ford", '"ford"', "Ford"])) == 2)
check("R318-T11 a negative with a word the keyword lacks does not block",
      "negative_blocks_keyword" not in codes(build_find(add_neg("ford zzqx"))))
ford_conflicts = [f for f in findings if f["code"] == "negative_blocks_keyword"]
check("R318-T11 Ford has zero conflicts under its match types", not ford_conflicts, ford_conflicts)

# R318-T12 manual cpc bid
check("R318-T12 MANUAL_CPC without a bid blocks manual_cpc_without_bid",
      "manual_cpc_without_bid" in codes(push.preflight(pkg, manual)))
mb = push.build_operations(pkg, 5000, CID, bid_strategy="MANUAL_CPC", cpc_bid=4.825)
check("R318-T12 cpc_bid 4.825 sets ad group cpc_bid_micros 4,830,000",
      creates(mb, "ad_group_operation")[0].get("cpc_bid_micros") == 4_830_000, creates(mb, "ad_group_operation")[0].get("cpc_bid_micros"))
check("R318-T12 MANUAL_CPC with a bid has no blocks", not blocks(push.preflight(pkg, mb)), blocks(push.preflight(pkg, mb)))
check("R318-T12 maximize clicks needs no bid", "manual_cpc_without_bid" not in codes(findings))
check("R318-T12 bad cpc_bid raises ValueError", all(raises(lambda b=b: push.build_operations(pkg, 5000, CID, cpc_bid=b))
                                                for b in (0, -1, float("nan"), "x")))

# R318-T13 size limits
def negs_n(n, tag):
    return [f"zzq{tag} {i}" for i in range(n)]
big = push.build_operations(pkg, 5000, CID, categories=[dict(pkg["category"], negatives=negs_n(5001, "a"))])
check("R318-T13 blocks 5,001 negatives in one shared list", "shared_list_too_large" in codes(push.preflight(pkg, big)))
ok5k = push.build_operations(pkg, 5000, CID, categories=[dict(pkg["category"], negatives=negs_n(5000, "a"))])
check("R318-T13 allows 5,000 negatives in one shared list", "shared_list_too_large" not in codes(push.preflight(pkg, ok5k)))
many = push.build_operations(pkg, 5000, CID, categories=[dict(pkg["category"], name=f"C{k}", negatives=negs_n(4000, k)) for k in range(3)])
fm = codes(push.preflight(pkg, many))
check(f"R318-T13 blocks {len(many['operations']):,} operations (over 10,000)", "too_many_operations" in fm
      and "shared_list_too_large" not in fm, fm)
check("R318-T13 Ford is under both limits", not {"too_many_operations", "shared_list_too_large"} & codes(findings))

# R318-T14 docstring
doc = push.__doc__ or ""
check("R318-T14 docstring names API v23 or later and the type_ note", "v23 or later" in doc and "type_" in doc and "ParseDict" in doc)

# 10. Dry run text
text = push.dry_run_text(r, findings)
check("dry run text says nothing was sent", text.startswith("Dry run: nothing was sent"))
check("dry run text has no em dash", "\u2014" not in text)
check("dry run text lists every operation", sum(1 for line in text.splitlines() if line[:4].strip().isdigit()) == len(r["operations"]))
check("dry run text shows $164.47/day", "$164.47/day" in text)

# 11. Mutation self check: break the builder's divisor and the budget check must catch it
saved = push.DAYS_PER_MONTH
try:
    push.DAYS_PER_MONTH = push.Decimal("30")
    broken = push.build_operations(pkg, 5000, CID)
    check("mutation: divisor 30 is caught as budget_mismatch", blocks(push.preflight(pkg, broken), "budget_mismatch"),
          creates(broken, "campaign_budget_operation")[0]["amount_micros"])
finally:
    push.DAYS_PER_MONTH = saved
check("mutation restored", not blocks(push.preflight(pkg, push.build_operations(pkg, 5000, CID))))

# 12. CLI runs isolated (python3 -I) from another folder and never sends
cli = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "push.py"), os.path.join(ROOT, "data", "ford_dealers_la.json"),
                      "--tier", "5000", "--customer", CID], capture_output=True, text=True, cwd=os.path.dirname(ROOT))
check("CLI text run exits 0 and starts with the dry run note",
      cli.returncode == 0 and cli.stdout.startswith(push.DRY_RUN_NOTE), (cli.returncode, cli.stderr[-300:]))
cli = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "push.py"), os.path.join(ROOT, "data", "ford_dealers_la.json"),
                      "--tier", "5000", "--customer", CID, "--json"], capture_output=True, text=True, cwd=os.path.dirname(ROOT))
try:
    js = json.loads(cli.stdout)
    ok = js["note"] == push.DRY_RUN_NOTE and js["dry_run"] is True and len(js["operations"]) == len(r["operations"])
except Exception as e:  # noqa: BLE001
    ok, js = False, repr(e)
check("CLI JSON run carries the dry run note and the same operations", ok, cli.stderr[-300:])
cli = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "push.py"), os.path.join(ROOT, "data", "ford_dealers_la.json"),
                      "--tier", "nan", "--customer", CID], capture_output=True, text=True, cwd=os.path.dirname(ROOT))
check("R318-T2 CLI refuses tier nan with exit 2", cli.returncode == 2 and "finite" in cli.stderr, (cli.returncode, cli.stderr[-200:]))
# round 326: categories without negatives, per category final URL, ad text and URL rules
nn = copy.deepcopy(cat); nn["negatives"] = []; nn["final_url"] = "https://www.ford.com/trucks/f150/"
rn = push.build_operations(pkg, 5000, CID, categories=[nn])
check("R326 a category with no negatives gets no shared list", (rn["summary"]["counts"]["shared_sets"], rn["summary"]["counts"]["campaign_shared_sets"]) == (0, 0))
check("R326 a category final URL replaces the estimate URL", creates(rn, "ad_group_ad_operation")[0]["ad"]["final_urls"] == ["https://www.ford.com/trucks/f150/"])
check("R326 a category with no negatives is clean in preflight", push.preflight(pkg, rn) == [], push.preflight(pkg, rn))
en = copy.deepcopy(cat); en["negatives"] = [""]
check("R326 an empty negative still makes the list and still blocks", push.build_operations(pkg, 5000, CID, categories=[en])["summary"]["counts"]["shared_sets"] == 1
      and blocks(push.preflight(pkg, push.build_operations(pkg, 5000, CID, categories=[en])), "bad_negative_text"))
for u in ("https://user:pw@ford.com/x", "https://www.ford.com@evil.example/x", "https://fo​rd.com/x", "https://bücher.de/", "https://[::1]/x"):
    bu = copy.deepcopy(cat); bu["final_url"] = u
    check(f"R326 final URL {u.encode('unicode_escape').decode()} blocks", blocks(push.preflight(pkg, push.build_operations(pkg, 5000, CID, categories=[bu])), "bad_final_url"))
for t in ("Ford {KeyWord:Deals}", "Ford Deals \U0001F697", "Ford​Deals", "Ford "):
    bt = copy.deepcopy(cat); bt["rsa"] = {"headlines": [t] + cat["rsa"]["headlines"][1:], "descriptions": cat["rsa"]["descriptions"]}
    check(f"R326 headline {t.encode('unicode_escape').decode()} blocks bad_ad_text", blocks(push.preflight(pkg, push.build_operations(pkg, 5000, CID, categories=[bt])), "bad_ad_text"))
check("R326 Ford's own ad text has no bad_ad_text", not [f for f in findings if f["code"] == "bad_ad_text"])

# round 326 recheck
for kw in ('"ford "f150"', "[ford", "ford [f150]"):
    bk = copy.deepcopy(cat); bk["positives"] = [kw]
    check(f"R326 recheck keyword {kw!r} blocks bad_keyword_text", blocks(push.preflight(pkg, push.build_operations(pkg, 5000, CID, categories=[bk])), "bad_keyword_text"))
bb = copy.deepcopy(cat); bb["final_url"] = "https://evil.example\\.ford.com/x"
check("R326 recheck a backslash final URL blocks", blocks(push.preflight(pkg, push.build_operations(pkg, 5000, CID, categories=[bb])), "bad_final_url"))
for t in ("Ford \U0001F3FB Deals", "Ford️ Deals", "Ford Deals ‼"):
    bt = copy.deepcopy(cat); bt["rsa"] = {"headlines": [t] + cat["rsa"]["headlines"][1:], "descriptions": cat["rsa"]["descriptions"]}
    check(f"R326 recheck headline {t.encode('unicode_escape').decode()} blocks", blocks(push.preflight(pkg, push.build_operations(pkg, 5000, CID, categories=[bt])), "bad_ad_text"))

# round 344: the multi group cases from the removed round 326 checks, kept on plain category fixtures
def plain(i):
    g = copy.deepcopy(cat)
    g["name"] = f"Ford group {i}"
    g["negatives"] = []
    g["positives"] = cat["positives"][i * 5:(i + 1) * 5]
    g["final_url"] = f"https://www.ford.com/group-{i}/"
    return g
G = [plain(i) for i in range(4)]
rg = push.build_operations(pkg, 5000, CID, categories=G)
cg = rg["summary"]["counts"]
# Round 1047: three RSAs per ad group
check("R344 four plain groups: 4 ad groups, 12 RSAs, no shared lists", (cg["ad_groups"], cg["rsas"], cg["shared_sets"], cg["campaign_shared_sets"]) == (4, 12, 0, 0), cg)
check("R344 keyword count matches the groups", cg["keywords"] == sum(len(g["positives"]) for g in G) == 20, cg["keywords"])
check("R344 preflight finds nothing on the four groups", push.preflight(pkg, rg) == [], push.preflight(pkg, rg))
gurls = [a["ad"]["final_urls"][0] for a in creates(rg, "ad_group_ad_operation")]
check("R344 each ad carries its group's final URL", gurls == [g["final_url"] for g in G for _ in range(3)], gurls)   # Round 1047: three RSAs per ad group
check("R344 the campaign, ad groups and ads are all paused", rg["summary"]["statuses"] == ["PAUSED"], rg["summary"]["statuses"])
mg = push.build_operations(pkg, 5000, CID, categories=[cat] + G)["summary"]["counts"]
check("R344 the Ford category plus four plain groups: only Ford gets a shared list", (mg["ad_groups"], mg["shared_sets"], mg["campaign_shared_sets"], mg["shared_negatives"]) == (5, 1, 1, 665), mg)

dd = plain(0); dd["negatives"] = ["Lease", "lease", " lease "]
check("R344 a group's repeated negatives make one list entry", push.build_operations(pkg, 5000, CID, categories=[dd])["summary"]["counts"]["shared_negatives"] == 1)
su = plain(1); su["final_url"] = " https://www.ford.com/x/ "
check("R344 a group's final URL is trimmed", creates(push.build_operations(pkg, 5000, CID, categories=[su]), "ad_group_ad_operation")[0]["ad"]["final_urls"] == ["https://www.ford.com/x/"])

src = open(os.path.join(ROOT, "push.py"), encoding="utf-8").read()
check("no em dash anywhere in push.py", "\u2014" not in src)
check("module has no network or Google Ads client imports",
      not any(s in src for s in ("import urllib", "import http", "import socket", "import requests", "google.ads", "googleads")))

# Review R329-1: an account id is ten ASCII digits; digits from other scripts are refused.
for bad in ("\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669\u0660", "\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19\uff10"):
    try:
        push.build_operations(pkg, 5000, bad); refused = False
    except ValueError:
        refused = True
    check(f"R329-1 account id {bad[:2]!r}... in another script is refused", refused)
check("R329-1 an ordinary id with spaces and dashes still works", push.build_operations(pkg, 5000, "987 654-3210")["customer_id"] == "9876543210")
mres = push.build_operations(pkg, 5000, "1234567890", bid_strategy="MANUAL_CPC")
mf = [x for x in push.preflight(pkg, mres) if x["code"] == "manual_cpc_without_bid"]
check("R329-3 the missing bid check names no internal parameter", mf and "cpc_bid" not in mf[0]["message"]
      and mf[0]["message"].startswith("manual bidding needs a cost per click bid for the ad group"), mf)

# ---------------------------------------------------------------- R374
# Round 374 (owner's decision, Oct 16 2026): a push sends only into an account that
# already exists under the connected manager account; the package never creates one.
import tempfile  # noqa: E402
ACCTS = [
    {"id": "1234567890", "name": "Ford Dealers LA", "status": "Enabled", "manager": False},
    {"id": "222-333-4444", "name": "Manager two", "status": "Enabled", "manager": True},
    {"id": "333 444 5555", "name": "Old client", "status": "Canceled", "manager": False},
    {"id": "4445556666", "name": "Paused client", "status": "SUSPENDED", "manager": False},
    {"id": "5556667777", "name": "Closed client", "status": "closed", "manager": False},
    {"id": "6667778888", "name": "Lower case", "status": "enabled", "manager": False},
]
def acodes(cid, accounts):
    return [f["code"] for f in push.account_findings(cid, accounts)]
check("R374 account_findings is public and ALLOWED_OPERATIONS is a set", callable(getattr(push, "account_findings", None))
      and isinstance(getattr(push, "ALLOWED_OPERATIONS", None), frozenset))
nr = push.account_findings(CID, None)
check("R374 no list (None) blocks account_list_not_read", [f["code"] for f in nr] == ["account_list_not_read"]
      and nr[0]["level"] == "block", nr)
check("R374 the not read message says the account cannot be confirmed",
      nr and nr[0]["message"] == "the accounts under the manager account have not been read, so this account cannot be confirmed", nr)
check("R374 findings have the preflight shape", all(set(f) == {"level", "code", "message", "where"} for f in
      push.account_findings(CID, None) + push.account_findings("9998887777", ACCTS) + push.account_findings("2223334444", ACCTS)))
check("R374 an enabled account on the list has no findings", acodes(CID, ACCTS) == [], acodes(CID, ACCTS))
check("R374 an id not on the list blocks account_not_under_manager", acodes("999-888-7777", ACCTS) == ["account_not_under_manager"],
      acodes("999-888-7777", ACCTS))
check("R374 an empty list blocks account_not_under_manager (read, but nothing under the manager)",
      acodes(CID, []) == ["account_not_under_manager"], acodes(CID, []))
check("R374 a manager account blocks account_is_manager", acodes("2223334444", ACCTS) == ["account_is_manager"], acodes("2223334444", ACCTS))
check("R374 a cancelled account blocks account_not_enabled", acodes("3334445555", ACCTS) == ["account_not_enabled"], acodes("3334445555", ACCTS))
check("R374 a suspended account blocks account_not_enabled", acodes("4445556666", ACCTS) == ["account_not_enabled"])
check("R374 a closed account blocks account_not_enabled", acodes("5556667777", ACCTS) == ["account_not_enabled"])
check("R374 a manager that is also cancelled gives both blocks",
      acodes("1112223333", [{"id": "111-222-3333", "status": "CANCELED", "manager": True}]) == ["account_is_manager", "account_not_enabled"])
check("R374 status is case insensitive (enabled, Enabled, ENABLED)",
      all(acodes(CID, [{"id": CID, "status": st, "manager": False}]) == [] for st in ("enabled", "Enabled", "ENABLED", " Enabled ")))
check("R374 a missing status is not enabled", acodes(CID, [{"id": CID, "manager": False}]) == ["account_not_enabled"])
check("R374 review: a row without the manager key blocks (fail closed)",
      acodes(CID, [{"id": CID, "status": "ENABLED"}]) == ["account_manager_unknown"], acodes(CID, [{"id": CID, "status": "ENABLED"}]))
check("R374 review: manager None or an unreadable value blocks",
      all(acodes(CID, [{"id": CID, "status": "ENABLED", "manager": m}]) == ["account_manager_unknown"] for m in (None, "", "maybe", [])))
check("R374 review: manager written as text false or true is read",
      acodes(CID, [{"id": CID, "status": "ENABLED", "manager": "false"}]) == []
      and acodes(CID, [{"id": CID, "status": "ENABLED", "manager": "True"}]) == ["account_is_manager"])
dup_ok = {"id": CID, "status": "ENABLED", "manager": False}
check("R374 review: the same id twice blocks if any row would block",
      acodes(CID, [dup_ok, {"id": "123-456-7890", "status": "CANCELED", "manager": False}]) == ["account_not_enabled"]
      and acodes(CID, [{"id": "123 456 7890", "status": "ENABLED", "manager": True}, dup_ok]) == ["account_is_manager"])
check("R374 review: the same id twice, both fine, has no findings", acodes(CID, [dup_ok, dict(dup_ok)]) == [])
check("R374 dashed and spaced ids match both ways",
      acodes("123 456 7890", ACCTS) == [] and acodes("123-456-7890", ACCTS) == [] and acodes("1234567890", ACCTS) == []
      and acodes("333-444-5555", ACCTS) == ["account_not_enabled"] and acodes("2223334444", ACCTS) == ["account_is_manager"])
check("R374 a dict of id to account works like a list", acodes(CID, {a["id"]: a for a in ACCTS}) == [])
check("R374 a list entry with a broken id is ignored, not matched",
      acodes(CID, [{"id": "12345", "status": "ENABLED"}, {"id": None}, "junk"]) == ["account_not_under_manager"])
check("R374 digits in another script never match", acodes("\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19\uff10",
      [{"id": "1234567890", "status": "ENABLED"}]) == ["bad_account_id"])
check("R374 the where names the account with dashes", push.account_findings("9998887777", ACCTS)[0]["where"] == "account 999-888-7777")
check("R374 account finding messages have no em dash", all("\u2014" not in f["message"] for f in
      push.account_findings(CID, None) + push.account_findings("9998887777", ACCTS) + push.account_findings("2223334444", ACCTS)
      + push.account_findings("3334445555", ACCTS)))
check("R374 preflight is unchanged on Ford (no account codes, still zero findings)", push.preflight(pkg, r) == [], push.preflight(pkg, r))

kinds = {k for op in r["operations"] for k in op}
check("R374 every operation kind on Ford is in ALLOWED_OPERATIONS", kinds <= push.ALLOWED_OPERATIONS, kinds - push.ALLOWED_OPERATIONS)
kinds_all = {k for res in (r, two, manual, loc, mb, rg) for op in res["operations"] for k in op}
check("R374 every kind in the other builds is allowed too", kinds_all <= push.ALLOWED_OPERATIONS, kinds_all - push.ALLOWED_OPERATIONS)
check("R374 no allowed kind makes or links an account",
      not [k for k in push.ALLOWED_OPERATIONS if k.startswith("customer")], sorted(push.ALLOWED_OPERATIONS))
saved_allowed = push.ALLOWED_OPERATIONS
try:
    push.ALLOWED_OPERATIONS = frozenset(saved_allowed - {"shared_set_operation"})
    check("R374 build_operations raises when it would emit a kind outside ALLOWED_OPERATIONS",
          raises(lambda: push.build_operations(pkg, 5000, CID), push.OperationNotAllowed))
finally:
    push.ALLOWED_OPERATIONS = saved_allowed
check("R374 restored: Ford builds again", len(push.build_operations(pkg, 5000, CID)["operations"]) == len(r["operations"]))

TOKENS = ("createcustomerclient", "create_customer_client", "customerservice", "customer_client_link",
          "customer_operation", "mutate_customer", "customerclientlink",
          "customer_manager_link", "customermanagerlink", "createcustomer")
hits = []
for dirpath, dirs, files in os.walk(ROOT):
    dirs[:] = [d for d in dirs if d not in ("__pycache__", "tests")]
    for fname in files:
        if fname.endswith((".py", ".js", ".html", ".md")) and fname != "HANDOFF.md":
            fpath = os.path.join(dirpath, fname)
            low = open(fpath, encoding="utf-8").read().lower()
            hits += [f"{os.path.relpath(fpath, ROOT)}: {t}" for t in TOKENS if t in low]
check("R374 no account creation calls in any non test .py, .js, .html or .md file of the package (HANDOFF.md aside)", not hits, hits)

text_unchecked = push.dry_run_text(r, findings)
text_checked = push.dry_run_text(r, findings + push.account_findings(CID, ACCTS), account_checked=True)
check("R374 dry run text without a list says the account was not checked",
      "The account was not checked against the manager account" in text_unchecked)
check("R374 dry run text with a list does not", "not checked against the manager account" not in text_checked)

with tempfile.TemporaryDirectory() as td:
    af = os.path.join(td, "accounts.json")
    json.dump(ACCTS, open(af, "w"))
    base_cmd = [sys.executable, "-I", os.path.join(ROOT, "push.py"), os.path.join(ROOT, "data", "ford_dealers_la.json"), "--tier", "5000"]
    cli = subprocess.run(base_cmd + ["--customer", CID, "--accounts", af], capture_output=True, text=True, cwd=os.path.dirname(ROOT))
    check("R374 CLI --accounts with an enabled account exits 0 and says nothing about an unchecked account",
          cli.returncode == 0 and "not checked against the manager account" not in cli.stdout, (cli.returncode, cli.stderr[-300:]))
    cli = subprocess.run(base_cmd + ["--customer", "999-888-7777", "--accounts", af], capture_output=True, text=True, cwd=os.path.dirname(ROOT))
    check("R374 CLI --accounts blocks an account not under the manager (exit 1)",
          cli.returncode == 1 and "account_not_under_manager" in cli.stdout, (cli.returncode, cli.stdout[-300:]))
    cli = subprocess.run(base_cmd + ["--customer", "333-444-5555", "--accounts", af, "--json"], capture_output=True, text=True, cwd=os.path.dirname(ROOT))
    try:
        js = json.loads(cli.stdout)
        ok = cli.returncode == 1 and js["account_checked"] is True and [f["code"] for f in js["findings"]] == ["account_not_enabled"]
    except Exception as e:  # noqa: BLE001
        ok = False
    check("R374 CLI --json carries the account findings and account_checked", ok, cli.stdout[-300:])
    cli = subprocess.run(base_cmd + ["--customer", CID, "--json"], capture_output=True, text=True, cwd=os.path.dirname(ROOT))
    try:
        ok = json.loads(cli.stdout)["account_checked"] is False
    except Exception:  # noqa: BLE001
        ok = False
    check("R374 CLI without --accounts says account_checked false", ok)
    bad = os.path.join(td, "bad.json")
    open(bad, "w").write('{"not": "a list"')
    cli = subprocess.run(base_cmd + ["--customer", CID, "--accounts", bad], capture_output=True, text=True, cwd=os.path.dirname(ROOT))
    check("R374 CLI refuses an unreadable account file with exit 2", cli.returncode == 2, (cli.returncode, cli.stderr[-200:]))
# Round 1047: three RSAs per ad group
check("R374 Ford dry run still 1 campaign, 1 ad group, 26 keywords, 1 list of 665, 3 RSAs, all paused",
      [c[k] for k in ("campaigns", "ad_groups", "keywords", "shared_sets", "shared_negatives", "rsas")] == [1, 1, 26, 1, 665, 3]
      and r["summary"]["statuses"] == ["PAUSED"])
doc = push.__doc__ or ""
check("R374 docstring lists account_findings and ALLOWED_OPERATIONS", "account_findings(customer_id, accounts)" in doc and "ALLOWED_OPERATIONS" in doc)

# Round 390: push only from an approved saved version (owner's decision, Oct 17 2026).
import estimates as _es  # noqa: E402
_st = _es.MemoryStore(); _pkg = json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8"))
_eid = _st.save(_pkg, by="rep@example.com")["id"]
def _refused(fn):
    try:
        fn()
    except push.NotApproved as e:
        return str(e) == push.PENDING_MESSAGE
    return False
check("R390 the owner's words", push.PENDING_MESSAGE == "This estimate is pending. A team member must approve it before it can be sent to an ad account.")
check("R390 a pending version is refused", _refused(lambda: push.approved_record(_st, _eid, 1)))
_st.approve(_eid, 1, by="lead@example.com")
_rec = push.approved_record(_st, _eid, 1)
check("R390 an approved version passes with its saved package", _rec["package"] == _pkg and push.approval_findings(_rec) == [])
_st.save(_pkg, by="rep@example.com", estimate_id=_eid)
check("R390 the new version after an edit is pending again", _refused(lambda: push.approved_record(_st, _eid, 2)))
check("R390 a version must be named", _refused(lambda: push.approved_record(_st, _eid, None)) and _refused(lambda: push.approved_record(_st, _eid, "1")))
check("R390 a record that only claims approval is refused", _refused(lambda: push.require_approved({"approval": "approved"})))
check("R390 the pending finding blocks", push.approval_findings(None)[0]["level"] == "block"
      and push.approval_findings(None)[0]["code"] == "estimate_pending")
_r = push.build_operations(_pkg, 5000, "123-456-7890")
check("R390 the CLI dry run says the approval was not checked", "The estimate approval was not checked" in push.dry_run_text(_r, []))
check("R390 still no send function", "def send" not in open(os.path.join(ROOT, "push.py"), encoding="utf-8").read())

# Round 581: every final URL stays on the business's own website (HANDOFF.md section 9).
def site_codes(est_url, final_url=None):
    p = copy.deepcopy(pkg); p["estimate"]["url"] = est_url
    cs = None
    if final_url is not None:
        g = copy.deepcopy(cat); g["final_url"] = final_url; cs = [g]
    return [f["code"] for f in blocks(push.preflight(p, push.build_operations(p, 5000, CID, categories=cs)))]
check("R581 Ford has no off site finding", "final_url_off_site" not in [f["code"] for f in findings])
for u in ("https://www.ford.com/trucks/", "https://ford.com/x", "http://shop.ford.com/a?b=1#c",
          "https://WWW.FORD.COM/x", "https://www.ford.com:443/x", "https://www.ford.com./x", "https://a.b.ford.com/"):
    check(f"R581 on site {u}", "final_url_off_site" not in site_codes("https://www.ford.com", u), site_codes("https://www.ford.com", u))
for u in ("https://evil.example/x", "https://ford.com.evil.example/x", "https://notford.com/", "https://www.ford.co/",
          "https://fordXcom.example/", "https://ford.com%2fevil.example/",
          "https://www.ford.com..evil/"):
    check(f"R581 off site {u} blocks", "final_url_off_site" in site_codes("https://www.ford.com", u), site_codes("https://www.ford.com", u))
check("R581 a percent host is refused even when it would decode on site", "final_url_off_site" in site_codes("https://www.ford.com", "https://evil%2eexample.ford.com/"))
check("R581 a bare suffix host is refused before the site check",   # Round 1047: three RSAs per ad group, one finding each
      site_codes("https://www.ford.com", "https://com/") == ["bad_final_url"] * 3)
check("R581 a bare estimate host works without www", "final_url_off_site" not in site_codes("https://ford.com", "https://www.ford.com/x"))
check("R581 a subdomain estimate keeps ads on that subdomain", "final_url_off_site" in site_codes("https://shop.ford.com", "https://www.ford.com/x")
      and "final_url_off_site" not in site_codes("https://shop.ford.com", "https://shop.ford.com/x"))
check("R581 www never leaves a bare suffix (www.com gives no site)", push._site_of("https://www.com") is None
      and "final_url_off_site" in site_codes("https://www.com", "https://evil.com/"))
for e in ("", "   ", "not a url", "https://user:pw@ford.com", "https://bücher.de", "https://localhost/", "https://ford%2ecom/",
          "https://1.2.3.4/", "https://www.co.uk/", "https://github.io/", "https://www.wixsite.com/", "https://my_shop.com/"):
    check(f"R581 estimate URL {e!r} gives no site, the ad blocks", "final_url_off_site" in site_codes(e, "https://www.ford.com/x"), site_codes(e, "https://www.ford.com/x"))
check("R581 an estimate URL without a scheme still names its site", push._site_of("www.ford.com/x") == {"host": "ford.com", "path": "", "subdomains": True})
check("R581 N581-1 a later :// in a scheme-less estimate URL is not the host", push._site_of("evil.com/https://ford.com") == {"host": "evil.com", "path": "", "subdomains": True})
# B581-1: public suffixes and shared hosts never widen the site.
check("R581 B581-1 joes.co.uk allows its subdomains only", "final_url_off_site" not in site_codes("https://www.joes.co.uk", "https://shop.joes.co.uk/x")
      and "final_url_off_site" in site_codes("https://www.joes.co.uk", "https://other.co.uk/"))
check("R581 B581-1 a github.io site does not reach other tenants", "final_url_off_site" in site_codes("https://joes.github.io/", "https://evil.github.io/")
      and "final_url_off_site" not in site_codes("https://joes.github.io/", "https://joes.github.io/menu"))
W = "https://www.wixsite.com/joes"
check("R581 B581-1 a wixsite page allows its own path", "final_url_off_site" not in site_codes(W, "https://www.wixsite.com/joes/menu?x=1")
      and "final_url_off_site" not in site_codes(W, "https://WWW.WIXSITE.COM/joes"))
check("R581 paths compare exactly (case sensitive)", "final_url_off_site" in site_codes(W, "https://www.wixsite.com/JOES"))
for e, good, bad in (("https://sites.google.com/view/joes", "https://sites.google.com/view/joes/menu", "https://sites.google.com/view/other"),
                     ("https://www.facebook.com/joespizza", "https://www.facebook.com/joespizza", "https://www.facebook.com/other"),
                     ("https://m.facebook.com/joespizza", "https://m.facebook.com/joespizza/", "https://x.m.facebook.com/joespizza"),
                     ("https://s3.amazonaws.com/joes/", "https://s3.amazonaws.com/joes/index.html", "https://s3.amazonaws.com/other/"),
                     ("https://www.joes.net.nz", "https://shop.joes.net.nz/", "https://evil.net.nz/")):
    check(f"R581 B581-1 recheck {e}", "final_url_off_site" not in site_codes(e, good) and "final_url_off_site" in site_codes(e, bad),
          (site_codes(e, good), site_codes(e, bad)))
check("R581 B581-1 recheck www.net.nz gives no site", push._site_of("https://www.net.nz") is None and push._site_of("https://www.facebook.com/") is None)
for u in ("https://www.wixsite.com/other", "https://www.wixsite.com/joesx", "https://www.wixsite.com/", "https://x.www.wixsite.com/joes",
          "https://wixsite.com/joes", "https://www.wixsite.com/joes/../other", "https://www.wixsite.com/joes/%2e%2e/other",
          "https://www.wixsite.com?/joes"):
    check(f"R581 B581-1 shared host {u} blocks", "final_url_off_site" in site_codes(W, u), site_codes(W, u))
check("R581 B581-1 a traversal in the estimate's own path gives no site", push._site_of("https://www.wixsite.com/joes/../x") is None)
check("R581 N581-2 an IP estimate URL blocks even an ad on that IP", push._site_of("https://1.2.3.4/") is None
      and "final_url_off_site" in site_codes("https://1.2.3.4/", "https://1.2.3.4/x"))
check("R581 N581-4 a double dot host is refused", "final_url_off_site" in site_codes("https://www.ford.com", "https://x..ford.com/"))
check("R581 N581-3 an underscore host is refused (safe side)", "final_url_off_site" in site_codes("https://www.ford.com", "https://my_shop.ford.com/"))
check("R581 a ? or # before the path keeps the left host", "final_url_off_site" in site_codes("https://www.ford.com", "https://evil.com?x=.ford.com")
      and "final_url_off_site" in site_codes("https://www.ford.com", "https://evil.com#.ford.com"))
check("R581 the shared host list holds the common ones", {"co.uk", "com.au", "github.io", "wixsite.com", "myshopify.com", "squarespace.com"} <= push.SHARED_SUFFIXES)
check("R581 a malformed final URL gives bad_final_url, not also off site", site_codes("https://www.ford.com", "ftp://ford.com/x").count("final_url_off_site") == 0
      and "bad_final_url" in site_codes("https://www.ford.com", "ftp://ford.com/x"))
mixed = [copy.deepcopy(cat), copy.deepcopy(cat)]
mixed[0]["final_url"] = "https://www.ford.com/a"; mixed[1]["final_url"] = "https://evil.example/b"; mixed[1]["name"] = "Second group"
mf = [f for f in push.preflight(pkg, push.build_operations(pkg, 5000, CID, categories=mixed)) if f["code"] == "final_url_off_site"]
check("R581 only the off site group is named",   # Round 1047: three RSAs per ad group, one finding each
      len(mf) == 3 and all("Second group" in x["where"] and "evil.example" in x["message"] for x in mf), mf)
check("R581 the message names the site and has no em dash", mf and "ford.com" in mf[0]["message"] and "\u2014" not in mf[0]["message"])
check("R581 on_site needs both sides", not push.on_site("https://ford.com", "") and not push.on_site("", "ford.com")
      and not push.on_site("https://ford.com", None)
      and push.on_site("https://x.ford.com/", "ford.com"))
check("R581 docstring names on_site", "on_site(url, site)" in (push.__doc__ or ""))

# Round 582: shared lists already in the account (the owner's decision, Oct 13 2026).
import tempfile  # noqa: E402
RC = push.build_operations(pkg, 5000, CID)
LIST_NAME = f"{cat['name']} negatives"
FORD_NEGS = [{"text": t, "match_type": m} for t, m in push._dedupe_negatives(cat["negatives"])]
def acct_list(n=111, name=LIST_NAME, negs=None, cid="1234567890", **kw):
    row = {"resource_name": f"customers/{cid}/sharedSets/{n}", "name": name, "type": "NEGATIVE_KEYWORDS",
           "status": "ENABLED", "negatives": FORD_NEGS if negs is None else negs}
    row.update(kw)
    return row
def rcodes(fs):
    return [f["code"] for f in fs]
before = json.dumps(RC, sort_keys=True)
o, fs = push.reconcile_shared_lists(RC, None, estimate_date="2026-10-13")
check("R582 lists never read blocks", rcodes(fs) == ["shared_lists_not_read"] and fs[0]["level"] == "block", fs)
o, fs = push.reconcile_shared_lists(RC, [], estimate_date="2026-10-13")
check("R582 an empty account changes nothing", fs == [] and o["operations"] == RC["operations"]
      and o["summary"]["shared_lists"] == {"reused": [], "renamed": [], "checked": True})
o, fs = push.reconcile_shared_lists(RC, [acct_list()], estimate_date="2026-10-13")
oc = o["summary"]["counts"]
check("R582 a matching list is reused", fs == [] and o["summary"]["shared_lists"]["reused"] == ["customers/1234567890/sharedSets/111"], fs)
check("R582 a reused list's create and negatives leave the build", oc["shared_sets"] == 0 and oc["shared_negatives"] == 0
      and not creates(o, "shared_set_operation") and not creates(o, "shared_criterion_operation"), oc)
check("R582 the campaign attaches the existing list", [x["shared_set"] for x in creates(o, "campaign_shared_set_operation")]
      == ["customers/1234567890/sharedSets/111"] and oc["campaign_shared_sets"] == 1)
check("R582 the build passed in is never changed", json.dumps(RC, sort_keys=True) == before)
check("R582 preflight on the reused build is clean", blocks(push.preflight(pkg, o)) == [], blocks(push.preflight(pkg, o)))
check("R582 everything else is unchanged", oc["keywords"] == 26 and oc["ad_groups"] == 1 and oc["rsas"] == 3 and o["summary"]["statuses"] == ["PAUSED"])   # Round 1047: three RSAs per ad group
shuffled = [{"text": "  " + n["text"].upper() + " ", "match_type": n["match_type"].lower()} for n in reversed(FORD_NEGS)]
o, fs = push.reconcile_shared_lists(RC, [acct_list(negs=shuffled, name="  " + LIST_NAME.upper())], estimate_date="2026-10-13")
check("R582 order, case and spacing are ignored", o["summary"]["shared_lists"]["reused"] == ["customers/1234567890/sharedSets/111"], fs)
for label, row in (("one negative fewer", acct_list(negs=FORD_NEGS[:-1])),
                   ("one negative more", acct_list(negs=FORD_NEGS + [{"text": "zzz extra", "match_type": "EXACT"}])),
                   ("another match type", acct_list(negs=[dict(FORD_NEGS[0], match_type="PHRASE")] + FORD_NEGS[1:])),
                   ("a removed list", acct_list(status="REMOVED")),
                   ("another list type", acct_list(type="NEGATIVE_PLACEMENTS")),
                   ("unreadable negatives", acct_list(negs="all")),
                   ("a broken negative", acct_list(negs=[{"text": None}] + FORD_NEGS))):
    o, fs = push.reconcile_shared_lists(RC, [row], estimate_date="2026-10-13")
    names = [x["name"] for x in creates(o, "shared_set_operation")]
    check(f"R582 {label}: a new list with the estimate date", fs == [] and names == [f"{LIST_NAME} 2026-10-13"]
          and o["summary"]["shared_lists"] == {"reused": [], "renamed": [f"{LIST_NAME} 2026-10-13"], "checked": True}
          and o["summary"]["counts"]["shared_negatives"] == 665, (fs, names))
o, fs = push.reconcile_shared_lists(RC, [acct_list(negs=[]), acct_list(n=112, name=f"{LIST_NAME} 2026-10-13", negs=[])],
                                    estimate_date="2026-10-13")
check("R582 the dated name taken too blocks", rcodes(fs) == ["shared_list_name_taken"] and "2026-10-13" in fs[0]["message"], fs)
for d in (None, "", "Oct 13 2026", "2026-10-13T00:00"):
    o, fs = push.reconcile_shared_lists(RC, [acct_list(negs=[])], estimate_date=d)
    check(f"R582 a taken name and estimate date {d!r} blocks", rcodes(fs) == ["shared_list_name_taken"], fs)
o, fs = push.reconcile_shared_lists(RC, [acct_list(cid="9999999999"), {"resource_name": "customers/1234567890/sharedSets/0", "name": LIST_NAME},
                                         {"resource_name": "sharedSets/5", "name": LIST_NAME}, "junk", None],
                                    estimate_date="2026-10-13")
check("R582 rows for another account or with a broken resource name are skipped", fs == [] and o["operations"] == RC["operations"], fs)
o, fs = push.reconcile_shared_lists(RC, ({"resource_name": "x"},), estimate_date="2026-10-13")
check("R582 a tuple of rows is read", fs == [] and o["operations"] == RC["operations"])
o, fs = push.reconcile_shared_lists(RC, {"a": acct_list()}, estimate_date="2026-10-13")
check("R582 a dict is not a list of rows, so it blocks as not read", rcodes(fs) == ["shared_lists_not_read"] and o["operations"] == RC["operations"])
check("R582 a string blocks as not read", rcodes(push.reconcile_shared_lists(RC, "[]", estimate_date="2026-10-13")[1]) == ["shared_lists_not_read"])
longcat = copy.deepcopy(cat); longcat["name"] = "L" * 240
RL = push.build_operations(pkg, 5000, CID, categories=[longcat])
o, fs = push.reconcile_shared_lists(RL, [acct_list(name="L" * 240 + " negatives", negs=[])], estimate_date="2026-10-13")
check("R582 a dated name over 255 characters blocks", rcodes(fs) == ["shared_list_name_taken"] and "255" in fs[0]["message"], fs)
two = [copy.deepcopy(cat), copy.deepcopy(cat)]; two[1]["name"] = "Second group"
R2 = push.build_operations(pkg, 5000, CID, categories=two)
o, fs = push.reconcile_shared_lists(R2, [acct_list(), acct_list(n=113, name="Second group negatives", negs=[])], estimate_date="2026-10-13")
check("R582 two groups: one reused, one renamed", fs == [] and o["summary"]["shared_lists"]["reused"] == ["customers/1234567890/sharedSets/111"]
      and o["summary"]["shared_lists"]["renamed"] == ["Second group negatives 2026-10-13"]
      and [x["name"] for x in creates(o, "shared_set_operation")] == ["Second group negatives 2026-10-13"], fs)
csx = [x["shared_set"] for x in creates(o, "campaign_shared_set_operation")]
check("R582 two groups: each attachment points at its own list", csx[0] == "customers/1234567890/sharedSets/111" and csx[1].startswith("customers/1234567890/sharedSets/-"), csx)
check("R582 two groups: preflight clean", blocks(push.preflight(pkg, o)) == [], blocks(push.preflight(pkg, o)))
check("R582 no operation kind outside the allowed set", all(k in push.ALLOWED_OPERATIONS for op in o["operations"] for k in op))
# Review corrections (B582-1, B582-2, N582-1 to 6)
reord = copy.deepcopy(RC)
ss_ops = [op for op in reord["operations"] if "shared_set_operation" in op]
reord["operations"] = [op for op in reord["operations"] if "shared_set_operation" not in op] + ss_ops
o, fs = push.reconcile_shared_lists(reord, [acct_list(negs=[])], estimate_date="2026-10-13")
check("R582 B582-1 lists created after their negatives are still compared in full (no reuse of an empty list)",
      o["summary"]["shared_lists"]["reused"] == [] and o["summary"]["counts"]["shared_negatives"] == 665, (fs, o["summary"]["shared_lists"]))
orphan = copy.deepcopy(RC)
orphan["operations"].append({"shared_criterion_operation": {"create": {"shared_set": "customers/1234567890/sharedSets/-999",
                                                                         "keyword": {"text": "x", "match_type": "EXACT"}}}})
check("R582 B582-1 a negative for an unknown list blocks", rcodes(push.reconcile_shared_lists(orphan, [], estimate_date="2026-10-13")[1]) == ["shared_list_build_broken"])
empty_list = copy.deepcopy(RC)
empty_list["operations"] = [op for op in empty_list["operations"] if "shared_criterion_operation" not in op]
check("R582 B582-1 a list with no negatives blocks", rcodes(push.reconcile_shared_lists(empty_list, [acct_list(negs=[])], estimate_date="2026-10-13")[1]) == ["shared_list_build_broken"])
case2 = [copy.deepcopy(cat), copy.deepcopy(cat)]; case2[1]["name"] = case2[0]["name"].upper()
RCASE = push.build_operations(pkg, 5000, CID, categories=case2)
o, fs = push.reconcile_shared_lists(RCASE, [acct_list()], estimate_date="2026-10-13")
check("R582 B582-2 two lists named alike but for case block, nothing reused", "duplicate_name" in rcodes(fs) and o["summary"].get("shared_lists") is None, fs)
check("R582 B582-2 preflight blocks names that differ only in case", "duplicate_name" in [f["code"] for f in blocks(push.preflight(pkg, RCASE))])
for st in (None, "", "UNKNOWN", "PAUSED"):
    o, fs = push.reconcile_shared_lists(RC, [acct_list(status=st)], estimate_date="2026-10-13")
    check(f"R582 N582-1 status {st!r} is never reused", o["summary"]["shared_lists"]["reused"] == [] and o["summary"]["shared_lists"]["renamed"] == [f"{LIST_NAME} 2026-10-13"], o["summary"]["shared_lists"])
o, fs = push.reconcile_shared_lists(RC, [acct_list(resource_name="customers/1234567890/sharedSets/111\n")], estimate_date="2026-10-13")
check("R582 N582-2 a resource name with a trailing newline is skipped", o["operations"] == RC["operations"] and fs == [])
o, fs = push.reconcile_shared_lists(RC, [acct_list(resource_name="customers/1234567890/sharedSets/\u0661\u0662")], estimate_date="2026-10-13")
check("R582 N582-2 non ASCII digits in a resource name are skipped", o["operations"] == RC["operations"])
for d in ("2026-13-45", "2026-02-30", "\uff12\uff10\uff12\uff16-10-13", " 2026-10-13x"):
    check(f"R582 N582-3 date {d!r} is refused", rcodes(push.reconcile_shared_lists(RC, [acct_list(negs=[])], estimate_date=d)[1]) == ["shared_list_name_taken"])
check("R582 N582-3 a padded real date is used", push.reconcile_shared_lists(RC, [acct_list(negs=[])], estimate_date=" 2026-10-13 ")[0]["summary"]["shared_lists"]["renamed"] == [f"{LIST_NAME} 2026-10-13"])
longer = copy.deepcopy(cat); longer["name"] = "N" * 250
check("R582 N582-4 preflight blocks a list name over 255 characters", "name_too_long" in [f["code"] for f in blocks(push.preflight(pkg, push.build_operations(pkg, 5000, CID, categories=[longer])))])
check("R582 N582-4 Ford names are within the limit", "name_too_long" not in [f["code"] for f in findings])
hand = copy.deepcopy(RC)
ss0 = next(op for op in hand["operations"] if "shared_set_operation" in op)
hand["operations"].insert(hand["operations"].index(ss0) + 1, {"shared_set_operation": {"create": {
    "resource_name": "customers/1234567890/sharedSets/-998", "name": f"{LIST_NAME} 2026-10-13", "type": "NEGATIVE_KEYWORDS"}}})
hand["operations"].append({"shared_criterion_operation": {"create": {"shared_set": "customers/1234567890/sharedSets/-998",
                                                                       "keyword": {"text": "zz", "match_type": "EXACT"}}}})
o, fs = push.reconcile_shared_lists(hand, [acct_list(negs=[])], estimate_date="2026-10-13")
check("R582 N582-5 a dated name equal to a later list's own name blocks with its own message",
      rcodes(fs) == ["shared_list_name_taken"] and "another list in this build" in fs[0]["message"], fs)
twin = push.build_operations(pkg, 5000, CID, categories=two)
tw_ss = [op["shared_set_operation"]["create"] for op in twin["operations"] if "shared_set_operation" in op]
second_rn = tw_ss[1]["resource_name"]; tw_ss[1]["resource_name"] = tw_ss[0]["resource_name"]
for op in twin["operations"]:
    for k in ("shared_criterion_operation", "campaign_shared_set_operation"):
        if k in op and op[k]["create"]["shared_set"] == second_rn:
            op[k]["create"]["shared_set"] = tw_ss[0]["resource_name"]
o, fs = push.reconcile_shared_lists(twin, [acct_list(name="Second group negatives")], estimate_date="2026-10-13")
check("R582 B582-3 two lists with one temporary name block, nothing reused", "shared_list_build_broken" in rcodes(fs)
      and o["summary"].get("shared_lists") is None, fs)
dup_att = copy.deepcopy(RC)
att = next(op for op in dup_att["operations"] if "campaign_shared_set_operation" in op)
dup_att["operations"].append(copy.deepcopy(att))
o, fs = push.reconcile_shared_lists(dup_att, [acct_list()], estimate_date="2026-10-13")
check("R582 B582-3 the same list attached twice blocks and the build comes back unchanged", rcodes(fs) == ["shared_list_build_broken"]
      and o["operations"] == dup_att["operations"], fs)
allmsgs = []
for args in ((RC, None), (RC, [acct_list(negs=[])]), (RCASE, []), (orphan, []), (empty_list, [acct_list(negs=[])]), (hand, [acct_list(negs=[])]),
             (twin, []), (dup_att, [acct_list()])):
    allmsgs += [f["message"] for f in push.reconcile_shared_lists(args[0], args[1], estimate_date="2026-10-13")[1]]
allmsgs += [f["message"] for f in push.reconcile_shared_lists(RC, [acct_list(negs=[])], estimate_date="bad")[1]]
allmsgs += [f["message"] for f in push.reconcile_shared_lists(RC, [acct_list(negs=[]), acct_list(n=112, name=f"{LIST_NAME} 2026-10-13")], estimate_date="2026-10-13")[1]]
check("R582 N582-6 every finding message has no em dash", len(allmsgs) >= 7 and all("\u2014" not in m for m in allmsgs), len(allmsgs))
txt = push.dry_run_text(push.reconcile_shared_lists(RC, [acct_list()], estimate_date="2026-10-13")[0], [])
check("R582 the dry run text names the reused list", "1 reused, 0 new" in txt and "reused customers/1234567890/sharedSets/111" in txt, txt[-600:])
check("R582 the dry run text without lists keeps the old line", "name clashes with what is already in the account" in push.dry_run_text(RC, []))
with tempfile.TemporaryDirectory() as td:
    lf = os.path.join(td, "lists.json"); json.dump([acct_list()], open(lf, "w"))
    cli = [sys.executable, os.path.join(ROOT, "push.py"), os.path.join(ROOT, "data", "ford_dealers_la.json"), "--tier", "5000", "--customer", CID]
    pj = subprocess.run(cli + ["--shared-lists", lf, "--json"], capture_output=True, text=True)
    jo = json.loads(pj.stdout) if pj.stdout.strip().startswith("{") else {}
    check("R582 CLI --shared-lists reuses the list", jo.get("summary", {}).get("shared_lists", {}).get("reused") == ["customers/1234567890/sharedSets/111"], pj.stdout[-300:] + pj.stderr[-300:])
    bad = os.path.join(td, "bad.json"); open(bad, "w").write("{}")
    pb = subprocess.run(cli + ["--shared-lists", bad], capture_output=True, text=True)
    check("R582 CLI a file that is not a list exits 2", pb.returncode == 2 and "shared list file" in pb.stderr, (pb.returncode, pb.stderr))
    pt = subprocess.run(cli + ["--shared-lists", lf], capture_output=True, text=True)
    check("R582 CLI text names the reused list", "reused customers/1234567890/sharedSets/111" in pt.stdout, pt.stdout[-300:])
check("R582 docstring names reconcile_shared_lists", "reconcile_shared_lists(result, existing, *, estimate_date)" in (push.__doc__ or ""))
check("R582 still no send function", "def send" not in open(os.path.join(ROOT, "push.py"), encoding="utf-8").read())

# Round 583: a suggested manual cpc bid, the volume weighted top of page bid.
from decimal import Decimal  # noqa: E402
import forecast as _fc  # noqa: E402
sb = push.suggested_cpc_bid(pkg)
check("R583 Ford's suggestion is the forecast's market rate in cents", sb == Decimal("4.82")
      and abs(float(sb) - _fc.market_bid(pkg["keyword_volumes"])) < 0.005, sb)
def kv(rows):
    return {"keyword_volumes": {f"k{i}": r for i, r in enumerate(rows)}}
check("R583 searches weight the bid", push.suggested_cpc_bid(kv([{"bid_high": 2, "monthly_searches": 300}, {"bid_high": 6, "monthly_searches": 100}])) == Decimal("3.00"))
check("R583 half a cent rounds up", push.suggested_cpc_bid(kv([{"bid_high": "1.005", "monthly_searches": 1}])) == Decimal("1.01"))
for label, rows in (("no volumes", []), ("no bids", [{"bid_high": None, "monthly_searches": 100}]),
                    ("no searches", [{"bid_high": 3, "monthly_searches": 0}]), ("a negative bid", [{"bid_high": -3, "monthly_searches": 10}]),
                    ("a bool", [{"bid_high": True, "monthly_searches": 10}]), ("not a number", [{"bid_high": "lots", "monthly_searches": 10}]),
                    ("infinite", [{"bid_high": float("inf"), "monthly_searches": 10}]), ("nan", [{"bid_high": float("nan"), "monthly_searches": 10}]),
                    ("a row that is not a dict", ["x"]), ("a bid under half a cent", [{"bid_high": 0.004, "monthly_searches": 10}])):
    check(f"R583 {label} gives no suggestion", push.suggested_cpc_bid(kv(rows)) is None, push.suggested_cpc_bid(kv(rows)))
check("R583 bad rows are skipped, good rows still count", push.suggested_cpc_bid(kv([{"bid_high": "x", "monthly_searches": 5}, {"bid_high": 2.5, "monthly_searches": 5}])) == Decimal("2.50"))
check("R583 a package without volumes, or not a dict, gives None", push.suggested_cpc_bid({}) is None and push.suggested_cpc_bid(None) is None
      and push.suggested_cpc_bid({"keyword_volumes": []}) is None)
mf = [x for x in push.preflight(pkg, push.build_operations(pkg, 5000, CID, bid_strategy="MANUAL_CPC")) if x["code"] == "manual_cpc_without_bid"]
check("R583 the missing bid check names the suggestion", mf and "(suggested: $4.82, the volume weighted top of page bid)" in mf[0]["message"], mf)
nv = copy.deepcopy(pkg); nv["keyword_volumes"] = {}
mf = [x for x in push.preflight(nv, push.build_operations(nv, 5000, CID, bid_strategy="MANUAL_CPC")) if x["code"] == "manual_cpc_without_bid"]
check("R583 without volumes the message has no suggestion", mf and mf[0]["message"] == "manual bidding needs a cost per click bid for the ad group", mf)
check("R583 the suggestion never sets a bid by itself", all("cpc_bid_micros" not in a for a in creates(push.build_operations(pkg, 5000, CID, bid_strategy="MANUAL_CPC"), "ad_group_operation")))
cli = [sys.executable, os.path.join(ROOT, "push.py"), os.path.join(ROOT, "data", "ford_dealers_la.json"), "--tier", "5000", "--customer", CID, "--bid-strategy", "MANUAL_CPC"]
ps = subprocess.run(cli + ["--cpc-bid", "suggested", "--json"], capture_output=True, text=True)
js = json.loads(ps.stdout) if ps.stdout.strip().startswith("{") else {}
check("R583 CLI --cpc-bid suggested sets $4.82 on the ad group", [a.get("cpc_bid_micros") for a in creates(js, "ad_group_operation")] == [4_820_000] if js else False, ps.stdout[-300:] + ps.stderr[-300:])
check("R583 CLI suggested passes preflight", js and not [f for f in js["findings"] if f["level"] == "block"], js.get("findings") if js else None)
check("R583 CLI a number still works", subprocess.run(cli + ["--cpc-bid", "3.10"], capture_output=True, text=True).returncode == 0)
with tempfile.TemporaryDirectory() as td:
    nf = os.path.join(td, "nv.json"); json.dump(nv, open(nf, "w"))
    pn = subprocess.run([sys.executable, os.path.join(ROOT, "push.py"), nf, "--tier", "5000", "--customer", CID,
                         "--bid-strategy", "MANUAL_CPC", "--cpc-bid", "suggested"], capture_output=True, text=True)
    check("R583 CLI suggested without volumes exits 2 in plain words", pn.returncode == 2 and "no suggested bid" in pn.stderr, (pn.returncode, pn.stderr))
pbad = subprocess.run(cli + ["--cpc-bid", "cheap"], capture_output=True, text=True)
check("R583 CLI a bid that is not a number exits 2", pbad.returncode == 2, (pbad.returncode, pbad.stderr[-200:]))
# Review corrections (B583-1, B583-2, N583-1 to 3)
for rows in ([{"bid_high": 1e26, "monthly_searches": 10}], [{"bid_high": "1e999999", "monthly_searches": "1e999999"}],
             [{"bid_high": 2, "monthly_searches": "1e30"}]):
    check(f"R583 B583-1 absurd row {str(rows)[:40]} gives None, never a crash", push.suggested_cpc_bid(kv(rows)) is None)
huge = copy.deepcopy(pkg); huge["keyword_volumes"] = {"x": {"bid_high": 1e26, "monthly_searches": 10}}
check("R583 B583-1 preflight survives an absurd row", "manual_cpc_without_bid" in codes(push.preflight(huge, push.build_operations(huge, 5000, CID, bid_strategy="MANUAL_CPC"))))
for v in ("1e400", "1e30", 1000.01):
    check(f"R583 B583-2 cpc bid {v!r} is refused in plain words", raises(lambda v=v: push.build_operations(pkg, 5000, CID, bid_strategy="MANUAL_CPC", cpc_bid=v)))
check("R583 B583-2 a $1,000 bid is the ceiling and still allowed", creates(push.build_operations(pkg, 5000, CID, bid_strategy="MANUAL_CPC", cpc_bid=1000), "ad_group_operation")[0]["cpc_bid_micros"] == 1_000_000_000)
pbig = subprocess.run(cli + ["--cpc-bid", "1e400"], capture_output=True, text=True)
check("R583 B583-2 CLI 1e400 exits 2 without a traceback", pbig.returncode == 2 and "Traceback" not in pbig.stderr, pbig.stderr[-200:])
check("R583 N583-2 a bid under half a cent is refused", raises(lambda: push.build_operations(pkg, 5000, CID, bid_strategy="MANUAL_CPC", cpc_bid=0.004)))
hi = [f for f in push.preflight(pkg, push.build_operations(pkg, 5000, CID, bid_strategy="MANUAL_CPC", cpc_bid=20)) if f["code"] == "cpc_bid_above_market"]
check("R583 N583-1 a bid over 3x the suggestion warns", len(hi) == 1 and hi[0]["level"] == "warn" and "$4.82" in hi[0]["message"], hi)
check("R583 N583-1 a bid at 3x does not warn", "cpc_bid_above_market" not in codes(push.preflight(pkg, push.build_operations(pkg, 5000, CID, bid_strategy="MANUAL_CPC", cpc_bid=14.46))))
check("R583 N583-1 no suggestion, no warning", "cpc_bid_above_market" not in codes(push.preflight(nv, push.build_operations(nv, 5000, CID, bid_strategy="MANUAL_CPC", cpc_bid=500))))
check("R583 N583-3 a negative search row is skipped", push.suggested_cpc_bid(kv([{"bid_high": 9, "monthly_searches": -50}, {"bid_high": 2, "monthly_searches": 10}])) == Decimal("2.00"))
pS = subprocess.run(cli + ["--cpc-bid", " Suggested ", "--json"], capture_output=True, text=True)
check("R583 N583-3 CLI ' Suggested ' is read as suggested", pS.returncode == 0 and '"cpc_bid_micros": 4820000' in pS.stdout, pS.stderr[-200:])
fb = copy.deepcopy(pkg); fb["keyword_volumes"] = {"x": {"bid_high": None, "monthly_searches": 10}}
check("R583 N583-3 where the forecast falls back to 5.00 the suggestion is None", _fc.plan(fb)["market_bid"] == 5.0 and push.suggested_cpc_bid(fb) is None)
for t in ("1e30", "1e400", 100000001):
    check(f"R583 N583-4 tier {t!r} is refused in plain words, not a crash", raises(lambda t=t: push.build_operations(pkg, t, CID)))
check("R583 N583-4 a tier at the build ceiling still builds and preflight blocks it", "tier_out_of_range" in codes(push.preflight(pkg, push.build_operations(pkg, 100000000, CID))))
check("R583 docstring names suggested_cpc_bid", "suggested_cpc_bid(pkg)" in (push.__doc__ or ""))


# ---------------------------------------------------------------- round 611: sending step checks
r611 = push.build_operations(pkg, 5000, CID)
camp_name = [b["create"]["name"] for o in r611["operations"] for k, b in o.items() if k == "campaign_operation"][0]
bud_name = [b["create"]["name"] for o in r611["operations"] for k, b in o.items() if k == "campaign_budget_operation"][0]
check("R611 names: a clean account passes", push.name_clash_findings(r611, {"campaigns": ["Other"], "budgets": []}) == [])
check("R611 names: the same campaign name blocks, case and spacing ignored",
      "campaign_name_taken" in codes(push.name_clash_findings(r611, {"campaigns": ["  " + camp_name.upper().replace(" ", "  ")], "budgets": []})))
check("R611 names: the same budget name blocks", "campaign_budget_name_taken" in codes(push.name_clash_findings(r611, {"campaigns": [], "budgets": [bud_name]})))
for bad in (None, {}, {"campaigns": None, "budgets": []}, "x"):
    check(f"R611 names: an unread account blocks ({bad!r})", codes(push.name_clash_findings(r611, bad)) == {"account_names_not_read"})

def att(*states, cid=CID):
    return [{"customer_id": cid, "state": st, "key": "e0v1"} for st in states]
check("R611 resend: no attempts allows", push.resend_findings([], CID, "e1v1") == [])
check("R611 resend: a lost answer blocks", codes(push.resend_findings(att("sending", "unknown"), CID, "e1v1")) == {"answer_lost"})
check("R611 resend: a send under way blocks", codes(push.resend_findings(att("sending"), CID, "e1v1")) == {"send_in_flight"})
def attk(*states, key="e1v1", cid=CID):
    return [{"customer_id": cid, "state": st, "key": key} for st in states]
check("R611 resend: done blocks a second build of the same version", codes(push.resend_findings(attk("sending", "done"), CID, key="e1v1")) == {"already_sent"})
check("R611 resend: done for another version does not block this one", push.resend_findings(attk("sending", "done"), CID, key="e1v2") == [])
check("R611 R611-2: another estimate's lost answer on this account blocks", codes(push.resend_findings(attk("sending", "unknown", key="e9v1"), CID, key="e1v1")) == {"answer_lost"})
check("R611 recheck: a key is required", codes(push.resend_findings([], CID, None)) == {"send_log_not_read"})
check("R611 recheck: a done row without its key is not trusted", codes(push.resend_findings([{"customer_id": CID, "state": "done"}], CID, "e1v1")) == {"send_log_not_read"})
check("R611 R611-3: resolved after done is not trusted", codes(push.resend_findings(attk("sending", "done", "resolved"), CID, key="e1v1")) == {"send_log_not_read"})
check("R611 R611-1: name rows that are not names block", codes(push.name_clash_findings(r611, {"campaigns": [{"name": camp_name}], "budgets": []})) == {"account_names_not_read"})
check("R611 R611-1: an empty name row blocks", codes(push.name_clash_findings(r611, {"campaigns": [""], "budgets": []})) == {"account_names_not_read"})
check("R611 resend: rejected allows a new send", push.resend_findings(att("sending", "rejected"), CID, "e1v1") == [])
check("R611 resend: resolved after a lost answer allows", push.resend_findings(att("sending", "unknown", "resolved"), CID, "e1v1") == [])
check("R611 resend: another account's lost answer does not block this one", push.resend_findings(att("unknown", cid="9999999999"), CID, "e1v1") == [])
check("R611 resend: dashes do not matter", codes(push.resend_findings(att("unknown", cid="1234567890"), CID, "e1v1")) == {"answer_lost"})
for bad in (None, [{"customer_id": CID, "state": "maybe"}], ["x"], [{"customer_id": "abc", "state": "done"}]):
    check(f"R611 resend: an unreadable log blocks ({str(bad)[:30]})", codes(push.resend_findings(bad, CID, "e1v1")) == {"send_log_not_read"})
check("R611 resend: a bad account id blocks", codes(push.resend_findings([], "12", "e1v1")) == {"bad_account_id"})

def fake_send(result):
    """What Google would answer and what reading back would show, from the operations themselves."""
    real, returned, rb = {}, [], {}
    for i, op in enumerate(result["operations"]):
        (kind, body), = op.items()
        c = body["create"]
        rn = f"customers/1234567890/{kind}/{1000 + i}"
        if isinstance(c.get("resource_name"), str):
            real[c["resource_name"]] = rn
        returned.append(rn)
    for op, rn in zip(result["operations"], returned):
        c = copy.deepcopy(list(op.values())[0]["create"])
        c["resource_name"] = rn
        for k in ("campaign", "campaign_budget", "ad_group", "shared_set"):
            if isinstance(c.get(k), str):
                c[k] = real.get(c[k], c[k])
        c["id"] = "42"   # extra fields Google adds are fine
        rb[rn] = c
    return returned, rb

ret, rb = fake_send(r611)
check("R611 readback: everything as built passes", push.readback_findings(r611, ret, rb) == [], push.readback_findings(r611, ret, rb)[:3])
check("R611 readback: a short answer blocks", codes(push.readback_findings(r611, ret[:-1], rb)) == {"answer_incomplete"})
check("R611 readback: an empty resource name blocks", codes(push.readback_findings(r611, ret[:-1] + [""], rb)) == {"answer_incomplete"})
check("R611 readback: no read back blocks", codes(push.readback_findings(r611, ret, None)) == {"readback_not_read"})
gone = dict(rb); gone.pop(ret[3])
check("R611 readback: a created item missing on read blocks", codes(push.readback_findings(r611, ret, gone)) == {"not_found"})
def mut(fn):
    r2 = copy.deepcopy(rb); fn(r2); return sorted(codes(push.readback_findings(r611, ret, r2)))
camp_i = [i for i, o in enumerate(r611["operations"]) if "campaign_operation" in o][0]
ad_i = [i for i, o in enumerate(r611["operations"]) if "ad_group_ad_operation" in o][0]
kw_i = [i for i, o in enumerate(r611["operations"]) if "ad_group_criterion_operation" in o][0]
check("R611 readback: a campaign read back enabled blocks", mut(lambda r: r[ret[camp_i]].update(status="ENABLED")) == ["readback_differs"])
check("R611 readback: a changed headline blocks", mut(lambda r: r[ret[ad_i]]["ad"]["responsive_search_ad"]["headlines"][0].update(text="Other")) == ["readback_differs"])
check("R611 readback: a lost headline blocks", mut(lambda r: r[ret[ad_i]]["ad"]["responsive_search_ad"]["headlines"].pop()) == ["readback_differs"])
check("R611 readback: a keyword under another ad group blocks", mut(lambda r: r[ret[kw_i]].update(ad_group="customers/1234567890/adGroups/1")) == ["readback_differs"])
check("R611 readback: a keyword with another match type blocks", mut(lambda r: r[ret[kw_i]]["keyword"].update(match_type="BROAD" if r[ret[kw_i]]["keyword"]["match_type"] != "BROAD" else "EXACT")) == ["readback_differs"])
bud_i = [i for i, o in enumerate(r611["operations"]) if "campaign_budget_operation" in o][0]
amt = r611["operations"][bud_i]["campaign_budget_operation"]["create"]["amount_micros"]
check("R611 readback: Google's int64 as a string reads the same", mut(lambda r: r[ret[bud_i]].update(amount_micros=str(amt))) == [])
check("R611 readback: another budget amount blocks", mut(lambda r: r[ret[bud_i]].update(amount_micros=amt + 10000)) == ["readback_differs"])
camp_body = r611["operations"][camp_i]["campaign_operation"]["create"]
def drop_defaults(r):
    c = r[ret[camp_i]]
    for k, v in list(c.items()):
        if v == {}:
            c.pop(k)
    ns = c.get("network_settings") or {}
    for k, v in list(ns.items()):
        if v is False:
            ns.pop(k)
check("R611 R611-4: fields Google leaves out at their default still match", mut(drop_defaults) == [], [k for k, v in camp_body.items() if v == {}])
check("R611 R611-4: a field set to True and missing on read still blocks", mut(lambda r: r[ret[camp_i]]["network_settings"].update(target_google_search=None)) == ["readback_differs"])
check("R611 R611-5: keyword text case and spacing on read match", mut(lambda r: r[ret[kw_i]]["keyword"].update(text="  " + r[ret[kw_i]]["keyword"]["text"].upper())) == [])
check("R611 R611-5: a headline in another case still blocks", mut(lambda r: r[ret[ad_i]]["ad"]["responsive_search_ad"]["headlines"][0].update(text=r[ret[ad_i]]["ad"]["responsive_search_ad"]["headlines"][0]["text"].upper())) == ["readback_differs"])
many = copy.deepcopy(rb)
for rn in ret:
    many[rn]["status"] = "REMOVED" if "status" in many[rn] else None
check("R611 readback: at most 5 lines per operation", len(push.readback_findings(r611, ret, many)) <= 5 * len(ret))
src = open(os.path.join(ROOT, "push.py"), encoding="utf-8").read()
check("R611 push.py still has no send function and no network", "def send" not in src and "import requests" not in src and "urllib.request" not in src and "socket" not in src)

# Round 632: several categories, one keyword set; negatives that block another category's keyword are dropped
GA = {"id": 1, "name": "A", "positives": ["[ford]", '"ford dealer"'], "negatives": ["parts", '"ford dealer"'], "rsa": cat["rsa"]}
GB = {"id": 2, "name": "B", "positives": ["[used ford]", "[ford]"], "negatives": ["[ford dealer]", "lease"], "rsa": cat["rsa"]}
mg, dr = push.merge_groups([GA, GB])
check("R632 merge: every keyword once, first spelling, first category first", mg["positives"] == ["[ford]", '"ford dealer"', "[used ford]"], mg["positives"])
check("R632 merge: a negative blocking another category's keyword is dropped and listed",
      [d["negative"] for d in dr] == ["[ford dealer]"] and "[ford dealer]" not in mg["negatives"], dr)
check("R632 merge: a negative blocking only its own category's keyword stays", '"ford dealer"' in mg["negatives"], mg["negatives"])
check("R632 merge: the first category leads and every category is kept as a group",
      mg["id"] == 1 and [g["id"] for g in mg["groups"]] == [1, 2], mg.get("groups"))
check("R632 merge: no category is refused", raises(lambda: push.merge_groups([])))
one = copy.deepcopy(pkg)
one["category"] = mg
check("R632/R634 preflight: several groups built as one merged ad group are blocked (groups_not_split)",
      bool(blocks(push.preflight(one, push.build_operations(one, 5000, CID)), "groups_not_split")))
check("R632/R634 preflight: the Ford fixture is not blocked for groups",
      not blocks(findings, "groups_not_split") and not blocks(findings, "groups_unreadable"))

# Round 634: several categories, the send. One paused campaign, one ad group per category.
ag = push.ad_groups(one)
built = push.build_operations(one, 5000, CID, categories=ag)
ops_ag = [op["ad_group_operation"]["create"] for op in built["operations"] if "ad_group_operation" in op]
check("R634 send: one ad group per category, in order, all paused",
      [a["name"] for a in ops_ag] == ["A", "B"] and all(a["status"] == "PAUSED" for a in ops_ag), ops_ag)
check("R634 send: one campaign and one budget for several categories",
      built["summary"]["counts"]["campaigns"] == 1 and built["summary"]["counts"]["campaign_budgets"] == 1, built["summary"])
pf = push.preflight(one, built)
check("R634 send: a build of one ad group per category passes the groups checks",
      not blocks(pf, "groups_not_split") and not blocks(pf, "groups_unreadable") and not blocks(pf, "ad_group_no_keywords"), pf)
check("R634 send: a keyword in two categories runs once, in the first ad group that has it",
      ag[0]["positives"] == ["[ford]", '"ford dealer"'] and ag[1]["positives"] == ["[used ford]"], [g["positives"] for g in ag])
check("R634 send: a dropped negative stays out of every group's list",
      all("[ford dealer]" not in g["negatives"] for g in ag), [g["negatives"] for g in ag])
check("R634 send: only a category's own conflict blocks, never a dropped one (as for one category)",
      [x["message"] for x in blocks(pf, "negative_blocks_keyword")] == ["negative 'ford dealer' would block keyword 'ford dealer'"]
      and all(x["where"] != "negative 'ford dealer'" or "'\"" not in x["message"] for x in pf), blocks(pf, "negative_blocks_keyword"))
ed = dict(one, custom_keywords=["ford deals"], estimate_edits={"keywords_removed": ["[used ford]"]})
ed["category"] = dict(mg, rsa={"headlines": ["Edited 1", "Edited 2", "Edited 3"], "descriptions": ["E d.", "E d two."]})
ag2 = push.ad_groups(ed)
check("R634 send: an added keyword goes to the first ad group only", "ford deals" in ag2[0]["positives"]
      and "ford deals" not in ag2[1]["positives"], [g["positives"] for g in ag2])
check("R634 send: a removed keyword leaves every ad group", all("[used ford]" not in g["positives"] for g in ag2))
check("R634 send: the edited ad belongs to the first ad group, the others keep their own",
      ag2[0]["rsa"]["headlines"][0] == "Edited 1" and ag2[1]["rsa"] == GB["rsa"], [g["rsa"] for g in ag2])
pf2 = push.preflight(ed, push.build_operations(ed, 5000, CID, categories=ag2))
check("R634 send: an ad group left with no keywords blocks (ad_group_no_keywords)",
      bool(blocks(pf2, "ad_group_no_keywords")), pf2)
same = copy.deepcopy(one)
same["category"] = dict(push.merge_groups([GA, dict(GB, name=" a ")])[0])
names = [g["name"] for g in push.ad_groups(same)]
check("R634 send: two categories with the same name get distinct ad group names", names == ["A", "a (2)"], names)
check("R634 send: one category builds exactly as before", push.ad_groups(pkg) == [pkg["category"]])
check("R634 send: unreadable groups raise in plain words and block in preflight",
      raises(lambda: push.ad_groups({"category": {"groups": "x"}}))
      and bool(blocks(push.preflight({"category": {"groups": ["x", 1]}, "estimate": {}}, {"operations": []}), "groups_unreadable")))
check("R634 send: more than GROUPS_MAX categories never build",
      raises(lambda: push.ad_groups({"category": {"groups": [dict(GA, id=i) for i in range(push.GROUPS_MAX + 1)]}})))

# Round 635: one campaign per category (the owner's decision Oct 29 item 11), package side
from decimal import Decimal as _D
three = copy.deepcopy(one)
GA2 = dict(GA, negatives=["parts"])   # review R635-8: a clean fixture, so "no blocks at all" can be asserted
GC = {"id": 3, "name": "C", "positives": ["[ford c]"], "negatives": [], "rsa": cat["rsa"]}
three["category"] = push.merge_groups([GA2, GB, GC])[0]
three["keyword_volumes"] = {}
three["tiers"] = [3000, 6000]
gs3 = push.ad_groups(three)
# Round 757 (the owner, Nov 10 2026: the account manager types every campaign budget): the split by share of
# searches and the even split are gone, so the three checks that held them are replaced by these.
three["keyword_volumes"] = {"Ford": {"monthly_searches": 3000}, "ford dealer": {"monthly_searches": 1000},
                            "used ford": {"monthly_searches": 1000}, "ford c": {"monthly_searches": True}}
def _why(fn):
    try:
        fn()
    except ValueError as e:
        return str(e)
    return ""
check("R757 split: with no typed budgets nothing is filled in, with or without searches read; the message names the plan",
      _why(lambda: push.split_budget(three, 5000, gs3)) == push.BUDGETS_NEEDED.format(plan="$5,000")
      and _why(lambda: push.split_budget(dict(three, keyword_volumes={}), 5000, gs3)) == push.BUDGETS_NEEDED.format(plan="$5,000")
      and _why(lambda: push.build_campaigns(three, 5000, CID)) == push.BUDGETS_NEEDED.format(plan="$5,000"))
check("R757 split: the searches read never change a typed split",
      [p["budget"] for p in push.split_budget(three, 5000, gs3, budgets=[1000, 1000, 3000])] == [_D(1000), _D(1000), _D(3000)]
      and [p["budget"] for p in push.split_budget(dict(three, keyword_volumes={}), 5000, gs3, budgets=[1000, 1000, 3000])]
      == [_D(1000), _D(1000), _D(3000)])
check("R757 split: no rule is left in the package to fill a budget",
      not hasattr(push, "_searches") and "searches" not in (push.split_budget.__doc__ or "").split("gone")[1])
rep = push.split_budget(three, 5000, gs3, budgets=["2500", "1500.50", "999.50"])
check("R635 split: a rep's own split is kept when it adds up", [p["budget"] for p in rep] == [_D(2500), _D("1500.50"), _D("999.50")]
      and rep[0]["by"] == "typed" and sum(p["share"] for p in rep) == 1, rep)
check("R635 split: a rep's split that does not add up, a zero, a third decimal, a wrong count or not a list is refused",
      all(raises(lambda b=b: push.split_budget(three, 5000, gs3, budgets=b)) for b in
          ([2500, 1500, 999], [5000, 0, 0], ["2500.001", "1500", "1499.999"], [2500, 2500], 5, ["1e999999", 1, 1], ["nan", 1, 1])))
check("R635 split: tiny, huge, sub cent and absurd plans are refused in plain words (review R635-1, R635-2)",
      all(raises(lambda t=t: push.split_budget(three, t, gs3, budgets=[1, 1, 1])) and
          push.BUDGETS_NEEDED[:20] not in _why(lambda t=t: push.split_budget(three, t, gs3))
          for t in ("0.004", "1e40", "1e999999", "5000.005", "-5", "inf")))
big = push.split_budget(three, "99999999.99", gs3, budgets=["99999997.99", 1, 1])
check("R635 split: a large plan still adds up exactly", sum(p["budget"] for p in big) == _D("99999999.99"), big)
check("R635 split: one category is not a split", raises(lambda: push.split_budget(pkg, 5000, [cat], budgets=[5000])))
bc = push.build_campaigns(three, 6000, CID, budgets=[3000, 2000, 1000])
camps = [c["result"] for c in bc["campaigns"]]
check("R635 build: one paused campaign, one budget and one ad group per category",
      len(camps) == 3 and all(r["summary"]["counts"]["campaigns"] == 1 and r["summary"]["counts"]["ad_groups"] == 1
                              and r["summary"]["statuses"] == ["PAUSED"] for r in camps), [r["summary"] for r in camps])
check("R635 build: each campaign's daily budget is its own share divided by 30.4",
      [r["summary"]["daily_budget"] for r in camps] == [98.68, 65.79, 32.89], [r["summary"]["daily_budget"] for r in camps])
check("R635 build: campaigns are named after their category and budget",
      [creates(r, "campaign_operation")[0]["name"] for r in camps] == ["A: $3,000 plan", "B: $2,000 plan", "C: $1,000 plan"])
check("R635 build: each campaign holds its own category's ad group as push.ad_groups gives it",
      [[k["keyword"]["text"] for k in creates(r, "ad_group_criterion_operation")] for r in camps]
      == [["ford", "ford dealer"], ["used ford"], ["ford c"]])
check("R635 build: in its own campaign a category keeps its own negative the merge dropped (review R635-7)",
      "ford dealer" in [k["keyword"]["text"] for k in creates(camps[1], "shared_criterion_operation")])
cf = push.campaigns_findings(bc)
check("R635 checks: a clean build has no blocks at all, and preflight runs per campaign and names it",
      not blocks(cf) and all(x["where"].startswith("campaign ") for x in cf if x["code"] != "tier_not_in_estimate"), cf)
check("R635 checks: a campaign under the $500 minimum blocks",
      bool(blocks(push.campaigns_findings(push.build_campaigns(three, 5000, CID, budgets=[4600, 300, 100])), "tier_out_of_range")))
over = push.build_campaigns(three, 150000, CID, budgets=[50000] * 3)
check("R635 checks: splitting never gets around the plan cap (review R635-3)",
      any(x["where"] == "campaigns" for x in blocks(push.campaigns_findings(over), "tier_out_of_range")))
bad = copy.deepcopy(bc)
bad["campaigns"][2]["result"]["summary"]["monthly_budget"] = 999
check("R635 checks: campaign budgets that do not add up to the plan block", bool(blocks(push.campaigns_findings(bad), "budget_mismatch")))
bad["campaigns"][2]["result"]["summary"]["monthly_budget"] = float("nan")
check("R635 checks: an unreadable campaign budget is a finding, never an exception",
      not raises(lambda: push.campaigns_findings(bad), Exception) and bool(blocks(push.campaigns_findings(bad), "budget_mismatch")))
check("R635 checks: a plan that is not one of the estimate's plans warns once (review R635-4)",
      [x["where"] for x in push.campaigns_findings(push.build_campaigns(three, 5000, CID, budgets=[3000, 1000, 1000]))
       if x["code"] == "tier_not_in_estimate" and x["where"] == "campaigns"] == ["campaigns"])
check("R635 checks: an empty or swapped build blocks (review R635-6)",
      bool(blocks(push.campaigns_findings({}), "campaigns_missing")) and bool(blocks(push.campaigns_findings({"campaigns": []}), "campaigns_missing"))
      and bool(blocks(push.campaigns_findings(dict(bc, campaigns=bc["campaigns"][:1])), "campaigns_missing"))
      and bool(blocks(push.campaigns_findings(dict(bc, campaigns=bc["campaigns"][::-1])), "groups_not_split")))
check("R635 build: one category refuses the option",
      "at least two categories" in _why(lambda: push.build_campaigns(pkg, 5000, CID, budgets=[5000])))
check("R757 build: a $0 campaign can never be built: a typed zero is refused in plain words",
      "above zero" in _why(lambda: push.build_campaigns(three, 5000, CID, budgets=[5000, 0, 0])))
en = push.build_campaigns(dict(three, estimate_negatives=["free"]), 6000, CID, budgets=[3000, 2000, 1000])
check("R635 build: the estimate's own negatives are on every campaign",
      all([k["keyword"]["text"] for k in creates(c["result"], "campaign_criterion_operation") if k.get("negative")] == ["free"]
          for c in en["campaigns"]))

# Round 637: one campaign per category as one request (the send, package side)
mc = push.merge_campaigns(bc)
mops = mc["operations"]
temps = [list(o.values())[0]["create"].get("resource_name") for o in mops]
temps = [t for t in temps if isinstance(t, str)]
check("R637 merge: one request holds every campaign's operations, in campaign order",
      len(mops) == sum(len(c["result"]["operations"]) for c in bc["campaigns"])
      and [x["name"] for x in creates(mc, "campaign_operation")] == ["A: $3,000 plan", "B: $2,000 plan", "C: $1,000 plan"])
check("R637 merge: no two operations share a temporary resource name, numbered from -1 across the request",
      len(temps) == len(set(temps)) and sorted(int(t.rsplit("/", 1)[1]) for t in temps) == list(range(-len(temps), 0)), temps[:6])
check("R637 merge: every reference points at something the request creates",
      all(v in temps for o in mops for k, v in list(o.values())[0]["create"].items()
          if k in ("campaign", "campaign_budget", "ad_group", "shared_set")))
mparts = push.campaign_parts(mc)
def _strip(ops):
    s = json.dumps(ops, sort_keys=True)
    import re as _re
    return _re.sub(r"/-[0-9]+", "/T", s)
check("R637 parts: the request splits back into each campaign's own operations, unchanged but for the names",
      [p["name"] for p in mparts] == ["A: $3,000 plan", "B: $2,000 plan", "C: $1,000 plan"]
      and all(_strip(p["operations"]) == _strip(c["result"]["operations"]) for p, c in zip(mparts, bc["campaigns"])))
ms = mc["summary"]
check("R637 merge: the summary keeps the plan, the sum of the daily budgets and one row per campaign",
      ms["monthly_budget"] == 6000 and abs(ms["daily_budget"] - (98.68 + 65.79 + 32.89)) < 1e-9
      and [r["monthly_budget"] for r in ms["campaigns"]] == [3000, 2000, 1000]
      and [r["category"] for r in ms["campaigns"]] == ["A", "B", "C"] and ms["statuses"] == ["PAUSED"]
      and ms["counts"]["campaigns"] == 3 and ms["counts"]["ad_groups"] == 3, ms)
check("R637 checks: the merged request as built has no blocks", blocks(push.merged_findings(bc, mc)) == [],
      push.merged_findings(bc, mc)[:3])
# the shared list plan reuses category A's list that is already in the account
a_negs = [{"text": t, "match_type": m} for t, m in push._dedupe_negatives(bc["campaigns"][0]["package"]["category"]["negatives"])]
ro, rfs = push.reconcile_shared_lists(mc, [acct_list(n=777, name="A negatives", negs=a_negs)], estimate_date="2026-10-30")
check("R637 lists: a list already in the account is reused for its own campaign only",
      rfs == [] and [x["shared_set"] for x in creates(ro, "campaign_shared_set_operation")][0] == "customers/1234567890/sharedSets/777"
      and [x["name"] for x in creates(ro, "shared_set_operation")] == ["B negatives"], rfs)
check("R637 checks: after the list plan the request still splits by reference and has no blocks",
      blocks(push.merged_findings(bc, ro, shared_lists=[acct_list(n=777, name="A negatives", negs=a_negs)],
                                  estimate_date="2026-10-30")) == [] and [len(p["operations"]) for p in push.campaign_parts(ro)][1:]
      == [len(p["operations"]) for p in mparts][1:], push.merged_findings(bc, ro)[:3])
def mtamper(fn, built=None, **kw):
    t = copy.deepcopy(mc if not kw else ro); fn(t)
    return sorted({x["code"] for x in blocks(push.merged_findings(built or bc, t, **kw))})
LISTS = dict(shared_lists=[acct_list(n=777, name="A negatives", negs=a_negs)], estimate_date="2026-10-30")
check("R637 checks: the request after the same list plan, given the same account lists, has no blocks",
      blocks(push.merged_findings(bc, ro, **LISTS)) == [], push.merged_findings(bc, ro, **LISTS)[:3])
check("R637 checks: the planned request checked as if no lists were read blocks (it is not the build)",
      [x["code"] for x in blocks(push.merged_findings(bc, ro))] == ["request_changed"])
check("R637 checks: lists that were not read block", "shared_lists_not_read" in
      {x["code"] for x in blocks(push.merged_findings(bc, ro, shared_lists=None, estimate_date="2026-10-30"))})
ad_ix = [i for i, o in enumerate(mops) if "ad_group_ad_operation" in o]
camp_ix = [i for i, o in enumerate(mops) if "campaign_operation" in o]
kw_ix = [i for i, o in enumerate(mops) if "ad_group_criterion_operation" in o]
CH = ["request_changed"]
check("R637 checks: an ad turned on in one campaign blocks",
      mtamper(lambda t: t["operations"][ad_ix[1]]["ad_group_ad_operation"]["create"].update(status="ENABLED")) == CH)
check("R637 checks: a campaign missing from the request blocks", mtamper(lambda t: t["operations"].pop(camp_ix[2])) == CH)
check("R637 checks: a renamed campaign blocks",
      mtamper(lambda t: t["operations"][camp_ix[0]]["campaign_operation"]["create"].update(name="X")) == CH)
check("R637 checks: a keyword moved to another campaign's ad group blocks",
      mtamper(lambda t: t["operations"][kw_ix[0]]["ad_group_criterion_operation"]["create"].update(
          ad_group=creates(mc, "ad_group_operation")[2]["resource_name"])) == CH)
check("R637 checks: an operation that belongs to no campaign blocks",
      mtamper(lambda t: t["operations"].append({"ad_group_criterion_operation": {"create": {
          "ad_group": "customers/1234567890/adGroups/-999", "status": "ENABLED", "keyword": {"text": "x", "match_type": "EXACT"}}}})) == CH)
check("R637 checks: a list created in the request and attached to two campaigns blocks",
      mtamper(lambda t: t["operations"].append({"campaign_shared_set_operation": {"create": {
          "campaign": creates(mc, "campaign_operation")[2]["resource_name"],
          "shared_set": creates(mc, "shared_set_operation")[0]["resource_name"]}}})) == CH)
b_list = creates(mc, "shared_set_operation")[1]["resource_name"]
def drop_b_list(t):
    t["operations"] = [o for o in t["operations"] if not (
        list(o.values())[0]["create"].get("resource_name") == b_list or list(o.values())[0]["create"].get("shared_set") == b_list)]
check("R637 checks: a campaign's negative list taken out of the request blocks (review R637-1a)", mtamper(drop_b_list) == CH)
def drop_one_neg(t):
    i = next(i for i, o in enumerate(t["operations"]) if "shared_criterion_operation" in o
             and o["shared_criterion_operation"]["create"]["shared_set"] == b_list)
    t["operations"].pop(i)
check("R637 checks: a negative taken out of a campaign's list blocks (review R637-1b)", mtamper(drop_one_neg) == CH)
def b_on_a_list(t):
    drop_b_list(t)
    t["operations"].append({"campaign_shared_set_operation": {"create": {
        "campaign": creates(mc, "campaign_operation")[1]["resource_name"], "shared_set": "customers/1234567890/sharedSets/777"}}})
check("R637 checks: a campaign moved onto another category's account list blocks (review R637-1c)",
      mtamper(b_on_a_list, **LISTS) == CH)
check("R637 checks: a negative written into a list already in the account blocks (review R637-1d)",
      mtamper(lambda t: t["operations"].append({"shared_criterion_operation": {"create": {
          "shared_set": "customers/1234567890/sharedSets/777", "keyword": {"text": "x", "match_type": "EXACT"}}}}), **LISTS) == CH)
def other_account(t):
    s2 = json.loads(json.dumps(t).replace("1234567890", "9999999999")); t.clear(); t.update(s2)
check("R637 checks: the request sent to another account blocks (review R637-2)", mtamper(other_account) == CH)
check("R637 checks: a request naming another account at the top blocks (review R637-2)",
      mtamper(lambda t: t.update(customer_id="9999999999")) == CH)
twice = copy.deepcopy(mc)
twice["operations"].append({"campaign_shared_set_operation": {"create": {
    "campaign": creates(mc, "campaign_operation")[2]["resource_name"], "shared_set": creates(mc, "shared_set_operation")[0]["resource_name"]}}})
reuse2 = copy.deepcopy(mc)
reuse2["operations"].append({"campaign_shared_set_operation": {"create": {
    "campaign": creates(mc, "campaign_operation")[2]["resource_name"], "shared_set": "customers/1234567890/sharedSets/5"}}})
reuse2["operations"].append({"campaign_shared_set_operation": {"create": {
    "campaign": creates(mc, "campaign_operation")[1]["resource_name"], "shared_set": "customers/1234567890/sharedSets/5"}}})
check("R637 parts: a list created in the request on two campaigns is refused; a list in the account on two is not",
      raises(lambda: push.campaign_parts(twice)) and len(push.campaign_parts(reuse2)) == 3)
pz = copy.deepcopy(three)
pz["geo"] = {"zip_radius": {"zips": [{"zip": "90012", "distance_mi": 0}]}}
bz = push.build_campaigns(pz, 6000, CID, budgets=[3000, 2000, 1000])
mz = push.merge_campaigns(bz)
check("R637 checks: ZIP codes waiting for Google ids block every campaign",
      bool(mz["pending_postal_codes"]) and len({x["where"].split(":")[0] for x in blocks(push.merged_findings(bz, mz))
                                                if x["code"] == "postal_ids_pending"}) == 3, blocks(push.merged_findings(bz, mz))[:3])
check("R637 checks: a request whose pending ZIP codes were cleared still blocks (review R637-3)",
      "request_changed" in {x["code"] for x in blocks(push.merged_findings(bz, dict(mz, pending_postal_codes=[])))})
def _bad_build(fn):
    b = copy.deepcopy(bc); fn(b); return b
check("R637 checks: a broken build blocks and never raises (review R637-4)",
      all(not raises(lambda b=b: push.merged_findings(b, mc), Exception) and blocks(push.merged_findings(b, mc)) for b in (
          {"campaigns": [1, 2]}, _bad_build(lambda b: b["campaigns"][0]["result"]["operations"].__setitem__(0, {"campaign_operation": {}})),
          _bad_build(lambda b: b["campaigns"][0]["result"]["operations"].__setitem__(0, {"a": {"create": {}}, "b": {"create": {}}})),
          _bad_build(lambda b: b["campaigns"][0]["result"]["summary"].pop("daily_budget")),
          _bad_build(lambda b: b["split"].__setitem__(0, None)))))
check("R637 merge: an unreadable budget or split is refused in plain words (review R637-5)",
      all(raises(lambda b=b: push.merge_campaigns(b)) for b in (
          _bad_build(lambda b: b["campaigns"][0]["result"]["summary"].pop("daily_budget")),
          _bad_build(lambda b: b["split"].__setitem__(0, None)), _bad_build(lambda b: b.__setitem__("plan", "x")))))
check("R637 checks: odd exceptions never reach a finding's words (review R637-6)",
      all("unhashable" not in x["message"] and "NoneType" not in x["message"]
          for b in ({"campaigns": [1, 2]}, _bad_build(lambda b: b["split"].__setitem__(0, None)))
          for x in push.merged_findings(b, mc)))
bud_t = copy.deepcopy(bc); bud_t["plan"] = _D(6001)
check("R637 checks: campaign budgets that no longer add up to the plan block",
      "budget_mismatch" in {x["code"] for x in blocks(push.merged_findings(bud_t, mc))})
_old_max = push.OPERATIONS_MAX
push.OPERATIONS_MAX = len(mops) - 1
check("R637 checks: the whole request over Google's operation limit blocks",
      "too_many_operations" in {x["code"] for x in blocks(push.merged_findings(bc, mc))})
push.OPERATIONS_MAX = _old_max
check("R637 checks: nothing readable never raises",
      all(not raises(lambda b=b, r=r: push.merged_findings(b, r), Exception) and blocks(push.merged_findings(b, r))
          for b, r in ((None, mc), ({}, mc), (bc, None), (bc, {}), (bc, {"operations": "x"}), (bc, {"operations": [1]}))))
other = copy.deepcopy(bc); other["campaigns"][1]["result"]["customer_id"] = "9999999999"
check("R637 merge: campaigns for two accounts, two bid strategies or a broken build are refused",
      raises(lambda: push.merge_campaigns(other)) and raises(lambda: push.merge_campaigns({}))
      and raises(lambda: push.merge_campaigns(dict(bc, campaigns=bc["campaigns"][:1])))
      and raises(lambda: push.merge_campaigns(dict(bc, split=bc["split"][:2]))))
bs = copy.deepcopy(bc); bs["campaigns"][2]["result"]["summary"]["bid_strategy"] = "MANUAL_CPC"
check("R637 merge: two bid strategies are refused", raises(lambda: push.merge_campaigns(bs)))
check("R637 merge: the merged request passes the build's allowed kinds and the dry run prints it",
      all(k in push.ALLOWED_OPERATIONS for o in mops for k in o)
      and push.dry_run_text(mc, push.merged_findings(bc, mc)).count("CREATE campaign  ") == 3)
mret, mrb = fake_send(mc)
check("R637 readback: the merged request read back as built passes", push.readback_findings(mc, mret, mrb) == [],
      push.readback_findings(mc, mret, mrb)[:3])
sp = push.sent_parts(mc, mret)
check("R637 sent: each campaign's own campaign, budget and ad group as Google named them",
      [s["campaign_name"] for s in sp] == ["A: $3,000 plan", "B: $2,000 plan", "C: $1,000 plan"]
      and [s["campaign"] for s in sp] == [mret[i] for i in camp_ix]
      and all(s["budget"] and len(s["ad_groups"]) == 1 for s in sp)
      and [s["monthly_budget"] for s in sp] == [3000, 2000, 1000], sp)
check("R637 sent: a short or broken answer is refused",
      raises(lambda: push.sent_parts(mc, mret[:-1])) and raises(lambda: push.sent_parts(mc, mret[:-1] + [""]))
      and raises(lambda: push.sent_parts(mc, None)))
check("R637 merge: the campaigns built are never changed by the merge",
      [x["name"] for x in creates(bc["campaigns"][1]["result"], "campaign_operation")] == ["B: $2,000 plan"]
      and creates(bc["campaigns"][1]["result"], "campaign_operation")[0]["resource_name"].endswith("/-2"))

# Round 756 (the owner's decision Nov 10 2026, item 5): Spanish as the language
# target with the English keywords and ads is said as a warning check, never a block.
def _lang(findings):
    return [x for x in findings if x["code"] == push.ENGLISH_COPY_CODE]
check("R756 English: no language warning", push.english_copy_target(pkg) == "" and push.language_findings(pkg) == []
      and _lang(findings) == [])
es = copy.deepcopy(pkg); es["estimate"]["language"] = "Spanish"
es_r = push.build_operations(es, 5000, CID)
es_f = push.preflight(es, es_r)
check("R756 Spanish target, English copy: one warning, where language, never a block",
      [(x["level"], x["where"]) for x in _lang(es_f)] == [("warn", "language")]
      and len(blocks(es_f)) == len(blocks(findings)), _lang(es_f))
check("R756 the warning says English keywords and ads and names Spanish as the target only",
      "keywords and ads are in English" in _lang(es_f)[0]["message"]
      and "Only the language target is Spanish" in _lang(es_f)[0]["message"], _lang(es_f)[0]["message"])
check("R756 the build is unchanged by the warning: still the Spanish language target and the same keywords",
      [o["campaign_criterion_operation"]["create"]["language"]["language_constant"] for o in es_r["operations"]
       if "campaign_criterion_operation" in o and "language" in o["campaign_criterion_operation"]["create"]]
      == ["languageConstants/1003"]
      and len(creates(es_r, "ad_group_criterion_operation")) == 26)
check("R756 every spelling push accepts for Spanish gives the warning",
      all(push.english_copy_target(dict(pkg, estimate=dict(pkg["estimate"], language=v))) == "Spanish"
          for v in ("Spanish", "spanish", " ES ", "es")))
for v, want in (("Spanish", ""), ("es", ""), ("English", "Spanish"), ("", "Spanish"), (None, "Spanish"),
                ("Klingon", "Spanish"), (7, "Spanish")):
    got = push.english_copy_target(dict(es, estimate=dict(es["estimate"], copy_language=v)))
    check(f"R756 copy_language {v!r}: {'no warning' if not want else 'the warning stays'}", got == want, got)
check("R756 English target never warns, whatever the copy language says",
      push.english_copy_target(dict(pkg, estimate=dict(pkg["estimate"], copy_language="Spanish"))) == "")
check("R756 never raises: no estimate, an unknown language, a broken package",
      all(not raises(lambda p=p: push.english_copy_note(p), Exception) and push.english_copy_note(p) == ""
          and push.language_findings(p) == []
          for p in (None, {}, [], {"estimate": None}, {"estimate": "x"}, {"estimate": {}},
                    {"estimate": {"language": "Klingon"}}, {"estimate": {"language": ["Spanish"]}})))
check("R756 the short sentence for a screen or the print",
      push.english_copy_note(es, short=True) == "Spanish is the language target only. The keywords and ads are in English."
      and push.english_copy_note(pkg, short=True) == "")
check("R756 the dry run prints the warning and still exits clean of blocks",
      push.ENGLISH_COPY_NOTE.format(language="Spanish") in push.dry_run_text(es_r, es_f)
      and "0 blocking, 1 warnings" in push.dry_run_text(es_r, es_f), push.dry_run_text(es_r, es_f)[-400:])
_names = dict(push.LANGUAGE_NAMES); push.LANGUAGE_NAMES.pop(1003)
check("R756 a language with no name in LANGUAGE_NAMES still warns, under the estimate's own word",
      push.english_copy_target(dict(pkg, estimate=dict(pkg["estimate"], language=" es "))) == "Es"
      and len(push.language_findings(es)) == 1)
push.LANGUAGE_NAMES.update(_names)
check("R756 every language push knows has a name", set(push.LANGUAGES.values()) == set(push.LANGUAGE_NAMES))
es3 = copy.deepcopy(three); es3["estimate"]["language"] = "Spanish"
es3_f = push.campaigns_findings(push.build_campaigns(es3, 6000, CID, budgets=[3000, 2000, 1000]))
check("R756 one campaign per category: the warning is said once for the build, not once a campaign",
      [(x["level"], x["where"]) for x in _lang(es3_f)] == [("warn", "language")] and not blocks(es3_f), es3_f)
check("R756 one campaign per category in English: no warning",
      _lang(push.campaigns_findings(push.build_campaigns(three, 6000, CID, budgets=[3000, 2000, 1000]))) == [])
for _t in (push.ENGLISH_COPY_NOTE, push.ENGLISH_COPY_SHORT):
    check("R756 wording: no long dash, no hyphenated compound, sentence case",
          "\u2014" not in _t and "\u2013" not in _t and "-" not in _t and _t[0] in "T{" and "the API" not in _t, _t)

# Round 757: budget_status, where typed budgets stand against the plan (for a screen; never raises on a typed value)
bs0 = push.budget_status(6000, 3, [])
check("R757 status: nothing typed: all missing, the whole plan left, not ready",
      bs0["missing"] == [0, 1, 2] and bs0["left"] == _D(6000) and bs0["assigned"] == 0 and not bs0["ready"]
      and bs0["errors"] == {} and bs0["cents"] == [None] * 3, bs0)
bs1 = push.budget_status(6000, 3, ["3,000", " $2000 ", ""])
check("R757 status: two typed, one empty: what is left is said, not ready",
      bs1["missing"] == [2] and bs1["left"] == _D(1000) and bs1["assigned"] == _D(5000) and not bs1["ready"]
      and bs1["cents"] == [300000, 200000, None], bs1)
bs2 = push.budget_status("6000", 3, ["3000", "2000.50", "999.50"])
check("R757 status: all typed and exactly the plan: ready, to the cent",
      bs2["ready"] and bs2["left"] == 0 and bs2["missing"] == [] and bs2["errors"] == {}, bs2)
bs3 = push.budget_status(6000, 3, [3000, 2000, 1500])
check("R757 status: over the plan: left is negative, not ready", bs3["left"] == _D(-500) and not bs3["ready"], bs3)
check("R757 status: one cent short is not ready (never a silent rounding)",
      not push.budget_status(6000, 3, [3000, 2000, "999.99"])["ready"]
      and push.budget_status(6000, 3, [3000, 2000, "999.99"])["left"] == _D("0.01"))
bs4 = push.budget_status(6000, 5, ["abc", "0", "-5", "10.001", True, "ignored"][:5])
check("R757 status: an unusable amount is a message for its own field, never an exception, and never counted",
      set(bs4["errors"]) == {0, 1, 2, 3, 4} and "above zero" in bs4["errors"][1] and "above zero" in bs4["errors"][2]
      and "dollars" in bs4["errors"][0] and "dollars" in bs4["errors"][3] and bs4["assigned"] == 0 and not bs4["ready"]
      and bs4["missing"] == [], bs4)
check("R757 status: odd values never raise: nan, inf, huge, a comma muddle, a list, not a list at all",
      all(not raises(lambda b=b: push.budget_status(6000, 3, b), Exception) and not push.budget_status(6000, 3, b)["ready"]
          for b in (["nan", "inf", "1e999999"], ["1,2,3", "1,00", "2,0000"], [[1], {}, 2.5], None, "3000", 7)))
check("R757 status: a long list is cut and a short one padded to the campaigns there are",
      push.budget_status(6000, 2, [3000, 3000, 9999])["ready"] and push.budget_status(6000, 3, [3000, 3000])["missing"] == [2])
check("R757 status: a plan or a count that cannot be read raises in plain words",
      all(raises(lambda a=a: push.budget_status(*a)) for a in ((0, 2, []), ("x", 2, []), (6000, 0, []), (6000, True, []),
                                                               (6000, "2", []), ("1e40", 2, []))))
check("R757 status: ready means split_budget takes the same amounts",
      [p["budget"] for p in push.split_budget(three, 6000, gs3, budgets=[_D(c) / 100 for c in bs2["cents"]])]
      == [_D(3000), _D("2000.50"), _D("999.50")])
check("R757 status: only plain amounts are amounts: a space or a sign inside, an exponent, an underscore are field errors",
      set(push.budget_status(6000, 5, ["1 500", "15$00", "1e3", "1_000", "$ 1,500"])["errors"]) == {0, 1, 2, 3}
      and push.budget_status(6000, 5, ["1 500", "15$00", "1e3", "1_000", "$ 1,500"])["cents"][4] == 150000)
check("R757 split: one cent over or under the plan is refused (review R757)",
      raises(lambda: push.split_budget(three, 6000, gs3, budgets=[3000, 2000, "999.99"]))
      and raises(lambda: push.split_budget(three, 6000, gs3, budgets=[3000, 2000, "1000.01"]))
      and not raises(lambda: push.split_budget(three, 6000, gs3, budgets=[3000, 2000, "1000.00"])))
check("R757 status: a field error alone keeps it from ready even when the readable amounts are the plan",
      not push.budget_status(6000, 3, [3000, 3000, "abc"])["ready"] and push.budget_status(6000, 3, [3000, 3000, "abc"])["left"] == 0)
check("R757 status: one campaign carries the plan", push.budget_status(5000, 1, [5000])["ready"])

# Round 792 (the owner's decisions of Nov 14 2026, item 3): print and the push read the Spanish set.
# push.with_copy builds a new package from one Spanish library category per chosen category.
ES_RSA = {"headlines": ["Concesionario Ford", "Ford nuevos y usados", "Visite hoy"],
          "descriptions": ["Encuentre su Ford en Los Angeles.", "Precios claros y ofertas cada mes."]}
ESX = {"id": pkg["category"]["id"], "name": "Concesionarios Ford", "positives": ["[concesionario ford]", '"ford usados"'],
       "negatives": ["repuestos", "[gratis]"], "rsa": ES_RSA}
_before = copy.deepcopy(pkg); _esx0 = copy.deepcopy(ESX)
w1 = push.with_copy(pkg, [ESX], "Spanish")
check("R792 one category: the Spanish keywords, negatives and ad replace the English ones",
      w1["category"]["positives"] == ESX["positives"] and w1["category"]["negatives"] == ESX["negatives"]
      and w1["category"]["rsa"] == ES_RSA, w1["category"].get("positives"))
check("R792 one category: id, name and path stay the English category's",
      all(w1["category"][k] == pkg["category"][k] for k in ("id", "name", "path")))
check("R792 copy_language is Spanish, so the English copy warning goes by itself",
      w1["estimate"]["copy_language"] == "Spanish" and push.english_copy_target(dict(w1, estimate=dict(w1["estimate"], language="Spanish"))) == ""
      and push.language_findings(dict(w1, estimate=dict(w1["estimate"], language="Spanish"))) == [])
check("R792 the forecast, tiers and area are the same objects' values; the package given is never changed",
      w1["forecast_points"] == pkg["forecast_points"] and w1["tiers"] == pkg["tiers"] and w1["geo"] == pkg["geo"]
      and pkg == _before and ESX == _esx0)
check("R792 the ad is a copy, so a later change to the package never reaches the library's own lists",
      w1["category"]["rsa"] is not ESX["rsa"] and w1["category"]["rsa"]["headlines"] is not ES_RSA["headlines"])
_sp = dict(w1, estimate=dict(w1["estimate"], language="Spanish"))
_r1 = push.build_operations(_sp, 5000, CID)
_kw1 = [op["ad_group_criterion_operation"]["create"]["keyword"]["text"] for op in _r1["operations"]
        if "ad_group_criterion_operation" in op and "keyword" in op["ad_group_criterion_operation"]["create"]]
_hl1 = [h["text"] for op in _r1["operations"] if "ad_group_ad_operation" in op
        for h in op["ad_group_ad_operation"]["create"]["ad"]["responsive_search_ad"]["headlines"]]
check("R792 the push builds the Spanish keywords and headlines with the Spanish language target",
      _kw1 == ["concesionario ford", "ford usados"] and _hl1[:3] == ES_RSA["headlines"]
      and any(op.get("campaign_criterion_operation", {}).get("create", {}).get("language", {}).get("language_constant")
              == "languageConstants/1003" for op in _r1["operations"]), (_kw1, _hl1))
_eng = dict(pkg, estimate=dict(pkg["estimate"], language="Spanish"))
_b_en = {x["code"] for x in push.preflight(_eng, push.build_operations(_eng, 5000, CID)) if x["level"] == "block"}
_b_es = {x["code"] for x in push.preflight(_sp, _r1) if x["level"] == "block"}
_w_es = {x["code"] for x in push.preflight(_sp, _r1)}
check("R792 the Spanish build adds no blocking check and drops the English copy warning",
      _b_es <= _b_en and push.ENGLISH_COPY_CODE not in _w_es, (_b_en, _b_es))
check("R792 one category stored as a list of one keeps a list of one, in Spanish",
      push.with_copy(dict(pkg, category=dict(pkg["category"], groups=[pkg["category"]])), [ESX], "es")["category"]["groups"][0]["positives"]
      == ESX["positives"])
_cu = dict(pkg, category=dict(pkg["category"], positives=pkg["category"]["positives"] + ["[ford mustang 2026]", "[concesionario ford]"]),
           custom_keywords=["[ford mustang 2026]", "[concesionario ford]"])
check("R792 keywords staff added are kept as typed, after the Spanish ones, each once",
      push.with_copy(_cu, [ESX], "Spanish")["category"]["positives"] == ["[concesionario ford]", '"ford usados"', "[ford mustang 2026]"],
      push.with_copy(_cu, [ESX], "Spanish")["category"]["positives"])
ESA = {"id": 1, "name": "A es", "positives": ["[ford es]", '"concesionario ford"'], "negatives": ["repuestos", '"concesionario ford"'], "rsa": ES_RSA}
ESB = {"id": 2, "name": "B es", "positives": ["[ford usado]", "[ford es]"], "negatives": ["[concesionario ford]", "arriendo"], "rsa": ES_RSA}
ESC = {"id": 3, "name": "C es", "positives": ["[ford c es]"], "negatives": [], "rsa": ES_RSA}
w3 = push.with_copy(three, [ESA, ESB, ESC], "Spanish")
g3 = push.ad_groups(w3)
check("R792 three categories: one ad group each, the English names, the Spanish keywords",
      [g["name"] for g in g3] == ["A", "B", "C"] and g3[0]["positives"][0] == "[ford es]" and g3[1]["positives"] == ["[ford usado]"]
      and g3[2]["positives"] == ["[ford c es]"], [(g["name"], g["positives"]) for g in g3])
check("R792 three categories: the merged set and the dropped negatives are worked out again in Spanish",
      w3["category"]["positives"] == ["[ford es]", '"concesionario ford"', "[ford usado]", "[ford c es]"]
      and [d["negative"] for d in w3["negatives_dropped"]] == ["[concesionario ford]"] and "[concesionario ford]" not in w3["category"]["negatives"],
      (w3["category"]["positives"], w3.get("negatives_dropped")))
_w3s = dict(w3, estimate=dict(w3["estimate"], language="Spanish"))
_bc = push.build_campaigns(_w3s, 6000, CID, budgets=[3000, 2000, 1000])
_cf = push.campaigns_findings(_bc)
check("R792 one campaign per category builds from the Spanish groups with no English copy warning and no split block",
      len(_bc["campaigns"]) == 3 and not [x for x in _cf if x["code"] in (push.ENGLISH_COPY_CODE, "groups_not_split", "campaigns_missing")],
      [x["code"] for x in _cf])
check("R792 refused: English, an unknown language, a count that does not match",
      raises(lambda: push.with_copy(pkg, [ESX], "English")) and raises(lambda: push.with_copy(pkg, [ESX], "Klingon"))
      and raises(lambda: push.with_copy(pkg, [ESX, ESX], "Spanish")) and raises(lambda: push.with_copy(three, [ESA], "Spanish"))
      and raises(lambda: push.with_copy(pkg, ESX, "Spanish")))
check("R792 refused: a category with no Spanish keywords, no headlines or no descriptions, or not a category",
      raises(lambda: push.with_copy(pkg, [dict(ESX, positives=[])], "Spanish"))
      and raises(lambda: push.with_copy(pkg, [dict(ESX, rsa={"headlines": [], "descriptions": ["x"]})], "Spanish"))
      and raises(lambda: push.with_copy(pkg, [dict(ESX, rsa={"headlines": ["x"], "descriptions": []})], "Spanish"))
      and raises(lambda: push.with_copy(pkg, [None], "Spanish")) and raises(lambda: push.with_copy(three, [ESA, ESB, "x"], "Spanish")))
try:
    push.with_copy(dict(pkg, estimate_edits={"keywords_removed": ["[ford]"]}), [ESX], "Spanish")
    _em = ""
except ValueError as exc:
    _em = str(exc)
check("R792 refused: an estimate with keyword or ad edits (made on the English set), in plain words", _em == push.COPY_EDITS_REFUSED, _em)
check("R792 refused: no package or no category", raises(lambda: push.with_copy(None, [ESX], "Spanish"))
      and raises(lambda: push.with_copy({"estimate": {}}, [ESX], "Spanish")))
check("R792 the refusal sentence keeps the house style (no dash, no hyphen)",
      "\u2014" not in push.COPY_EDITS_REFUSED and "-" not in push.COPY_EDITS_REFUSED)

check("R792 copy_missing: the shared rule for the screen and with_copy",
      not push.copy_missing(pkg["category"], ESX) and push.copy_missing(pkg["category"], None)
      and push.copy_missing(pkg["category"], dict(ESX, positives=[" "])) and push.copy_missing(pkg["category"], dict(ESX, rsa={}))
      and push.copy_missing(pkg["category"], dict(ESX, rsa={"h": ["a"], "d": []}))
      and not push.copy_missing({"positives": ["x"]}, dict(ESX, rsa={})))
check("R792 review B3: a path from a keyword with accents keeps whole words; ASCII paths are unchanged",
      push._paths("Vehículos eléctricos", "carro eléctrico hyundai") == ("Vehículos", "CarroEléctrico")
      and push._paths("Ford Dealers", "[ford showroom]") == ("FordDealers", "Showroom")
      and push._alnum_words("a_b c-d") == ["a", "b", "c", "d"], (push._paths("Vehículos eléctricos", "carro eléctrico hyundai"),
                                                              push._paths("Ford Dealers", "[ford showroom]")))

# Round 793 (campaign management survey, round 7 part 1): the build document, estimator side.
def _doc_ops(d):
    n = 0
    for c in d["campaigns"]:
        lo = c["locations"]
        n += 2 + len(lo["ids"]) + len(lo["excluded_ids"]) + (1 if lo["radius"] else 0) + 1 + len(c["negatives"]["keywords"])
        for sl in c["negatives"]["shared_lists"]:
            n += 2 + len(sl["keywords"])
        for g in c["ad_groups"]:
            n += 1 + len(g["keywords"]) + len(g["ads"])
    return n
r793 = push.build_operations(pkg, 5000, CID)
d793 = push.build_document(r793, pkg, {"estimate_id": "est_1", "version": 2, "approved_by": "a@b.c", "approved_at": "2026-11-14T10:00:00Z"})
c793 = d793["campaigns"][0]
check("R793 one campaign: every operation is in the document, once", _doc_ops(d793) == len(r793["operations"]),
      (_doc_ops(d793), len(r793["operations"])))
k793 = r793["summary"]["counts"]
check("R793 one campaign: the counts match the build's own",
      len(d793["campaigns"]) == k793["campaigns"] and sum(len(g["keywords"]) for g in c793["ad_groups"]) == k793["keywords"]
      and sum(len(sl["keywords"]) for sl in c793["negatives"]["shared_lists"]) == k793["shared_negatives"]
      and sum(len(g["ads"]) for g in c793["ad_groups"]) == k793["rsas"] and len(c793["ad_groups"]) == k793["ad_groups"])
check("R793 the fields read from the operations: name, paused, budget, bidding, radius, language, account, source",
      c793["status"] == "PAUSED" and c793["budget"] == {"daily_micros": 164470000, "monthly": "5000"}
      and c793["bidding"] == {"strategy": "MAXIMIZE_CLICKS"} and c793["locations"]["radius"]["units"] == "MILES"
      and c793["networks"] == "GOOGLE_SEARCH" and c793["locations"]["mode"] == "PRESENCE"
      and d793["language"] == {"target": "en", "copy": "en"} and d793["account"]["customer_id"] == "1234567890"
      and d793["source"]["estimate_id"] == "est_1" and d793["source"]["version"] == 2, (c793["budget"], d793["language"]))
check("R793 the ad as sent: headlines, descriptions, paths, final address",
      (lambda ad, op: ad["headlines"] == [h["text"] for h in op["responsive_search_ad"]["headlines"]]
       and ad["final_url"] == op["final_urls"][0] and ad["path1"] == op["responsive_search_ad"].get("path1", ""))(
          c793["ad_groups"][0]["ads"][0],
          next(o["ad_group_ad_operation"]["create"]["ad"] for o in r793["operations"] if "ad_group_ad_operation" in o)))
check("R793 the fixture's document is ready: no finding", push.document_findings(d793) == [], push.document_findings(d793))
check("R793 the document is plain data (round trips through JSON unchanged)", json.loads(json.dumps(d793)) == d793)
_m793 = push.build_operations(pkg, 5000, CID, cpc_bid="2.50", bid_strategy="MANUAL_CPC")
_md = push.build_document(_m793, pkg)
check("R793 manual bidding carries its bid on the campaign and the ad group",
      _md["campaigns"][0]["bidding"] == {"strategy": "MANUAL_CPC", "cpc_bid_micros": 2500000}
      and _md["campaigns"][0]["ad_groups"][0]["cpc_bid_micros"] == 2500000 and push.document_findings(_md) == [],
      _md["campaigns"][0]["bidding"])
_bc793 = push.build_campaigns(three, 6000, CID, budgets=[3000, 2000, 1000])
_mc793 = push.merge_campaigns(_bc793)
_d3 = push.build_document(_mc793, three)
check("R793 one campaign per category: one campaign each, in order, monthly from each row, every operation once",
      [c["ad_groups"][0]["name"] for c in _d3["campaigns"]] == ["A", "B", "C"]
      and [c["budget"]["monthly"] for c in _d3["campaigns"]] == ["3000", "2000", "1000"]
      and _doc_ops(_d3) == len(_mc793["operations"]), [c["budget"] for c in _d3["campaigns"]])
_es793 = dict(w1, estimate=dict(w1["estimate"], language="Spanish"))
_esd = push.build_document(push.build_operations(_es793, 5000, CID), _es793)
_end = push.build_document(push.build_operations(_eng, 5000, CID), _eng)
check("R793 Spanish built from the Spanish set says es and es; English copy under a Spanish target warns once, never blocks",
      _esd["language"] == {"target": "es", "copy": "es"} and push.document_findings(_esd) == []
      and _end["language"] == {"target": "es", "copy": "en"}
      and [(x["level"], x["code"]) for x in push.document_findings(_end)] == [("warn", push.ENGLISH_COPY_CODE)])

def _dmut(fn):
    d = copy.deepcopy(d793)
    fn(d)
    return {x["code"] for x in push.document_findings(d) if x["level"] == "block"}
_g0 = lambda d: d["campaigns"][0]["ad_groups"][0]
_ad0 = lambda d: _g0(d)["ads"][0]
_cases = [
    ("an unknown top field", lambda d: d.update(extra=1), "doc_unknown_field"),
    ("an unknown ad field", lambda d: _ad0(d).update(tracking={}), "doc_unknown_field"),
    ("the wrong schema", lambda d: d.update(version=2), "doc_schema"),
    ("a bad account", lambda d: d["account"].update(customer_id="123"), "doc_customer_id"),
    ("another platform", lambda d: d["account"].update(platform="meta"), "doc_platform"),
    ("a bad language", lambda d: d["language"].update(target="fr"), "doc_language"),
    ("no campaigns", lambda d: d.update(campaigns=[]), "doc_campaigns"),
    ("eleven campaigns", lambda d: d.update(campaigns=[copy.deepcopy(d["campaigns"][0]) for _ in range(11)]), "doc_campaigns"),
    ("two campaigns with one name", lambda d: d["campaigns"].append(copy.deepcopy(d["campaigns"][0])), "doc_duplicate_name"),
    ("a name over the name limit", lambda d: d["campaigns"][0].update(name="x" * (push.DOCUMENT_NAME_MAX + 1)), "doc_name"),
    ("a monthly budget that is not daily times 30.4", lambda d: d["campaigns"][0]["budget"].update(monthly="6000"), "budget_mismatch"),
    ("no monthly budget", lambda d: d["campaigns"][0]["budget"].update(monthly=None), "doc_budget_monthly"),
    ("a monthly budget of zero", lambda d: d["campaigns"][0]["budget"].update(monthly="0"), "doc_budget_monthly"),
    ("a ZIP still waiting for its Google id", lambda d: d["campaigns"][0]["locations"].update(pending_postal_codes=["90001"]), "postal_ids_pending"),
    ("a keyword with a backtick", lambda d: _g0(d)["keywords"].append({"text": "ford`s", "match": "BROAD"}), "doc_keyword_chars"),
    ("not paused", lambda d: d["campaigns"][0].update(status="ENABLED"), "doc_not_paused"),
    ("another network", lambda d: d["campaigns"][0].update(networks="OTHER"), "doc_networks"),
    ("a zero budget", lambda d: d["campaigns"][0]["budget"].update(daily_micros=0), "doc_budget"),
    ("a budget not in cents", lambda d: d["campaigns"][0]["budget"].update(daily_micros=164470001), "doc_budget"),
    ("an unknown bidding", lambda d: d["campaigns"][0]["bidding"].update(strategy="TARGET_CPA"), "doc_bidding"),
    ("manual with no bid", lambda d: d["campaigns"][0]["bidding"].update(strategy="MANUAL_CPC"), "manual_cpc_without_bid"),
    ("a bid over the ceiling", lambda d: _g0(d).update(cpc_bid_micros=10**12), "doc_cpc_bid"),
    ("a place targeted and excluded", lambda d: d["campaigns"][0]["locations"].update(ids=["1013962"], excluded_ids=["1013962"]), "doc_location_both"),
    ("a location id 0", lambda d: d["campaigns"][0]["locations"].update(ids=["0"]), "doc_location_ids"),
    ("a radius of 600 miles", lambda d: d["campaigns"][0]["locations"]["radius"].update(radius=600), "radius_out_of_range"),
    ("a center off the map", lambda d: d["campaigns"][0]["locations"]["radius"].update(latitude_micro=91_000_000), "doc_radius_center"),
    ("no place at all", lambda d: d["campaigns"][0]["locations"].update(radius=None), "doc_no_location"),
    ("another location mode", lambda d: d["campaigns"][0]["locations"].update(mode="PRESENCE_OR_INTEREST"), "doc_location_mode"),
    ("a list over 5,000", lambda d: d["campaigns"][0]["negatives"]["shared_lists"][0].update(keywords=[{"text": "x", "match": "EXACT"}] * 5001), "shared_list_too_large"),
    ("no ad groups", lambda d: d["campaigns"][0].update(ad_groups=[]), "doc_ad_groups"),
    ("two ad groups with one name", lambda d: d["campaigns"][0]["ad_groups"].append(copy.deepcopy(_g0(d))), "doc_duplicate_name"),
    ("no keywords", lambda d: _g0(d).update(keywords=[]), "doc_keywords"),
    ("a keyword of 11 words", lambda d: _g0(d)["keywords"].append({"text": " ".join(["a"] * 11), "match": "BROAD"}), "doc_keyword_words"),
    ("a keyword of 81 characters", lambda d: _g0(d)["keywords"].append({"text": "a" * 81, "match": "BROAD"}), "doc_keyword_text"),
    ("a keyword with a refused character", lambda d: _g0(d)["keywords"].append({"text": "ford!", "match": "BROAD"}), "doc_keyword_chars"),
    ("a bad match type", lambda d: _g0(d)["keywords"][0].update(match="BROAD_MATCH_MODIFIER"), "doc_match_type"),
    # Round 1047: three RSAs per ad group, so a fourth ad is over the limit and no ad at all is under it
    ("four ads", lambda d: _g0(d)["ads"].append(copy.deepcopy(_ad0(d))), "doc_ads"),
    ("no ads", lambda d: _g0(d).update(ads=[]), "doc_ads"),
    ("two ads the same, case blind", lambda d: _g0(d)["ads"].__setitem__(1, dict(_ad0(d), headlines=[h.upper() for h in _ad0(d)["headlines"]])), "doc_duplicate_ad"),
    ("16 headlines", lambda d: _ad0(d).update(headlines=[f"Headline {i}" for i in range(16)]), "doc_headlines"),
    ("a headline of 31 characters", lambda d: _ad0(d)["headlines"].__setitem__(0, "x" * 31), "doc_headline"),
    ("a repeated headline", lambda d: _ad0(d)["headlines"].__setitem__(1, _ad0(d)["headlines"][0]), "doc_duplicate_headline"),
    ("one description", lambda d: _ad0(d).update(descriptions=["Only one"]), "doc_descriptions"),
    ("a description of 91 characters", lambda d: _ad0(d)["descriptions"].__setitem__(0, "x" * 91), "doc_description"),
    ("a path of 16 characters", lambda d: _ad0(d).update(path1="x" * 16), "path_too_long"),
    ("a second path with no first", lambda d: _ad0(d).update(path1="", path2="Ford"), "path2_without_path1"),
    ("not a web address", lambda d: _ad0(d).update(final_url="ftp://www.ford.com"), "doc_final_url"),
    ("a source version of 0", lambda d: d["source"].update(version=0), "doc_source_version"),
]
_missed = [label for label, fn, code in _cases if code not in _dmut(fn)]
check(f"R793 every limit and refusal is caught by its own code ({len(_cases)} mutations)", not _missed, _missed)
check("R793 document_findings never raises on junk and blocks it",
      all(push.document_findings(j) and push.document_findings(j)[0]["level"] == "block"
          for j in (None, [], "x", {}, {"schema": "build_document", "version": 1, "campaigns": "x"}, {1: 2},
                    dict(copy.deepcopy(d793), campaigns=[None]))))
check("R793 build_document refuses what it cannot read, in plain words",
      raises(lambda: push.build_document(None, pkg)) and raises(lambda: push.build_document({"operations": "x"}, pkg))
      and raises(lambda: push.build_document(r793, None))
      and raises(lambda: push.build_document({"customer_id": CID, "operations": [{"mystery_operation": {"create": {}}}]}, pkg))
      and raises(lambda: push.build_document({"customer_id": "12", "operations": []}, pkg))
      and raises(lambda: push.build_document({"customer_id": CID, "operations": [
          {"ad_group_operation": {"create": {"campaign": "customers/1/campaigns/-9", "name": "x"}}}]}, pkg)))

def _opmut(fn):
    r = copy.deepcopy(r793)
    fn(r["operations"])
    return raises(lambda: push.build_document(r, pkg))
_kwi = next(i for i, o in enumerate(r793["operations"]) if "ad_group_criterion_operation" in o)
_agi = next(i for i, o in enumerate(r793["operations"]) if "ad_group_operation" in o)
_adi = next(i for i, o in enumerate(r793["operations"]) if "ad_group_ad_operation" in o)
check("R793 review: build_document refuses what it would misread: a negative ad group keyword, a keyword not enabled, "
      "an ad group or ad not paused, a keyword of the wrong shape, a budget of the wrong shape",
      _opmut(lambda o: o[_kwi]["ad_group_criterion_operation"]["create"].update(negative=True))
      and _opmut(lambda o: o[_kwi]["ad_group_criterion_operation"]["create"].update(status="PAUSED"))
      and _opmut(lambda o: o[_agi]["ad_group_operation"]["create"].update(status="ENABLED"))
      and _opmut(lambda o: o[_adi]["ad_group_ad_operation"]["create"].update(status="ENABLED"))
      and _opmut(lambda o: o[_kwi]["ad_group_criterion_operation"]["create"].update(keyword=None))
      and _opmut(lambda o: o[0]["campaign_budget_operation"]["create"].update(amount_micros=[1])))
_pz = dict(r793, pending_postal_codes=["90001"])
check("R793 review B1: a ZIP still waiting for its Google id is carried and blocks, as preflight does",
      push.build_document(_pz, pkg)["campaigns"][0]["locations"]["pending_postal_codes"] == ["90001"]
      and "postal_ids_pending" in {x["code"] for x in push.document_findings(push.build_document(_pz, pkg))})
_two = copy.deepcopy(d793); _two["campaigns"].append(copy.deepcopy(_two["campaigns"][0])); _two["campaigns"][1]["name"] = "Other"
_two["campaigns"][0]["locations"]["radius"]["units"] = ["MILES"]; _two["campaigns"][1]["status"] = "ENABLED"
check("R793 review: one campaign that cannot be checked never hides the next campaign's findings",
      {"doc_unreadable", "doc_not_paused"} <= {x["code"] for x in push.document_findings(_two)},
      [x["code"] for x in push.document_findings(_two)])
_r793_before = copy.deepcopy(r793); push.build_document(r793, pkg)
check("R793 build_document never changes the build it reads", r793 == _r793_before)
check("R793 the finding messages keep the house style (no dash, no hyphenated word)",
      not [x["message"] for label, fn, code in _cases for x in push.document_findings((lambda d: (fn(d), d)[1])(copy.deepcopy(d793)))
           if "\u2014" in x["message"] or __import__("re").search(r"[A-Za-z]-[A-Za-z]", x["message"])])

def _dwarn(fn):
    d = copy.deepcopy(d793)
    fn(d)
    return [(x["level"], x["code"]) for x in push.document_findings(d)]
check("R793 recheck: what preflight passes never blocks the document: http and HTTPS addresses, 600 campaign negatives, "
      "1,100 keywords warn only; a monthly plan above the default cap is the estimate's own business",
      _dwarn(lambda d: _ad0(d).update(final_url="http://www.ford.com")) == [("warn", "doc_final_url_http")]
      and _dwarn(lambda d: _ad0(d).update(final_url="HTTPS://WWW.FORD.COM")) == []
      and _dwarn(lambda d: d["campaigns"][0]["negatives"].update(keywords=[{"text": f"n{i}", "match": "EXACT"} for i in range(600)]))
      == [("warn", "doc_campaign_negatives")]
      and _dwarn(lambda d: _g0(d).update(keywords=[{"text": f"k{i}", "match": "EXACT"} for i in range(1100)])) == [("warn", "doc_keywords")]
      and _dwarn(lambda d: d["campaigns"][0]["budget"].update(daily_micros=1973680000, monthly="60000")) == [])
check("R793 recheck: headlines compare as preflight does (lower case), so Strasse and Straße are two headlines",
      _dwarn(lambda d: _ad0(d)["headlines"][:2].__class__ and _ad0(d).update(headlines=["Straße Ford", "STRASSE FORD"] + _ad0(d)["headlines"][2:])) == [])


# Round 1047 (the owner, Dec 9 2026: three RSAs per ad group): ad 1 the library ad, ads 2 and 3 its variants
# (variants.rsa_variants), consecutive creates sharing the final URL, the paths and the paused status, in both
# builds; the counts, the build document, preflight and the per group match all see every ad.
def _ad_runs(res):
    """[(ad group name, [ad creates])] in build order, and whether each group's ads are consecutive."""
    out, cur, ok, last = [], None, True, None
    for op in res["operations"]:
        (k, b), = op.items()
        c = b["create"]
        if k == "ad_group_operation":
            cur = (c["name"], c["resource_name"], [])
            out.append(cur)
        elif k == "ad_group_ad_operation":
            if cur is None or c["ad_group"] != cur[1] or (cur[2] and last != "ad_group_ad_operation"):
                ok = False
            cur[2].append(c)
        last = k
    return [(n, ads) for n, _rn, ads in out], ok
def _texts(a):
    r = a["ad"]["responsive_search_ad"]
    return [h["text"] for h in r["headlines"]], [d["text"] for d in r["descriptions"]]
r47 = push.build_operations(pkg, 5000, CID)
runs47, consec47 = _ad_runs(r47)
ads47 = runs47[0][1]
check("R1047 the Ford build has 3 RSAs in its one ad group, counted as 3", len(runs47) == 1 and len(ads47) == 3
      and r47["summary"]["counts"]["rsas"] == 3, r47["summary"]["counts"])
check("R1047 the ads are consecutive creates at the end of their ad group", consec47
      and [next(iter(op)) for op in r47["operations"]][-3:] == ["ad_group_ad_operation"] * 3)
check("R1047 all ads share the final URL, both paths and PAUSED",
      len({(json.dumps(a["ad"]["final_urls"]), a["ad"]["responsive_search_ad"]["path1"],
            a["ad"]["responsive_search_ad"]["path2"], a["status"]) for a in ads47}) == 1 and ads47[0]["status"] == "PAUSED")
check("R1047 ad 1 is the library ad unchanged", _texts(ads47[0]) == (cat["rsa"]["headlines"], cat["rsa"]["descriptions"]))
_keys47 = [(frozenset(h.lower() for h in hs), frozenset(d.lower() for d in ds)) for hs, ds in map(_texts, ads47)]
check("R1047 ads 2 and 3 differ from ad 1 and from each other", len(set(_keys47)) == 3)
check("R1047 the ads are exactly variants.rsa_variants of the library ad and the group's keywords",
      [_texts(a) for a in ads47] == [tuple(x) for x in push.variants.rsa_variants(
          cat["rsa"]["headlines"], cat["rsa"]["descriptions"], keywords=cat["positives"], language="en")]
      and [_texts(a) for a in ads47] == [tuple(x) for x in push.group_ads(cat, "en")])
check("R1047 every ad text is within Google's limits",
      all(push.HEADLINES_MIN <= len(hs) <= push.HEADLINES_MAX and push.DESCRIPTIONS_MIN <= len(ds) <= push.DESCRIPTIONS_MAX
          and all(len(h) <= push.HEADLINE_MAX for h in hs) and all(len(d) <= push.DESCRIPTION_MAX for d in ds)
          for hs, ds in map(_texts, ads47)))
check("R1047 preflight passes the 3 ad build", blocks(push.preflight(pkg, r47)) == [], blocks(push.preflight(pkg, r47)))
check("R1047 the dry run lists 3 responsive search ads", push.dry_run_text(r47, []).count("CREATE responsive search ad") == 3
      and "responsive search ads: 3" in push.dry_run_text(r47, []))
# Language: the copy language decides the variants' words
check("R1047 the ad language is the copy language, English by default",
      push._ad_language(pkg) == "en" and push._ad_language({}) == "en"
      and push._ad_language(dict(pkg, estimate=dict(pkg["estimate"], language="Spanish"))) == "en"
      and push._ad_language(dict(pkg, estimate=dict(pkg["estimate"], language="Spanish", copy_language="Spanish"))) == "es")
_es47 = copy.deepcopy(pkg)
_es47["estimate"].update(language="Spanish", copy_language="Spanish")
_es47["category"]["positives"] = ['"concesionario ford"', "[ford usado]", "ford híbrido"]
_es47["category"]["rsa"] = {"headlines": ["Concesionario Ford", "Ofertas De Ford", "Ford Usados", "Financiamiento Fácil",
                                          "Visítenos Hoy", "Precios Bajos"],
                            "descriptions": ["Encuentre su Ford hoy.", "Llame para precios y financiamiento.",
                                             "Gran selección de vehículos.", "Visite nuestro concesionario."]}
_esads = [_texts(a) for a in _ad_runs(push.build_operations(_es47, 5000, CID))[0][0][1]]
_eng = ("near you", "shop ", "find ", "today", "looking for", "explore", "contact us", "get in touch")
# Round 1052: ads 2 and 3 lead with the Spanish benefit lines, then a benefit line on the keyword (or the keyword
# alone when no template fits: "Concesionario Ford Sin Complicaciones" is 37 characters).
check("R1052 a Spanish estimate gets 3 ads led by Spanish benefit lines and its keywords, no English template words",
      len(_esads) == 3 and _esads[1][0][:3] == ["Logra El Resultado Que Buscas", "Disfruta Tu Tranquilidad", "Concesionario Ford"]
      and _esads[2][0][:3] == ["Decide Con Total Confianza", "Menos Estrés, Más Tiempo Libre", "Ford Usado de Confianza"]
      and not [t for hs, ds in _esads[1:] for t in hs + ds if any(w in t.lower() for w in _eng)], _esads)
# Round 1052 (review B1052-1): the push passes the category's path and name, so a law category's ads 2 and 3
# lead with the care lines and the Ford dealer's with the benefit lines.
_law52 = copy.deepcopy(pkg)
_law52["category"]["path"] = ["Law", "Family Law", "Divorce Lawyers"]
_law52["category"]["name"] = "Divorce Lawyers"
_lawads = [_texts(a) for a in _ad_runs(push.build_operations(_law52, 5000, CID))[0][0][1]]
_fordads = [_texts(a) for a in _ad_runs(push.build_operations(pkg, 5000, CID))[0][0][1]]
check("R1052 the push gives a law category the care lines and the Ford dealer the benefit lines",
      _lawads[1][0][:2] == ["Clear Answers, Caring Help", "Talk With Someone Who Listens"]
      and _fordads[1][0][:2] == ["Get The Result You Want", "Enjoy Real Peace Of Mind"], [_lawads[1][0][:2], _fordads[1][0][:2]])
# Several categories, one campaign: 3 ads per group, and the per group match holds every ad
_g47 = push.ad_groups(three)
_r3 = push.build_operations(three, 6000, CID, categories=_g47)
_runs3, _c3 = _ad_runs(_r3)
check("R1047 several categories: 3 ads in every ad group, consecutive", _c3 and [len(a) for _n, a in _runs3] == [3] * len(_g47)
      and _r3["summary"]["counts"]["rsas"] == 3 * len(_g47))
check("R1047 several categories: preflight passes the correct build", "groups_not_split" not in codes(push.preflight(three, _r3)),
      push.preflight(three, _r3))
def _tamper47(fn):
    o = copy.deepcopy(_r3)
    fn(o["operations"])
    return codes(push.preflight(three, o))
def _ad_idx(o, n):
    return [i for i, op in enumerate(o) if "ad_group_ad_operation" in op][n]
def _change(o):
    a = o[_ad_idx(o, 1)]["ad_group_ad_operation"]["create"]["ad"]["responsive_search_ad"]
    a["headlines"][0]["text"] = "Something Else"
def _swap(o):
    i, j = _ad_idx(o, 1), _ad_idx(o, 2)
    o[i], o[j] = o[j], o[i]
def _path(o):
    o[_ad_idx(o, 2)]["ad_group_ad_operation"]["create"]["ad"]["responsive_search_ad"]["path2"] = "Other"
check("R1047 groups_not_split blocks a removed ad", "groups_not_split" in _tamper47(lambda o: o.pop(_ad_idx(o, 1))))
check("R1047 groups_not_split blocks a changed ad", "groups_not_split" in _tamper47(_change))
check("R1047 groups_not_split blocks an extra ad", "groups_not_split" in _tamper47(lambda o: o.insert(_ad_idx(o, 2) + 1, copy.deepcopy(o[_ad_idx(o, 0)]))))
check("R1047 groups_not_split blocks ads 2 and 3 swapped", "groups_not_split" in _tamper47(_swap))
check("R1047 groups_not_split blocks an ad with its own paths", "groups_not_split" in _tamper47(_path))
check("R1047 preflight blocks two ads the same in one ad group",
      "duplicate_ad" in _tamper47(lambda o: o.__setitem__(_ad_idx(o, 1), copy.deepcopy(o[_ad_idx(o, 0)]))))
check("R1047 preflight blocks a fourth ad in one ad group",
      "too_many_ads" in _tamper47(lambda o: o.insert(_ad_idx(o, 2) + 1, copy.deepcopy(o[_ad_idx(o, 2)]))))
# Themed ad groups, one campaign
_th47 = copy.deepcopy(pkg); _th47["estimate"]["ad_group_structure"] = "themed"
_tg47 = push.push_groups(_th47)
_rt = push.build_operations(_th47, 5000, CID, categories=_tg47)
_runst, _ct = _ad_runs(_rt)
check("R1047 themed ad groups: 3 ads in every ad group, each group's own keywords in its variants",
      _ct and len(_tg47) > 1 and [len(a) for _n, a in _runst] == [3] * len(_tg47)
      and all([_texts(a) for a in ads] == [tuple(x) for x in push.group_ads(g, "en")] for g, (_n, ads) in zip(_tg47, _runst)))
check("R1047 themed ad groups: preflight passes the correct build", blocks(push.preflight(_th47, _rt)) == [],
      blocks(push.preflight(_th47, _rt)))
_rt2 = copy.deepcopy(_rt); _rt2["operations"].pop([i for i, op in enumerate(_rt2["operations"]) if "ad_group_ad_operation" in op][4])
check("R1047 themed ad groups: a removed ad blocks", "groups_not_split" in codes(push.preflight(_th47, _rt2)))
# One campaign per category
_bc47 = push.build_campaigns(three, 6000, CID, budgets=[3000, 2000, 1000])
check("R1047 one campaign per category: 3 ads in every ad group of every campaign, no blocks",
      all({len(a) for _n, a in _ad_runs(c["result"])[0]} == {3} and _ad_runs(c["result"])[1]
          and c["result"]["summary"]["counts"]["rsas"] == 3 * c["result"]["summary"]["counts"]["ad_groups"]
          for c in _bc47["campaigns"])
      and not blocks(push.campaigns_findings(_bc47)), push.campaigns_findings(_bc47))
_m47 = push.merge_campaigns(_bc47)
check("R1047 one campaign per category: the merged request counts every ad",
      _m47["summary"]["counts"]["rsas"] == sum(c["result"]["summary"]["counts"]["rsas"] for c in _bc47["campaigns"])
      and not blocks(push.merged_findings(_bc47, _m47)))
# The build document
_d47 = push.build_document(r47, pkg)
check("R1047 the build document has 3 ads in the ad group and passes its own check",
      [len(g["ads"]) for g in _d47["campaigns"][0]["ad_groups"]] == [3] and push.document_findings(_d47) == [],
      push.document_findings(_d47))
_dm47 = push.build_document(_m47, three)
check("R1047 the one campaign per category document: 3 ads in every ad group, no findings",
      all(len(g["ads"]) == 3 for c in _dm47["campaigns"] for g in c["ad_groups"]) and push.document_findings(_dm47) == [],
      push.document_findings(_dm47))
_dd = copy.deepcopy(_d47); _dd["campaigns"][0]["ad_groups"][0]["ads"][2]["headlines"][0] = "x" * 31
check("R1047 the document still checks every ad (a long headline in ad 3 is found and named, as campaign management names it)",
      [(x["code"], x["where"]) for x in push.document_findings(_dd)] == [("doc_headline", "campaign 1 ad group 1 ad 3")],
      push.document_findings(_dd))

print(f"\n{'ALL GREEN' if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
