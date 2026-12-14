"""Themed ad groups inside one category (round 807; the owner's decision of
Nov 10 2026, item 7: "Keywords segmented into themed ad groups"). Stdlib only.

What it does
------------
`suggest(keywords, category_name)` splits one category's keywords into ad
groups by theme (Ford: Dealer, Body types, Hybrid, Buy, and a General group
for the rest). It is deterministic (the same keywords always give the same
groups, in the same order) and explainable (each group says which words put
a keyword there). The rep then moves keywords, makes a new group, merges,
renames or removes an empty group with `apply`, and the saved version keeps
the result. `check` is the one rule for what a stored grouping may hold.

Why it works this way
---------------------
* No model and no network: the decision asks for "deterministic and
  explainable", and the package must lift out alone (HANDOFF section 3).
* A word in nearly every keyword (the brand, "ford") says nothing about a
  theme, so words in at least CORE_SHARE of the keywords, and the category
  name's own words, are left out.
* Plain modifiers ("new", "best", "the") never make a theme on their own.
* A small table of word families (FAMILIES) folds words that mean the same
  intent: dealer, dealership and showroom are one Dealer theme; sedan, suv,
  coupe and crossover are one Body types theme. The table is data, printed
  in HANDOFF section 7.22, and a family wins over a plain word.
* A keyword joins the most specific theme it has (the fewest keywords), so
  "ford car dealer" is a Dealer keyword, not a Car keyword. Ties go to the
  word that comes first in the keyword ("hybrid cars" is Hybrid).
* A theme needs at least MIN_GROUP keywords; smaller ones fall back into the
  default group, and at most MAX_THEMES themes are kept (largest first). A
  category under SMALL_CATEGORY keywords stays one group.
* The forecast stays at campaign level (the decision): nothing here changes
  a volume, a bid or a click.

Shape of a stored grouping (version 1)
--------------------------------------
    {"v": 1, "default": 0,
     "groups": [{"name": "General", "theme": "", "why": "...",
                 "keywords": ["[ford]", "\\"new ford\\""]}, ...]}

Keywords are the category's own spellings (match type marks kept); two
spellings are the same keyword when push.parse_keyword gives the same text
(case and spaces ignored) and match type. An empty group is allowed while
editing and is never built (`buildable`).
"""
import copy
import json
import re
import unicodedata

try:
    from . import push
except ImportError:  # run from this folder
    import push

VERSION = 1
SMALL_CATEGORY = 8      # the decision: one group for a small category (under about 8 keywords)
MIN_GROUP = 3           # a theme with fewer keywords goes back to the default group
MAX_THEMES = 8          # themed groups suggested, plus the default group
CORE_SHARE = 0.6        # a word in this share of the keywords is the category's own word
NAME_SHARE = 0.3        # a word of the category name in this share is too
GROUPS_MAX = 50         # groups a stored grouping may hold (empty ones count)
NAME_MAX = push.NAME_MAX
DEFAULT_NAME = "General"

# Words that never make a theme alone. Kept short on purpose: a word left out
# here only risks a theme the rep can merge away.
MODIFIERS = frozenset("""
a an and the of for in on to with at by from or my your our me i near best top
new newest latest cheap cheapest affordable good great free online official
""".split())

