"""Spanish library checks (round 746). Run: python3 tests/check_library_es.py
Part A always runs on small English and Spanish files written to a temporary
folder: finding the Spanish files, loading and merging them, the status of
every group, and tools/check_translation.py catching each kind of mistake.
Part B runs the translation check on every real Spanish file in data/library/
against its English file and skips cleanly when there is none. No network."""
import json, os, subprocess, sys, tempfile

# Round 622: every temporary folder this file makes lives under one folder of
# its own, removed when the file exits, so a run leaves nothing behind.
import atexit as _atexit, shutil as _shutil  # noqa: E401,E402
tempfile.tempdir = tempfile.mkdtemp(prefix="lms-check-")
_atexit.register(_shutil.rmtree, tempfile.tempdir, True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tools")]
import library  # noqa: E402
import check_translation  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

def copy(d):
    return json.loads(json.dumps(d))

def write(folder, name, d):
    with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
        fh.write(d if isinstance(d, str) else json.dumps(d, ensure_ascii=False))

def raises(fn):
    try:
        fn()
    except library.LibraryError:
        return True
    return False

def message(fn):
    try:
        fn()
    except library.LibraryError as e:
        return str(e)
    return ""

# ---- A. synthetic English files and their Spanish files
auto = {
    "root": "Automotive", "l10n": 2, "exported": "2026-10-27T01:06:45.267Z",
    "note": "neg arrays are indexes into negativeDictionary",
    "negativeDictionary": ["lease", "used", "parts", "chevy"],
    "errors": {},
    "categories": [
        {"id": 1, "xref": "1", "name": "Automotive", "parentId": 0, "path": ["Automotive"],
         "isLeaf": False, "selectable": False, "assignable": False},
        {"id": 2, "xref": "2282", "name": "Ford Dealers - General", "parentId": 1,
         "path": ["Automotive", "Car Dealers", "Ford Dealers", "Ford Dealers - General"],
         "isLeaf": True, "selectable": True, "assignable": True,
         "pos": ["[ford]", "\"ford dealer\"", "ford truck showroom", "\"ford f 150\""], "neg": [0, 2, 3],
         "rsa": [{"h": ["Ford Dealership", "Local Ford Dealer", "Test Drive Today"],
                  "d": ["Large selection of new Ford cars.", "Visit our showroom today!"]}]},
    ],
}
# The Spanish file: the English dictionary first (same indexes), then the
# Spanish additions; pos[i] is the Spanish of the English pos[i].
auto_es = copy(auto)
auto_es.update({
    "language": "es",
    "translated": {"by": "Translator", "from_matchcraft": False, "language": "es-US", "date": "2026-11-10",
                   "source_file": "lms_automotive_library_2026-10-27.json",
                   "source_exported": "2026-10-27T01:06:45.267Z"},
    "negativeEnglishCount": 4,
    "negativeDictionary": ["lease", "used", "parts", "chevy", "empleo", "usados", "gratis"],
})
auto_es["categories"][1].update({
    "pos": ["[ford]", "\"concesionario ford\"", "sala de exhibición de camiones ford", "\"ford f 150\""],
    "posKept": [0],
    "neg": [0, 2, 3, 4, 5],
    "rsa": [{"h": ["Concesionario Ford", "Su Concesionario Ford Local", "Pruebe Uno Hoy"],
             "d": ["Gran selección de autos Ford nuevos.", "¡Visite nuestra sala de exhibición hoy!"]}],
})
law = {"root": "Law", "exported": "2026-10-27T01:10:00Z",
       # "empleo" is an English negative here and a Spanish addition in the
       # automotive file: after the merge both are one dictionary entry.
       "negativeDictionary": ["free", "empleo", "jobs"], "errors": {},
       "categories": [{"id": 50, "name": "Divorce Lawyers", "path": ["Law", "Divorce Lawyers"], "selectable": True,
                       "pos": ["\"divorce lawyer\"", "divorce attorney"], "neg": [2, 0, 1],
                       "rsa": [{"h": ["Divorce Lawyers"], "d": ["Talk to a divorce lawyer."]}]}]}
law_es = copy(law)
law_es.update({"language": "es", "negativeEnglishCount": 3,
               "translated": {"by": "Translator", "date": "2026-11-09", "source_file": "lms_law_library_2026-10-27.json",
                              "source_exported": "2026-10-27T01:10:00Z"},
               "negativeDictionary": ["free", "empleo", "jobs", "gratis", "pro bono"]})
law_es["categories"][0].update({"pos": ["\"abogado de divorcio\"", "abogada de divorcio"], "neg": [2, 0, 1, 4, 3],
                                "rsa": [{"h": ["Abogados de Divorcio"], "d": ["Hable con un abogado de divorcio."]}]})
law_es_old = copy(law_es)
law_es_old["categories"][0]["pos"] = ["\"viejo\"", "viejo dos"]
pets = {"root": "Pets", "exported": "2026-10-27T01:20:00Z", "negativeDictionary": ["free"], "errors": {},
        "categories": [{"id": 70, "name": "Vets", "path": ["Pets", "Vets"], "selectable": True,
                        "pos": ["vet near me"], "neg": [0], "rsa": []}]}

tmp = tempfile.mkdtemp()
for name, d in (("lms_automotive_library_2026-10-27.json", auto),
                ("lms_automotive_library_es_2026-11-10.json", auto_es),
                ("lms_law_library_2026-10-27.json", law),
                ("lms_law_library_es_2026-11-09.json", law_es),
                ("lms_law_library_es_2026-11-01.json", law_es_old),
                ("lms_pets_library_2026-10-27.json", pets),
                ("lms_law_library_es_9999-99-99.json", "{}"),
                ("lms_law_keywords_es_2026-11-09.csv", "x"),
                ("notes.json", "x")):
    write(tmp, name, d)
# a newer modification time on the older file must not make it win
os.utime(os.path.join(tmp, "lms_law_library_es_2026-11-01.json"), (4e9, 4e9))

# A1. finding the files
check("the English file name pattern refuses a Spanish file name",
      library.FILE_RE.match("lms_automotive_library_es_2026-11-10.json") is None
      and library.FILE_RE.match("lms_automotive_library_2026-10-27.json") is not None)
mt = library.ES_FILE_RE.match("lms_arts_entertainment_library_es_2026-11-10.json")
check("the Spanish file name pattern reads the group and the date",
      bool(mt) and mt.groups() == ("arts_entertainment", "2026-11-10"), mt and mt.groups())
check("the Spanish file name pattern refuses an English file name and other languages",
      not any(library.ES_FILE_RE.match(n) for n in (
          "lms_automotive_library_2026-10-27.json", "lms_automotive_library_fr_2026-11-10.json",
          "lms_automotive_library_es_2026-11-10.json.bak", "lms_automotive_keywords_es_2026-11-10.json",
          "lms_automotive_library_es_2026-11-10.csv", "lms_Automotive_library_es_2026-11-10.json")))
sf = library.spanish_files(tmp)
check("spanish_files lists the Spanish files newest first, an impossible date left out",
      [(d, r, os.path.basename(p)) for d, r, p in sf] == [
          ("2026-11-10", "automotive", "lms_automotive_library_es_2026-11-10.json"),
          ("2026-11-09", "law", "lms_law_library_es_2026-11-09.json"),
          ("2026-11-01", "law", "lms_law_library_es_2026-11-01.json")], sf)
gf = library.spanish_group_files(tmp)
check("spanish_group_files picks the newest Spanish file of every group, by the date in its name",
      [(r, d, os.path.basename(p)) for r, d, p in gf] == [
          ("automotive", "2026-11-10", "lms_automotive_library_es_2026-11-10.json"),
          ("law", "2026-11-09", "lms_law_library_es_2026-11-09.json")], gf)
check("a folder that is not there has no Spanish files",
      library.spanish_files(os.path.join(tmp, "nope")) == [] and library.spanish_group_files(os.path.join(tmp, "nope")) == [])
try:
    linked = tempfile.mkdtemp()
    os.symlink(os.path.join(tmp, "lms_law_library_es_2026-11-09.json"),
               os.path.join(linked, "lms_law_library_es_2026-12-31.json"))
    check("a linked Spanish file is skipped", library.spanish_files(linked) == [], library.spanish_files(linked))
except (OSError, NotImplementedError):
    print("SKIP linked file check (links not supported here)")

# A2. the English loader never reads a Spanish file
check("library_files lists only the English files",
      sorted(os.path.basename(p) for _d, _r, p in library.library_files(tmp)) == [
          "lms_automotive_library_2026-10-27.json", "lms_law_library_2026-10-27.json", "lms_pets_library_2026-10-27.json"],
      library.library_files(tmp))
check("the newest file is English even beside a newer Spanish file",
      not any("_es_" in os.path.basename(library.newest_file(tmp, r)) for r in ("automotive", "law")))
en = library.load(tmp)
check("the English load reads the three English groups only", len(en) == 4 and [g["file"] for g in en.groups] == [
    "lms_automotive_library_2026-10-27.json", "lms_law_library_2026-10-27.json", "lms_pets_library_2026-10-27.json"], en.groups)
check("English keywords stay English beside a Spanish file",
      en.category(2)["positives"] == auto["categories"][1]["pos"] and en.category(50)["positives"] == law["categories"][0]["pos"])
check("no Spanish negative leaks into the English dictionary",
      not {"usados", "gratis", "pro bono"} & set(en.negative_dictionary), en.negative_dictionary)
check("an English category has the same fields as before",
      set(en.category(2)) == {"id", "xref", "name", "path", "selectable", "positives", "negatives", "rsa"}, sorted(en.category(2)))
check("an English library has no language, no translations and no Spanish extras",
      en.language is None and en.translated == [] and en.spanish_extras(2) is None, (en.language, en.translated))

# A3. load_spanish: every Spanish group, merged
es = library.load_spanish(tmp)
check("load_spanish returns a Library of the two Spanish groups",
      isinstance(es, library.Library) and len(es) == 3 and set(es.ids()) == {1, 2, 50}, es and sorted(es.ids()))
check("it says it is Spanish", es.language == "es", es.language)
check("it names each group's file and the English export it came from", es.translated == [
    {"group": "automotive", "file": "lms_automotive_library_es_2026-11-10.json", "date": "2026-11-10",
     "source_file": "lms_automotive_library_2026-10-27.json", "source_exported": "2026-10-27T01:06:45.267Z"},
    {"group": "law", "file": "lms_law_library_es_2026-11-09.json", "date": "2026-11-09",
     "source_file": "lms_law_library_2026-10-27.json", "source_exported": "2026-10-27T01:10:00Z"}], es.translated)
c2, c50 = es.category(2), es.category(50)
check("keywords are the Spanish ones, match type marks kept", c2["positives"] == auto_es["categories"][1]["pos"], c2["positives"])
check("the older Spanish file of a group is not read", c50["positives"] == law_es["categories"][0]["pos"], c50["positives"])
check("negatives expand to English then Spanish through the merged dictionary",
      c2["negatives"] == ["lease", "parts", "chevy", "empleo", "usados"]
      and c50["negatives"] == ["jobs", "free", "empleo", "pro bono", "gratis"], (c2["negatives"], c50["negatives"]))
check("a negative two groups share is stored once in the merged dictionary",
      es.negative_dictionary.count("empleo") == 1 and es.negative_dictionary.count("gratis") == 1, es.negative_dictionary)
check("the Spanish negatives of a category survive the merge",
      c2["negatives_spanish"] == ["empleo", "usados"] and c50["negatives_spanish"] == ["pro bono", "gratis"],
      (c2["negatives_spanish"], c50["negatives_spanish"]))
check("a text that is English in one group and Spanish in another stays English where it was English",
      "empleo" in c50["negatives"] and "empleo" not in c50["negatives_spanish"], c50["negatives_spanish"])
check("the keywords kept in English survive the merge", c2["kept_english"] == ["[ford]"] and c50["kept_english"] == [],
      (c2["kept_english"], c50["kept_english"]))
check("spanish_extras gives the same two lists", es.spanish_extras(2) == {
    "kept_english": ["[ford]"], "negatives_spanish": ["empleo", "usados"]}, es.spanish_extras(2))
check("a category with no keywords has empty extras", es.spanish_extras(1) == {"kept_english": [], "negatives_spanish": []})
def unknown():
    try:
        es.spanish_extras(999)
    except KeyError:
        return True
    return False
check("spanish_extras on an unknown category is a KeyError, as category is", unknown())
check("the ads are the Spanish ones in package shape", c2["rsa"]["headlines"][0] == "Concesionario Ford"
      and len(c2["rsa"]["descriptions"]) == 2, c2["rsa"])
check("search and stats work on the Spanish library", [h["id"] for h in es.search("ford")] == [2]
      and es.stats()["groups"] == 2 and es.stats()["keywords"] == 6, es.stats())
check("the newest English export time of the groups is shown", es.exported == "2026-10-27T01:10:00Z", es.exported)

import pathlib  # noqa: E402
check("a pathlib folder is accepted", len(library.load_spanish(pathlib.Path(tmp))) == 3)
os.environ[library.ENV_SOURCE] = tmp
check("the folder may come from the environment setting", len(library.load_spanish()) == 3)
os.environ[library.ENV_SOURCE] = os.path.join(tmp, "lms_law_library_2026-10-27.json")
check("an environment setting that names one file has no Spanish", library.load_spanish() is None)
del os.environ[library.ENV_SOURCE]
only_en = tempfile.mkdtemp()
write(only_en, "lms_automotive_library_2026-10-27.json", auto)
check("a folder with no Spanish file gives None", library.load_spanish(only_en) is None)
check("a file source gives None", library.load_spanish(os.path.join(tmp, "lms_automotive_library_es_2026-11-10.json")) is None)
check("a URL source gives None, and nothing is fetched", library.load_spanish("https://127.0.0.1:1/lib/") is None)
check("a folder that is not there gives None", library.load_spanish(os.path.join(tmp, "nope")) is None)
check("a number as the source is refused", raises(lambda: library.load_spanish(12)))
only_es = tempfile.mkdtemp()
write(only_es, "lms_law_library_es_2026-11-09.json", law_es)
check("Spanish files load without their English files beside them", len(library.load_spanish(only_es)) == 1)

def one(doc, name="lms_law_library_es_2026-11-09.json", beside=True):
    """A folder with the automotive Spanish file and one changed Spanish file."""
    d = tempfile.mkdtemp()
    if beside:
        write(d, "lms_automotive_library_es_2026-11-10.json", auto_es)
    write(d, name, doc)
    return d
def changed(base, mutate):
    d = copy(base); mutate(d); return d
for label, doc in (
        ("no translated object", changed(law_es, lambda d: d.pop("translated"))),
        ("translated that is not an object", changed(law_es, lambda d: d.__setitem__("translated", "yes"))),
        ("no translated by", changed(law_es, lambda d: d["translated"].pop("by"))),
        ("no source_exported", changed(law_es, lambda d: d["translated"].pop("source_exported"))),
        ("a blank source_exported", changed(law_es, lambda d: d["translated"].__setitem__("source_exported", " "))),
        ("no language", changed(law_es, lambda d: d.pop("language"))),
        ("another language", changed(law_es, lambda d: d.__setitem__("language", "en"))),
        ("no negativeEnglishCount", changed(law_es, lambda d: d.pop("negativeEnglishCount"))),
        ("a negativeEnglishCount past the dictionary", changed(law_es, lambda d: d.__setitem__("negativeEnglishCount", 6))),
        ("a true/false negativeEnglishCount", changed(law_es, lambda d: d.__setitem__("negativeEnglishCount", True))),
        ("a posKept index past the keywords", changed(law_es, lambda d: d["categories"][0].__setitem__("posKept", [2]))),
        ("a posKept that is not a list", changed(law_es, lambda d: d["categories"][0].__setitem__("posKept", "0"))),
        ("a negative index past the dictionary", changed(law_es, lambda d: d["categories"][0].__setitem__("neg", [9]))),
        ("a file that is a list", []),
        ("broken JSON", "{not json")):
    msg = message(lambda: library.load_spanish(one(doc)))
    check(f"a Spanish file with {label} is refused and named",
          msg.startswith("lms_law_library_es_2026-11-09.json:") and "/" not in msg.split(":", 1)[0], msg)
check("a category id in two Spanish groups is refused", raises(lambda: library.load_spanish(
    one(changed(law_es, lambda d: d["categories"][0].__setitem__("id", 2))))))
saved = library.MAX_TOTAL_BYTES
library.MAX_TOTAL_BYTES = 1000
check("the Spanish files' total size is capped", raises(lambda: library.load_spanish(tmp)))
library.MAX_TOTAL_BYTES = saved
saved = library.MAX_BYTES
library.MAX_BYTES = 500
check("one Spanish file's size is capped", raises(lambda: library.load_spanish(tmp)))
library.MAX_BYTES = saved
saved = library.MAX_GROUPS
library.MAX_GROUPS = 1
check("the number of Spanish groups is capped", raises(lambda: library.load_spanish(tmp)))
library.MAX_GROUPS = saved
lost = changed(law_es, lambda d: d["categories"][0].__setitem__("neg", [0, None]))
ql = library.load_spanish(one(lost))
check("a category with a lost negative is set aside in Spanish too", 50 in ql.quarantined and ql.raw(50) is None, ql.quarantined)
check("loading again gives the same answer",
      len(library.load_spanish(tmp)) == 3 and library.load_spanish(tmp).category(2)["negatives_spanish"] == ["empleo", "usados"])

# A4. spanish_status: none, current, stale
write(tmp, "lms_law_library_2026-11-05.json", dict(law, exported="2026-11-05T02:00:00Z"))   # law exported again
st = library.spanish_status(tmp)
check("status has one row per English group, by group name", [r["group"] for r in st] == ["automotive", "law", "pets"], st)
by = {r["group"]: r for r in st}
check("status: current when the Spanish file came from this English export", by["automotive"] == {
    "group": "automotive", "english_file": "lms_automotive_library_2026-10-27.json",
    "english_exported": "2026-10-27T01:06:45.267Z", "spanish_file": "lms_automotive_library_es_2026-11-10.json",
    "spanish_date": "2026-11-10", "source_exported": "2026-10-27T01:06:45.267Z", "state": "current"}, by["automotive"])
check("status: stale when the group was exported again after the translation", by["law"] == {
    "group": "law", "english_file": "lms_law_library_2026-11-05.json", "english_exported": "2026-11-05T02:00:00Z",
    "spanish_file": "lms_law_library_es_2026-11-09.json", "spanish_date": "2026-11-09",
    "source_exported": "2026-10-27T01:10:00Z", "state": "stale"}, by["law"])
check("status: none when the group has no Spanish file", by["pets"] == {
    "group": "pets", "english_file": "lms_pets_library_2026-10-27.json", "english_exported": "2026-10-27T01:20:00Z",
    "spanish_file": None, "spanish_date": None, "source_exported": None, "state": "none"}, by["pets"])
check("status of a folder with no library is empty", library.spanish_status(only_es) == [] and
      library.spanish_status(os.path.join(tmp, "nope")) == [])
nosrc = tempfile.mkdtemp()
write(nosrc, "lms_law_library_2026-10-27.json", law)
write(nosrc, "lms_law_library_es_2026-11-09.json", changed(law_es, lambda d: d.pop("translated")))
check("status: a Spanish file that does not say its source is stale, never current",
      library.spanish_status(nosrc)[0]["state"] == "stale" and library.spanish_status(nosrc)[0]["source_exported"] is None)
write(nosrc, "lms_law_library_es_2026-11-10.json", "{not json")
check("status: an unreadable Spanish file is a LibraryError that names it",
      message(lambda: library.spanish_status(nosrc)).startswith("lms_law_library_es_2026-11-10.json:"))

# A5. tools/check_translation.py: a good translation passes, each mistake is caught by its own check
def kinds(en_doc, es_doc, names=None):
    f, _s = check_translation.check(en_doc, es_doc, names)
    return sorted({x.split(": ", 1)[0] for x in f})
NAMES = ["Ford", "F"]
f, s = check_translation.check(auto, auto_es, NAMES)
check("a good translation passes every check", f == [] and s["failed"] == {}, f)
check("the counts say what was looked at", (s["categories"], s["keywords"], s["headlines"], s["descriptions"],
                                           s["negatives_english"], s["negatives_spanish"]) == (2, 4, 3, 2, 4, 3), s)
check("identical keywords are counted: one kept on purpose, one made of names and numbers only",
      (s["keywords_identical"], s["keywords_kept"], s["keywords_names_only"], s["keywords_unlisted"]) == (2, 1, 1, 0), s)
check("the second good translation passes too", check_translation.check(law, law_es)[0] == [], check_translation.check(law, law_es)[0])
check("every failure starts with the name of a known check", all(
    x.split(": ", 1)[0] in check_translation.CHECKS for x in check_translation.check(auto, law_es)[0]))

def cat(d):
    return d["categories"][1]
def ad(d):
    return cat(d)["rsa"][0]
CASES = [
    ("a headline over 30 characters", "headline length", lambda d: ad(d)["h"].__setitem__(1, "Su Concesionario Ford Más Cercano")),
    ("a description over 90 characters", "description length", lambda d: ad(d)["d"].__setitem__(0, "Gran selección. " * 6)),
    ("a lost keyword", "keyword count", lambda d: cat(d)["pos"].pop()),
    ("an added keyword", "keyword count", lambda d: cat(d)["pos"].append("camionetas ford nuevas")),
    ("a keyword that lost its phrase marks", "match type", lambda d: cat(d)["pos"].__setitem__(1, "concesionario ford")),
    ("a keyword that changed from exact to phrase", "match type", lambda d: cat(d)["pos"].__setitem__(0, "\"ford\"")),
    ("a broad keyword that gained exact marks", "match type", lambda d: cat(d)["pos"].__setitem__(2, "[sala de exhibición ford]")),
    ("a keyword with half its marks", "match type", lambda d: cat(d)["pos"].__setitem__(1, "\"concesionario ford")),
    ("a keyword with a capital letter", "keyword case", lambda d: cat(d)["pos"].__setitem__(1, "\"Concesionario Ford\"")),
    # Round 817 (Codex C800-1): preflight blocks a keyword over 10 words or 80 characters, so the checker does too.
    ("a keyword of 11 words", "keyword length",
     lambda d: cat(d)["pos"].__setitem__(1, "\"concesionario de autos ford en la ciudad de los angeles hoy\"")),
    ("a keyword of 81 characters", "keyword length",
     lambda d: cat(d)["pos"].__setitem__(1, "\"" + "concesionariofordnuevos" * 3 + "concesionarx" + "\"")),
    ("a Spanish negative that blocks a Spanish keyword", "conflict", lambda d: d["negativeDictionary"].__setitem__(5, "concesionario")),
    ("a dropped English negative", "english negatives", lambda d: cat(d)["neg"].remove(2)),
    ("a negative index outside the dictionary", "english negatives", lambda d: cat(d)["neg"].append(77)),
    ("a brace left in a headline", "brace", lambda d: ad(d)["h"].__setitem__(0, "{KeyWord:Ford}")),
    ("a brace left in a description", "brace", lambda d: ad(d)["d"].__setitem__(0, "Autos Ford en {LOCATION(City)}.")),
    ("a brace left in a keyword", "brace", lambda d: cat(d)["pos"].__setitem__(2, "camiones {ford}")),
    ("a brace left in a Spanish negative", "brace", lambda d: d["negativeDictionary"].__setitem__(6, "gratis}")),
    ("an empty headline", "empty text", lambda d: ad(d)["h"].__setitem__(0, " ")),
    ("an empty description", "empty text", lambda d: ad(d)["d"].__setitem__(0, "")),
    ("an empty keyword", "empty text", lambda d: cat(d)["pos"].__setitem__(1, "\"\"")),
    ("an exclamation mark in a headline", "exclamation", lambda d: ad(d)["h"].__setitem__(2, "Pruebe Uno Hoy!")),
    ("an opening exclamation mark in a headline", "exclamation", lambda d: ad(d)["h"].__setitem__(2, "¡Pruebe Uno Hoy")),
    ("two exclamation marks in a description", "exclamation", lambda d: ad(d)["d"].__setitem__(1, "¡Visite hoy! ¡Llame ya!")),
    ("a lost headline", "ad count", lambda d: ad(d)["h"].pop()),
    ("an added description", "ad count", lambda d: ad(d)["d"].append("Llame hoy.")),
    ("a lost ad", "ad count", lambda d: cat(d).__setitem__("rsa", [])),
    ("an English dictionary entry changed", "dictionary", lambda d: d["negativeDictionary"].__setitem__(1, "usado")),
    ("a Spanish negative put before the English ones", "dictionary", lambda d: d["negativeDictionary"].insert(0, "gratis")),
    ("a wrong negativeEnglishCount", "dictionary", lambda d: d.__setitem__("negativeEnglishCount", 3)),
    ("no negativeEnglishCount", "dictionary", lambda d: d.pop("negativeEnglishCount")),
    ("a repeated keyword the English does not have", "duplicate keyword",
     lambda d: cat(d)["pos"].__setitem__(2, "concesionario ford") or cat(d)["pos"].__setitem__(1, "\"sala ford\"")
     or cat(d)["pos"].__setitem__(3, "\"sala ford\"")),
    ("a keyword left in English and not listed", "kept in english", lambda d: cat(d)["pos"].__setitem__(1, "\"ford dealer\"")),
    ("a posKept index past the keywords", "kept in english", lambda d: cat(d).__setitem__("posKept", [9])),
    ("a missing category", "categories", lambda d: d["categories"].pop()),
    ("categories in another order", "categories", lambda d: d["categories"].reverse()),
    ("a changed category id", "categories", lambda d: cat(d).__setitem__("id", 3)),
    ("a translated category name", "categories", lambda d: cat(d).__setitem__("name", "Concesionarios Ford - General")),
    ("a changed path", "categories", lambda d: cat(d).__setitem__("path", ["Automotriz"])),
    ("no language", "header", lambda d: d.pop("language")),
    ("no translated object", "header", lambda d: d.pop("translated")),
    ("no source_exported", "header", lambda d: d["translated"].pop("source_exported")),
    ("a translation of another export", "header", lambda d: d["translated"].__setitem__("source_exported", "2026-09-01T00:00:00Z")),
    ("a changed exported value", "header", lambda d: d.__setitem__("exported", "2026-11-10T00:00:00Z")),
    ("keywords given as one text", "shape", lambda d: cat(d).__setitem__("pos", "ford")),
    ("no dictionary", "shape", lambda d: d.pop("negativeDictionary")),
]
for label, expect, mutate in CASES:
    got = kinds(auto, changed(auto_es, mutate), NAMES)
    # Exactly its own check: a mistake that also trips another check would
    # send the translator looking in the wrong place.
    check(f"catches {label} by its own check ({expect})", got == [expect], got)
check("a document that is not an object is refused, not crashed on", kinds(auto, []) == ["shape"] and kinds(None, auto_es) == ["shape"])

# Round 817 (review): exactly 10 words and exactly 80 characters are within the limits.
for _label, _kw in (("10 words", "\"concesionario de autos ford en la ciudad de los angeles\""),
                    ("80 characters", "\"" + "concesionariofordnuevos" * 3 + "concesionar" + "\"")):
    _d = copy(auto_es)
    cat(_d)["pos"][1] = _kw
    check(f"a keyword of exactly {_label} passes the length check", "keyword length" not in kinds(auto, _d, NAMES),
          kinds(auto, _d, NAMES))

# English negatives beside Spanish keywords. "parts" is an English negative of
# the category; a Spanish keyword that holds the word would never run.
def with_parts(d):
    cat(d)["pos"][2] = "sala de parts ford"
check("catches an English negative that blocks a translated keyword it did not block in English (english negative blocks)",
      kinds(auto, changed(auto_es, with_parts), NAMES) == ["english negative blocks"],
      kinds(auto, changed(auto_es, with_parts), NAMES))
def dropped_for_a_reason(d):
    with_parts(d)
    cat(d)["neg"].remove(2)
    cat(d)["negDropped"] = [2]
f2, s2 = check_translation.check(auto, changed(auto_es, dropped_for_a_reason), NAMES)
check("an English negative taken off because it blocks a Spanish keyword passes when negDropped lists it",
      f2 == [] and s2.get("english_negatives_dropped") == 1, (f2, s2.get("english_negatives_dropped")))
def dropped_for_nothing(d):
    cat(d)["neg"].remove(2)
    cat(d)["negDropped"] = [2]
check("negDropped cannot thin the English negatives: one that blocks no Spanish keyword is refused",
      kinds(auto, changed(auto_es, dropped_for_nothing), NAMES) == ["english negatives"],
      kinds(auto, changed(auto_es, dropped_for_nothing), NAMES))
def listed_but_kept(d):
    with_parts(d)
    cat(d)["negDropped"] = [2]
check("a negative listed in negDropped and still on the category is refused",
      "english negatives" in kinds(auto, changed(auto_es, listed_but_kept), NAMES))
check("negDropped must be indexes into the English dictionary",
      "english negatives" in kinds(auto, changed(auto_es, lambda d: cat(d).__setitem__("negDropped", [5])), NAMES)
      and "english negatives" in kinds(auto, changed(auto_es, lambda d: cat(d).__setitem__("negDropped", "2")), NAMES))
def never_an_english_negative(d):
    with_parts(d)
    cat(d)["negDropped"] = [1]      # "used" is in the dictionary but was never on this category
check("negDropped cannot list a negative the English category never had",
      "english negatives" in kinds(auto, changed(auto_es, never_an_english_negative), NAMES))

# Review R746 (corrections): each of these passed or crashed before the fix.
both = changed(auto_es, lambda d: ad(d).update({"headlines": ["X" * 200], "descriptions": ["Y" * 500]}))
check("an ad that holds both h/d and headlines/descriptions is refused (the loader and the checker would read different lines)",
      kinds(auto, both, NAMES) == ["shape"], kinds(auto, both, NAMES))
check("a null added to a Spanish neg list is caught (the loader would set the category aside)",
      kinds(auto, changed(auto_es, lambda d: cat(d)["neg"].append(None)), NAMES) == ["english negatives"],
      kinds(auto, changed(auto_es, lambda d: cat(d)["neg"].append(None)), NAMES))
auto_lost = changed(auto, lambda d: cat(d)["neg"].append(None))
check("a null the English list already has is let through",
      kinds(auto_lost, changed(auto_es, lambda d: cat(d)["neg"].append(None)), NAMES) == [],
      kinds(auto_lost, changed(auto_es, lambda d: cat(d)["neg"].append(None)), NAMES))
check("a category id the loader would refuse is a shape failure, not a crash",
      kinds(auto, changed(auto_es, lambda d: cat(d).__setitem__("id", [2])), NAMES) == ["shape"])
def padded(negative):
    d = copy(auto_es)
    d["negativeDictionary"][5] = negative
    return kinds(auto, d, NAMES)
check("a padded, quoted or double spaced Spanish negative still blocks its keyword",
      padded(" concesionario ") == ["conflict"] and padded("\"concesionario\"") == ["conflict"]
      and padded("concesionario\u00a0ford") == ["conflict"] and padded("concesionario  ford") == ["conflict"],
      (padded(" concesionario "), padded("\"concesionario\""), padded("concesionario\u00a0ford"), padded("concesionario  ford")))

hostile = tempfile.mkdtemp()
write(hostile, "lms_automotive_library_2026-10-27.json", auto)
write(hostile, "lms_automotive_library_es_2026-11-10.json", '{"language":"es","x":' + "9" * 5000 + "}")
check("a number of thousands of digits is a LibraryError that names the file, in the load and in the status",
      message(lambda: library.load_spanish(hostile)).startswith("lms_automotive_library_es_2026-11-10.json:")
      and message(lambda: library.spanish_status(hostile)).startswith("lms_automotive_library_es_2026-11-10.json:"),
      (message(lambda: library.load_spanish(hostile)), message(lambda: library.spanish_status(hostile))))
write(hostile, "lms_automotive_library_es_2026-11-10.json", auto_es)
real_open = open
def no_open(path, *a, **k):
    if str(path).endswith("_es_2026-11-10.json"):
        raise PermissionError(13, "Permission denied", str(path))
    return real_open(path, *a, **k)
library.open = no_open     # the module's own name wins over the builtin
try:
    m1, m2 = message(lambda: library.load_spanish(hostile)), message(lambda: library.spanish_status(hostile))
finally:
    del library.open
check("a Spanish file that cannot be opened is a LibraryError with the base name and no folder path",
      m1.startswith("lms_automotive_library_es_2026-11-10.json:") and hostile not in m1
      and m2.startswith("lms_automotive_library_es_2026-11-10.json:") and hostile not in m2, (m1, m2))
check("the status of a file path or of a missing folder is empty, not an error",
      library.spanish_status(os.path.join(hostile, "lms_automotive_library_2026-10-27.json")) == []
      and library.spanish_status(os.path.join(hostile, "nope")) == [])
many = tempfile.mkdtemp()
for i in range(library.MAX_GROUPS + 1):
    write(many, f"lms_g{i}_library_2026-10-27.json", "{}")
check("the status keeps the load's cap on the number of groups",
      "more than" in message(lambda: library.spanish_status(many)), message(lambda: library.spanish_status(many)))
cap = library.MAX_TOTAL_BYTES
library.MAX_TOTAL_BYTES = 10
try:
    m3 = message(lambda: library.spanish_status(hostile))
finally:
    library.MAX_TOTAL_BYTES = cap
check("the status keeps the load's cap on the total size", "200 MB" in m3, m3)
check("a name that ends in a newline is not a Spanish library file",
      not library.ES_FILE_RE.match("lms_law_library_es_2026-11-09.json\n"))

# The conflict check compares with the accents off on both sides: Google
# treats "camión" and "camion" as the same search.
def conflict(negative, keyword):
    d = copy(auto_es)
    d["negativeDictionary"][5] = negative
    cat(d)["pos"][2] = keyword
    return [x for x in check_translation.check(auto, d, NAMES)[0] if x.startswith("conflict: ")]
check("an unaccented negative blocks an accented keyword", len(conflict("camion", "venta de camión ford")) == 1,
      conflict("camion", "venta de camión ford"))
check("an accented negative blocks an unaccented keyword", len(conflict("camión", "venta de camion ford")) == 1)
check("a decomposed accent is the same letter", len(conflict("camión", "venta de camión ford")) == 1)
check("the tilde of the letter after n comes off too", len(conflict("ano", "ford del año")) == 1)
check("the message keeps the spellings of the file", "'camión'" in conflict("camión", "venta de camion ford")[0]
      and "'venta de camion ford'" in conflict("camión", "venta de camion ford")[0], conflict("camión", "venta de camion ford"))
check("a negative blocks whole words only", conflict("camion", "venta de camiones ford") == [])
check("a negative of several words blocks them in that order only",
      len(conflict("de camión", "venta de camion ford")) == 1 and conflict("camión de", "venta de camion ford") == [])
check("a Spanish negative blocks a keyword kept in English too", len(conflict("ford", "sala de exhibición")) >= 1)
check("fold lowercases and takes the accents off", check_translation.fold("CAMIÓN Año Güero") == "camion ano guero",
      check_translation.fold("CAMIÓN Año Güero"))
# A block the English category already has ("parts" beside "ford parts showroom")
# is the English library's own and is counted, not failed; a new one fails (above).
auto_parts = changed(auto, lambda d: cat(d)["pos"].__setitem__(2, "ford parts showroom"))
f3, s3 = check_translation.check(auto_parts, changed(auto_es, lambda d: cat(d)["pos"].__setitem__(2, "sala de parts ford")), NAMES)
check("an English negative that already blocks the English keyword is counted, not failed",
      f3 == [] and s3["english_negative_blocks"] == 1, (f3, s3["english_negative_blocks"]))

# Identical keywords: listed in posKept, or names and numbers only.
check("without a names list an identical keyword of names must be listed", kinds(auto, auto_es) == ["kept in english"], kinds(auto, auto_es))
f, s = check_translation.check(auto, changed(auto_es, lambda d: cat(d).pop("posKept")), ["f"])
check("a kept keyword taken off the list is caught, and counted as not listed",
      {x.split(": ", 1)[0] for x in f} == {"kept in english"} and s["keywords_unlisted"] == 2 and s["failed"] == {"kept in english": 2}, (f, s))
check("names are matched whatever their case or accents", check_translation.check(auto, auto_es, ["FÓRD", "f"])[0] == [])
check("a names list never excuses a word that is not on it", kinds(auto, changed(
    auto_es, lambda d: cat(d)["pos"].__setitem__(1, "\"ford dealer\"")), NAMES) == ["kept in english"])
check("listing the keyword in posKept excuses it", check_translation.check(auto, changed(
    auto_es, lambda d: (cat(d)["pos"].__setitem__(1, "\"ford dealer\""), cat(d).__setitem__("posKept", [0, 1]))), NAMES)[0] == [])
dup_en = changed(auto, lambda d: cat(d)["pos"].__setitem__(3, "[ford]"))
dup_es = changed(auto_es, lambda d: cat(d)["pos"].__setitem__(3, "[ford]") or cat(d).__setitem__("posKept", [0, 3]))
check("a repeat the English already has is allowed", check_translation.check(dup_en, dup_es, NAMES)[0] == [],
      check_translation.check(dup_en, dup_es, NAMES)[0])
lost_en = changed(law, lambda d: d["categories"][0].__setitem__("neg", [0, None]))
lost_es = changed(law_es, lambda d: d["categories"][0].__setitem__("neg", [0, None, 3]))
check("a negative the English export lost is not blamed on the translation",
      check_translation.check(lost_en, lost_es)[0] == [], check_translation.check(lost_en, lost_es)[0])
shape2 = changed(auto_es, lambda d: cat(d).__setitem__("rsa", {"headlines": ad(d)["h"], "descriptions": ad(d)["d"]}))
check("ads in the package shape are read too", check_translation.check(
    changed(auto, lambda d: cat(d).__setitem__("rsa", {"headlines": ad(d)["h"], "descriptions": ad(d)["d"]})), shape2, NAMES)[0] == [])
check("the checker changes neither document", auto_es == copy(auto_es) and check_translation.check(auto, auto_es, NAMES)[0] == []
      and auto_es["categories"][1]["neg"] == [0, 2, 3, 4, 5])

# The command line: PASS or FAIL lines, exit 1 on any failure. Isolated (-I)
# so it runs with nothing but this folder, as the next owner will run it.
cli = tempfile.mkdtemp(prefix="lms cli ")   # a path with a space
write(cli, "en.json", auto); write(cli, "es.json", auto_es); write(cli, "names.json", NAMES)
write(cli, "bad.json", changed(auto_es, lambda d: ad(d)["h"].__setitem__(1, "Su Concesionario Ford Más Cercano")))
def tool(*args):
    # -X utf8: the tool prints Spanish text and -I ignores PYTHONIOENCODING, so the
    # encoding is asked for on the command line; the environment is passed as it is.
    return subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", os.path.join(ROOT, "tools", "check_translation.py"),
                           *[os.path.join(cli, a) for a in args]], capture_output=True, text=True, encoding="utf-8",
                          timeout=120)
