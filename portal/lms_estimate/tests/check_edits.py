"""Edit checks (round 391). Run: python3 tests/check_edits.py
Removing keywords and adding or removing ad copy on an estimate's category,
with the push preview's own rules. No network."""
import copy, json, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import edits  # noqa: E402
import push  # noqa: E402
import forecast  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

def err(fn):
    try:
        fn()
    except edits.EditError as e:
        return str(e)
    return None

PKG = json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8"))
CAT = PKG["category"]
HEADS, DESCS = push._first_rsa(CAT["rsa"])  # noqa: SLF001

cat, s = edits.apply(CAT)
check("no edit changes nothing", cat == CAT and not edits.changed(s))
before = copy.deepcopy(CAT)
cat, s = edits.apply(CAT, drop_keywords="[ford]\n\"ford coupe\"")
check("two keywords removed by their spelling", len(cat["positives"]) == len(CAT["positives"]) - 2
      and "[ford]" not in cat["positives"] and s["keywords_removed"] == ["[ford]", '"ford coupe"'], s)
check("the caller's category is never changed", CAT == before)
check("a keyword is matched by text and match type, spacing and case aside", edits.apply(CAT, drop_keywords="[  FORD ]")[1]["keywords_removed"] == ["[ford]"])
check("the same text with another match type is not that keyword", "not in the estimate" in (err(lambda: edits.apply(CAT, drop_keywords='"ford"')) or ""))
check("an unknown keyword names its line", err(lambda: edits.apply(CAT, drop_keywords="[ford]\n[no such]")).startswith("Keywords to remove, line 2, is not in the estimate"))
check("every keyword removed is refused", err(lambda: edits.apply(CAT, drop_keywords="\n".join(CAT["positives"]))) == "At least one keyword must stay in the estimate.")
cat, s = edits.apply(CAT, add_headlines="Ford Deals In Pasadena\nford deals in pasadena", drop_headlines="Ford Vehicles")
h, d = push._first_rsa(cat["rsa"])  # noqa: SLF001
check("a headline added once (case aside) and one removed", h.count("Ford Deals In Pasadena") == 1 and "Ford Vehicles" not in h
      and len(h) == len(HEADS) and s["headlines_added"] == ["Ford Deals In Pasadena"] and d == DESCS, (h, s))
check("an added headline already there is not added twice", edits.apply(CAT, add_headlines=HEADS[0].upper())[1]["headlines_added"] == [])
check("a headline over 30 characters", err(lambda: edits.apply(CAT, add_headlines="x" * 31)) == "Headlines to add, line 1, is 31 characters; the limit is 30.")
check("30 characters is fine", edits.apply(CAT, drop_headlines=HEADS[0], add_headlines="x" * 30)[1]["headlines_added"] == ["x" * 30])
check("an exclamation mark in a headline", "exclamation" in (err(lambda: edits.apply(CAT, add_headlines="Great deals!")) or ""))
check("a description may have one", edits.apply(CAT, drop_descriptions=DESCS[0], add_descriptions="Visit today!")[1]["descriptions_added"] == ["Visit today!"])
check("a description over 90 characters", err(lambda: edits.apply(CAT, add_descriptions="y" * 91)) == "Descriptions to add, line 1, is 91 characters; the limit is 90.")
for bad, why in (("Deals {KeyWord:Ford}", "customizer"), ("Ford ​ deals", "U+200B"), ("Ford \U0001F697", "U+1F697")):
    check(f"ad text the push refuses is refused here: {why}", why in (err(lambda b=bad: edits.apply(CAT, add_headlines=b)) or ""))
check("too many headlines", err(lambda: edits.apply(CAT, add_headlines="\n".join(f"Extra line {i}" for i in range(4)))) ==
      f"The ad needs 3 to 15 headlines; this edit leaves {len(HEADS) + 4}.")
check("too few descriptions", err(lambda: edits.apply(CAT, drop_descriptions="\n".join(DESCS[:len(DESCS) - 1]))) ==
      "The ad needs 2 to 4 descriptions; this edit leaves 1.")
check("an unknown headline to remove", err(lambda: edits.apply(CAT, drop_headlines="Not in the ad")).startswith("Headlines to remove, line 1, is not in the estimate"))
check("at most 50 lines a box", err(lambda: edits.apply(CAT, drop_keywords="\n".join(f"x{i}" for i in range(51)))) == "At most 50 lines in each edit box.")
listed = dict(CAT, rsa=[{"headlines": HEADS, "descriptions": DESCS}, {"headlines": ["Second ad"], "descriptions": ["Kept"]}])
cat, _s = edits.apply(listed, drop_headlines=HEADS[0])
check("a list of ads: the first is edited, the rest kept", isinstance(cat["rsa"], list) and cat["rsa"][1] == listed["rsa"][1]
      and HEADS[0] not in cat["rsa"][0]["headlines"])
