"""Three responsive search ads per ad group (round 1047; the owner, Dec 9 2026: "I need three RSA ads per ad
group", and "it has to be a variant: go through all the ad copy and make two more variants").

The category library carries one RSA per category (5,784 of 5,787 categories; about 10 to 14 headlines and 4
descriptions). `rsa_variants` keeps that ad as ad 1, exactly as the push has always sent it, and makes ads 2
and 3 from the same copy:

  * the library headlines are dealt alternately into two halves, so between them ads 2 and 3 use every
    headline, and each is topped up from the other half to at least TARGET_HEADLINES;
  * the library descriptions are dealt the same way (1st and 3rd to ad 2, 2nd and 4th to ad 3);
  * each variant leads with benefit headlines (round 1052, the owner Dec 9 2026: "selling them the dream"),
    then one benefit headline built on the ad group's own keyword, so ad 2 and ad 3 differ from ad 1, from
    each other and between ad groups: ad 2 "Get The Result You Want", "Enjoy Real Peace Of Mind",
    "<keyword> Without The Hassle"; ad 3 "Feel Confident In Your Choice", "Less Stress, More Time For You",
    "<second keyword> You Can Count On". Place words ("near me") come off a keyword first. Each variant
    also gets one benefit description. Spanish estimates get the same in Spanish (BENEFIT["es"]). Law,
    health, finance and advocacy categories, and funeral, weight loss and similar names, get the "care"
    lines instead (clear answers and support, no promised result; tone_for, review B1052-1).

Every text is checked against Google's limits (30 characters a headline, 90 a description, 3 to 15
headlines, 2 to 4 descriptions) and repeats are dropped, case blind. A variant that cannot meet the limits,
or that would be the same set of headlines and descriptions as an ad before it, is left out, so an ad group
gets 1, 2 or 3 ads and never two of the same ad. Deterministic: the same copy and keywords give the same
ads every time, so a preview and its send match. Standard library only."""

from types import MappingProxyType

HEADLINE_MAX, DESCRIPTION_MAX = 30, 90
HEADLINES_MIN, HEADLINES_MAX = 3, 15
DESCRIPTIONS_MIN, DESCRIPTIONS_MAX = 2, 4
ADS_MAX = 3            # Google serves up to 3 enabled responsive search ads in one ad group
TARGET_HEADLINES = 8   # Google rates an RSA with fewer headlines lower; top a half up to this


def _keyword_text(raw):
    """The words of a keyword without its match type marks ('[x]', '"x"', bare)."""
    s = str(raw or "").strip()
    if len(s) >= 2 and ((s[0] == "[" and s[-1] == "]") or (s[0] == '"' and s[-1] == '"')):
        s = s[1:-1]
    return " ".join(s.replace("+", " ").split())


# Review R1047-1: a keyword that ends in where the searcher is ("plumber near me") would read "Plumber Near Me
# Near You"; the place words are taken off before the keyword becomes a headline, and nothing is left of
# a keyword that was only place words.
PLACE_TAILS = ("near me now", "near me", "nearby", "near you", "close to me", "close by", "in my area", "around me",
               "cerca de mi", "cerca de mí", "cerca")
# Review R1047-3: title case as the library writes its copy, but known short forms stay capitals, typed all
# capitals are not kept (Google limits excessive capitals), and Spanish small words stay small.
ACRONYMS = {"ac", "hvac", "suv", "suvs", "atv", "rv", "bmw", "dui", "dwi", "cpa", "irs", "llc", "tv", "usa", "er",
            "ada", "it", "ev", "evs", "gmc", "lgbt", "lgbtq", "seo", "ppc", "cdl", "ged", "mri", "dds", "ent", "ob", "gyn", "pc", "hoa"}
SMALL_ES = {"de", "del", "la", "las", "el", "los", "y", "e", "en", "para", "con", "por", "a", "al", "o", "u"}


def _title(text, english=True):
    out = []
    for i, w in enumerate(text.split()):
        lw = w.lower()
        if lw in ACRONYMS:
            out.append(lw.upper())
        elif i and not english and lw in SMALL_ES:
            out.append(lw)
        else:
            out.append(lw[:1].upper() + lw[1:])
    return " ".join(out)


def _strip_place(text):
    t = " ".join(text.split())
    low = t.lower()
    for tail in PLACE_TAILS:
        if low == tail:
            return ""
        if low.endswith(" " + tail):
            return t[: -len(tail) - 1].rstrip()
    return t


def _clean(items, limit):
    """Texts in order, trimmed, within the limit, repeats dropped case blind."""
    out, seen = [], set()
    for x in items:
        t = " ".join(str(x or "").split())
        if t and len(t) <= limit and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def _theme_phrases(keywords, english=True, limit=HEADLINE_MAX):
    """The ad group's keywords as title case phrases, place words off, in keyword order, each a headline."""
    return _clean((_title(_strip_place(_keyword_text(k)), english) for k in keywords or ()), limit)