# Word families: words that mean one intent. A two word entry ("sports car")
# is matched before its single words. Labels are the group names.
FAMILIES = (
    ("dealer", "Dealer", ("dealer", "dealership", "showroom", "lot", "store", "shop", "outlet")),
    ("buy", "Buy", ("buy", "purchase", "sale", "deal", "price", "cost", "quote", "order")),
    ("finance", "Financing", ("finance", "financing", "lease", "leasing", "loan", "credit", "payment",
                              "apr", "rebate", "incentive")),
    ("used", "Used and certified", ("used", "preowned", "pre owned", "certified", "cpo")),
    ("service", "Service and repair", ("service", "repair", "maintenance", "part", "mechanic",
                                       "oil change", "tire", "brake", "inspection")),
    ("body", "Body types", ("sedan", "suv", "coupe", "crossover", "truck", "pickup", "van", "minivan",
                            "hatchback", "convertible", "wagon", "sports car")),
    ("location", "Near me", ("near me", "nearby", "local", "closest")),
    ("emergency", "Emergency", ("emergency", "24 hour", "same day", "urgent")),
    ("review", "Reviews and ratings", ("review", "rating", "reviews", "rated")),
)
def _fold(word):
    """A light, explainable plural fold: cars to car, batteries to battery."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss") and not word.endswith("us"):
        return word[:-1]
    return word


_FAMILY_LABEL = {key: label for key, label, _ in FAMILIES}
_FAMILY_WORDS = {}
_FAMILY_PAIRS = {}
for _key, _label, _words in FAMILIES:
    for _w in _words:
        # Folded the same way as a keyword's words, so "sports car" matches "sports cars".
        if " " in _w:
            _FAMILY_PAIRS[tuple(_fold(x) for x in _w.split())] = _key
        else:
            _FAMILY_WORDS[_fold(_w)] = _key


_NAME_WORD = re.compile(r"[0-9a-z\u00e0-\u00ff]+")


# Review B807-1: every invisible or direction changing character, not a short
# list: format, control, private use, surrogate and separator categories, plus
# the Hangul fillers that render blank.
_BLANK_LOOKING = frozenset("\u115f\u1160\u3164\uffa0")


def _hidden(name):
    return any(unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp") or ch in _BLANK_LOOKING
               for ch in name)


class ThemeError(ValueError):
    """A grouping or an edit that cannot be used. The message is plain."""


def _norm(text):
    return " ".join(str(text or "").split())


def kw_key(spelling):
    """The identity of a keyword: text without case or extra spaces, and its match type."""
    text, mt = push.parse_keyword(spelling)
    return text.lower() + "|" + mt


def _words(spelling):
    text, _mt = push.parse_keyword(spelling)
    return [_fold(w) for w in _NAME_WORD.findall(text.lower())]


def _themes_of(words, core):
    """Themes a keyword's words point at, in the order they appear, each once.
    A theme is ("f", family key) or ("w", word)."""
    out, i = [], 0
    while i < len(words):
        pair = tuple(words[i:i + 2])
        if len(pair) == 2 and pair in _FAMILY_PAIRS:
            t, i = ("f", _FAMILY_PAIRS[pair]), i + 2
        else:
            w, i = words[i], i + 1
            if w in core:
                continue
            if w in _FAMILY_WORDS:
                t = ("f", _FAMILY_WORDS[w])
            elif w in MODIFIERS or len(w) < 2 or w.isdigit():
                continue
            else:
                t = ("w", w)
        if t not in out:
            out.append(t)
    return out


def _label(theme):
    kind, value = theme
    return _FAMILY_LABEL[value] if kind == "f" else value[:1].upper() + value[1:]


def _theme_key(theme):
    return theme[0] + ":" + theme[1]


def unique_keywords(keywords):
    """The category's keywords, each once (first spelling kept), as text."""
    out, seen = [], set()
    if not isinstance(keywords, (list, tuple)):   # review B807-2: never raises on a number or text
        return out
    for k in keywords:
        if not isinstance(k, str) or not push.parse_keyword(k)[0]:   # "[]" and '""' hold no keyword
            continue
        key = kw_key(k)
        if key not in seen:
            seen.add(key)
            out.append(k)
    return out


