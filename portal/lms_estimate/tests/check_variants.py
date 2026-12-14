"""Three responsive search ads per ad group: the variant maker (round 1047; the owner, Dec 9 2026).
Run: python3 tests/check_variants.py
Part A: the Ford fixture's ad and its themed ad groups. Part B: Google's limits, repeats and edge cases.
Part C runs every library category's ad through it when a library file is present and skips cleanly
when none is. Part D does the same for the Spanish library files (lms_<root>_library_es_<date>.json) with
language "es". No network."""
import glob, json, os, re, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import variants as V  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

def key(ad):
    return (frozenset(h.lower() for h in ad[0]), frozenset(d.lower() for d in ad[1]))

def valid(ad):
    hs, ds = ad
    return (3 <= len(hs) <= 15 and 2 <= len(ds) <= 4 and all(0 < len(h) <= 30 for h in hs)
            and all(0 < len(d) <= 90 for d in ds) and len({h.lower() for h in hs}) == len(hs)
            and len({d.lower() for d in ds}) == len(ds))

PKG = json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8"))
RSA = PKG["category"]["rsa"]
H, D = list(RSA["headlines"]), list(RSA["descriptions"])
KW = ['"new ford hybrid"', '"ford hybrid"', '"ford hybrid cars"']

# A. Ford
ads = V.rsa_variants(H, D, keywords=KW)
check("Ford: three ads", len(ads) == 3, len(ads))
check("ad 1 is the library ad, unchanged and in order", ads[0] == (H, D), ads[0])
check("every ad within Google's limits, no repeats inside an ad", all(valid(a) for a in ads), ads)
check("no two ads the same set of headlines and descriptions", len({key(a) for a in ads}) == 3)
lib_h = {h.lower() for h in H}
used = {h.lower() for a in ads[1:] for h in a[0]}
check("ads 2 and 3 between them use every library headline", lib_h <= used, sorted(lib_h - used))
check("ads 2 and 3 between them use every library description", {d.lower() for d in D} <= {d.lower() for a in ads[1:] for d in a[1]})
# Round 1052 (the owner, Dec 9 2026: "ad copy needs to be focused on benefits customers will get, selling
# them the dream"): ads 2 and 3 lead with benefit lines, then one benefit line on the ad group's keyword.
check("R1052 ad 2 leads with benefit lines, then a benefit line on the first keyword",
      ads[1][0][:3] == ["Get The Result You Want", "Enjoy Real Peace Of Mind", "New Ford Hybrid Made Easy"], ads[1][0][:3])
check("R1052 ad 3 leads with benefit lines, then a benefit line on the second keyword",
      ads[2][0][:3] == ["Feel Confident In Your Choice", "Less Stress, More Time For You", "Ford Hybrid You Can Count On"],
      ads[2][0][:3])
short3 = V.rsa_variants(H, D, keywords=['"ford"'])
check("R1052 the longer keyword template is used when it fits ('Ford Without The Hassle')",
      short3[1][0][2] == "Ford Without The Hassle" and short3[2][0][2] == "Ford You Can Count On", short3[1][0][:3])
check("R1052 a keyword too long for every template is used as it is, after the benefit lines",
      V.rsa_variants(H, D, keywords=['"' + "ab " * 9 + '"'])[1][0][2] == ("Ab " * 9).strip())
echo = ("Compare ", " Near You", "Looking For", " Options")
check("R1052 no keyword echo template in ads 2 and 3 ('Compare ... Options', '... Near You', 'Looking For')",
      not any(e in x for a in ads[1:] for x in a[0] + a[1] for e in echo if x not in H + D))
# Review S1052-6 and S1052-3: words, not spaces, so "free." is caught; Spanish claim words too.
claims = {"best", "guarantee", "guaranteed", "#1", "free", "cheapest", "cheap", "lowest", "top", "approved", "cure",
          "mejor", "gratis", "garantizado", "garantizada", "garantía", "barato", "aprobado", "cura"}
phrases_bad = ("number one", "top rated", "número uno", "el más barato")
bl = [x for lang in V.BENEFIT.values() for tone in lang.values() for v in tone.values()
      for x in ((v,) if isinstance(v, str) else v)]
check("R1052 the benefit lines promise an outcome, never a claim the business has not made (best, free, guaranteed)",
      not [x for x in bl if claims & set(re.findall(r"[\w#]+", x.lower())) or any(p in x.lower() for p in phrases_bad)], bl)
