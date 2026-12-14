"""Check a Spanish library file against the English file it was translated from (round 746).

  python3 tools/check_translation.py <english.json> <spanish.json> [names.json]

Prints one PASS or FAIL line per check, then the counts, and exits 1 when any
check failed. Run it before a `lms_<root>_library_es_<date>.json` file is
dropped in data/library/: the loader trusts the file's shape, this is what
says the translation still lines up with the English export, keyword for
keyword and ad for ad, and fits Google's limits.

names.json (optional) is a JSON list of words that count as names (brands,
places, people). A keyword that is word for word the English one must be
listed in the category's posKept, unless every word of it is a name from that
list or has no letters ("ford f 150"): those cannot be translated, so they
need no listing.

Tests call check(english_doc, spanish_doc, names=None) -> (fails, stats).
Standard library only. Reads the two files, writes nothing.
"""
import json
import os
import sys
import unicodedata

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import negatives  # noqa: E402

HEADLINE_MAX = 30       # Google's limit for a responsive search ad headline
DESCRIPTION_MAX = 90    # and for a description
KEYWORD_MAX_CHARS = 80  # Google's keyword limits, the same as push.KEYWORD_MAX_CHARS
KEYWORD_MAX_WORDS = 10  # and push.KEYWORD_MAX_WORDS (round 817, Codex C800-1)
SHOWN = 20              # FAIL lines printed per check; the rest are counted

# Every failure text starts with one of these names and ": ", so the command
# line can print one PASS or FAIL line per check and tests can ask which check
# caught a mistake.
CHECKS = (
    "shape",                # both documents are library exports the checks can read
    "header",               # language, translated, exported
    "categories",           # same ids, names and paths in the same order
    "keyword count",
    "ad count",             # same number of ads, headlines and descriptions
    "match type",           # same wrapper as the English keyword at the same index
    "keyword case",         # lowercase, not empty
    "keyword length",       # at most 80 characters and 10 words without the match type marks, as preflight blocks
    "headline length",
    "description length",
    "empty text",
    "exclamation",          # none in a headline, at most one in a description
    "brace",                # no { or } anywhere: an ad customizer left in would be sent as is
    "dictionary",           # the English negatives keep their indexes
    "english negatives",    # every English negative of a category is still on it, or in negDropped with a reason
    "english negative blocks",   # no English negative blocks a translated keyword it did not block in English
    "conflict",             # a Spanish negative would block a Spanish keyword
    "duplicate keyword",
    "kept in english",      # identical to the English and not listed in posKept
)


def fold(text):
    """Lowercase with the accents taken off.

    Google treats "camión" and "camion" as the same search, so a negative
    blocks a keyword whichever way either one is spelled; the conflict check
    compares both sides this way."""
    return "".join(ch for ch in unicodedata.normalize("NFD", text.lower()) if not unicodedata.combining(ch))


def wrapper(keyword):
    """The match type marks of a keyword: ("[", "]") exact, ('"', '"') phrase, ("", "") broad."""
    return (keyword[:1] if keyword[:1] in ('[', '"') else "", keyword[-1:] if keyword[-1:] in (']', '"') else "")


def bare(keyword):
    """A keyword without its match type marks."""
    return keyword.strip('[]"').strip()


def plain(negative):
    """A negative as the conflict checks compare it: accents off, no match type
    marks, every run of white space (a non breaking space too) as one space.
    Review R746-O1: a padded or quoted negative slipped past the phrase match."""
    return " ".join(fold(bare(negative)).split())


def _ads(cat):
    """A category's ads as [(headlines, descriptions)], from the exporter's {h, d} or the package shape."""
    rsa = cat.get("rsa") or []
    out = []
    for ad in (rsa if isinstance(rsa, list) else [rsa]):
        if isinstance(ad, dict):
            out.append((list(ad.get("h", ad.get("headlines")) or []), list(ad.get("d", ad.get("descriptions")) or [])))
    return out


def _texts(v):
    return v if isinstance(v, list) and all(isinstance(x, str) for x in v) else None


