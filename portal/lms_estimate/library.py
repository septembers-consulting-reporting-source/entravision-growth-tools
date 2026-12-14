"""Category library loader.

The library is what `exporter/lms_bulk_export.js` writes: one
`lms_<root>_library_<YYYY-MM-DD>.json` per top level category (plus the
categories, keywords and ads CSVs, which are for people, not for this loader).
The JSON holds every category in the subtree; negatives are stored once in
`negativeDictionary` and each category's `neg` array holds indexes into it.

Where it is read from, first match wins:
  1. the `source` argument (a file, a folder or an https URL);
  2. the LMS_LIBRARY_SOURCE environment setting (same three forms);
  3. this package's data/library/ folder.
A folder is read as one library: the newest file of every top level group
(the <root> in the file name) is loaded and the groups are merged (round
568; the bulk export writes one file per group, 26 of them). "Newest" is the
date in the file name, so a copied file with a fresh modification time never
outranks a newer export. A file or a URL is read as that one file.

Stdlib only. Never contacts advertiserreports: people run the exporter and
drop the files in data/library/.

Spanish (round 746). The platform has no Spanish library, so the English
export is translated one group at a time and each translated group is saved
beside its English file as `lms_<root>_library_es_<YYYY-MM-DD>.json` (the date
is the day it was translated). The English loader never reads those files
(FILE_RE does not match their names); `load_spanish` reads them, and
`spanish_status` says which groups have one and whether it still matches the
English export it was translated from. `tools/check_translation.py` checks a
translated file against its English file before it is dropped here.
"""
import datetime
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIR = os.path.join(HERE, "data", "library")
ENV_SOURCE = "LMS_LIBRARY_SOURCE"
FILE_RE = re.compile(r"^lms_([a-z0-9_]+)_library_(\d{4}-\d{2}-\d{2})\.json$")
# A Spanish file's name. FILE_RE above needs the date straight after "_library_",
# so it never matches one of these and an English load never reads one.
ES_FILE_RE = re.compile(r"^lms_([a-z0-9_]+)_library_es_(\d{4}-\d{2}-\d{2})\.json\Z")   # \Z: a name ending in a newline is not a library file
MAX_BYTES = 50_000_000   # the host repo refuses to commit files over 50 MB, so no library file can be bigger
MAX_TOTAL_BYTES = 200_000_000   # all group files of one folder together (round 568); about 16 times today's 12.6 MB
MAX_GROUPS = 100          # the bulk export writes 26 groups today
URL_TIMEOUT = 20          # seconds per socket operation
URL_DEADLINE = 60         # seconds for the whole download


LOST_NEGATIVE = ("a negative keyword was lost in the export (written as null by the exporter "
                 "before round 568); export this group again")


class LibraryError(Exception):
    """The library could not be found, read or trusted. Never guessed around."""


def _files(folder, pattern):
    """Files in a folder whose name matches `pattern`, newest first: [(date, root, path)]."""
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    out = []
    for n in names:
        mt = pattern.match(n)
        path = os.path.join(folder, n)
        if not mt or os.path.islink(path) or not os.path.isfile(path):
            continue   # links are skipped: the library is a real file dropped in this folder
        try:
            datetime.date.fromisoformat(mt.group(2))
        except ValueError:
            continue   # an impossible date (9999-99-99) never outranks a real export
        out.append((mt.group(2), mt.group(1), path))
    out.sort(key=lambda r: (r[0], r[1]), reverse=True)
    return out


def library_files(folder=DEFAULT_DIR):
    """Library files in a folder, newest first: [(date, root, path)]."""
    return _files(folder, FILE_RE)


def spanish_files(folder=DEFAULT_DIR):
    """Spanish library files in a folder, newest first: [(date, root, path)].

    Same rules as library_files: links are skipped and the date must be real."""
    return _files(folder, ES_FILE_RE)