check("R1052 no '!' in a benefit headline and no line in all capitals (Google's editorial rules)",
      not [x for x in bl if not x.endswith(".") and "!" in x] and not [x for x in bl if x.isupper()])
check("R1052 the table of lines is read only (a preview and its send cannot drift)",
      type(V.BENEFIT).__name__ == "mappingproxy" and type(V.BENEFIT["en"]["dream"]).__name__ == "mappingproxy")
# Review B1052-1: law, health, finance, advocacy and funeral categories get the care lines.
check("R1052 tone: law, health, finance, advocacy roots and funeral or weight loss names are care, the rest dream",
      [V.tone_for(["Law", "Divorce Lawyers"]), V.tone_for(["Health Services", "Dentists"]), V.tone_for(["Finance & Insurance"]),
       V.tone_for(["Advocacy"]), V.tone_for(["Home & Garden", "Cremation Services"]), V.tone_for([], "Weight Loss Programs"),
       V.tone_for(["Spa & Beauty", "Botox Injections"]), V.tone_for(PKG["category"]["path"], PKG["category"]["name"]),
       V.tone_for(), V.tone_for("Law"), V.tone_for(["Automotive"], "Funeraria Local"),
       V.tone_for([], "Divorce Lawyers"), V.tone_for([], "Abogados De Inmigración"), V.tone_for([], "Personal Loans")]
      == ["care"] * 7 + ["dream", "dream", "dream", "care", "care", "care", "care"])
care = V.rsa_variants(H, D, keywords=['"divorce lawyer"'], tone="care")
check("R1052 care: ads 2 and 3 lead with the care lines and promise no result",
      care[1][0][:3] == ["Clear Answers, Caring Help", "Talk With Someone Who Listens", "Divorce Lawyer Help"]
      and care[2][0][:3] == ["Support When You Need It", "Feel Informed And Supported", "Divorce Lawyer Support"]
      and not any(x in V.BENEFIT["en"]["dream"]["lead_a"] + V.BENEFIT["en"]["dream"]["lead_b"] for a in care[1:] for x in a[0]),
      [a[0][:3] for a in care[1:]])
check("R1052 care in Spanish", V.rsa_variants(H, D, keywords=['"abogado"'], language="es", tone="care")[1][0][:3]
      == ["Respuestas Claras Y Apoyo", "Habla Con Alguien Que Escucha", "Abogado Con Apoyo"])
check("R1052 an unknown tone falls back to the benefit lines", V.rsa_variants(H, D, keywords=KW, tone="x") == ads)
# Review S1052-5 and S1052-7: the middle template, and a template exactly at the limit.
mid = V.rsa_variants(H, D, keywords=['"x"', '"ford hybrid sedans"'], language="es")   # 18 + 13 = 31 with "de Confianza"
check("R1052 Spanish: '<keyword> Confiable' when '<keyword> de Confianza' does not fit",
      mid[2][0][2] == "Ford Hybrid Sedans Confiable", mid[2][0][:3])
at30 = V.rsa_variants(H, D, keywords=['"' + "abcdefghijk" + '"'])   # "Abcdefghijk Without The Hassle" is 30
check("R1052 a keyword template of exactly 30 characters is kept", at30[1][0][2] == "Abcdefghijk Without The Hassle"
      and len(at30[1][0][2]) == 30, at30[1][0][:3])
brace = V.rsa_variants(H, D, keywords=['"{k} <b>"'])
check("R1052 braces and markup in a keyword stay plain text (only the template is formatted)",
      brace[1][0][2] == "{k} <b> Without The Hassle", brace[1][0][:3])
check("R1052 every benefit and care line fits Google's limits with the keyword slot empty",
      all(len(x.format(k="")) <= (V.DESCRIPTION_MAX if x.endswith(".") else V.HEADLINE_MAX) for x in bl))
check("each variant has at least 8 headlines (Google rates fewer lower)", all(len(a[0]) >= 8 for a in ads[1:]))
check("R1052 English variants carry one benefit description each, in the library's title case",
      [a[1][-1] for a in ads[1:]] == [V.BENEFIT["en"]["dream"]["desc_a"], V.BENEFIT["en"]["dream"]["desc_b"]], [a[1][-1] for a in ads[1:]])