# Round 1052 (the owner, Dec 9 2026: "ad copy needs to be focused on benefits customers will get, selling them
# the dream"). Ads 2 and 3 lead with what the customer gets (the result, the feeling, the time saved), not with
# a keyword echo such as "Compare Ford Hybrid Options". The lines have to read right for all 5,786 library
# categories (a plumber, a Ford dealer, an amusement park, an advocacy group), so they promise an outcome and
# never a fact the business has not stated (no prices, no guarantees, no "best"). Title case and, in Spanish,
# the informal "tu" form, as the library writes its own copy. Each ad then carries one benefit headline built
# on the ad group's own keyword, so the ad stays relevant to the search and differs between ad groups.
def _frozen(d):
    """Review S1052-1: read only, so nothing that imports this module can change what a preview and its send
    build."""
    return MappingProxyType({k: _frozen(v) if isinstance(v, dict) else v for k, v in d.items()})


BENEFIT = _frozen({
    "en": {
        "dream": {
            "lead_a": ("Get The Result You Want", "Enjoy Real Peace Of Mind"),
            "lead_b": ("Feel Confident In Your Choice", "Less Stress, More Time For You"),
            "kw_a": ("{k} Without The Hassle", "{k} Made Easy", "{k}"),
            "kw_b": ("{k} You Can Count On", "{k} You Can Trust", "{k}"),
            "desc_a": "Picture The Result You Want. We Help You Get There, Step By Step.",
            "desc_b": "Feel Confident From Start To Finish. Enjoy The Outcome You Came For, Without The Stress.",
        },
        "care": {
            "lead_a": ("Clear Answers, Caring Help", "Talk With Someone Who Listens"),
            "lead_b": ("Support When You Need It", "Feel Informed And Supported"),
            "kw_a": ("{k} Questions Answered", "{k} Help", "{k}"),
            "kw_b": ("{k} Help When You Need It", "{k} Support", "{k}"),
            "desc_a": "Get Clear Answers And Caring Help. Talk With Someone Who Takes The Time To Listen.",
            "desc_b": "Feel Informed And Supported At Every Step. Reach Out Whenever You Are Ready.",
        },
    },
    "es": {
        "dream": {
            "lead_a": ("Logra El Resultado Que Buscas", "Disfruta Tu Tranquilidad"),
            "lead_b": ("Decide Con Total Confianza", "Menos Estrés, Más Tiempo Libre"),
            "kw_a": ("{k} Sin Complicaciones", "{k}"),
            "kw_b": ("{k} de Confianza", "{k} Confiable", "{k}"),
            "desc_a": "Imagina El Resultado Que Quieres. Te Ayudamos A Lograrlo, Paso A Paso.",
            "desc_b": "Siente Confianza De Principio A Fin. Disfruta El Resultado Que Buscas, Sin Estrés.",
        },
        "care": {
            "lead_a": ("Respuestas Claras Y Apoyo", "Habla Con Alguien Que Escucha"),
            "lead_b": ("Apoyo Cuando Lo Necesitas", "Infórmate Con Confianza"),
            "kw_a": ("{k} Con Apoyo", "{k}"),
            "kw_b": ("{k} Cuando Lo Necesitas", "{k}"),
            "desc_a": "Recibe Respuestas Claras Y Apoyo Humano. Habla Con Alguien Que Te Escucha.",
            "desc_b": "Recibe Información Y Acompañamiento En Cada Paso. Contáctanos Cuando Quieras.",
        },
    },
})

# Review B1052-1: a promised result reads wrong, and can break advertising rules, for a lawyer (bar rules on
# promised outcomes), a clinic or a weight loss program (health outcome claims), a lender (implied approval)
# and a funeral home. Those categories get the "care" lines: clear answers and support, no outcome promised.
CARE_ROOTS = frozenset({"law", "health services", "finance & insurance", "advocacy"})
CARE_WORDS = ("funeral", "cremat", "hospice", "cemeter", "mortuar", "burial", "memorial", "grief", "church",
              "worship", "bail", "bankrupt", "rehab", "addiction", "weight loss", "botox", "injectab",
              "attorney", "lawyer", "clinic", "loan",
              "funeraria", "cremaci", "cementerio", "iglesia", "fianza", "bancarrota", "adicci", "abogad", "clínica",
              "préstamo")


def tone_for(path=(), name=""):
    """"care" for a category whose library path starts at a CARE_ROOTS root or whose name or path holds a
    CARE_WORDS word; "dream" (the benefit lines) for every other category, and when nothing is known."""
    parts = [str(x) for x in path] if isinstance(path, (list, tuple)) else []
    if parts and " ".join(parts[0].split()).lower() in CARE_ROOTS:
        return "care"
    text = " ".join(parts + [str(name or "")]).lower()
    return "care" if any(w in text for w in CARE_WORDS) else "dream"


