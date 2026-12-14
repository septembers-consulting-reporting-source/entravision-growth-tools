"""Themed ad group checks (round 807; the owner's decision Nov 10 2026, item 7).
Run: python3 tests/check_themes.py
The suggestion on the Ford fixture, its rules, the edits (move, new, merge,
rename, remove), the stored grouping check and the reconcile after keyword
edits. Part B runs every library category when a library file is present and
skips cleanly when none is. No network."""
import copy, json, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import themes  # noqa: E402
import library  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

def err(fn):
    try:
        fn()
    except themes.ThemeError as e:
        return str(e)
    return None

PKG = json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8"))
CAT = PKG["category"]
KWS = list(CAT["positives"])
G = themes.suggest(KWS, CAT["name"])
names = [g["name"] for g in G["groups"]]
by = {g["name"]: g for g in G["groups"]}

# A. The Ford suggestion (the decision's own example: dealer, models, body types)
check("Ford: General first, then Body types, Dealer, Buy, Hybrid", names == ["General", "Body types", "Dealer", "Buy", "Hybrid"], names)
check("Dealer holds dealer, dealership and showroom keywords, and car dealer", sorted(by["Dealer"]["keywords"]) == sorted(
    ['"ford showroom"', '"ford car dealer"', '"new ford dealer"', '"ford dealership"', '"ford dealer"']), by["Dealer"]["keywords"])
check("Body types holds the ten body keywords, sports car included", len(by["Body types"]["keywords"]) == 10
      and '"new ford sports car"' in by["Body types"]["keywords"], by["Body types"]["keywords"])
check("hybrid cars is Hybrid, not Car (the first word wins a tie)", '"ford hybrid cars"' in by["Hybrid"]["keywords"])
check("General keeps the brand alone, new ford, car and model", sorted(by["General"]["keywords"]) == sorted(
    ['[ford]', '"new ford"', '"new ford car"', '"ford car"', '"new ford model"']), by["General"]["keywords"])
check("every keyword sits in exactly one group, the check agrees", themes.check(G, KWS) == [], themes.check(G, KWS))
check("each themed group says why", by["Dealer"]["why"] == 'Keywords with "showroom", "dealer" or "dealership".', by["Dealer"]["why"])
check("a plural shows once in the why line", by["Hybrid"]["why"] == 'Keywords with "hybrid".', by["Hybrid"]["why"])
check("deterministic: the same keywords give the same grouping", themes.suggest(list(KWS), CAT["name"]) == G)
check("order of keywords within a group follows the category", by["Buy"]["keywords"] == ['"buy new ford"', '"purchase new ford"', '"purchase ford"'])
check("the category name never hides a family (Ford Dealers keeps Dealer)", "Dealer" in names)
check("the default group is the first", G["default"] == 0 and G["v"] == 1)
check("the caller's list is never changed", KWS == list(CAT["positives"]))

# Rules
small = KWS[:7]
gs = themes.suggest(small, CAT["name"])
check("under 8 keywords stays one group", len(gs["groups"]) == 1 and gs["groups"][0]["keywords"] == small, gs)
check("8 keywords may split", themes.SMALL_CATEGORY == 8)
dup = themes.suggest(KWS + ['"FORD  dealer"', 7, None, "", "  "], CAT["name"])
check("a repeat (case and spaces aside) and things that are not keywords are skipped", dup == G, themes.summary(dup))
check("the same text under another match type is another keyword", themes.kw_key("[ford dealer]") != themes.kw_key('"ford dealer"'))
two = ['"tire shop a"', '"tire shop b"', '"oil change x"', '"oil change y"', '"oil change z"', '"brake fix"', '"wash a"', '"wash b"', '"wash c"']
g2 = themes.suggest(two, "Auto care")
n2 = [g["name"] for g in g2["groups"]]
check("a two word family (oil change) and a single word family (tire, brake) meet in one theme", "Service and repair" in n2
      and len(next(g for g in g2["groups"] if g["name"] == "Service and repair")["keywords"]) == 6, themes.summary(g2))
check("a plain word with three keywords is its own theme", "Wash" in n2, n2)
check("a word in most keywords is the category's own word, never a theme",
      [g["name"] for g in themes.suggest(['"acme %s"' % w for w in "a b c d e f g h".split()])["groups"]] == ["General"])
twos = ['"x alpha"', '"x alpha 2"', '"y beta"', '"y beta 2"', '"z gamma"', '"z gamma 2"', '"w delta"', '"w delta 2"']
check("a theme under 3 keywords goes back to General", [g["name"] for g in themes.suggest(twos)["groups"]] == ["General"])
many = []
for w in "alpha beta gamma delta epsilon zeta eta theta iota kappa".split():
    many += ['"%s one"' % w, '"%s two"' % w, '"%s three"' % w]
gm = themes.suggest(many)
check("at most 8 themes plus General", len(gm["groups"]) == themes.MAX_THEMES + 1 and themes.check(gm, many) == [], themes.summary(gm))
check("modifiers alone make no theme (new, best, near)", all(g["name"] not in ("New", "Best", "Near") for g in G["groups"]))
allthemed = ['"a sedan"', '"b sedan"', '"c sedan"', '"a coupe"', '"b dealer"', '"c dealer"', '"d dealer"', '"e dealer"']
ga = themes.suggest(allthemed)
check("General may be empty and says so; it is never built", ga["groups"][0]["keywords"] == [] and "not built" in ga["groups"][0]["why"]
      and all(n != "General" for n, _ in themes.buildable(ga)), themes.summary(ga))
tie = ['"red widget"', '"blue widget"', '"green widget"', '"red gadget"', '"blue gadget"', '"green gadget"', '"widget gadget"', '"misc one"']
gt = themes.suggest(tie)
wg = next(g for g in gt["groups"] if g["keywords"] and '"widget gadget"' in g["keywords"])
check("a tie between two equally common words goes to the first word in the keyword", wg["name"] == "Widget", themes.summary(gt))
tn = ['"tire rotation"', '"tire repair"', '"tire sale"', '"tire shop near"', '"spa day"', '"spa deal"', '"spa visit"', '"misc"', '"other"']
check("a family word in the category name still makes its theme (name Tire service)", any(
    g["name"] == "Service and repair" for g in themes.suggest(tn, "Tire service")["groups"]), themes.summary(themes.suggest(tn, "Tire service")))