def _shape(doc, which):
    """Why a document cannot be checked, or "" when it can."""
    if not isinstance(doc, dict) or not isinstance(doc.get("categories"), list) \
            or _texts(doc.get("negativeDictionary")) is None:
        return f"{which} file is not a library export: categories and negativeDictionary are required"
    for c in doc["categories"]:
        if not isinstance(c, dict) or "id" not in c or isinstance(c["id"], bool) or not isinstance(c["id"], (int, str)):
            return f"{which} file has a category without a usable id"
        if c.get("pos") is not None and _texts(c["pos"]) is None:
            return f"{which} file: category {c['id']}: pos must be a list of text"
        if not isinstance(c.get("neg") or [], list):
            return f"{which} file: category {c['id']}: neg must be a list"
        rsa = c.get("rsa") or []
        for ad in (rsa if isinstance(rsa, list) else [rsa]):
            if not isinstance(ad, dict) or any(ad.get(k) is not None and _texts(ad[k]) is None
                                               for k in ("h", "d", "headlines", "descriptions")):
                return f"{which} file: category {c['id']}: each ad must hold lists of text"
            # Review R746-B3: the loader reads "headlines" before "h" and this
            # checker read "h" first, so an ad holding both could be checked on
            # one pair and served from the other. One style per ad.
            if ("h" in ad and "headlines" in ad) or ("d" in ad and "descriptions" in ad):
                return f"{which} file: category {c['id']}: an ad holds both h/d and headlines/descriptions"
    return ""