r = tool("en.json", "es.json", "names.json")
check("the command line passes a good translation with exit 0", r.returncode == 0 and "FAIL" not in r.stdout
      and r.stdout.count("PASS ") == len(check_translation.CHECKS) and r.stdout.strip().endswith("ALL GREEN"),
      (r.returncode, r.stdout[-300:], r.stderr[-300:]))
r = tool("en.json", "bad.json", "names.json")
check("the command line fails a bad one with exit 1 and names the check", r.returncode == 1
      and "FAIL headline length" in r.stdout and "33 characters" in r.stdout and "1 FAILED" in r.stdout,
      (r.returncode, r.stdout[-300:], r.stderr[-300:]))
r = tool("en.json", "es.json")
check("the names file is optional (the identical name keyword then fails)", r.returncode == 1 and "FAIL kept in english" in r.stdout,
      (r.returncode, r.stdout[-300:]))
r = tool("en.json", "nope.json")
check("a file that is not there is a FAIL line and exit 1, not a traceback", r.returncode == 1 and r.stdout.startswith("FAIL ")
      and "Traceback" not in r.stderr, (r.returncode, r.stdout[-200:], r.stderr[-200:]))
r = tool("en.json")
check("too few arguments prints the usage and exits 2", r.returncode == 2 and "check_translation.py <english.json>" in r.stdout,
      (r.returncode, r.stdout[-200:]))