def suggest(keywords, category_name=""):
    """Split one category's keywords into themed groups. Returns a version 1
    grouping (see the module text). Never raises on odd keywords: text that is
    not a keyword is skipped, repeats are kept once."""
    kws = unique_keywords(keywords)
    general = {"name": DEFAULT_NAME, "theme": "", "why": "Keywords with no theme of their own.", "keywords": []}
    if len(kws) < SMALL_CATEGORY:
        general["why"] = f"A category under {SMALL_CATEGORY} keywords stays one ad group."
        general["keywords"] = list(kws)
        return {"v": VERSION, "default": 0, "groups": [general]}
    words = {k: _words(k) for k in kws}
    count = {}
    for k in kws:
        for w in set(words[k]):
            count[w] = count.get(w, 0) + 1
    core = {w for w, n in count.items() if n >= CORE_SHARE * len(kws)}
    # The category name's own words count as the category's words when they are
    # common in its keywords (a third or more), never when they name a family
    # ("Ford Dealers" must not hide the Dealer theme).
    for w in _NAME_WORD.findall(str(category_name or "").lower()):
        w = _fold(w)
        if w not in _FAMILY_WORDS and count.get(w, 0) >= NAME_SHARE * len(kws):
            core.add(w)
    themes = {k: _themes_of(words[k], core) for k in kws}
    df = {}
    for k in kws:
        for t in themes[k]:
            df[t] = df.get(t, 0) + 1
    seen_words = {}   # theme -> words that put keywords there, in first seen order
    assigned = {}
    for k in kws:
        cands = [t for t in themes[k] if df[t] >= MIN_GROUP]
        if not cands:
            continue
        fam = [t for t in cands if t[0] == "f"]
        pool = fam or cands
        best = min(pool, key=lambda t: (df[t], pool.index(t)))
        assigned[k] = best
    sizes = {}
    for t in assigned.values():
        sizes[t] = sizes.get(t, 0) + 1
    kept = sorted((t for t, n in sizes.items() if n >= MIN_GROUP), key=lambda t: (-sizes[t], _label(t).lower()))
    kept = kept[:MAX_THEMES]
    groups = {t: {"name": _label(t), "theme": _theme_key(t), "why": "", "keywords": []} for t in kept}
    for k in kws:
        t = assigned.get(k)
        if t in groups:
            groups[t]["keywords"].append(k)
            ws = seen_words.setdefault(t, [])
            for w in _family_words_in(k, t):
                if _fold(w.split()[-1]) not in {_fold(x.split()[-1]) for x in ws}:
                    ws.append(w)
        else:
            general["keywords"].append(k)
    out = [general] + [groups[t] for t in kept]
    for g in out[1:]:
        t = next(x for x in kept if _theme_key(x) == g["theme"])
        ws = seen_words.get(t) or [t[1]]
        g["why"] = "Keywords with " + _or_list(ws) + "."
    if not general["keywords"]:
        general["why"] = "Every keyword found a theme; this group is empty and is not built."
    _dedupe_names(out)
    return {"v": VERSION, "default": 0, "groups": out}


def _family_words_in(spelling, theme):
    """The words of one keyword that belong to its theme, as typed (for the why line)."""
    text, _ = push.parse_keyword(spelling)
    raw = _NAME_WORD.findall(text.lower())
    folded = [_fold(w) for w in raw]
    kind, value = theme
    found, i = [], 0
    while i < len(folded):
        pair = tuple(folded[i:i + 2])
        if kind == "f" and len(pair) == 2 and _FAMILY_PAIRS.get(pair) == value:
            found.append(" ".join(raw[i:i + 2]))
            i += 2
            continue
        w = folded[i]
        if (kind == "f" and _FAMILY_WORDS.get(w) == value) or (kind == "w" and w == value):
            found.append(raw[i])
        i += 1
    return found


def _or_list(words):
    q = ['"' + w + '"' for w in words[:6]]
    if len(words) > 6:
        q.append("similar words")
    return q[0] if len(q) == 1 else ", ".join(q[:-1]) + " or " + q[-1]


def _name_key(name):
    # Review B807-1: one accented letter and a letter plus a combining accent are one name.
    return unicodedata.normalize("NFKC", _norm(name)).casefold()