def check(english_doc, spanish_doc, names=None):
    """(fails, stats) for a Spanish library document against its English one.

    fails is a list of texts, each starting with a name from CHECKS; empty
    means the file may be dropped in data/library/. stats counts what was
    looked at. `names` is a list of words that count as names (see the top of
    this file)."""
    fails = []
    stats = {"categories": 0, "keywords": 0, "headlines": 0, "descriptions": 0,
             "keywords_identical": 0, "keywords_kept": 0, "keywords_names_only": 0, "keywords_unlisted": 0,
             "kept_but_changed": 0, "negatives_english": 0, "negatives_spanish": 0,
             "english_negative_blocks": 0}

    def fail(kind, text):
        fails.append(f"{kind}: {text}")

    for doc, which in ((english_doc, "the English"), (spanish_doc, "the Spanish")):
        why = _shape(doc, which)
        if why:
            fail("shape", why)
    if fails:
        return fails, stats
    en, es = english_doc, spanish_doc

    # Header: the file says it is Spanish and which English export it came from.
    if es.get("language") != "es":
        fail("header", f'"language" must be "es" (got {es.get("language")!r})')
    tr = es.get("translated")
    if not isinstance(tr, dict):
        fail("header", 'the "translated" object is missing')
    else:
        for key in ("by", "source_exported"):
            if not isinstance(tr.get(key), str) or not tr[key].strip():
                fail("header", f'"translated" must say "{key}"')
        if isinstance(tr.get("source_exported"), str) and tr["source_exported"] != en.get("exported"):
            fail("header", f'translated from another export: source_exported is {tr["source_exported"]!r}, '
                           f'the English file was exported {en.get("exported")!r}')
    if es.get("exported") != en.get("exported"):
        fail("header", f'"exported" must be the English file\'s ({en.get("exported")!r}), got {es.get("exported")!r}')

    # Dictionary: the English entries first, in the same order, so every
    # English index means the same negative in both files.
    en_dict, es_dict = en["negativeDictionary"], es["negativeDictionary"]
    count = es.get("negativeEnglishCount")
    if isinstance(count, bool) or not isinstance(count, int) or count != len(en_dict):
        fail("dictionary", f"negativeEnglishCount must be {len(en_dict)} (the size of the English dictionary), got {count!r}")
    count = len(en_dict)
    if es_dict[:count] != en_dict:
        first = next((i for i, (a, b) in enumerate(zip(en_dict, es_dict)) if a != b), min(len(en_dict), len(es_dict)))
        fail("dictionary", f"the first {count} entries must equal the English dictionary; they differ from index {first}")
    stats["negatives_english"] = count
    stats["negatives_spanish"] = max(0, len(es_dict) - count)
    for i, text in enumerate(es_dict[count:], count):
        if "{" in text or "}" in text:
            fail("brace", f"Spanish negative {i} holds a brace: {text!r}")
        if not text.strip():
            fail("empty text", f"Spanish negative {i} is empty")

    en_ids = [c["id"] for c in en["categories"]]
    es_ids = [c["id"] for c in es["categories"]]
    if en_ids != es_ids:
        in_en, in_es = set(map(str, en_ids)), set(map(str, es_ids))
        gone = [i for i in en_ids if str(i) not in in_es]
        new = [i for i in es_ids if str(i) not in in_en]
        fail("categories", f"the category ids differ or are in another order "
                           f"({len(gone)} missing: {gone[:5]}, {len(new)} not in the English: {new[:5]})")
    name_words = {fold(w) for w in (names or []) if isinstance(w, str)}

    def untranslatable(keyword):
        """Every word is a name from the list or has no letters, so there is nothing to translate."""
        words = bare(keyword).split()
        return bool(words) and all(not any(ch.isalpha() for ch in w) or fold(w) in name_words
                                   or fold(w).strip(".,'-") in name_words for w in words)

    es_by_id = {}
    for c in es["categories"]:
        es_by_id.setdefault(c["id"], c)
    for ec in en["categories"]:
        sc = es_by_id.get(ec["id"])
        if sc is None:
            continue   # already reported under "categories"
        stats["categories"] += 1
        who = f"category {ec['id']} ({ec.get('name', '')})"
        if sc.get("name") != ec.get("name") or sc.get("path") != ec.get("path"):
            fail("categories", f"{who}: the name and path must stay as in the English file")

        # Keywords.
        en_pos, es_pos = ec.get("pos") or [], sc.get("pos") or []
        stats["keywords"] += len(es_pos)
        kept = sc.get("posKept")
        kept = [] if kept is None else kept
        if not isinstance(kept, list) or any(isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < len(es_pos)
                                             for i in kept):
            fail("kept in english", f"{who}: posKept must be a list of indexes into pos")
            kept = []
        kept = set(kept)
        if len(en_pos) != len(es_pos):
            fail("keyword count", f"{who}: {len(es_pos)} keywords, the English has {len(en_pos)}")
        for i, (a, b) in enumerate(zip(en_pos, es_pos)):
            if wrapper(a) != wrapper(b):
                fail("match type", f"{who}: keyword {i} {b!r} lost the match type of {a!r}")
            if b != b.lower():
                fail("keyword case", f"{who}: keyword {i} {b!r} is not lowercase")
            if not bare(b):
                fail("empty text", f"{who}: keyword {i} is empty")
            if len(bare(b)) > KEYWORD_MAX_CHARS or len(bare(b).split()) > KEYWORD_MAX_WORDS:
                fail("keyword length", f"{who}: keyword {i} {b!r} has {len(bare(b))} characters and "
                                       f"{len(bare(b).split())} words (limits {KEYWORD_MAX_CHARS} and {KEYWORD_MAX_WORDS})")
            if "{" in b or "}" in b:
                fail("brace", f"{who}: keyword {i} holds a brace: {b!r}")
            if a == b:
                stats["keywords_identical"] += 1
                if i in kept:
                    stats["keywords_kept"] += 1
                elif untranslatable(b):
                    stats["keywords_names_only"] += 1
                else:
                    stats["keywords_unlisted"] += 1
                    fail("kept in english", f"{who}: keyword {i} {b!r} is the English keyword and is not in posKept")
            elif i in kept:
                stats["kept_but_changed"] += 1   # counted, not failed: a kept keyword may have had a typo fixed
        extra = (len(es_pos) - len(set(es_pos))) - (len(en_pos) - len(set(en_pos)))
        if extra > 0:
            seen, twice = set(), []
            for p in es_pos:
                if p in seen and p not in twice:
                    twice.append(p)
                seen.add(p)
            fail("duplicate keyword", f"{who}: {extra} more repeated keywords than the English has: {twice[:5]}")

        # Ads.
        en_ads, es_ads = _ads(ec), _ads(sc)
        if len(en_ads) != len(es_ads):
            fail("ad count", f"{who}: {len(es_ads)} ads, the English has {len(en_ads)}")
        for n, ((eh, ed), (sh, sd)) in enumerate(zip(en_ads, es_ads)):
            if len(eh) != len(sh):
                fail("ad count", f"{who}: ad {n} has {len(sh)} headlines, the English has {len(eh)}")
            if len(ed) != len(sd):
                fail("ad count", f"{who}: ad {n} has {len(sd)} descriptions, the English has {len(ed)}")
        for n, (sh, sd) in enumerate(es_ads):
            stats["headlines"] += len(sh)
            stats["descriptions"] += len(sd)
            for what, texts, limit in (("headline", sh, HEADLINE_MAX), ("description", sd, DESCRIPTION_MAX)):
                for i, t in enumerate(texts):
                    where = f"{who}: ad {n} {what} {i}"
                    if len(t) > limit:
                        fail(f"{what} length", f"{where} is {len(t)} characters (limit {limit}): {t!r}")
                    if not t.strip():
                        fail("empty text", f"{where} is empty")
                    if "{" in t or "}" in t:
                        fail("brace", f"{where} holds a brace: {t!r}")
                    if what == "headline" and ("!" in t or "¡" in t):
                        fail("exclamation", f"{where} holds an exclamation mark: {t!r}")
                    if what == "description" and t.count("!") > 1:
                        fail("exclamation", f"{where} holds {t.count('!')} exclamation marks (limit 1): {t!r}")

        # Negatives.
        en_neg, es_neg = ec.get("neg") or [], sc.get("neg") or []
        # None is a negative the old exporter lost (the loader sets such a
        # category aside); it is the English file's problem, so it is let through.
        bad = [i for i in es_neg if i is not None
               and (isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < len(es_dict))]
        if bad:
            fail("english negatives", f"{who}: neg points outside the dictionary: {bad[:5]}")
            continue
        # Review R746-B4: a null the translation added would make the loader
        # set the whole category aside, so the Spanish list may hold only the
        # nulls the English list already has.
        if sum(1 for i in es_neg if i is None) != sum(1 for i in en_neg if i is None):
            fail("english negatives", f"{who}: neg holds a lost negative (null) the English category does not have")
            continue
        have = set(es_neg)
        lost = [i for i in en_neg if i not in have]
        # negDropped: English negatives taken off this category on purpose,
        # because in Spanish they would block one of its own keywords ("motor"
        # is a fine English negative beside "motorcycle engine parts" and blocks
        # "refacciones de motor de motocicleta"). Only such a block excuses a
        # drop, so the list cannot be used to thin the English negatives.
        dropped = sc.get("negDropped") or []
        if not isinstance(dropped, list) or any(isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < count
                                                for i in dropped):
            fail("english negatives", f"{who}: negDropped must be a list of indexes into the English dictionary")
            dropped = []
        if dropped:
            folded = [fold(p) for p in es_pos]
            blocks = {n for n, _p in negatives.conflicts(folded, [plain(en_dict[i]) for i in dropped])}
            idle = [en_dict[i] for i in dropped if plain(en_dict[i]) not in blocks or i not in en_neg]
            if idle:
                fail("english negatives", f"{who}: negDropped lists negatives that block no Spanish keyword: {idle[:5]}")
            still = [en_dict[i] for i in dropped if i in have]
            if still:
                fail("english negatives", f"{who}: negDropped lists negatives that are still on the category: {still[:5]}")
            stats["english_negatives_dropped"] = stats.get("english_negatives_dropped", 0) + len(dropped)
            lost = [i for i in lost if i not in set(dropped)]
        if lost:
            shown = [en_dict[i] for i in lost[:5] if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < count]
            fail("english negatives", f"{who}: {len(lost)} English negatives were dropped: {shown}")
        # Accents off on both sides (see fold). negatives.conflicts strips the
        # match type marks and lowercases; it answers with the folded texts,
        # so the original spellings are looked up again for the message.
        spanish = [es_dict[i] for i in es_neg if i is not None and i >= count]
        spell_n, spell_p = {}, {}
        for t in spanish:
            if plain(t):   # an empty negative is the empty text check's to report
                spell_n.setdefault(plain(t), t)
        folded_pos = [fold(p) for p in es_pos]
        for p in es_pos:
            spell_p.setdefault(fold(bare(p)), p)
        for n, p in negatives.conflicts(folded_pos, list(spell_n)):
            fail("conflict", f"{who}: the Spanish negative {spell_n[n]!r} would block the keyword {spell_p.get(p, p)!r}")
        # Counted only: an English negative that blocks a translated keyword
        # ("auto" beside "seguro de auto"). The English library has such
        # blocks of its own, so this is for the translator to read, not a failure.
        english = {plain(es_dict[i]) for i in es_neg if i is not None and i < count} - {""}
        blocked = {p for _n, p in negatives.conflicts(folded_pos, sorted(english))}
        stats["english_negative_blocks"] += len(blocked)
        # A block the English category does not have is new with the
        # translation: the keyword would never run. That one fails; the fix is
        # another wording or the negative in negDropped.
        own = {n for n, _p in negatives.conflicts([fold(p) for p in (ec.get("pos") or [])], sorted(english))}
        fresh = sorted({n for n, _p in negatives.conflicts(folded_pos, sorted(english))} - own)
        if fresh:
            fail("english negative blocks", f"{who}: English negatives {fresh[:5]} would block translated keywords "
                                            f"they do not block in English")

    by_check = {}
    for f in fails:
        kind = f.split(": ", 1)[0]
        by_check[kind] = by_check.get(kind, 0) + 1
    stats["failed"] = by_check
    return fails, stats


