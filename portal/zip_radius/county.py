"""County and state for each ZIP, from public Census data only (round 580).

Source: the US Census 2020 ZCTA to county relationship file, national
(tab20_zcta520_county20_natl.txt, public domain, pipe separated). Jefe
downloads it once and drops it beside the Gazetteer file; see ../README.md.

* A ZIP that crosses county lines gets the county holding most of its land
  (ties: most water, then the lower county code). Every county it touches is
  kept in `counties` for later use.
* The state comes from the first two digits of the county code (a FIPS state
  code), using the fixed table below. It never comes from a vendor file.
* DMA stays None: Nielsen DMAs are not public data.

Lookup order: ZIP_RADIUS_COUNTY_FILE (a file or a folder), else the newest
relationship file in the same folder as the Gazetteer file in use. No file
means county and state stay blank, and the radius still works. A file that
cannot be read also leaves them blank, with a notice saying so.

Stdlib only. Nothing here calls the network.
"""
import os
import re
import threading

ENV_SOURCE = "ZIP_RADIUS_COUNTY_FILE"
FILE_RE = re.compile(r"^tab(\d{2})_zcta5(\d{2})_county(\d{2})_natl\.txt$")
MAX_BYTES = 40_000_000
UNREADABLE = "County and state are blank: the Census ZIP to county file could not be read."
NOT_FOUND = "County and state are blank: ZIP_RADIUS_COUNTY_FILE names no Census ZIP to county file."
DIGITS_RE = re.compile(r"^[0-9]+$")

# Column names carry the vintage (…_20 for 2020); match any two digit vintage.
COLS = {
    "zip": re.compile(r"^GEOID_ZCTA5_\d{2}$"),
    "county_geoid": re.compile(r"^GEOID_COUNTY_\d{2}$"),
    "county_name": re.compile(r"^NAMELSAD_COUNTY_\d{2}$"),
    "land": re.compile(r"^AREALAND_PART$"),
    "water": re.compile(r"^AREAWATER_PART$"),
}
NEEDED = ("zip", "county_geoid", "county_name", "land")

# FIPS state code to USPS code: the 50 states, DC, and the territories the
# Census publishes ZCTAs for.
STATES = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO", "09": "CT", "10": "DE",
    "11": "DC", "12": "FL", "13": "GA", "15": "HI", "16": "ID", "17": "IL", "18": "IN", "19": "IA",
    "20": "KS", "21": "KY", "22": "LA", "23": "ME", "24": "MD", "25": "MA", "26": "MI", "27": "MN",
    "28": "MS", "29": "MO", "30": "MT", "31": "NE", "32": "NV", "33": "NH", "34": "NJ", "35": "NM",
    "36": "NY", "37": "NC", "38": "ND", "39": "OH", "40": "OK", "41": "OR", "42": "PA", "44": "RI",
    "45": "SC", "46": "SD", "47": "TN", "48": "TX", "49": "UT", "50": "VT", "51": "VA", "53": "WA",
    "54": "WV", "55": "WI", "56": "WY", "60": "AS", "66": "GU", "69": "MP", "72": "PR", "78": "VI",
}
ZIP_RE = re.compile(r"^\d{5}$")
COUNTY_RE = re.compile(r"^\d{5}$")


class CountyFileError(Exception):
    """The relationship file is present but cannot be used."""


def relationship_files(folder):
    """Relationship files in a folder, newest vintage first: [(vintage, path)]."""
    try:
        names = os.listdir(folder)
    except (FileNotFoundError, NotADirectoryError, PermissionError, TypeError):
        return []
    out = []
    for n in names:
        m = FILE_RE.match(n)
        p = os.path.join(folder, n)
        if m and os.path.isfile(p) and not os.path.islink(p):
            out.append((m.group(1), p))
    return sorted(out, reverse=True)


def _resolve(gazetteer_path=None):
    """(path or None, notice when a setting points nowhere)."""
    env = os.environ.get(ENV_SOURCE, "").strip()
    if env:
        if os.path.isdir(env):
            files = relationship_files(env)
            # Review N580-2: a folder setting with no file in it is said, not silent.
            return (files[0][1], None) if files else (None, NOT_FOUND)
        return env, None
    if not gazetteer_path:
        return None, None
    files = relationship_files(os.path.dirname(os.path.abspath(gazetteer_path)))
    return (files[0][1] if files else None), None


