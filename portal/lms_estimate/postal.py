"""Google location ids for US ZIP codes (round 574), so a ZIP radius area can
be pushed as postal code locations.

The ids come from Google's own public geo targets list (the CSV linked from
https://developers.google.com/google-ads/api/data/geotargets), turned into a
small file by `tools/build_postal.py`:

  data/geo/postal_us_<YYYY-MM-DD>.csv   columns zip, criteria_id (US only)

The newest file by the date in its name is read; LMS_POSTAL_SOURCE points at
another file or folder. No file means no ids: every ZIP stays "Google ids
pending" and the push stays blocked. An id is only ever read from this file,
never guessed, and a ZIP Google does not list stays pending. A file named
directly must follow the same postal_us_<date>.csv name (US only, round 575).

Stdlib only.
"""
import csv
import io
import os
import re
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIR = os.path.join(HERE, "data", "geo")
ENV_SOURCE = "LMS_POSTAL_SOURCE"
# Review B574-1: US only. A ZIP is a US code; another country's ids (Berlin 10115) must never
# be read for a US ZIP of the same digits.
FILE_RE = re.compile(r"^postal_(us)_(\d{4}-\d{2}-\d{2})\.csv\Z")   # review N575-1: \Z, a name ending in a line break is no match
COLUMNS = ("zip", "criteria_id")
ZIP_RE = re.compile(r"^\d{5}$")
ID_RE = re.compile(r"^[1-9]\d{0,11}$")   # the same rule push.py applies (review N571-3)
MAX_BYTES = 10_000_000
MAX_ROWS = 100_000


class PostalError(Exception):
    pass


def postal_files(folder=DEFAULT_DIR):
    """[(date, path)] newest first, for postal_<cc>_<date>.csv files in a folder."""
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    out = [(m.group(2), os.path.join(folder, n)) for n in names for m in [FILE_RE.match(n)] if m]
    return sorted(out, reverse=True)


def resolve_source(source=None):
    """The file to read, or None when there is none yet.

    Codex C574-1 (round 575): the US only rule covers a file named directly
    (an argument or LMS_POSTAL_SOURCE) as well as a folder. A named file must
    be called postal_us_<date>.csv, or it is refused before it is read or
    cached, so another country's ids (Berlin 10115) never reach a US ZIP.
    Review N575-2: the name is the only country check (the file holds no
    country column); a renamed or linked foreign file is not detected, which
    is why the file is only ever written by tools/build_postal.py."""
    src = source or os.environ.get(ENV_SOURCE) or DEFAULT_DIR
    if os.path.isdir(src):
        files = postal_files(src)
        return files[0][1] if files else None
    if not os.path.isfile(src):
        return None
    if not FILE_RE.match(os.path.basename(src)):
        raise PostalError("the postal code file must be a US file named postal_us_<date>.csv")
    return src


def load(source=None):
    """{zip: google id} from the postal file; None when there is no file yet."""
    path = resolve_source(source)
    if path is None:
        given = source or os.environ.get(ENV_SOURCE)
        if given and not os.path.isdir(given):
            raise PostalError("the postal code file was not found")
        return None
    try:
        if os.path.getsize(path) > MAX_BYTES:
            raise PostalError("the postal code file is larger than 10 MB")
        return _read(path)
    except PostalError:
        raise
    except (OSError, csv.Error, UnicodeDecodeError) as exc:
        raise PostalError(f"the postal code file could not be read ({type(exc).__name__})") from None


def _read(path):
    ids = {}
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    # Review B574-2: a file cut off mid line ("90013,90") would give a wrong
    # id; the builder always ends the file with a line break, so a file that
    # does not is refused as a whole.
    if not text.endswith("\n"):
        raise PostalError("the postal code file is cut off (it does not end with a line break)")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    if tuple(reader.fieldnames or ())[:2] != COLUMNS:
        raise PostalError("the postal code file must start with the columns zip, criteria_id")
    for n, r in enumerate(reader, 2):
        if n - 1 > MAX_ROWS:
            raise PostalError(f"the postal code file has more than {MAX_ROWS:,} rows")
        z = str(r.get("zip") or "").strip()
        cid = str(r.get("criteria_id") or "").strip()
        if not ZIP_RE.match(z):
            raise PostalError(f"row {n}: zip must be 5 digits")
        if not ID_RE.match(cid):
            raise PostalError(f"row {n}: criteria_id must be digits, not starting with 0")
        if z in ids:
            raise PostalError(f"row {n}: zip {z} appears twice")
        ids[z] = cid
    return ids


def ids_for(zips, table):
    """{zip: id} for the ZIPs the table lists; the others are left out (pending)."""
    if not table:
        return {}
    return {z: table[z] for z in zips if isinstance(z, str) and z in table}


_LOCK = threading.Lock()
_CACHE = {"key": None, "table": None, "error": None}


def cached(source=None):
    """load(), parsed once per file version (path, modification time, size).
    Review N574-2: a file that cannot be read is remembered as such for its
    version too (no re-read on every request), and a file that vanishes
    between finding and reading is a PostalError."""
    path = resolve_source(source)
    if path is None:
        return load(source)
    try:
        st = os.stat(path)
    except OSError:
        raise PostalError("the postal code file could not be read (it moved)") from None
    key = (path, st.st_mtime_ns, st.st_size)
    with _LOCK:
        if _CACHE["key"] != key:
            try:
                table, error = load(path), None
            except PostalError as exc:
                table, error = None, str(exc)
            _CACHE.update(key=key, table=table, error=error)
        if _CACHE["error"]:
            raise PostalError(_CACHE["error"])
        return _CACHE["table"]