check("a plain word of the category name that is common is the category's own word", all(
    g["name"] != "Spa" for g in themes.suggest(tn, "Spa")["groups"]) and any(g["name"] == "Spa" for g in themes.suggest(tn)["groups"]))
check("Spanish words with accents are read as words", themes._words('"reparación de frenos"') == ["reparación", "de", "freno"])

# B. Edits
g = themes.apply(G, {"op": "move", "keywords": ['"ford car"', '"new ford car"'], "to": 2})
check("move two keywords to Dealer", '"ford car"' in g["groups"][2]["keywords"] and '"ford car"' not in g["groups"][0]["keywords"]
      and themes.check(g, KWS) == [])
check("the original grouping is never changed by an edit", G == themes.suggest(KWS, CAT["name"]))
check("move by another spelling of the same keyword", '"ford car"' in themes.apply(G, {"op": "move", "keywords": ['"FORD   car"'], "to": 1})["groups"][1]["keywords"])
check("move a keyword that is in no group is refused", err(lambda: themes.apply(G, {"op": "move", "keywords": ['"nope"'], "to": 1})) == "A chosen keyword is not in any ad group.")
check("move with nothing chosen", err(lambda: themes.apply(G, {"op": "move", "keywords": [], "to": 1})) == "Choose at least one keyword.")
check("move to a group that is not there", err(lambda: themes.apply(G, {"op": "move", "keywords": ['"ford car"'], "to": 9})) == "That ad group is not there.")
check("move to True is refused (a bool is not an index)", err(lambda: themes.apply(G, {"op": "move", "keywords": ['"ford car"'], "to": True})) == "That ad group is not there.")
g = themes.apply(G, {"op": "new", "name": "  New  models ", "keywords": ['"new ford model"', '"new ford"']})
check("new group from chosen keywords, name tidied", g["groups"][-1]["name"] == "New models" and g["groups"][-1]["keywords"] == ['"new ford"', '"new ford model"']
      and themes.check(g, KWS) == [], g["groups"][-1])
check("a new group's name must be unique, case aside", err(lambda: themes.apply(G, {"op": "new", "name": "dealer", "keywords": ['"ford car"']})) == "Another ad group is called 'Dealer'.")
check("a name over 255 characters", err(lambda: themes.apply(G, {"op": "rename", "group": 1, "name": "x" * 256})) == "A name is at most 255 characters.")
check("a name with a hidden character", err(lambda: themes.apply(G, {"op": "rename", "group": 1, "name": "Body​types"})) == "The name has a hidden character.")
check("a C1 control character in a name", err(lambda: themes.apply(G, {"op": "rename", "group": 1, "name": "Body\x9btypes"})) == "The name has a hidden character.")
check("an empty name", err(lambda: themes.apply(G, {"op": "rename", "group": 1, "name": "   "})) == "An ad group needs a name.")
check("rename keeps its own name in another case", themes.apply(G, {"op": "rename", "group": 1, "name": "BODY TYPES"})["groups"][1]["name"] == "BODY TYPES")
g = themes.apply(G, {"op": "merge", "from": 3, "into": 2})
check("merge Buy into Dealer", [x["name"] for x in g["groups"]] == ["General", "Body types", "Dealer", "Hybrid"]
      and len(g["groups"][2]["keywords"]) == 8 and themes.check(g, KWS) == [])
check("the default group cannot be merged away", "cannot be merged away" in (err(lambda: themes.apply(G, {"op": "merge", "from": 0, "into": 1})) or ""))
check("a group into itself", err(lambda: themes.apply(G, {"op": "merge", "from": 1, "into": 1})) == "Choose another ad group to merge into.")
check("remove a group that still has keywords is refused", "only an empty ad group" in (err(lambda: themes.apply(G, {"op": "remove", "group": 1})) or ""))
emp = themes.apply(G, {"op": "move", "keywords": by["Hybrid"]["keywords"], "to": 0})
g = themes.apply(emp, {"op": "remove", "group": 4})
check("an empty group can be removed", [x["name"] for x in g["groups"]] == ["General", "Body types", "Dealer", "Buy"] and themes.check(g, KWS) == [])
check("an empty group is never built", "Hybrid" not in [n for n, _ in themes.buildable(emp)] and len(themes.buildable(emp)) == 4)
check("the default group cannot be removed", err(lambda: themes.apply(ga, {"op": "remove", "group": 0})) == "The default group stays.")
moved_def = copy.deepcopy(G); moved_def["default"] = 3
g = themes.apply(moved_def, {"op": "merge", "from": 1, "into": 2})
check("the default index follows a merge before it", g["default"] == 2 and g["groups"][2]["name"] == "Buy")
check("an unknown edit", err(lambda: themes.apply(G, {"op": "split"})) == "That change cannot be read.")
check("an edit that is not an object", err(lambda: themes.apply(G, "move")) == "That change cannot be read.")
check("too many groups", err(lambda: themes.apply(dict(G, groups=G["groups"] + [dict(name=f"g{i}", keywords=[]) for i in range(46)]),
                                                  {"op": "new", "name": "one more", "keywords": ['"ford car"']})) == "At most 50 ad groups.")