check("the same input gives the same ads (preview and send match)", V.rsa_variants(H, D, keywords=KW) == ads)
check("ads 2 and 3 differ between ad groups (theme)", V.rsa_variants(H, D, keywords=['[ford]'])[1] != ads[1])

# B. limits and edges
es = V.rsa_variants(H, D, keywords=KW, language="es")
words = {"Near", "You", "Shop", "Find", "Today", "Looking", "Explore"}
new_h = [h for a in es[1:] for h in a[0] if h.lower() not in lib_h]   # the library's own copy may say "Today"
check("R1052 Spanish: benefit lines in Spanish, then the keyword lines, no English template words",
      new_h == ["Logra El Resultado Que Buscas", "Disfruta Tu Tranquilidad", "New Ford Hybrid",
                "Decide Con Total Confianza", "Menos Estrés, Más Tiempo Libre", "Ford Hybrid de Confianza"]
      and not any(w in h.split() for h in new_h for w in words), new_h)
check("R1052 Spanish: one Spanish benefit description each, no English one",
      [a[1][-1] for a in es[1:]] == [V.BENEFIT["es"]["dream"]["desc_a"], V.BENEFIT["es"]["dream"]["desc_b"]]
      and all(not d.startswith(("Looking", "Explore", "Picture", "Feel")) for a in es[1:] for d in a[1]))
check("es-US counts as Spanish", V.rsa_variants(H, D, keywords=KW, language="es-US") == es)
long_kw = ['"' + "x" * 31 + '"']
check("a keyword over 30 characters makes no theme headline", all(len(h) <= 30 for a in V.rsa_variants(H, D, keywords=long_kw) for h in a[0]))
check("no keywords: the variants are the split copy alone", all(valid(a) for a in V.rsa_variants(H, D)) and len(V.rsa_variants(H, D)) == 3)
short = V.rsa_variants(["One", "Two", "Three"], ["First line", "Second line"], language="es")
check("a three headline Spanish ad with no keywords never repeats ad 1", len({key(a) for a in short}) == len(short), short)
check("an empty ad gives the empty ad only", V.rsa_variants([], [], keywords=KW)[0] == ([], []) and
      all(valid(a) for a in V.rsa_variants([], [], keywords=KW)[1:]) is True)
check("never more than three ads", len(V.rsa_variants(H * 2, D * 2, keywords=KW * 3)) <= V.ADS_MAX)
check("a repeated library headline is dealt once", all(valid(a) for a in V.rsa_variants(H + [H[0].upper()], D, keywords=KW)[1:]))
check("match marks and plus signs are dropped from theme headlines",
      V.rsa_variants(H, D, keywords=["+ford +hybrid"])[1][0][2] == "Ford Hybrid Without The Hassle")

near = V.rsa_variants(H, D, keywords=['plumber near me', '"plumbers nearby"', 'near me'])
near_h = [h for a in near[1:] for h in a[0] if h.lower() not in lib_h]
check("review R1047-1: place words come off a keyword ('Plumber Near Me Near You' never made)",
      near_h == ["Get The Result You Want", "Enjoy Real Peace Of Mind", "Plumber Without The Hassle",
                 "Feel Confident In Your Choice", "Less Stress, More Time For You", "Plumbers You Can Count On"], near_h)
check("review R1047-1: no description says 'near me'", not any("near me" in d.lower() for a in near for d in a[1]))
svc = [h for a in V.rsa_variants(H, D, keywords=['"divorce lawyer"'])[1:] for h in a[0] if h.lower() not in lib_h]
check("review R1047-2: no 'Shop' or 'Find ... Today' on a service", not any(h.startswith(("Shop ", "Find ")) for h in svc), svc)
check("review R1047-3: short forms stay capitals", V._title("hvac repair") == "HVAC Repair" and V._title("ac unit") == "AC Unit")
check("short forms seen in the library stay capitals (LGBT)", V._title("lgbt rights organization") == "LGBT Rights Organization")
check("review R1047-3: typed capitals are not kept", V._title("FREE QUOTE") == "Free Quote")
check("review R1047-3: Spanish small words stay small", V._title("reparación de techos", english=False) == "Reparación de Techos")
spaced = V.rsa_variants(["One  Two", "Three", "Four"], ["A b", "C d"], language="es")
fold = lambda ad: (frozenset(" ".join(h.split()).lower() for h in ad[0]), frozenset(" ".join(d.split()).lower() for d in ad[1]))
check("review R1047-5: the repeat check folds spacing as preflight does (no variant equals ad 1 but for spaces)",
      len({fold(a) for a in spaced}) == len(spaced), spaced)