def _dedupe_names(groups):
    names = set()
    for g in groups:
        base = _norm(g["name"]) or "Ad group"
        name, n = base, 2
        while _name_key(name) in names:
            name, n = f"{base} ({n})", n + 1
        names.add(_name_key(name))
        g["name"] = name


def _is_version(v):
    return type(v) is int and v == VERSION   # True is not version 1


def check(grouping, keywords):
    """Plain problems with a stored grouping against the category's keywords
    (an empty list means it can be saved and built). Every keyword must sit in
    exactly one group; names are non empty, unique (case and spaces ignored)
    and at most NAME_MAX characters; at most GROUPS_MAX groups; `default`
    points at a group. Never raises."""
    problems = []
    if not isinstance(grouping, dict) or not _is_version(grouping.get("v")) or not isinstance(grouping.get("groups"), list):
        return ["The ad groups cannot be read."]
    groups = grouping["groups"]
    if not groups:
        return ["There must be at least one ad group."]
    if len(groups) > GROUPS_MAX:
        problems.append(f"At most {GROUPS_MAX} ad groups, this has {len(groups)}.")
    d = grouping.get("default")
    if isinstance(d, bool) or not isinstance(d, int) or not 0 <= d < len(groups):
        problems.append("The default ad group is missing.")
    want = {kw_key(k): k for k in unique_keywords(keywords)}
    where, names = {}, {}
    for i, g in enumerate(groups):
        if not isinstance(g, dict) or not isinstance(g.get("keywords"), list) or not isinstance(g.get("name"), str):
            problems.append(f"Ad group {i + 1} cannot be read.")
            continue
        name = _norm(g["name"])
        if not name:
            problems.append(f"Ad group {i + 1} needs a name.")
        elif len(name) > NAME_MAX:
            problems.append(f"Ad group {i + 1}: a name is at most {NAME_MAX} characters.")
        elif _hidden(name):
            problems.append(f"Ad group {i + 1}: the name has a hidden character.")
        elif _name_key(name) in names:
            problems.append(f"Two ad groups are called {name!r}.")
        else:
            names[_name_key(name)] = i
        for k in g["keywords"]:
            if not isinstance(k, str):
                problems.append(f"Ad group {i + 1} holds something that is not a keyword.")
                continue
            key = kw_key(k)
            if key not in want:
                problems.append(f"{k} is not one of this category's keywords.")
            elif key in where:
                problems.append(f"{k} is in two ad groups.")
            else:
                where[key] = i
    missing = [want[k] for k in want if k not in where]
    if missing:
        problems.append(f"{len(missing)} keyword(s) are in no ad group, first {missing[0]}.")
    return problems


def reconcile(grouping, keywords, category_name=""):
    """A grouping brought in line with the category's keywords as they are now
    (after keywords were added or removed for the estimate): removed keywords
    leave their group, new ones join the default group, nothing else moves.
    A `default` stored as digits ("1", as some stores give numbers back) is
    read as the number (review N807-1: the rep's groups are never dropped for
    that). A grouping that still cannot be read is suggested again from the
    keywords and the category name. Returns a new grouping."""
    g = copy.deepcopy(grouping) if isinstance(grouping, dict) else grouping
    if isinstance(g, dict) and isinstance(g.get("default"), str) and g["default"].isdigit():
        g["default"] = int(g["default"])
    if check_shape(g):
        return suggest(keywords, category_name)
    want = {kw_key(k): k for k in unique_keywords(keywords)}
    placed = set()
    for grp in g["groups"]:
        keep = []
        for k in grp["keywords"]:
            key = kw_key(k) if isinstance(k, str) else None
            if key in want and key not in placed:
                placed.add(key)
                keep.append(want[key])
        grp["keywords"] = keep
    d = g["default"]
    g["groups"][d]["keywords"].extend(k for key, k in want.items() if key not in placed)
    return g