# C. The stored grouping check (never raises)
check("not a grouping", themes.check(None, KWS) == ["The ad groups cannot be read."] and themes.check({"v": 2, "groups": []}, KWS) == ["The ad groups cannot be read."])
bad = copy.deepcopy(G); bad["groups"][1]["keywords"].append('"ford dealer"')
check("a keyword in two groups", '"ford dealer" is in two ad groups.' in themes.check(bad, KWS), themes.check(bad, KWS))
bad = copy.deepcopy(G); bad["groups"][1]["keywords"].pop()
check("a keyword in no group", any("in no ad group" in p for p in themes.check(bad, KWS)), themes.check(bad, KWS))
bad = copy.deepcopy(G); bad["groups"][1]["keywords"].append('"chevy"')
check("a keyword that is not the category's", '"chevy" is not one of this category\'s keywords.' in themes.check(bad, KWS))
bad = copy.deepcopy(G); bad["groups"][2]["name"] = " body  TYPES "
check("two groups with one name (case and spaces aside)", any("Two ad groups" in p for p in themes.check(bad, KWS)), themes.check(bad, KWS))
bad = copy.deepcopy(G); bad["default"] = 7
check("default out of range", "The default ad group is missing." in themes.check(bad, KWS))
bad = copy.deepcopy(G); bad["default"] = True
check("default True is not an index", "The default ad group is missing." in themes.check(bad, KWS))
bad = copy.deepcopy(G); bad["groups"][1]["keywords"].append(5)
check("a number among the keywords", any("not a keyword" in p for p in themes.check(bad, KWS)))
bad = copy.deepcopy(G); bad["groups"][1]["name"] = 3
check("a name that is not text", any("cannot be read" in p for p in themes.check(bad, KWS)))
for junk in ([], "x", 1, {"v": 1, "groups": [1]}, {"v": 1, "default": 0, "groups": [{"name": "a", "keywords": "abc"}]}):
    try:
        out = themes.check(junk, KWS)
        ok = bool(out)
    except Exception as e:  # noqa: BLE001
        ok, out = False, repr(e)
    check(f"junk grouping {junk!r:.40} gives problems, never raises", ok, out)

# Review B807-1 and B807-2 (the fast recheck of blockers)
for ch in ("\u200e", "\u200f", "\u202e", "\u2066", "\u00ad", "\u2060", "\u180e", "\u3164", "\ue000"):
    check(f"a hidden character U+{ord(ch):04X} in a name is refused by apply and by check",
          err(lambda: themes.apply(G, {"op": "rename", "group": 1, "name": "Dealer" + ch})) == "The name has a hidden character."
          and any("hidden character" in p for p in themes.check(dict(G, groups=[dict(x) for x in G["groups"][:1]] + [dict(G["groups"][1], name="Body" + ch)] + G["groups"][2:]), KWS)))
cafe = themes.apply(G, {"op": "rename", "group": 1, "name": "Caf\u00e9"})
check("one accented letter and a combining accent are one name", err(lambda: themes.apply(cafe, {"op": "rename", "group": 2, "name": "Cafe\u0301"})) == "Another ad group is called 'Caf\u00e9'.")
for junk in (5, 3.2, "abc", None, {"a": 1}):
    try:
        out = themes.check(G, junk)
        ok = isinstance(out, list) and any("in no ad group" in p or "not one of" in p for p in out)
    except Exception as e:  # noqa: BLE001
        ok, out = False, repr(e)
    check(f"keywords given as {junk!r} give problems, never raise", ok, out)
check("a version of True is not version 1", themes.check(dict(G, v=True), KWS) == ["The ad groups cannot be read."])
check("a keyword with no text ([] or empty quotes) is skipped", themes.unique_keywords(["[]", '""', "[ford]"]) == ["[ford]"])
rs = themes.apply(G, {"op": "rename", "group": 2, "name": "My dealers"}); rs["default"] = "0"
check("reconcile keeps the rep's groups when the default comes back as digits", themes.reconcile(rs, KWS)["groups"][2]["name"] == "My dealers")
check("reconcile of junk suggests again with the category name", themes.reconcile("junk", KWS, CAT["name"]) == G
      and themes.reconcile("junk", tn, "Spa") == themes.suggest(tn, "Spa") != themes.suggest(tn))
js = json.loads(json.dumps(themes.apply(G, {"op": "new", "name": "Models", "keywords": ['"new ford model"']})))
check("a grouping read back from JSON still checks", themes.check(js, KWS) == [])

# D. Reconcile after keyword edits on the estimate
fewer = [k for k in KWS if k not in ('"ford dealer"', '[ford]')] + ['"ford lease deals"']
r = themes.reconcile(G, fewer)
check("reconcile: removed keywords leave, a new one joins General, nothing else moves",
      themes.check(r, fewer) == [] and '"ford lease deals"' in r["groups"][0]["keywords"]
      and '"ford dealer"' not in r["groups"][2]["keywords"] and r["groups"][1]["keywords"] == G["groups"][1]["keywords"], themes.summary(r))
check("reconcile of junk suggests again", themes.reconcile("junk", KWS) == themes.suggest(KWS))
check("summary lines", themes.summary(G)[2] == 'Dealer (5): Keywords with "showroom", "dealer" or "dealership".', themes.summary(G))

src = open(os.path.join(ROOT, "themes.py"), encoding="utf-8").read()
check("no em dash, no network, stdlib only", chr(0x2014) not in src and "urllib" not in src and "socket" not in src
      and "requests" not in src and "import lms_host" not in src)

# E. Every library category, when a library file is present (skips cleanly otherwise)
try:
    lib = library.load()
except Exception as e:  # noqa: BLE001
    lib = None
    print(f"SKIP part E: no library ({type(e).__name__})")
if lib is not None:
    n = bad_n = nondet = over = 0
    for cid in lib.ids():
        c = lib.category(cid)
        kws = c.get("positives") or []
        if not kws:
            continue
        n += 1
        g = themes.suggest(kws, c.get("name"))
        if themes.check(g, kws):
            bad_n += 1
        if themes.suggest(list(kws), c.get("name")) != g:
            nondet += 1
        if len(g["groups"]) > themes.MAX_THEMES + 1:
            over += 1
    check(f"part E: every library category ({n}) gives a grouping the check accepts", n > 0 and bad_n == 0, bad_n)
    check("part E: deterministic on every category", nondet == 0, nondet)
    check("part E: never more than 8 themes plus General", over == 0, over)