# A6. one small real group, as a Spanish file in a temporary folder. The texts
# stay as they are (nobody has translated it); the Spanish marks are added and
# every keyword is listed in posKept. This proves part B's path end to end on
# real data while data/library/ has no Spanish file. Nothing is written there.
skipped = 0
SMALL = os.path.join(library.DEFAULT_DIR, "lms_advocacy_library_2026-10-27.json")
if not os.path.isfile(SMALL):
    print("SKIP real group as a temporary Spanish file (no lms_advocacy_library_2026-10-27.json in data/library/)")
    skipped += 1
else:
    before = sorted(os.listdir(library.DEFAULT_DIR))
    with open(SMALL, encoding="utf-8-sig") as fh:
        real_en = json.load(fh)
    real_es = copy(real_en)
    real_es.update({"language": "es", "negativeEnglishCount": len(real_en["negativeDictionary"]),
                    "translated": {"by": "Translator", "from_matchcraft": False, "language": "es-US", "date": "2026-11-10",
                                   "source_file": os.path.basename(SMALL), "source_exported": real_en["exported"]}})
    real_es["negativeDictionary"] = real_en["negativeDictionary"] + ["empleos"]
    for c in real_es["categories"]:
        if c.get("pos"):
            c["posKept"] = list(range(len(c["pos"])))
            c["neg"] = list(c.get("neg") or []) + [len(real_en["negativeDictionary"])]
    f, s = check_translation.check(real_en, real_es)
    n_kw = sum(len(c.get("pos") or []) for c in real_en["categories"])
    print(f"     {os.path.basename(SMALL)} as Spanish: {s['categories']} categories, {s['keywords']} keywords, "
          f"{s['headlines']} headlines, {s['descriptions']} descriptions")
    check("real group: the checker passes its Spanish copy", f == [], f[:5])
    check("real group: every category and keyword was looked at, all kept in English",
          s["categories"] == len(real_en["categories"]) and s["keywords"] == n_kw == s["keywords_kept"] and n_kw > 0, s)
    check("real group: a headline made too long is caught", kinds(real_en, changed(
        real_es, lambda d: next(c for c in d["categories"] if c.get("rsa"))["rsa"][0]["h"].__setitem__(0, "x" * 31))) == ["headline length"])
    rf = tempfile.mkdtemp()
    _shutil.copy(SMALL, rf)
    write(rf, "lms_advocacy_library_es_2026-11-10.json", real_es)
    rl = library.load_spanish(rf)
    with_kw = [c["id"] for c in real_en["categories"] if c.get("pos")]
    check("real group: load_spanish reads it", rl.language == "es" and len(rl) == len(library.load(rf)) and
          rl.translated[0]["source_exported"] == real_en["exported"], rl.translated)
    check("real group: every category with keywords has its kept keywords and its Spanish negative",
          all(rl.category(i)["kept_english"] == rl.category(i)["positives"] and rl.category(i)["negatives_spanish"] == ["empleos"]
              for i in with_kw) and len(with_kw) > 0)
    check("real group: its status is current", [r["state"] for r in library.spanish_status(rf)] == ["current"],
          library.spanish_status(rf))
    check("real group: nothing was written to data/library/", sorted(os.listdir(library.DEFAULT_DIR)) == before)