check("not a category", err(lambda: edits.apply(None)) == "The estimate has no category to edit.")
check("EditError is a ValueError, so the host shows it as a plain message", issubclass(edits.EditError, ValueError))

# The package after an edit: the push builds it, the market bid is worked out over the keywords that stay.
pkg = copy.deepcopy(PKG)
cat, s = edits.apply(pkg["category"], drop_keywords="[ford]", add_headlines="Ford Deals In Pasadena")
pkg["category"] = cat
edits.apply_to(pkg, s)
check("a removed keyword leaves the keyword volumes", "ford" not in pkg["keyword_volumes"] and "ford" in PKG["keyword_volumes"])
check("the market bid is worked out again", forecast.market_bid(pkg["keyword_volumes"]) != forecast.market_bid(PKG["keyword_volumes"]))
r = push.build_operations(pkg, 5000, "123-456-7890")
check("the push builds the edited estimate: 25 keywords and the added headline", r["summary"]["counts"]["keywords"] == 25
      and any(h.get("text") == "Ford Deals In Pasadena" for op in r["operations"] if "ad_group_ad_operation" in op
              for h in op["ad_group_ad_operation"]["create"]["ad"]["responsive_search_ad"]["headlines"]))
check("and its preflight passes", not [x for x in push.preflight(pkg, r) if x["level"] == "block"], push.preflight(pkg, r))
both = copy.deepcopy(PKG); both["category"]["positives"] = list(both["category"]["positives"]) + ['"ford lease deals"']
both["custom_keywords"] = ['"ford lease deals"']
c2, s2 = edits.apply(both["category"], drop_keywords='"ford lease deals"'); both["category"] = c2; edits.apply_to(both, s2)
check("removing an added keyword drops it from the added list too", "custom_keywords" not in both)
check("the Ford fixture itself is unchanged", forecast.plan(PKG)["tiers"][1]["clicks"] == forecast.plan(json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json"))))["tiers"][1]["clicks"])

# Review R391 optional 2: a keyword whose text stays under another match type keeps its volume.
both2 = copy.deepcopy(PKG)
c3, s3 = edits.apply(both2["category"], drop_keywords='"ford coupe"'); both2["category"] = c3
both2["category"]["positives"] = list(c3["positives"]) + ["ford coupe"]
edits.apply_to(both2, s3)
kv_has = lambda pk, k: any(" ".join(x.lower().split()) == k for x in pk["keyword_volumes"])
check("a removed keyword whose text stays under another match type keeps its volume", kv_has(both2, "ford coupe") == kv_has(PKG, "ford coupe"))
both3 = copy.deepcopy(PKG); both3["keyword_volumes"]["ford coupe"] = {"monthly_searches": 10, "competition": "Low", "bid_low": 1, "bid_high": 2}
c4, s4 = edits.apply(both3["category"], drop_keywords='"ford coupe"'); both3["category"] = c4; edits.apply_to(both3, s4)
check("and one whose text is gone loses it", not kv_has(both3, "ford coupe"))
both5 = copy.deepcopy(both3); both5["category"]["positives"] = list(both5["category"]["positives"])
both6 = copy.deepcopy(PKG); both6["keyword_volumes"]["ford coupe"] = {"monthly_searches": 10, "competition": "Low", "bid_low": 1, "bid_high": 2}
c6, s6 = edits.apply(both6["category"], drop_keywords='"ford coupe"'); c6["positives"] = list(c6["positives"]) + ["[ford coupe]"]
both6["category"] = c6; edits.apply_to(both6, s6)
check("kept when the same text stays as exact", kv_has(both6, "ford coupe"))
check("R391-3 a line separator inside a headline never splits it into two", edits.apply(CAT, drop_headlines=HEADS[0], add_headlines="Ford\u2028Deals")[1]["headlines_added"] == ["Ford Deals"])
src = open(os.path.join(ROOT, "edits.py"), encoding="utf-8").read()
check("no em dash, no network, stdlib only", chr(0x2014) not in src and "urllib" not in src and "socket" not in src and "requests" not in src)

print("\nALL GREEN" if not fails else f"\n{len(fails)} FAILED: {', '.join(fails)}")
sys.exit(1 if fails else 0)