# ---- F. round 820: the saved version stores the grouping (themes.SAVED_KEY)
_cat = {"id": 2161484, "name": PKG["category"]["name"], "positives": list(PKG["category"]["positives"])}
_k = themes.category_key(_cat)
_sug = themes.suggest(_cat["positives"], _cat["name"])
check("part F: for_save stores nothing nobody changed (review B820-1)",
      themes.for_save([_cat]) == {} and themes.for_save([_cat], {_k: _sug}) == {})
_ren = themes.apply(_sug, {"op": "rename", "group": 1, "name": "Models"})
_cat2 = dict(_cat, positives=[p for p in _cat["positives"] if p != '"ford showroom"'] + ["ford truck lot"])
(_c, _g, _src), = themes.groupings([_cat2], {_k: _ren})
check("part F: a saved grouping is kept, reconciled: removed keyword out, new one in the default group",
      _src == "saved" and _g["groups"][1]["name"] == "Models" and themes.check(_g, _cat2["positives"]) == []
      and "ford truck lot" in _g["groups"][_g["default"]]["keywords"]
      and '"ford showroom"' not in [k for x in _g["groups"] for k in x["keywords"]], (_src, _g["groups"][1]["name"]))
check("part F: for_save carries the earlier grouping over", themes.for_save([_cat2], {_k: _ren})[_k] == _g)
_bad = [None, "x", {"v": 1, "groups": [], "default": 0}, {"v": True, "groups": [{"name": "A", "keywords": []}], "default": 0},
        {"v": 1, "groups": [{"name": "A\u200b", "keywords": list(_cat["positives"])}], "default": 0}]
check("part F: a saved grouping that cannot be read or fails the check is suggested again",
      all(themes.groupings([_cat], {_k: b})[0][2] == "suggested" for b in _bad))
check("part F: category keys: an id as text, never True, a float, an empty or hidden id",
      themes.category_key({"id": 7}) == "7" and all(themes.category_key(b) == "" for b in
      ({"id": True}, {"id": 1.5}, {"id": " "}, {"id": "a\u202eb"}, {"id": "x" * 65}, {}, None)))
check("part F: odd input never raises", themes.groupings(None) == [] and themes.stored({"estimate": []}) == {}
      and themes.for_save([{"name": "no id", "positives": ["[a]"]}]) == {})

# ---- G. round 824: the editing screen posts its groupings (themes.posted, for_save edited)
import json as _json
_p, _pp = themes.posted([_cat], _json.dumps({_k: _ren}))
check("part G: a posted grouping is read", _pp == [] and _p[_k]["groups"][1]["name"] == "Models", _pp)
check("part G: empty text is nothing", themes.posted([_cat], "") == ({}, []) and themes.posted([_cat], None) == ({}, []))
check("part G: text that cannot be read, or is too long, says why and keeps nothing",
      all(themes.posted([_cat], t)[0] == {} and themes.posted([_cat], t)[1] for t in
          ("{", "[]", "null", "x" * (themes.POSTED_MAX + 1), '{"' + _k + '":' + "[" * 50000 + "]" * 50000 + "}")))
_dup = themes.apply(_sug, {"op": "rename", "group": 1, "name": "Models"})
_dup["groups"][2]["name"] = "MODELS"
_d, _dp = themes.posted([_cat], _json.dumps({_k: _dup}))
check("part G: a posted grouping that fails the check names its category and why (never quietly dropped)",
      _d == {} and _dp and _dp[0].startswith(_cat["name"] + ": ") and "Two ad groups" in _dp[0], _dp)
_r, _rp = themes.posted([_cat2], _json.dumps({_k: _ren, "999": _ren}))
check("part G: posted keywords are reconciled; a key for a category not sent is left out",
      _rp == [] and list(_r) == [_k] and themes.check(_r[_k], _cat2["positives"]) == [])
check("part G: what was posted wins over the earlier version; put back to the suggestion stores nothing",
      themes.for_save([_cat], {_k: _ren}, {_k: _sug}) == {}
      and themes.for_save([_cat], {}, {_k: _ren})[_k]["groups"][1]["name"] == "Models"
      and themes.for_save([_cat], {_k: _ren}, "x") == themes.for_save([_cat], {_k: _ren}))

# ---- H. round 836 (Codex C824-1): a rerun keeps the saved groups, and Save keeps what was not touched
_show = themes.apply(_sug, {"op": "rename", "group": 2, "name": "Showrooms"})
_carried = themes.for_save([_cat2], {_k: _show})
check("part H: the saved grouping carried to a rerun is reconciled to its keywords and keeps the saved names",
      list(_carried) == [_k] and [g["name"] for g in _carried[_k]["groups"]][2] == "Showrooms"
      and themes.check(_carried[_k], _cat2["positives"]) == []
      and "ford truck lot" in _carried[_k]["groups"][_carried[_k]["default"]]["keywords"])
_both = themes.apply(_carried[_k], {"op": "rename", "group": 1, "name": "Models"})
_saved = themes.for_save([_cat2], {_k: _show}, {_k: _both})
check("part H: an edit started from the carried grouping keeps the earlier rename and adds the new one",
      [g["name"] for g in _saved[_k]["groups"]][1:3] == ["Models", "Showrooms"], _saved)
_small = {"id": 77, "name": "Ford Service", "positives": ["[ford service]", "ford repair", "ford oil change"]}
_svc = themes.apply(themes.suggest(_small["positives"], _small["name"]), {"op": "rename", "group": 0, "name": "Service"})
_two = themes.for_save([_cat, _small], {_k: _show, "77": _svc}, {_k: _ren})
check("part H: a category not posted in this edit keeps the earlier version's grouping (merged per category)",
      sorted(_two) == sorted([_k, "77"]) and _two["77"]["groups"][0]["name"] == "Service"
      and _two[_k]["groups"][1]["name"] == "Models", sorted(_two))
check("part H: an untouched estimate carries nothing to a rerun", themes.for_save([_cat2], {}) == {}
      and themes.for_save([_cat2], {_k: themes.suggest(_cat2["positives"], _cat2["name"])}) == {})