def check_shape(grouping):
    """Problems with the grouping's shape alone (no keyword rules)."""
    if not isinstance(grouping, dict) or not _is_version(grouping.get("v")) or not isinstance(grouping.get("groups"), list) \
            or not grouping["groups"]:
        return ["The ad groups cannot be read."]
    d = grouping.get("default")
    if isinstance(d, bool) or not isinstance(d, int) or not 0 <= d < len(grouping["groups"]):
        return ["The default ad group is missing."]
    for g in grouping["groups"]:
        if not isinstance(g, dict) or not isinstance(g.get("keywords"), list) or not isinstance(g.get("name"), str):
            return ["The ad groups cannot be read."]
    return []


def _index(grouping, i, what="ad group"):
    if isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < len(grouping["groups"]):
        raise ThemeError(f"That {what} is not there.")
    return i


def apply(grouping, op):
    """One edit, returning a new grouping (the old one is never changed).
    Edits:
      {"op": "move", "keywords": [...], "to": i}
      {"op": "new", "name": "...", "keywords": [...]}    a new group, keywords moved into it
      {"op": "merge", "from": i, "into": j}              i's keywords join j, i goes
      {"op": "rename", "group": i, "name": "..."}
      {"op": "remove", "group": i}                       only an empty group
    The default group can be renamed and merged into, never removed or merged
    away. Raises ThemeError with a plain message."""
    if check_shape(grouping):
        raise ThemeError("The ad groups cannot be read.")
    if not isinstance(op, dict):
        raise ThemeError("That change cannot be read.")
    g = copy.deepcopy(grouping)
    kind = op.get("op")
    if kind in ("move", "new"):
        keys = op.get("keywords")
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
            raise ThemeError("Choose at least one keyword.")
        moving = {kw_key(k) for k in keys}
        if kind == "new":
            if len(g["groups"]) >= GROUPS_MAX:
                raise ThemeError(f"At most {GROUPS_MAX} ad groups.")
            name = _clean_name(op.get("name"), g, None)
            g["groups"].append({"name": name, "theme": "", "why": "Made by hand.", "keywords": []})
            to = len(g["groups"]) - 1
        else:
            to = _index(g, op.get("to"))
        found = []
        for grp in g["groups"]:
            stay = []
            for k in grp["keywords"]:
                (found if isinstance(k, str) and kw_key(k) in moving else stay).append(k)
            grp["keywords"] = stay
        missing = moving - {kw_key(k) for k in found}
        if missing:
            raise ThemeError("A chosen keyword is not in any ad group.")
        g["groups"][to]["keywords"].extend(found)
        return g
    if kind == "merge":
        i, j = _index(g, op.get("from")), _index(g, op.get("into"))
        if i == j:
            raise ThemeError("Choose another ad group to merge into.")
        if i == g["default"]:
            raise ThemeError(f"The default group cannot be merged away; merge the other group into it.")
        g["groups"][j]["keywords"].extend(g["groups"][i]["keywords"])
        del g["groups"][i]
        if g["default"] > i:
            g["default"] -= 1
        return g
    if kind == "rename":
        i = _index(g, op.get("group"))
        g["groups"][i]["name"] = _clean_name(op.get("name"), g, i)
        return g
    if kind == "remove":
        i = _index(g, op.get("group"))
        if i == g["default"]:
            raise ThemeError("The default group stays.")
        if g["groups"][i]["keywords"]:
            raise ThemeError("Move or merge its keywords first; only an empty ad group can be removed.")
        del g["groups"][i]
        if g["default"] > i:
            g["default"] -= 1
        return g
    raise ThemeError("That change cannot be read.")


def _clean_name(name, grouping, own):
    if not isinstance(name, str) or not _norm(name):
        raise ThemeError("An ad group needs a name.")
    name = _norm(name)
    if len(name) > NAME_MAX:
        raise ThemeError(f"A name is at most {NAME_MAX} characters.")
    if _hidden(name):
        raise ThemeError("The name has a hidden character.")
    for i, grp in enumerate(grouping["groups"]):
        if i != own and _name_key(grp.get("name")) == _name_key(name):
            raise ThemeError(f"Another ad group is called {grp.get('name')!r}.")
    return name