def _lines(english, tone):
    lang = BENEFIT["en" if english else "es"]
    return lang.get(tone) or lang["dream"]


def _with_keyword(templates, phrase):
    """The first template that fits HEADLINE_MAX with this keyword in it; "" when none does or there is no
    keyword. Only the fixed template is formatted; the keyword is a value, so braces in it stay text."""
    if not phrase:
        return ""
    for t in templates:
        h = t.format(k=phrase)
        if len(h) <= HEADLINE_MAX:
            return h
    return ""


def _theme_headlines(phrases, english, tone="dream"):
    """(headlines for ad 2, headlines for ad 3): benefit lines first, then one benefit line on the keyword.
    Ad 2 builds on the first keyword, ad 3 on the second (the first when there is only one)."""
    b = _lines(english, tone)
    k1 = phrases[0] if phrases else ""
    k2 = phrases[1] if len(phrases) > 1 else k1
    a = list(b["lead_a"]) + [_with_keyword(b["kw_a"], k1)]
    c = list(b["lead_b"]) + [_with_keyword(b["kw_b"], k2)]
    return _clean(a, HEADLINE_MAX), _clean(c, HEADLINE_MAX)


def _theme_descriptions(phrases, english, tone="dream"):
    """One benefit description each for ads 2 and 3, in English and in Spanish."""
    b = _lines(english, tone)
    a, c = b["desc_a"], b["desc_b"]
    return (a if len(a) <= DESCRIPTION_MAX else ""), (c if len(c) <= DESCRIPTION_MAX else "")


def _fold(text):
    return " ".join(str(text).split()).casefold()


def _key(heads, descs):
    """Review R1047-5: the same fold (spacing and case) as the push preflight's duplicate_ad."""
    return (frozenset(_fold(h) for h in heads), frozenset(_fold(d) for d in descs))


def _fits(heads, descs):
    return (HEADLINES_MIN <= len(heads) <= HEADLINES_MAX and DESCRIPTIONS_MIN <= len(descs) <= DESCRIPTIONS_MAX
            and all(len(h) <= HEADLINE_MAX for h in heads) and all(len(d) <= DESCRIPTION_MAX for d in descs))


def _half(theme, own, other):
    """Theme headlines first, then this half, topped up from the other half to TARGET_HEADLINES."""
    heads = _clean(list(theme) + list(own), HEADLINE_MAX)
    for h in other:
        if len(heads) >= TARGET_HEADLINES:
            break
        heads = _clean(heads + [h], HEADLINE_MAX)
    return heads[:HEADLINES_MAX]


def rsa_variants(heads, descs, *, keywords=(), language="en", tone="dream"):
    """[(headlines, descriptions)]: ad 1 is the library ad as given (unchanged); ads 2 and 3 are variants
    from all of its copy and the ad group's keywords. 1 to ADS_MAX ads, no two the same. `tone` is
    tone_for(the category's path, its name): "dream" (benefit lines) or "care" (review B1052-1)."""
    first = ([str(h) for h in heads or ()], [str(d) for d in descs or ()])
    ads = [first]
    lib_h = _clean(first[0], HEADLINE_MAX)
    lib_d = _clean(first[1], DESCRIPTION_MAX)
    english = str(language or "en").lower().split("-")[0].split("_")[0] in ("en", "")
    phrases = _theme_phrases(keywords, english)
    th_a, th_b = _theme_headlines(phrases, english, tone)
    td_a, td_b = _theme_descriptions(phrases, english, tone)
    h_even, h_odd = lib_h[0::2], lib_h[1::2]
    d_even, d_odd = lib_d[0::2], lib_d[1::2]
    cands = []
    for theme, own, other, d_own, d_other, td in ((th_a, h_even, h_odd, d_even, d_odd, td_a),
                                                  (th_b, h_odd, h_even, d_odd, d_even, td_b)):
        hs = _half(theme, own, other)
        ds = _clean(list(d_own) + ([td] if td else []), DESCRIPTION_MAX)
        for d in d_other:   # at least two descriptions
            if len(ds) >= DESCRIPTIONS_MIN:
                break
            ds = _clean(ds + [d], DESCRIPTION_MAX)
        cands.append((hs, ds[:DESCRIPTIONS_MAX]))
    seen = {_key(*first)}
    for hs, ds in cands:
        if len(ads) >= ADS_MAX or not _fits(hs, ds) or _key(hs, ds) in seen:
            continue
        seen.add(_key(hs, ds))
        ads.append((hs, ds))
    return ads