# ---------------------------------------------------------------------------
# Part I, round 994 (the owner's decision of Nov 10 2026, item 7, part 3, first slice): the push builds
# the themed ad groups. push.themed_ad_groups splits each category into the groups the Ad groups card
# shows (saved, else suggested); build_operations builds them; preflight accepts exactly that build.
import push  # noqa: E402
_CID = "123-456-7890"
_T = push.themed_ad_groups(PKG)
_ford = [_g for _g, _ in themes.buildable(G)]
check("part I: the Ford fixture splits into the card's groups, in order, named <category>: <group>",
      [g["name"] for g in _T] == [f"{CAT['name']}: {n}" for n in _ford] and len(_T) == 5, [g["name"] for g in _T])
_all = [k for g in _T for k in g["positives"]]
check("part I: every keyword of the category is in exactly one ad group, in its own spelling",
      sorted(_all) == sorted(KWS) and len(_all) == len(set(_all)), _all)
check("part I: the first ad group carries the category's negatives, the others none",
      _T[0]["negatives"] == CAT["negatives"] and all(g["negatives"] == [] for g in _T[1:]))
check("part I: every ad group keeps the category's ad and final URL and says which category it came from",
      all(g["rsa"] == CAT["rsa"] and g.get("final_url") == CAT.get("final_url")
          and g[push.THEMED_KEY] == CAT["name"] for g in _T))
check("part I: the package itself is never changed", PKG["category"]["positives"] == KWS and "themed_from" not in CAT)
_B = push.build_operations(PKG, 5000, _CID, categories=_T)
_c = _B["summary"]["counts"]
# Round 1047: three RSAs per ad group
check("part I: the build has 5 paused ad groups, 26 keywords, 15 ads and one list of 665 negatives",
      (_c["ad_groups"], _c["keywords"], _c["rsas"], _c["shared_sets"], _c["shared_negatives"], _c["campaign_shared_sets"])
      == (5, 26, 15, 1, 665, 1), _c)
_lists = [op["shared_set_operation"]["create"]["name"] for op in _B["operations"] if "shared_set_operation" in op]
check("part I: the one list is still named after the category", _lists == [f"{CAT['name']} negatives"], _lists)
_paths = {(op["ad_group_ad_operation"]["create"]["ad"]["responsive_search_ad"]["path1"])
          for op in _B["operations"] if "ad_group_ad_operation" in op}
check("part I: paths come from the category name, as before", _paths == {push._paths(CAT["name"], "x")[0]}, _paths)
_pf = push.preflight(PKG, _B)
check("part I: preflight passes the themed build (no block)", not [f for f in _pf if f["level"] == "block"],
      [f for f in _pf if f["level"] == "block"])
_D = push.build_operations(PKG, 5000, _CID)
check("part I: the default build is unchanged (one ad group for the category)",
      _D == push.build_operations(PKG, 5000, _CID, categories=[CAT]) and _D["summary"]["counts"]["ad_groups"] == 1)
check("part I: the default build still passes preflight", not [f for f in push.preflight(PKG, _D) if f["level"] == "block"])
_doc = push.build_document(_B, PKG)
check("part I: the build document reads the themed build with no block",
      len(_doc["campaigns"][0]["ad_groups"]) == 5 and not [f for f in push.document_findings(_doc) if f["level"] == "block"],
      [f for f in push.document_findings(_doc) if f["level"] == "block"])

def _tamper(fn):
    b = copy.deepcopy(_B)
    fn(b["operations"])
    return [f["code"] for f in push.preflight(PKG, b) if f["level"] == "block"]
def _kw_ops(ops):
    return [i for i, op in enumerate(ops) if "ad_group_criterion_operation" in op]
def _ag_rns(ops):
    return [op["ad_group_operation"]["create"]["resource_name"] for op in ops if "ad_group_operation" in op]
def _move_kw(o):
    k = o.pop(_kw_ops(o)[0])
    at = [i for i, op in enumerate(o) if "ad_group_operation" in op][1]
    k["ad_group_criterion_operation"]["create"]["ad_group"] = o[at]["ad_group_operation"]["create"]["resource_name"]
    o.insert(at + 1, k)
check("part I tamper: a keyword moved to another ad group blocks", "groups_not_split" in _tamper(_move_kw))
check("part I tamper: a keyword dropped blocks", "groups_not_split" in _tamper(lambda o: o.pop(_kw_ops(o)[-1])))
_TH = copy.deepcopy(PKG)
_TH["estimate"][push.STRUCTURE_KEY] = push.STRUCTURE_THEMED
def _tamper_th(fn):
    b = copy.deepcopy(_B)
    fn(b["operations"])
    return [f["code"] for f in push.preflight(_TH, b) if f["level"] == "block"]
check("part I: an estimate saved as themed passes its themed build", _tamper_th(lambda o: None) == [])
check("part I: an estimate saved as themed blocks the one ad group build",
      "groups_not_split" in [f["code"] for f in push.preflight(_TH, _D) if f["level"] == "block"])
check("part I: an estimate not saved as themed judges other builds as before (the R344 plain groups contract)",
      push.structure_themed(PKG) is False and push.structure_themed({"estimate": {"ad_group_structure": "THEMED"}}) is False)
check("part I tamper: an ad group renamed blocks when the estimate is saved as themed",
      "groups_not_split" in _tamper_th(lambda o: [op["ad_group_operation"]["create"].update(name="x")
                                               for op in o if "ad_group_operation" in op][:1]))
check("part I tamper: a changed headline in one themed ad group blocks",
      "groups_not_split" in _tamper(lambda o: [op for op in o if "ad_group_ad_operation" in op][2]["ad_group_ad_operation"]
                                    ["create"]["ad"]["responsive_search_ad"]["headlines"][0].update(text="Other")))
check("part I tamper: a negative taken out of the list blocks",
      "groups_not_split" in _tamper(lambda o: o.pop(next(i for i, op in enumerate(o) if "shared_criterion_operation" in op))))
_wrong = copy.deepcopy(_T)
_wrong[1]["negatives"] = list(CAT["negatives"])
_wrong[0]["negatives"] = []
_bw = push.build_operations(PKG, 5000, _CID, categories=_wrong)
check("part I tamper: the list on the second ad group instead of the first blocks",
      "groups_not_split" in [f["code"] for f in push.preflight(PKG, _bw) if f["level"] == "block"])
