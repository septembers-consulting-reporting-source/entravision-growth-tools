"""Google location ids for US states, counties, cities and congressional
districts (round 641; the owner's decision Oct 29 item 8, "some clients will be
zip only or a mix between that state, city etc"), so an area can be a list of
places, each sent as Google's own location for it.

The ids come from Google's public geo targets list (the CSV linked from
https://developers.google.com/google-ads/api/data/geotargets), turned into a
small file by `tools/build_places.py`:

  data/geo/places_us_<YYYY-MM-DD>.csv
  columns criteria_id, name, canonical_name, type, state

`type` is one of TYPES. The newest file by the date in its name is read;
LMS_PLACES_SOURCE points at another file or folder. No file means no places:
the area can still be a radius or ZIP codes. An id is only ever read from this
file, never guessed.

Not in it: DMA regions (TV markets). Google's geo targets CSV of Oct 6 2026
lists none; their ids come from a separate Google list, an open question for
the owner.

Stdlib only.
"""
import bisect
import csv
import io
import os
import re
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIR = os.path.join(HERE, "data", "geo")
ENV_SOURCE = "LMS_PLACES_SOURCE"
FILE_RE = re.compile(r"^places_(us)_(\d{4}-\d{2}-\d{2})\.csv\Z")
COLUMNS = ("criteria_id", "name", "canonical_name", "type", "state")
TYPES = ("State", "County", "City", "Congressional District")
ID_RE = re.compile(r"^[1-9][0-9]{0,11}\Z")   # the same rule push.py applies (round 642: ASCII digits only)
MAX_BYTES = 20_000_000
MAX_ROWS = 200_000
MAX_QUERY = 100
SEARCH_MAX = 50

# USPS codes, so "Austin, TX" finds Austin, Texas.
STATE_CODES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
    "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming",
}


class PlacesError(Exception):
    pass


def places_files(folder=DEFAULT_DIR):
    """[(date, path)] newest first, for places_us_<date>.csv files in a folder."""
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    out = [(m.group(2), os.path.join(folder, n)) for n in names for m in [FILE_RE.match(n)] if m]
    return sorted(out, reverse=True)


def resolve_source(source=None):
    """The file to read, or None when there is none yet. A file named directly
    must be called places_us_<date>.csv (US only), or it is refused."""
    src = source or os.environ.get(ENV_SOURCE) or DEFAULT_DIR
    if os.path.isdir(src):
        files = places_files(src)
        return files[0][1] if files else None
    if not os.path.isfile(src):
        return None
    if not FILE_RE.match(os.path.basename(src)):
        raise PlacesError("the places file must be a US file named places_us_<date>.csv")
    return src


def load(source=None):
    """[{criteria_id, name, canonical_name, type, state}] from the places file;
    None when there is no file yet."""
    path = resolve_source(source)
    if path is None:
        given = source or os.environ.get(ENV_SOURCE)
        if given and not os.path.isdir(given):
            raise PlacesError("the places file was not found")
        return None
    try:
        if os.path.getsize(path) > MAX_BYTES:
            raise PlacesError("the places file is larger than 20 MB")
        with open(path, encoding="utf-8", newline="") as fh:
            text = fh.read()
    except PlacesError:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise PlacesError(f"the places file could not be read ({type(exc).__name__})") from None
    return parse(text)


def parse(text):
    """The checked rows of a places file's text (raises PlacesError)."""
    if not text.endswith("\n"):   # a file cut off mid line is refused whole, as postal.py does
        raise PlacesError("the places file is cut off (it does not end with a line break)")
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        if tuple(reader.fieldnames or ()) != COLUMNS:
            raise PlacesError("the places file must have the columns " + ", ".join(COLUMNS))
        out, seen = [], set()
        for n, r in enumerate(reader, 2):
            if n - 1 > MAX_ROWS:
                raise PlacesError(f"the places file has more than {MAX_ROWS:,} rows")
            row = {k: str(r.get(k) or "").strip() for k in COLUMNS}
            if not ID_RE.match(row["criteria_id"]):
                raise PlacesError(f"row {n}: criteria_id must be digits, not starting with 0")
            if row["criteria_id"] in seen:
                raise PlacesError(f"row {n}: criteria_id {row['criteria_id']} appears twice")
            if row["type"] not in TYPES:
                raise PlacesError(f"row {n}: type must be one of {', '.join(TYPES)}")
            if not row["name"] or not row["state"] or not row["canonical_name"]:
                raise PlacesError(f"row {n}: name, canonical_name and state are needed")
            seen.add(row["criteria_id"])
            out.append(row)
    except csv.Error as exc:
        raise PlacesError(f"the places file could not be read ({type(exc).__name__})") from None
    return out


def _norm(text):
    return " ".join(str(text or "").lower().replace(".", " ").split())


_STATES = {" ".join(v.lower().split()) for v in STATE_CODES.values()}
_INDEX = {"rows": None, "norm": None, "keys": None, "order": None}
_INDEX_LOCK = threading.Lock()
_TOP = chr(0x10FFFF)   # round 646: sorts after every character, so key + _TOP ends a prefix range