def spanish_group_files(folder=DEFAULT_DIR):
    """The newest Spanish file of every group in a folder, by group name: [(root, date, path)]."""
    best = {}
    for date, root, path in spanish_files(folder):
        if root not in best:   # spanish_files is newest first
            best[root] = (root, date, path)
    return [best[r] for r in sorted(best)]


def newest_file(folder=DEFAULT_DIR, root=None):
    for date, r, path in library_files(folder):
        if root is None or r == root:
            return path
    return None


def group_files(folder=DEFAULT_DIR):
    """The newest library file of every group in a folder, by group name: [(root, date, path)].

    A group whose only file is older than the others still counts: every
    group is exported on its own, so its newest file is its current one."""
    best = {}
    for date, root, path in library_files(folder):
        if root not in best:   # library_files is newest first
            best[root] = (root, date, path)
    return [best[r] for r in sorted(best)]


def source_files(source):
    """The files load(source) reads for a file or folder source; [] for a URL or nothing."""
    if isinstance(source, os.PathLike):
        source = os.fspath(source)
    if not isinstance(source, str) or not source.strip() or re.match(r"^[a-z][a-z0-9+.-]*://", source, re.I):
        return []
    if os.path.isdir(source):
        return [path for _, _, path in group_files(source)]
    return [source]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: the configured https URL is the only place read."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise LibraryError(f"the library URL redirected ({code}); set the final https URL instead")


def _read_url(url):
    """Read an https URL set by whoever configures the tool, never by an end user.

    Redirects are refused (no downgrade to http, no hop to another host), the
    body is capped at 64 MB and the whole download has a deadline.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise LibraryError("a library URL must be a full https address")
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    start = time.monotonic()
    chunks, size = [], 0
    try:
        with opener.open(req, timeout=URL_TIMEOUT) as resp:
            if urllib.parse.urlsplit(resp.geturl()).scheme != "https":
                raise LibraryError("the library URL did not stay on https")
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BYTES:
                    raise LibraryError("the library at that URL is larger than the 50 MB limit")
                if time.monotonic() - start > URL_DEADLINE:
                    raise LibraryError("the library download took longer than 60 seconds")
                chunks.append(chunk)
    except LibraryError:
        raise
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise LibraryError("could not read the library URL: " + str(getattr(e, "reason", e))) from None
    return b"".join(chunks)


def _read_source(source):
    """(raw bytes, label) for one file or https URL. A folder is load()'s job (every group)."""
    if isinstance(source, os.PathLike):
        source = os.fspath(source)
    if not isinstance(source, str) or not source.strip():
        raise LibraryError("the library source must be a file, a folder or an https URL")
    if re.match(r"^[a-z][a-z0-9+.-]*://", source, re.I):
        return _read_url(source), source
    if not os.path.isfile(source):
        raise LibraryError("library file not found: " + source)
    with open(source, "rb") as fh:
        data = fh.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise LibraryError("library file is larger than the 50 MB limit")
    return data, source


def resolve_source(source=None):
    """The source that load() would read, or None when there is no library.

    For the default folder this is the folder itself (every group is read),
    or None when it holds no library file."""
    if source:
        return source
    env = os.environ.get(ENV_SOURCE, "").strip()
    if env:
        return env
    return DEFAULT_DIR if library_files(DEFAULT_DIR) else None


def _parse(raw, label):
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except RecursionError:
        raise LibraryError(label + ": library JSON is nested too deeply") from None
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise LibraryError(label + ": library is not valid JSON: " + str(e)) from None