# ---- B. the real Spanish files, when there are any
real = library.spanish_group_files()
if not real:
    print("SKIP real Spanish library check (no lms_<root>_library_es_<date>.json in data/library/)")
    skipped += 1
else:
    english = {r: p for r, _d, p in library.group_files()}
    for root, date, path in real:
        name = os.path.basename(path)
        with open(path, encoding="utf-8-sig") as fh:
            es_doc = json.load(fh)
        # Its English file: the one it says it was translated from when that
        # file is still here, otherwise the group's newest English file.
        tr = es_doc.get("translated") if isinstance(es_doc, dict) else None
        named = os.path.join(library.DEFAULT_DIR, os.path.basename(str(tr.get("source_file") or ""))) \
            if isinstance(tr, dict) else ""
        en_path = named if named and library.FILE_RE.match(os.path.basename(named)) and os.path.isfile(named) \
            else english.get(root)
        check(f"{name}: its English file is in data/library/", bool(en_path), root)
        if not en_path:
            continue
        with open(en_path, encoding="utf-8-sig") as fh:
            en_doc = json.load(fh)
        f, s = check_translation.check(en_doc, es_doc)
        print(f"     {name} against {os.path.basename(en_path)}: {s['categories']} categories, {s['keywords']} keywords "
              f"({s['keywords_kept']} kept in English), {s['negatives_spanish']} Spanish negatives")
        check(f"{name}: the translation check passes", f == [], (len(f), f[:5]))
    big = library.load_spanish()
    check("the real Spanish library loads every Spanish group", big is not None and big.language == "es"
          and len(big.translated) == len(real), big and big.translated)
    # Round 817 (Codex C800-1): every category whose Spanish keyword was over a
    # limit now builds and passes preflight with no keyword length finding.
    sys.path.insert(0, ROOT)
    import push  # noqa: E402
    with open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8") as fh:
        ford = json.load(fh)
    C800 = (6600084, 11373183, 9493268, 9971438, 9680788, 9680790, 8942712, 2767125, 3131631, 6909407, 7454146,
            10511372, 8583625, 8583714, 9100783, 9100787, 9496081, 9799770, 10292240, 9763076, 9763082, 9763083,
            9710262, 2162682, 8507301, 6257694, 2163025, 2354629, 2163036, 8981746, 10327158, 10327159, 10089587,
            5812936, 5812938, 5812943, 5812944, 10375767, 10375808, 10576411, 6165205, 10329714, 9872218)
    long_codes = {"keyword_too_long", "keyword_too_many_words"}
    found = []
    for cid in C800:
        sc = big.category(cid)
        if sc is None:
            found.append((cid, "missing"))
            continue
        w = push.with_copy(ford, [sc], "Spanish")
        w = dict(w, estimate=dict(w["estimate"], language="Spanish"))
        codes = {x["code"] for x in push.preflight(w, push.build_operations(w, 5000, "1234567890"))}
        if codes & long_codes:
            found.append((cid, sorted(codes & long_codes)))
    check("R817 C800-1: the 43 Spanish categories that had a keyword over a limit build with no keyword length finding",
          found == [], found)
    check("R817 the checker's keyword limits are push's", (check_translation.KEYWORD_MAX_CHARS,
          check_translation.KEYWORD_MAX_WORDS) == (push.KEYWORD_MAX_CHARS, push.KEYWORD_MAX_WORDS))
    states = {r["group"]: r["state"] for r in library.spanish_status()}
    print(f"     Spanish status: {sum(1 for v in states.values() if v == 'current')} current, "
          f"{sum(1 for v in states.values() if v == 'stale')} stale, {sum(1 for v in states.values() if v == 'none')} none")
    # Printed, not failed: a group exported again makes its Spanish file stale
    # until it is translated again, and that must not turn the whole gate red.

note = f" ({skipped} skipped" + (": no real Spanish library yet)" if not real else ")") if skipped else ""
print(f"\n{'ALL GREEN' + note if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