def buildable(grouping):
    """The groups that would be built: those with keywords, in order, as
    (name, keywords). Empty groups are never built (the design)."""
    if check_shape(grouping):
        raise ThemeError("The ad groups cannot be read.")
    return [(_norm(g["name"]), list(g["keywords"])) for g in grouping["groups"] if g["keywords"]]


def summary(grouping):
    """One line per group for a screen or a log: name, count, why."""
    if check_shape(grouping):
        return []
    return [f'{g["name"]} ({len(g["keywords"])}): {g.get("why") or ""}'.rstrip(": ") for g in grouping["groups"]]


# ---------------------------------------------------------------------------
# Round 820 (the owner's decision of Nov 10, item 7, part 2b, slice 1): the saved
# version stores the grouping a person made. A package keeps one grouping per
# category under pkg["estimate"][SAVED_KEY], keyed by the category's id as text, and
# only when it differs from what `suggest` gives for the same keywords: an untouched
# grouping is the suggestion, so storing it would freeze today's engine into the
# version and send every later keyword to the default group (review B820-1). Opening
# a version reads its stored grouping, brought in line with the keywords as they are
# now (reconcile); a category with none, or one that cannot be read, is suggested.
# Saving a new version carries the earlier version's groupings over, reconciled, so
# the rep's groups survive keyword edits. Nothing here changes what the printable
# estimate or the push builds (the next rounds read `buildable`).

SAVED_KEY = "ad_groups"
SAVED_KEY_MAX = 64       # characters of a category id kept as a key
SAVED_CATEGORIES_MAX = 50
WHY_MAX = 300            # characters of a group's why line kept from stored data
THEME_MAX = 120


def category_key(category):
    """The text a category's grouping is stored under: its id ("2161786"), or "" when
    it has none that can be read (then it is always suggested, never stored)."""
    cid = category.get("id") if isinstance(category, dict) else None
    if isinstance(cid, bool) or not isinstance(cid, (int, str)):
        return ""
    key = str(cid).strip()
    return key if key and len(key) <= SAVED_KEY_MAX and not _hidden(key) else ""


def _keywords_of(category):
    pos = category.get("positives") if isinstance(category, dict) else None
    return [k for k in pos if isinstance(k, str)] if isinstance(pos, list) else []   # never a string letter by letter


def stored(pkg):
    """The groupings a package was saved with ({key: grouping}), or {}."""
    est = pkg.get("estimate") if isinstance(pkg, dict) else None
    got = est.get(SAVED_KEY) if isinstance(est, dict) else None
    return got if isinstance(got, dict) else {}


def _known(grouping):
    """A stored grouping rebuilt from the known fields only (review N820-4): v, default
    (a whole number, or up to three ASCII digits as text), and each group's name, theme,
    why and keywords, the text fields cut to their limits. None when it cannot be read."""
    if not isinstance(grouping, dict) or not isinstance(grouping.get("groups"), list):
        return None
    d = grouping.get("default")
    if isinstance(d, str) and d.isascii() and d.isdigit() and len(d) <= 3:
        d = int(d)
    groups = []
    for g in grouping["groups"][:GROUPS_MAX + 1]:
        if not isinstance(g, dict):
            return None
        theme, why = g.get("theme"), g.get("why")
        groups.append({"name": g.get("name"), "theme": theme[:THEME_MAX] if isinstance(theme, str) else "",
                       "why": why[:WHY_MAX] if isinstance(why, str) else "", "keywords": g.get("keywords")})
    out = {"v": grouping.get("v"), "default": d, "groups": groups}
    return None if check_shape(out) else out