def _load(path):
    with open(path, encoding="utf-8-sig") as fh:
        return json.load(fh)


def main(argv):
    if len(argv) not in (3, 4):
        print(__doc__.strip().split("\n\n")[1].strip())
        return 2
    try:
        en, es = _load(argv[1]), _load(argv[2])
        names = _load(argv[3]) if len(argv) == 4 else None
    except (OSError, ValueError) as e:
        print(f"FAIL could not read the files: {e}")
        return 1
    if names is not None and (not isinstance(names, list) or not all(isinstance(w, str) for w in names)):
        print("FAIL the names file must be a JSON list of words")
        return 1
    fails, stats = check(en, es, names)
    for kind in CHECKS:
        mine = [f for f in fails if f.startswith(kind + ": ")]
        if not mine:
            print("PASS " + kind)
            continue
        print(f"FAIL {kind}  ({len(mine)})")
        for f in mine[:SHOWN]:
            print("     " + f[len(kind) + 2:])
        if len(mine) > SHOWN:
            print(f"     and {len(mine) - SHOWN} more")
    print(f"\n{stats['categories']} categories, {stats['keywords']} keywords, {stats['headlines']} headlines, "
          f"{stats['descriptions']} descriptions, {stats['negatives_spanish']} Spanish negatives added to "
          f"{stats['negatives_english']} English ones")
    print(f"keywords identical to the English: {stats['keywords_identical']} ({stats['keywords_kept']} in posKept, "
          f"{stats['keywords_names_only']} names or numbers only, {stats['keywords_unlisted']} not listed); "
          f"listed in posKept but changed: {stats['kept_but_changed']}")
    print(f"translated keywords an English negative of their own category would block: {stats['english_negative_blocks']}")
    print("\nALL GREEN" if not fails else f"\n{len(fails)} FAILED")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