_four = push.build_operations(PKG, 5000, _CID, categories=_T[:4])
check("part I tamper: a themed build missing its last ad group blocks when the estimate is saved as themed",
      "groups_not_split" in [f["code"] for f in push.preflight(_TH, _four) if f["level"] == "block"])

# Review corrections (B994-1, B994-2, N994-1, N994-5) and the mutations that survived the first review
for _odd in ("x", {"headlines": 5}, ["x"], [5]):
    _op = copy.deepcopy(PKG)
    _op["category"]["rsa"] = _odd
    try:
        _codes = [f["code"] for f in push.preflight(_op, _B) if f["level"] == "block"]
    except Exception as _e:  # noqa: BLE001
        _codes = [type(_e).__name__]
    check(f"part I B994-1: an ad that cannot be read ({_odd!r}) blocks, never raises", "groups_not_split" in _codes, _codes)
_ev = copy.deepcopy(PKG)
_ev["category"][push.THEMED_KEY] = "Evil Name"
_evb = push.build_operations(_ev, 5000, _CID)
_evh = push.build_operations(_ev, 5000, _CID, categories=push.ad_groups(_ev))
check("part I B994-2: a stored themed_from never renames the list or the paths (default build and ad_groups)",
      _evb == _D and _evh == _D and push.THEMED_KEY not in push.ad_groups(_ev)[0]
      and all(push.THEMED_KEY not in g or g[push.THEMED_KEY] == CAT["name"] for g in push.themed_ad_groups(_ev)))
_evm = copy.deepcopy(PKG)
_evm["category"] = push.merge_groups([dict(copy.deepcopy(CAT), themed_from="Evil"), {
    "id": 79, "name": "Ford Parts", "positives": ["[ford parts]", "ford part store"], "negatives": [], "rsa": CAT["rsa"],
    "themed_from": "Evil"}])[0]
check("part I B994-2: several categories: ad_groups drops a stored themed_from",
      all(push.THEMED_KEY not in g for g in push.ad_groups(_evm)))
def _stray(o):
    k = o[_kw_ops(o)[0]]["ad_group_criterion_operation"]["create"]
    k["ad_group"] = _ag_rns(o)[1]
check("part I N994-1: a keyword that names another ad group than the one it follows blocks", "groups_not_split" in _tamper(_stray))
def _stray_ad(o):
    a = [op for op in o if "ad_group_ad_operation" in op][0]["ad_group_ad_operation"]["create"]
    a["ad_group"] = _ag_rns(o)[2]
check("part I N994-1: an ad that names another ad group than the one it follows blocks", "groups_not_split" in _tamper(_stray_ad))
def _late(o):
    o.append({"ad_group_criterion_operation": {"create": {"ad_group": _ag_rns(o)[0], "status": "ENABLED",
                                                           "keyword": {"text": "ford extra", "match_type": "BROAD"}}}})
check("part I N994-1: a keyword after the campaign's own parts blocks", "groups_not_split" in _tamper(_late))
_ads = [op["ad_group_ad_operation"]["create"]["ad"]["responsive_search_ad"] for op in _B["operations"] if "ad_group_ad_operation" in op]
check("part I: both paths come from the category name and each group's first keyword",
      [(a["path1"], a["path2"]) for a in _ads]   # Round 1047: three RSAs per ad group, sharing the paths
      == [push._paths(CAT["name"], push.parse_keyword(g["positives"][0])[0]) for g in _T for _ in range(3)])
_sh = copy.deepcopy(PKG)
_sh["category"]["name"] = "Ford"
_tsh = push.themed_ad_groups(_sh)
_ash = [op["ad_group_ad_operation"]["create"]["ad"]["responsive_search_ad"]["path1"]
        for op in push.build_operations(_sh, 5000, _CID, categories=_tsh)["operations"] if "ad_group_ad_operation" in op]
check("part I: a short category name gives every themed ad the category's own path1, not the group's",
      len(_tsh) == 5 and set(_ash) == {push._paths("Ford", "x")[0]}, _ash)
_cs = copy.deepcopy(PKG)
_cs["category"]["positives"] = [k.upper() if i == 3 else k for i, k in enumerate(KWS)]
_tcs = push.themed_ad_groups(_cs)
check("part I: a keyword sends in the category's own spelling, even when the grouping holds another case",
      sorted(k for g in _tcs for k in g["positives"]) == sorted(_cs["category"]["positives"]))
_np = copy.deepcopy(PKG)
_np["category"]["positives"] = 5
check("part I N994-5: positives that are not a list never raise and never split",
      [g["name"] for g in push.themed_ad_groups(_np)] == [CAT["name"]])
_orig_t = push.themed_ad_groups
try:
    push.themed_ad_groups = lambda pkg: (_ for _ in ()).throw(RuntimeError("x"))
    try:
        _pr = push.preflight(PKG, _D)
        _ok = not [f for f in _pr if f["level"] == "block"]
    except Exception:  # noqa: BLE001
        _ok = False
    check("part I: preflight never raises when the themed groups cannot be worked out", _ok)
finally:
    push.themed_ad_groups = _orig_t

# The saved grouping wins over the suggestion
_key = themes.category_key(CAT)
_merged = themes.apply(themes.apply(G, {"op": "merge", "from": 4, "into": 3}), {"op": "rename", "group": 3, "name": "Shop"})
_sp = copy.deepcopy(PKG)
_sp["estimate"][themes.SAVED_KEY] = {_key: _merged}
_ts = push.themed_ad_groups(_sp)
check("part I: a saved grouping is what the push builds (merged and renamed)",
      [g["name"].split(": ", 1)[1] for g in _ts] == ["General", "Body types", "Dealer", "Shop"]
      and len(_ts[3]["positives"]) == 6, [g["name"] for g in _ts])