def merge(docs):
    """One library document from several group exports [(root, doc)], or a LibraryError.

    Each group has its own negativeDictionary; the merged one keeps each text
    once and every category's neg indexes are rewritten to point into it. A
    category id in two groups is refused (the platform's ids are unique, so a
    repeat means a broken or doctored file). Nothing is guessed around: one
    bad group file refuses the whole load and names the file."""
    negs, index, cats, errors, groups, seen = [], {}, [], {}, [], {}
    for root, doc, label in docs:
        label = os.path.basename(str(label))   # review N568-5: messages name the file, never the server path
        if not isinstance(doc, dict) or not isinstance(doc.get("categories"), list) \
                or not isinstance(doc.get("negativeDictionary"), list):
            raise LibraryError(label + ": not a library export: categories and negativeDictionary are required")
        own = doc["negativeDictionary"]
        if not all(isinstance(x, str) for x in own):
            raise LibraryError(label + ": every entry in negativeDictionary must be text")
        err = doc.get("errors")
        if err is not None and not isinstance(err, dict):
            raise LibraryError(label + ": errors must be an object of category id to message")
        try:
            # Review N568-1: every group is checked on its own first, so any
            # problem the checks find names the file to export again.
            Library(doc, label)
        except LibraryError as e:
            raise LibraryError(f"{label}: {e}") from None
        except RecursionError:
            raise LibraryError(label + ": library JSON is nested too deeply") from None
        for c in doc["categories"]:
            key = str(c["id"])
            if key in seen:
                raise LibraryError(f"category {c['id']} is in both {seen[key]} and {label}")
            seen[key] = label
        remap = []
        for text in own:
            if text not in index:
                index[text] = len(negs)
                negs.append(text)
            remap.append(index[text])
        for c in doc["categories"]:
            if isinstance(c, dict) and isinstance(c.get("neg"), list):
                n = len(remap)
                bad = [i for i in c["neg"] if i is not None and (isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < n)]
                if bad:
                    raise LibraryError(f"{label}: category {c.get('id')} points at a negative that is not in the dictionary")
                # None (a negative the old exporter lost) stays None so Library sets the category aside.
                c = dict(c, neg=[None if i is None else remap[i] for i in c["neg"]])
            cats.append(c)
        for k, v in (err or {}).items():
            errors[f"{root}:{k}"] = v
        groups.append({"group": root, "root": doc.get("root"), "exported": doc.get("exported"),
                       "file": label, "categories": len(doc["categories"])})
    exported = [g["exported"] for g in groups if isinstance(g["exported"], str)]
    return {"root": groups[0]["root"] if len(groups) == 1 else None,
            "exported": max(exported) if exported else None,
            "negativeDictionary": negs, "categories": cats, "errors": errors, "groups": groups}


def _load_folder(folder):
    files = group_files(folder)
    if not files:
        raise LibraryError("no lms_<root>_library_<date>.json file in the library folder")
    if len(files) > MAX_GROUPS:
        raise LibraryError(f"more than {MAX_GROUPS} library groups in the library folder")
    docs, total = [], 0
    for root, _date, path in files:
        raw, label = _read_source(path)
        total += len(raw)
        if total > MAX_TOTAL_BYTES:
            raise LibraryError("the library files together are larger than the 200 MB limit")
        docs.append((root, _parse(raw, os.path.basename(label)), label))
    try:
        return Library(merge(docs), os.path.basename(os.path.normpath(folder)))
    except RecursionError:
        raise LibraryError("library JSON is nested too deeply") from None


def load(source=None):
    """Load and validate a library. Raises LibraryError when none is available.

    A folder loads the newest file of every group, merged (round 568)."""
    src = resolve_source(source)
    if not src:
        raise LibraryError("no category library: drop the lms_<root>_library_<date>.json files from "
                           "lms_bulk_export.js into data/library/, or set " + ENV_SOURCE)
    if isinstance(src, os.PathLike):
        src = os.fspath(src)
    if isinstance(src, str) and not re.match(r"^[a-z][a-z0-9+.-]*://", src, re.I) and os.path.isdir(src):
        return _load_folder(src)
    raw, label = _read_source(src)
    return Library(_parse(raw, os.path.basename(str(label))), label)


def _is_url(source):
    return bool(re.match(r"^[a-z][a-z0-9+.-]*://", source, re.I))