# C. every library category (skips cleanly with no library)
files = [f for f in glob.glob(os.path.join(ROOT, "data", "library", "lms_*_library_*.json")) if "_es_" not in f]
if not files:
    print("SKIP library categories: no library file in data/library/")
else:
    bad, three, n, lead, echoed, cares = [], 0, 0, 0, [], 0
    for f in files:
        for cat in json.load(open(f, encoding="utf-8")).get("categories", []):
            r = cat.get("rsa") or []
            if not cat.get("pos") or not r:
                continue
            h, d = r[0].get("h", []) or [], r[0].get("d", []) or []
            if not valid((h, d)):
                continue   # a library ad the push would refuse anyway; ad 1 is never changed
            n += 1
            tone = V.tone_for(cat.get("path"), cat.get("name"))
            cares += tone == "care"
            out = V.rsa_variants(h, d, keywords=cat.get("pos", [])[:5], tone=tone)
            three += len(out) == 3
            if not all(valid(a) for a in out[1:]) or len({key(a) for a in out}) != len(out):
                bad.append(cat.get("name"))
            lib = set(h) | set(d)
            T = V.BENEFIT["en"][tone]
            lead += all(a[0][:2] == list(T["lead_a" if i == 1 else "lead_b"]) for i, a in enumerate(out) if i)
            ph = V._theme_phrases(cat.get("pos", [])[:5])
            ok = set(T["lead_a"] + T["lead_b"]) | {T["desc_a"], T["desc_b"]}
            ok |= {t.format(k=x) for x in ph for t in T["kw_a"] + T["kw_b"]}
            libf = {" ".join(x.split()).lower() for x in lib}   # _clean folds the library's own spacing
            echoed += [x for a in out[1:] for x in a[0] + a[1] if x.lower() not in libf and x not in ok]
    check(f"library: every variant valid and distinct ({n} categories)", not bad, bad[:5])
    check(f"R1052 library: ads 2 and 3 lead with the benefit lines ({lead} of {n})", lead == n, lead)
    check("R1052 library: every new line is a benefit line or a benefit line on the keyword (no other template)", not echoed, echoed[:5])
    check(f"R1052 library: law, health, finance, advocacy and funeral categories get the care lines ({cares} of {n})",
          900 <= cares <= 1300, cares)
    check(f"library: three ads for nearly every category ({three} of {n})", three >= 0.98 * n, three)

# D. every Spanish library category (round 1048 follow up; skips cleanly with no Spanish library). A Spanish
# estimate's variants add only the ad group's keywords: no English template word may appear in a line the
# library ad does not already have.
es_files = glob.glob(os.path.join(ROOT, "data", "library", "lms_*_library_es_*.json"))
if not es_files:
    print("SKIP Spanish library categories: no Spanish library file in data/library/")
else:
    english = {"near", "you", "shop", "find", "looking", "explore", "compare", "options", "contact", "get", "touch"}
    bad, words, three, n = [], [], 0, 0
    for f in es_files:
        for cat in json.load(open(f, encoding="utf-8")).get("categories", []):
            r = cat.get("rsa") or []
            if not cat.get("pos") or not r:
                continue
            h, d = r[0].get("h", []) or [], r[0].get("d", []) or []
            if not valid((h, d)):
                continue
            n += 1
            out = V.rsa_variants(h, d, keywords=cat.get("pos", [])[:5], language="es",
                                 tone=V.tone_for(cat.get("path"), cat.get("name")))
            three += len(out) == 3
            if out[0] != (list(h), list(d)) or not all(valid(a) for a in out[1:]) or len({key(a) for a in out}) != len(out):
                bad.append(cat.get("name"))
            lib = {x.lower() for x in h} | {x.lower() for x in d}
            words += [x for a in out[1:] for x in a[0] + a[1]
                      if x.lower() not in lib and english & set(x.lower().split())]
    check(f"Spanish library: ad 1 unchanged, every variant valid and distinct ({n} categories)", not bad, bad[:5])
    check("Spanish library: no English template word in any new line", not words, words[:5])
    check(f"Spanish library: three ads for nearly every category ({three} of {n})", three >= 0.98 * n, three)

print(f"\n{'ALL GREEN' if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