_bs = push.build_operations(_sp, 5000, _CID, categories=_ts)
check("part I: the saved grouping's build passes preflight", not [f for f in push.preflight(_sp, _bs) if f["level"] == "block"])
_spt = copy.deepcopy(_sp)
_spt["estimate"][push.STRUCTURE_KEY] = push.STRUCTURE_THEMED
check("part I: once a grouping is saved, the suggested build is not what a themed estimate sends",
      "groups_not_split" in [f["code"] for f in push.preflight(_spt, _B) if f["level"] == "block"]
      and not [f for f in push.preflight(_spt, _bs) if f["level"] == "block"])
_swap = copy.deepcopy(_B)
_agi = [i for i, op in enumerate(_swap["operations"]) if "ad_group_operation" in op]
_n = [_swap["operations"][i]["ad_group_operation"]["create"]["name"] for i in _agi]
for _i, _nm in zip(_agi, [_n[1], _n[0]] + _n[2:]):
    _swap["operations"][_i]["ad_group_operation"]["create"]["name"] = _nm
check("part I tamper: two ad groups' names swapped block when the estimate is saved as themed",
      "groups_not_split" in [f["code"] for f in push.preflight(_TH, _swap) if f["level"] == "block"])
for _junk in ("x", 5, None, {"v": 1}, {"v": 1, "default": 9, "groups": []}, {"v": 1, "default": 0, "groups": [{"name": 3}]}):
    _jp = copy.deepcopy(PKG)
    _jp["estimate"][themes.SAVED_KEY] = {_key: _junk}
    try:
        _ok = [g["name"] for g in push.themed_ad_groups(_jp)] == [g["name"] for g in _T]
    except Exception:  # noqa: BLE001
        _ok = False
    check(f"part I: an unreadable saved grouping ({type(_junk).__name__}) is suggested again, never an error", _ok)
_jp = copy.deepcopy(PKG)
_jp["estimate"] = {"ad_groups": "nope"}
check("part I: an estimate whose saved groupings are not a mapping is suggested", len(push.themed_ad_groups(_jp)) == 5)

# Small categories, several categories, edits
_small = {"id": 77, "name": "Ford Service", "positives": ["[ford service]", "ford repair", "ford oil change"],
          "negatives": ["-free"], "rsa": CAT["rsa"]}
_one = dict(PKG, category=_small)
check("part I: a small category stays one ad group, the very same dict", push.themed_ad_groups(_one)[0] is _small
      and len(push.themed_ad_groups(_one)) == 1)
_m = copy.deepcopy(PKG)
_m["category"] = push.merge_groups([copy.deepcopy(CAT), _small])[0]
_m["custom_keywords"] = ["ford truck dealer"]
_m["estimate_edits"] = {"keywords_removed": [KWS[0]]}
_tm = push.themed_ad_groups(_m)
_names = [g["name"] for g in _tm]
check("part I: several categories: the big one splits, the small one stays one ad group with its own name",
      _names[-1] == "Ford Service" and all(n.startswith(CAT["name"] + ": ") for n in _names[:-1]), _names)
_flat = [k for g in _tm for k in g["positives"]]
check("part I: several categories: a removed keyword leaves, an added one is sent once, in the first category",
      KWS[0] not in _flat and _flat.count("ford truck dealer") == 1
      and "ford truck dealer" in [k for g in _tm[:-1] for k in g["positives"]], _flat)
check("part I: several categories: the same keywords as the per category build",
      sorted(_flat) == sorted(k for g in push.ad_groups(_m) for k in g["positives"]))
_bm = push.build_operations(_m, 5000, _CID, categories=_tm)
_bad = [f for f in push.preflight(_m, _bm) if f["level"] == "block" and f["code"] in ("groups_not_split", "groups_unreadable")]
check("part I: several categories: the themed build passes the groups checks", not _bad, _bad)
_bp = push.build_operations(_m, 5000, _CID, categories=push.ad_groups(_m))
check("part I: several categories: the per category build still passes the groups checks",
      not [f for f in push.preflight(_m, _bp) if f["code"] in ("groups_not_split", "groups_unreadable")])
_lst = [op["shared_set_operation"]["create"]["name"] for op in _bm["operations"] if "shared_set_operation" in op]
check("part I: several categories: one list per category, each named after its category",
      _lst == [f"{CAT['name']} negatives", "Ford Service negatives"], _lst)

_smt = dict(_one, estimate=dict(PKG["estimate"], **{push.STRUCTURE_KEY: push.STRUCTURE_THEMED}))
check("part I: a small category saved as themed passes its one ad group build",
      not [f for f in push.preflight(_smt, push.build_operations(_smt, 5000, _CID, categories=push.themed_ad_groups(_smt)))
           if f["code"] == "groups_not_split"])
_mst = copy.deepcopy(_m)
_mst["category"] = push.merge_groups([_small, dict(_small, id=78, name="Ford Parts")])[0]
_mst["estimate"][push.STRUCTURE_KEY] = push.STRUCTURE_THEMED
check("part I: several small categories saved as themed pass the build of one ad group each (themed equals per category)",
      push.themed_ad_groups(_mst) == push.ad_groups(_mst) and not [f for f in push.preflight(
          _mst, push.build_operations(_mst, 5000, _CID, categories=push.themed_ad_groups(_mst))) if f["code"] == "groups_not_split"])
_mt = copy.deepcopy(_m)
_mt["estimate"][push.STRUCTURE_KEY] = push.STRUCTURE_THEMED
check("part I: several categories saved as themed block the per category build",
      "groups_not_split" in [f["code"] for f in push.preflight(_mt, _bp) if f["level"] == "block"]
      and "groups_not_split" not in [f["code"] for f in push.preflight(_mt, _bm) if f["level"] == "block"])

# Names: unique and never longer than Google allows
_long = copy.deepcopy(PKG)
_long["category"]["name"] = "F" * 300
_tl = push.themed_ad_groups(_long)
check("part I: names are cut to the push's limit and stay distinct",
      all(len(g["name"]) <= push.NAME_MAX for g in _tl) and len({push._name_key(g["name"]) for g in _tl}) == len(_tl)
      and all(g["name"].endswith(": " + n) for g, n in zip(_tl, _ford)), [len(g["name"]) for g in _tl])