def _read_spanish(path):
    """(document, base name) of one Spanish group file, or a LibraryError that names it.

    Review R746-B1 and B2: every failure here is a LibraryError with the base
    name only. A file that cannot be opened or has gone since the folder was
    listed would otherwise raise OSError with the server path in its text, and
    a number of several thousand digits makes json raise a plain ValueError."""
    name = os.path.basename(str(path))
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
    except OSError:
        raise LibraryError(name + ": the library file could not be read") from None
    if len(raw) > MAX_BYTES:
        raise LibraryError(name + ": library file is larger than the 50 MB limit")
    try:
        return _parse(raw, name), name, len(raw)
    except LibraryError:
        raise
    except ValueError:
        raise LibraryError(name + ": library is not valid JSON") from None


def _spanish_header(doc, name):
    """The `translated` object of one Spanish group file, or a LibraryError naming the file.

    A file that does not say it is Spanish, or does not say which English
    export it was translated from, is refused: without source_exported nobody
    can tell whether it still matches the English library beside it."""
    if not isinstance(doc, dict):
        raise LibraryError(name + ": not a library export: categories and negativeDictionary are required")
    if doc.get("language") != "es":
        raise LibraryError(name + ': not a Spanish library file: "language" must be "es"')
    tr = doc.get("translated")
    if not isinstance(tr, dict):
        raise LibraryError(name + ': not a Spanish library file: the "translated" object is missing')
    for key in ("by", "source_exported"):
        if not isinstance(tr.get(key), str) or not tr[key].strip():
            raise LibraryError(f'{name}: not a Spanish library file: "translated" must say "{key}"')
    return tr


def _spanish_extras(doc, name):
    """{category id: {kept_english, negatives_spanish}} for one checked Spanish group file.

    Worked out per file before the merge is used, because merge() rewrites
    every neg index into one shared dictionary and after that an index no
    longer says whether a negative came with the English export or was added
    in Spanish. Call it only on a document merge() has accepted (so every
    category has an id, text keywords and neg indexes inside the dictionary)."""
    own = doc["negativeDictionary"]
    count = doc.get("negativeEnglishCount")
    if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= len(own):
        raise LibraryError(name + ": negativeEnglishCount must be a number from 0 to the size of negativeDictionary")
    out = {}
    for c in doc["categories"]:
        pos = c.get("pos") or []
        kept = c.get("posKept")
        if kept is None:
            kept = []
        if not isinstance(kept, list) or any(isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < len(pos)
                                             for i in kept):
            raise LibraryError(f"{name}: category {c['id']}: posKept must be a list of indexes into pos")
        out[c["id"]] = {
            "kept_english": [pos[i] for i in sorted(set(kept))],
            "negatives_spanish": [own[i] for i in (c.get("neg") or []) if i is not None and i >= count],
        }
    return out


def load_spanish(source=None):
    """Every Spanish group of a folder merged into one Library, or None when it has no Spanish file.

    `source` is a folder. With none given the folder is found the way load()
    finds it (the LMS_LIBRARY_SOURCE setting, then data/library/). A source
    that is one file or a URL is one English library, so it has no Spanish:
    None. Same limits and the same refusals as load(): one bad group file
    refuses the whole load and names the file.

    The Library returned has language "es", `translated` (one entry per group:
    group, file, date, source_file, source_exported), and for every category
    `kept_english` (keywords left in English on purpose) and
    `negatives_spanish` (the negatives added in Spanish), in category(cid)
    and in spanish_extras(cid)."""
    src = source or os.environ.get(ENV_SOURCE, "").strip() or DEFAULT_DIR
    if isinstance(src, os.PathLike):
        src = os.fspath(src)
    if not isinstance(src, str) or not src.strip():
        raise LibraryError("the library source must be a file, a folder or an https URL")
    if _is_url(src) or not os.path.isdir(src):
        return None
    files = spanish_group_files(src)
    if not files:
        return None
    if len(files) > MAX_GROUPS:
        raise LibraryError(f"more than {MAX_GROUPS} Spanish library groups in the library folder")
    docs, headers, total = [], [], 0
    for root, date, path in files:
        doc, name, size = _read_spanish(path)
        total += size
        if total > MAX_TOTAL_BYTES:
            raise LibraryError("the Spanish library files together are larger than the 200 MB limit")
        headers.append((root, date, name, _spanish_header(doc, name)))
        docs.append((root, doc, name))
    try:
        lib = Library(merge(docs), os.path.basename(os.path.normpath(src)))
    except RecursionError:
        raise LibraryError("library JSON is nested too deeply") from None
    extras = {}
    for (_root, doc, _label), (_r, _d, name, _tr) in zip(docs, headers):
        extras.update(_spanish_extras(doc, name))
    lib.language = "es"
    lib.translated = [{"group": root, "file": name,
                       "date": tr["date"] if isinstance(tr.get("date"), str) else date,
                       "source_file": tr.get("source_file"), "source_exported": tr["source_exported"]}
                      for root, date, name, tr in headers]
    lib._spanish = extras
    return lib