def resolve_source(gazetteer_path=None):
    return _resolve(gazetteer_path)[0]


def state_for(county_geoid):
    return STATES.get((county_geoid or "")[:2])


def _int(v):
    v = v.strip()
    if not v:
        return 0
    if not DIGITS_RE.match(v):   # review N580-5: ASCII digits only
        raise ValueError
    return int(v)


def parse(text, label="the ZIP to county file"):
    """{zip: {county, county_fips, state, counties: [county_fips, ...]}}."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or not lines[0].strip():
        raise CountyFileError(f"{label} is empty.")
    head = [h.strip() for h in lines[0].split("|")]
    ix = {}
    for key, rx in COLS.items():
        hits = [i for i, h in enumerate(head) if rx.match(h)]
        if len(hits) == 1:
            ix[key] = hits[0]
    if any(k not in ix for k in NEEDED):
        raise CountyFileError(f"{label} is missing a column.")
    parts = {}
    for n, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        cells = line.split("|")
        try:
            z = cells[ix["zip"]].strip()
            geoid = cells[ix["county_geoid"]].strip()
            name = cells[ix["county_name"]].strip()
            land = _int(cells[ix["land"]])
            water = _int(cells[ix["water"]]) if "water" in ix else 0
        except (IndexError, ValueError):
            raise CountyFileError(f"{label}, line {n}: a value could not be read.") from None
        if not z:
            continue   # county land outside every ZCTA: the file lists it with a blank ZCTA
        if not ZIP_RE.match(z) or not COUNTY_RE.match(geoid) or not name:
            raise CountyFileError(f"{label}, line {n}: a value is out of range.")
        parts.setdefault(z, []).append((land, water, geoid, name))
    if not parts:
        raise CountyFileError(f"{label} has no ZIP rows.")
    out = {}
    for z, rows in parts.items():
        best = sorted(rows, key=lambda r: (-r[0], -r[1], r[2]))[0]
        out[z] = {"county": best[3], "county_fips": best[2], "state": state_for(best[2]),
                  "counties": sorted({r[2] for r in rows})}
    return out


def _decode(raw):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    # Review N580-1: Latin 1 only for a file with no UTF-8 multibyte sequence
    # at all. A UTF-8 file with one bad byte is refused, not misread.
    if re.search(rb"[\xc2-\xf4][\x80-\xbf]", raw):
        raise CountyFileError("The ZIP to county file is not valid text.")
    return raw.decode("latin-1")


_LOCK = threading.Lock()
_CACHE = {"key": None, "table": None, "version": None}


def load(gazetteer_path=None):
    """(table or None, version or None, notice or None). Never raises."""
    path, notice = _resolve(gazetteer_path)
    if not path:
        return None, None, notice
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None, None, UNREADABLE
    key = (path, st.st_mtime_ns, st.st_size)
    with _LOCK:
        if _CACHE["key"] == key:
            # Review N580-3: a failure is kept too, so a bad file is not re-read on every lookup.
            return _CACHE["table"], _CACHE["version"], (None if _CACHE["table"] else UNREADABLE)
        table, version = None, None
        if st.st_size <= MAX_BYTES and os.path.isfile(path):
            try:
                with open(path, "rb") as fh:
                    raw = fh.read(MAX_BYTES + 1)   # review N580-4: a file growing mid read is still capped
                if len(raw) <= MAX_BYTES:
                    table = parse(_decode(raw), os.path.basename(path))
            except (OSError, CountyFileError):
                table = None
        if table:
            m = FILE_RE.match(os.path.basename(path))
            version = f"Census ZIP to county 20{m.group(2)}" if m else "Census ZIP to county"
        _CACHE.update(key=key, table=table, version=version)
        return table, version, (None if table else UNREADABLE)


def clear_cache():
    with _LOCK:
        _CACHE.update(key=None, table=None, version=None)