_clash = copy.deepcopy(PKG)
_sv = dict(_small, name=f"{CAT['name']}: Dealer")
_clash["category"] = push.merge_groups([copy.deepcopy(CAT), _sv])[0]
_tc = [g["name"] for g in push.themed_ad_groups(_clash)]
check("part I: a category named like another's themed group gets a distinct name",
      len({push._name_key(n) for n in _tc}) == len(_tc) and _tc[-1] == f"{CAT['name']}: Dealer (2)", _tc)

# A grouping that disagrees with the keywords never splits the category
_orig = themes.groupings
try:
    _dup = copy.deepcopy(G)
    _dup["groups"][1]["keywords"].append(_dup["groups"][0]["keywords"][0])
    themes.groupings = lambda cats, saved=None: [(c, _dup, "saved") for c in cats]
    check("part I: a keyword in two groups never splits the category", push.themed_ad_groups(PKG)[0] is CAT)
    _less = copy.deepcopy(G)
    _less["groups"][1]["keywords"].pop()
    themes.groupings = lambda cats, saved=None: [(c, _less, "saved") for c in cats]
    check("part I: a grouping missing a keyword never splits the category", push.themed_ad_groups(PKG)[0] is CAT)
    themes.groupings = lambda cats, saved=None: (_ for _ in ()).throw(RuntimeError("x"))
    check("part I: an engine that fails never splits the category", push.themed_ad_groups(PKG) == [CAT])
    themes.groupings = lambda cats, saved=None: []
    check("part I: an engine that gives nothing never splits the category", push.themed_ad_groups(PKG) == [CAT])
finally:
    themes.groupings = _orig
try:
    push.themed_ad_groups({})
    _raised = False
except ValueError:
    _raised = True
check("part I: an estimate with no category raises ValueError", _raised)

# ---------------------------------------------------------------------------
# Part J, round 995 (the owner's decisions of Nov 30 2026, items 2 and 3): themed ad groups are the
# default. push.push_groups gives the themed build for a version saved themed and the old build for one
# saved before; one campaign per category sends each category's themed groups in its own campaign.
_svc = {k: v for k, v in _small.items() if k != "negatives"}
_old2 = copy.deepcopy(PKG)
_old2["category"] = push.merge_groups([copy.deepcopy(CAT), copy.deepcopy(_svc)])[0]
_new2 = copy.deepcopy(_old2)
_new2["estimate"] = dict(_new2.get("estimate") or {}, **{push.STRUCTURE_KEY: push.STRUCTURE_THEMED})
check("part J: a version saved before round 995 sends one ad group per category, as before",
      push.push_groups(_old2) == push.ad_groups(_old2) and not push.structure_themed(_old2))
_sg = push.push_groups(_new2)
check("part J: a version saved themed sends the split category's groups and the small one whole",
      [g["name"] for g in _sg] == [f"{CAT['name']}: {n}" for n in _ford] + ["Ford Service"]
      and _sg == push.themed_ad_groups(_new2), [g["name"] for g in _sg])
check("part J: the one category Ford version saved themed sends its 5 groups",
      len(push.push_groups(dict(PKG, estimate=dict(PKG.get("estimate") or {}, ad_group_structure="themed")))) == 5)
_one = push.build_operations(_new2, 5000, _CID, categories=_sg)
check("part J: the one campaign themed build passes preflight",
      not [f for f in push.preflight(_new2, _one) if f["level"] == "block"]
      and _one["summary"]["counts"]["ad_groups"] == 6, [f for f in push.preflight(_new2, _one) if f["level"] == "block"])
_stale = push.build_operations(_new2, 5000, _CID, categories=push.ad_groups(_new2))
check("part J: a one ad group per category build of a themed version blocks",
      "groups_not_split" in [f["code"] for f in push.preflight(_new2, _stale) if f["level"] == "block"])
_bc_old = push.build_campaigns(_old2, 5000, _CID, budgets=[3000, 2000])
check("part J: one campaign per category, saved before: one ad group a campaign, unchanged",
      [c["result"]["summary"]["counts"]["ad_groups"] for c in _bc_old["campaigns"]] == [1, 1]
      and not [f for f in push.campaigns_findings(_bc_old) if f["level"] == "block"])
_bc = push.build_campaigns(_new2, 5000, _CID, budgets=[3000, 2000])
_bcc = [c["result"]["summary"]["counts"] for c in _bc["campaigns"]]
check("part J: one campaign per category, saved themed: the Ford campaign holds its 5 groups, Service 1",
      [c["ad_groups"] for c in _bcc] == [5, 1] and [c["keywords"] for c in _bcc] == [26, 3], _bcc)
_bf = [f for f in push.campaigns_findings(_bc) if f["level"] == "block"]
check("part J: the themed campaigns pass every campaign check", not _bf, _bf)
_bm = push.merge_campaigns(_bc)
_mf = [f for f in push.merged_findings(_bc, _bm) if f["level"] == "block"]
check("part J: the themed campaigns as one request pass the request checks", not _mf, _mf)
_l1 = [op["shared_set_operation"]["create"]["name"] for op in _bc["campaigns"][0]["result"]["operations"]
       if "shared_set_operation" in op]
check("part J: the Ford campaign keeps one list named after the category", _l1 == [f"{CAT['name']} negatives"], _l1)
_bad = copy.deepcopy(_bc)
_fx = _bad["campaigns"][0]
_fx["result"] = push.build_operations(_fx["package"], 3000, _CID, name=_bc["campaigns"][0]["result"]["operations"][0]
                                      .get("campaign_budget_operation", {}).get("create", {}).get("name"))
check("part J: a themed campaign built as one ad group blocks",
      [f for f in push.campaigns_findings(_bad) if f["level"] == "block"])
check("part J: the package is never changed by push_groups or build_campaigns",
      _new2["category"] == push.merge_groups([copy.deepcopy(CAT), copy.deepcopy(_svc)])[0])

print("\nALL GREEN" if not fails else f"\n{len(fails)} FAILED: {', '.join(fails)}")
sys.exit(1 if fails else 0)