def spanish_status(folder=DEFAULT_DIR):
    """Which English groups have a Spanish file, and whether it is still current.

    One row per English group, by group name: {group, english_file,
    english_exported, spanish_file, spanish_date, source_exported, state}.
    state is "none" (no Spanish file), "current" (the Spanish file was
    translated from this very English export: its source_exported equals the
    English file's exported) or "stale" (the group was exported again since,
    or the Spanish file does not say what it was translated from). Reads only
    the header values; the files are not checked here (load_spanish does)."""
    seen = {"bytes": 0}
    def header(path):
        doc, _name, size = _read_spanish(path)   # the same guarded read for both languages: base names only
        seen["bytes"] += size
        if seen["bytes"] > MAX_TOTAL_BYTES:
            raise LibraryError("the library files together are larger than the 200 MB limit")
        return doc if isinstance(doc, dict) else {}
    if isinstance(folder, os.PathLike):
        folder = os.fspath(folder)
    if not isinstance(folder, str) or not os.path.isdir(folder):
        return []   # review R746-B5: a file path or a missing folder has no groups to report
    english = group_files(folder)
    spanish = {root: (date, path) for root, date, path in spanish_group_files(folder)}
    if len(english) > MAX_GROUPS or len(spanish) > MAX_GROUPS:
        raise LibraryError(f"more than {MAX_GROUPS} library groups in the library folder")   # the same cap as load()
    rows = []
    for root, _date, path in english:
        exported = header(path).get("exported")
        row = {"group": root, "english_file": os.path.basename(path), "english_exported": exported,
               "spanish_file": None, "spanish_date": None, "source_exported": None, "state": "none"}
        if root in spanish:
            date, es_path = spanish[root]
            tr = header(es_path).get("translated")
            source = tr.get("source_exported") if isinstance(tr, dict) else None
            row.update(spanish_file=os.path.basename(es_path), spanish_date=date, source_exported=source,
                       state="current" if isinstance(source, str) and source == exported else "stale")
        rows.append(row)
    return rows


def _strings(v, what, cid):
    if v is None:
        return []
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise LibraryError(f"category {cid}: {what} must be a list of text")
    return v


def _rsa(raw):
    """One RSA as {headlines, descriptions}; accepts the exporter's {h, d} list or the package shape."""
    if isinstance(raw, list):
        raw = raw[0] if raw else {}
    if not isinstance(raw, dict):
        return {"headlines": [], "descriptions": []}
    return {"headlines": list(raw.get("headlines", raw.get("h", [])) or []),
            "descriptions": list(raw.get("descriptions", raw.get("d", [])) or [])}