def _built(rows):
    """Round 646: (norm, keys, order) worked out once per rows list: norm is
    [(name, state)] normalised (review R641-3), keys the normalised names in
    sorted order and order the row index of each key, so a search finds the
    names that start with the query by bisection instead of reading all 23k
    rows (about 10 ms a search on the Mac's shell before)."""
    with _INDEX_LOCK:
        if _INDEX["rows"] is not rows:
            norm = [(_norm(r["name"]), _norm(r["state"])) for r in rows]
            order = sorted(range(len(norm)), key=lambda i: norm[i][0])
            _INDEX.update(rows=rows, norm=norm, keys=[norm[i][0] for i in order], order=order)
        return _INDEX["norm"], _INDEX["keys"], _INDEX["order"]


def _prefix(rows, qn):
    """Round 646: the row indexes whose normalised name starts with qn."""
    norm, keys, order = _built(rows)
    lo = bisect.bisect_left(keys, qn)
    hi = bisect.bisect_left(keys, qn + _TOP, lo)
    while hi < len(keys) and keys[hi].startswith(qn):   # review R646-1: a name with U+10FFFF right after the query
        hi += 1
    return norm, order[lo:hi]


def _as_list(v, what):
    """Review R641-4: one string is a list of one; a list, tuple or set as is; anything else is refused."""
    if v is None:
        return []
    if isinstance(v, (str, int)) and not isinstance(v, bool):
        return [v]
    if isinstance(v, (list, tuple, set, frozenset)):
        return list(v)
    raise PlacesError(f"{what} must be a list")


def search(rows, query, types=None, limit=20):
    """The places whose name starts with the query, case and dots ignored:
    "Austin", "Austin, TX", "Travis County, Texas", "Texas". A part after the
    last comma names the state (its name or USPS code). Exact names first, then
    by type in TYPES order, then by name. At most `limit` (capped at SEARCH_MAX).
    `types` limits the result to some of TYPES."""
    if not rows or not isinstance(query, str):
        return []
    q = query.strip()[:MAX_QUERY]
    if not q:
        return []
    stn = None
    if "," in q:
        head, st = q.rsplit(",", 1)
        code = "".join(st.replace(".", " ").split()).upper()   # review R641-1: "D.C." and "DC" alike
        named = _norm(STATE_CODES.get(code, st))
        if named in _STATES:
            q, stn = head, named
        # review R641-2: a part that names no state stays in the name ("..., 2026 districts")
    qn = _norm(q)
    if not qn:
        return []
    want = set(str(t) for t in _as_list(types, "types")) & set(TYPES) if types else set(TYPES)
    hits = []
    norm, idx = _prefix(rows, qn)   # round 646: only the names that start with the query
    for i in idx:
        r, (name, state) = rows[i], norm[i]
        if r["type"] not in want:
            continue
        if stn is not None and state != stn:
            continue
        hits.append((name != qn, TYPES.index(r["type"]), name, r["criteria_id"], r))
    hits.sort(key=lambda h: h[:4])
    n = max(1, min(int(limit) if isinstance(limit, int) and not isinstance(limit, bool) else 20, SEARCH_MAX))
    return [dict(h[4]) for h in hits[:n]]


def by_ids(rows, ids):
    """({id: row} for the ids the file lists, [ids it does not]) in the order given."""
    index = {r["criteria_id"]: r for r in rows or []}
    found, missing = {}, []
    for i in _as_list(ids, "ids"):
        k = str(i).strip()
        if k in index:
            found[k] = dict(index[k])
        else:
            missing.append(k)
    return found, missing


def label(row):
    """How a place is shown: "Austin, Texas (city)"."""
    kind = row["type"].lower()
    if row["type"] == "State":
        return f"{row['name']} (state)"
    return f"{row['name']}, {row['state']} ({kind})"


_LOCK = threading.Lock()
_CACHE = {"key": None, "rows": None, "error": None}


def cached(source=None):
    """load(), parsed once per file version (path, modification time, size); a
    file that cannot be read is remembered as such for its version too.
    Review R641-5: the rows are shared by every caller, so they come back as a
    tuple; a caller never changes a row (search and by_ids return copies)."""
    path = resolve_source(source)
    if path is None:
        return load(source)
    try:
        st = os.stat(path)
    except OSError:
        raise PlacesError("the places file could not be read (it moved)") from None
    key = (path, st.st_mtime_ns, st.st_size)
    with _LOCK:
        if _CACHE["key"] == key:
            if _CACHE["error"] is not None:
                raise PlacesError(_CACHE["error"])
            return _CACHE["rows"]
        try:
            rows = tuple(load(path))
        except PlacesError as exc:
            _CACHE.update(key=key, rows=None, error=str(exc))
            raise
        _CACHE.update(key=key, rows=rows, error=None)
        return rows