def groupings(categories, saved=None):
    """[(category, grouping, source)] for each category that is a dict, in order.
    source is "saved" when `saved` ({key: grouping}) holds a readable grouping for the
    category that, reconciled to its keywords, passes `check`; otherwise the grouping
    is a fresh suggestion and source is "suggested". A second category with the same
    key is always suggested. Never raises on odd stored data."""
    saved = saved if isinstance(saved, dict) else {}
    out, seen = [], set()
    for c in categories if isinstance(categories, (list, tuple)) else []:
        if not isinstance(c, dict):
            continue
        kws, name, key = _keywords_of(c), str(c.get("name") or ""), category_key(c)
        r = None
        if key and key not in seen:
            seen.add(key)
            try:   # review N820-3: one bad stored entry never drops the other categories
                g = _known(saved.get(key))
                r = reconcile(g, kws, name) if g is not None else None
                if r is not None and check(r, kws):
                    r = None
            except Exception:  # noqa: BLE001 - stored data the engine cannot read is suggested again
                r = None
        out.append((c, r, "saved") if r is not None else (c, suggest(kws, name), "suggested"))
    return out


def for_save(categories, previous=None, edited=None):
    """The {key: grouping} a new version is saved with: for each category with a key,
    the earlier version's grouping (`previous`, as `stored` gives it) reconciled to the
    keywords as they are now, only when it differs from the suggestion for those
    keywords (a person changed it). At most SAVED_CATEGORIES_MAX categories.
    Round 824: `edited` ({key: grouping}, as `posted` gives it) is what the person
    changed on the screen before saving; a key in it wins over `previous`, so a
    grouping put back to the suggestion is not stored."""
    merged = dict(previous) if isinstance(previous, dict) else {}
    if isinstance(edited, dict):
        merged.update(edited)
    out = {}
    for c, g, src in groupings(categories, merged):
        key = category_key(c)
        if src != "saved" or not key or key in out or len(out) >= SAVED_CATEGORIES_MAX:
            continue
        if g != suggest(_keywords_of(c), str(c.get("name") or "")):
            out[key] = g
    return out


# ---------------------------------------------------------------------------
# Round 824 (the owner's decision of Nov 10, item 7, part 2b, slice 2): the editing
# screen. The screen edits the groupings in the browser with the same five edits as
# `apply` (move, new, merge, rename, remove) and posts the result with every form of
# the estimate as one JSON object, {category key: grouping}, for the categories it
# shows. `posted` reads that object back for the categories the estimate sends: each
# entry is rebuilt from the known fields (`_known`), brought in line with the keywords
# as they are now (`reconcile`) and checked (`check`). Unlike a stored grouping, which
# is quietly suggested again when it cannot be read, a posted one that fails says why,
# so a change the person just made is never lost without a word. A key for a category
# the estimate no longer sends is left out.

POSTED_MAX = 200_000     # characters of the posted JSON read at all


def posted(categories, text):
    """({key: grouping}, problems) from the screen's posted JSON text. Empty text gives
    ({}, []). Never raises."""
    if not isinstance(text, str) or not text.strip():
        return {}, []
    if len(text) > POSTED_MAX:
        return {}, ["The ad group changes are too long to read. Reload the estimate and make them again."]
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return {}, ["The ad group changes cannot be read. Reload the estimate and make them again."]
    out, problems, seen = {}, [], set()
    for c in categories if isinstance(categories, (list, tuple)) else []:
        if not isinstance(c, dict):
            continue
        key = category_key(c)
        if not key or key in seen or key not in data:
            continue
        seen.add(key)
        name = str(c.get("name") or "Category")
        kws = _keywords_of(c)
        try:
            g = _known(data[key])
            r = reconcile(g, kws, name) if g is not None else None
            bad = ["The ad groups cannot be read."] if r is None else check(r, kws)
        except Exception:  # noqa: BLE001 - odd posted data is a plain problem, never a 500
            r, bad = None, ["The ad groups cannot be read."]
        if bad:
            problems.append(f"{name}: {bad[0]}")
            continue
        out[key] = r
        if len(out) >= SAVED_CATEGORIES_MAX:
            break
    return out, problems