class Library:
    def __init__(self, doc, label=""):
        if not isinstance(doc, dict) or not isinstance(doc.get("categories"), list) \
                or not isinstance(doc.get("negativeDictionary"), list):
            raise LibraryError("not a library export: categories and negativeDictionary are required")
        self.label = label
        # Round 746: None for an English library (the export has no language
        # field); "es" for a Spanish file and for what load_spanish returns.
        self.language = doc.get("language") if isinstance(doc.get("language"), str) else None
        self.translated = []     # load_spanish fills it: one entry per Spanish group file
        self._spanish = None     # load_spanish fills it: {category id: kept_english, negatives_spanish}
        self.root = doc.get("root")
        groups = doc.get("groups")
        self.groups = list(groups) if isinstance(groups, list) else []
        self.exported = doc.get("exported")
        errors = doc.get("errors")
        if errors is not None and not isinstance(errors, dict):
            # Review R319-T2: stats() counts it and a list or text would be miscounted.
            raise LibraryError("errors must be an object of category id to message")
        self.errors = errors or {}
        self.negative_dictionary = doc["negativeDictionary"]
        if not all(isinstance(x, str) for x in self.negative_dictionary):
            raise LibraryError("every entry in negativeDictionary must be text")
        n = len(self.negative_dictionary)
        self._by_id = {}
        self.quarantined = {}
        seen = set()   # review N568-6: 1 and "1" are the same category to the host, which picks by text
        for c in doc["categories"]:
            if not isinstance(c, dict) or "id" not in c or isinstance(c["id"], bool) \
                    or not isinstance(c["id"], (int, str)):
                raise LibraryError("a category without a usable id")
            cid = c["id"]
            if str(cid) in seen:
                raise LibraryError(f"category {cid} appears twice")
            seen.add(str(cid))
            if not isinstance(c.get("name", ""), str):
                raise LibraryError(f"category {cid}: name must be text")
            _strings(c.get("pos"), "pos", cid)
            _strings(c.get("path"), "path", cid)
            neg = c.get("neg") or []
            if not isinstance(neg, list):
                raise LibraryError(f"category {cid}: neg must be a list")
            for i in neg:   # review N568-2: a bad index refuses even beside a lost one
                if i is not None and (isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < n):
                    raise LibraryError(f"category {cid} points at a negative that is not in the dictionary")
            if any(i is None for i in neg):
                # Round 568: the bulk exporter before round 568 wrote a negative
                # whose text is a built in property name ("constructor") as null.
                # Which negative it was is gone, so the category is set aside
                # (never offered with a negative missing) and named in stats();
                # re-export its group with the fixed exporter to bring it back.
                self.quarantined[cid] = LOST_NEGATIVE
                continue
            rsa = c.get("rsa") or []
            for ad in (rsa if isinstance(rsa, list) else [rsa]):
                if not isinstance(ad, dict):
                    raise LibraryError(f"category {cid}: each RSA must be an object")
                for key in ("h", "d", "headlines", "descriptions"):
                    _strings(ad.get(key), "RSA " + key, cid)
            self._by_id[cid] = c

    def __len__(self):
        return len(self._by_id)

    def ids(self):
        return list(self._by_id)

    def raw(self, cid):
        return self._by_id.get(cid)

    def category(self, cid):
        """A category in the estimate package shape forecast.py, render.py and push.py read."""
        c = self._by_id.get(cid)
        if c is None:
            raise KeyError(cid)
        path = c.get("path") or [c.get("name", "")]
        out = {
            "id": c["id"],
            "xref": c.get("xref"),
            "name": c.get("name", ""),
            "path": list(path),
            "selectable": bool(c.get("selectable")),
            "positives": list(c.get("pos") or []),
            "negatives": [self.negative_dictionary[i] for i in (c.get("neg") or [])],
            "rsa": _rsa(c.get("rsa")),
        }
        if self._spanish is not None:   # only what load_spanish returns; an English category is unchanged
            out.update(self.spanish_extras(cid))
        return out

    def spanish_extras(self, cid):
        """Round 746: {kept_english, negatives_spanish} for a category of a library
        from load_spanish; None for any other library. KeyError for an unknown id."""
        if cid not in self._by_id:
            raise KeyError(cid)
        if self._spanish is None:
            return None
        x = self._spanish.get(cid) or {}
        return {"kept_english": list(x.get("kept_english") or []),
                "negatives_spanish": list(x.get("negatives_spanish") or [])}

    def search(self, text, limit=20):
        """Categories whose name or path holds every word of `text`, ready ones first.

        Ready = selectable with positive keywords. Then a name match beats a
        path only match, then shallower categories, then the name.
        """
        words = [w for w in re.split(r"[^a-z0-9]+", (text or "").lower()) if w]
        if not words:
            return []
        hits = []
        for c in self._by_id.values():
            name = (c.get("name") or "").lower()
            path = " > ".join(c.get("path") or []).lower()
            if all(w in path or w in name for w in words):
                ready = bool(c.get("selectable")) and bool(c.get("pos"))
                in_name = all(w in name for w in words)
                hits.append(((not ready, not in_name, len(c.get("path") or []), name), c["id"]))
        hits.sort()
        return [self.category(cid) for _, cid in hits[:limit]]

    def _index(self):
        """Round 606: one lowercase row per category, built once per library
        (about 7,000 rows, a few milliseconds) so typing never rescans the export."""
        idx = getattr(self, "_idx", None)
        if idx is None:
            idx = []
            for c in self._by_id.values():
                path = list(c.get("path") or [c.get("name") or ""])
                name = (c.get("name") or "").lower()
                ready = bool(c.get("selectable")) and bool(c.get("pos"))
                idx.append((c["id"], name, " > ".join(path).lower(), ready, len(path), str(path[0])))
            self._idx = idx
        return idx

    def group_counts(self):
        """Round 606: [(group, categories)] by group name. A group is the first
        step of a category's path, the top level category it was exported under.
        Round 889 (circles audit Nov 21, rank 5): worked out once per library,
        which never changes after it is built; each call gets its own list."""
        kept = getattr(self, "_group_counts", None)
        if kept is None:
            counts = {}
            for row in self._index():
                counts[row[5]] = counts.get(row[5], 0) + 1
            kept = tuple(sorted(counts.items(), key=lambda kv: kv[0].lower()))
            self._group_counts = kept
        return list(kept)

    def find(self, text="", group="", limit=50):
        """Round 606: the category picker's search, (total, [summary]).

        Every word of `text` must be in the category's name or path (the path
        holds its group), as `search` does; `group` keeps one top level group.
        A group alone lists that group. Neither: (0, []). Ready ones first,
        then a name match before a path only match, then shallower, then the
        name. A summary is small on purpose (the picker never ships keywords):
        id, name, path, group, keywords and negatives counts, ready.
        """
        words = [w for w in re.split(r"[^a-z0-9]+", (text or "").lower()) if w][:12]
        group = str(group or "").strip()
        if not words and not group:
            return 0, []
        hits = []
        for cid, name, path, ready, depth, grp in self._index():
            if group and grp != group:
                continue
            if words and not all(w in path or w in name for w in words):
                continue
            in_name = all(w in name for w in words) if words else True
            hits.append(((not ready, not in_name, depth, name), cid))
        hits.sort()
        out = []
        for _k, cid in hits[:max(0, int(limit))]:
            c = self._by_id[cid]
            path = list(c.get("path") or [c.get("name") or ""])
            out.append({"id": cid, "name": c.get("name") or "", "path": path, "group": str(path[0]),
                        "keywords": len(c.get("pos") or []), "negatives": len(c.get("neg") or []),
                        "ready": bool(c.get("selectable")) and bool(c.get("pos"))})
        return len(hits), out

    def stats(self):
        """Round 889 (circles audit Nov 21, rank 5): counted once per library, which
        never changes after it is built; each call gets its own copy."""
        kept = getattr(self, "_stats", None)
        if kept is None:
            kept = self._count_stats()
            self._stats = kept
        return dict(kept)

    def _count_stats(self):
        cats = list(self._by_id.values())
        return {
            "root": self.root,
            "exported": self.exported,
            "categories": len(cats),
            "with_keywords": sum(1 for c in cats if c.get("pos")),
            "keywords": sum(len(c.get("pos") or []) for c in cats),
            "unique_negatives": len(self.negative_dictionary),
            "export_errors": len(self.errors),
            "groups": len(self.groups) or 1,
            "quarantined": len(self.quarantined),
        }
