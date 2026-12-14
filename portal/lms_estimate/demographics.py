"""Census figures for an estimate's area: population, households and median
household income (round 648; the owner's decision Oct 29 item 11: "Census ACS
figures for it (population, households, median income), like Entravision's ZIP
Code Mapping app, on screen and in the printable estimate. Public Census data
only; speed first").

Source: the U.S. Census Bureau's American Community Survey 5 year estimates by
ZIP code tabulation area (ZCTA), from the public Census data API (ACS_URL). No
key is needed for this volume; a key may be passed (`key=`) and is sent only
to that one https host, never in an error, a log line or a page.

  summarize(zips, *, year=ACS_YEAR, key=None, opener=None) ->
    {year, dataset, zips_asked, zips_found, zips_missing: [zip],
     population, households, median_income, median_top, median_method,
     source, notices: [text]}

  peek(zips, *, year=ACS_YEAR, key=None, opener=None) -> the same answer
    summarize would give when every ZCTA's row is already in the cache, else
    None. Round 684: it never makes a request (key and opener are taken only so
    the arguments match), so the host's print never waits on the Census. Bad
    input raises the same invalid_input CensusError as summarize, before any
    lookup.

Why each figure is what it is:
* Population (B01003) and households (B11001) are sums over the area's ZCTAs.
* A median cannot be summed. For one ZCTA the published median (B19013) is
  used. For several, the households in each income bracket (B19001, 16
  brackets) are summed over the area and the median is read from that
  distribution by linear interpolation inside the bracket that holds the
  middle household, the usual way to estimate a median from grouped counts.
  When the middle household is in the open top bracket the median is
  "$200,000 or more" (median_top), never a made up figure.
* A ZIP with no ZCTA (a PO box or a ZIP created after 2020) has no Census
  figures: it is listed in zips_missing and said in a notice, never guessed.
* Census marks a figure it cannot publish with a large negative number; such
  a figure is left out and said in a notice.

Speed: ZCTAs go 200 to a request, each ZCTA's row is cached for the life of
the process (the ACS changes once a year), and nothing is fetched for a ZCTA
already read. If the year asked for is not published yet (404), the year
before is used once and the result says so. Errors raise CensusError with a
`code`: invalid_input or unavailable. A failed request is never cached and
never turned into partial totals.

Stdlib only.
"""
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ACS_URL = "https://api.census.gov/data/{year}/acs/acs5"
ACS_YEAR = "2024"          # the newest 5 year release when this was written (2020 to 2024)
DATASET = "ACS 5-year"
GEO = "zip code tabulation area"
BATCH = 200                # ZCTAs in one request (the URL stays near 1,400 characters)
MAX_ZIPS = 5000            # the area's own limit (area.MAX_ZIPS)
TIMEOUT = 15               # seconds per request
BUDGET = 45                # seconds for all requests of one summary
MAX_REPLY = 5_000_000
CACHE_MAX = 50_000         # ZCTA rows kept (there are about 33,800 ZCTAs)
TOP_BRACKET = 200000
ZIP_RE = re.compile(r"[0-9]{5}")
YEAR_RE = re.compile(r"20[1-9][0-9]")

POP, HH, MEDIAN = "B01003_001E", "B11001_001E", "B19013_001E"
# B19001: households by income in the past 12 months, 16 brackets (lower, upper) in dollars.
BRACKETS = ((0, 10000), (10000, 15000), (15000, 20000), (20000, 25000), (25000, 30000), (30000, 35000),
            (35000, 40000), (40000, 45000), (45000, 50000), (50000, 60000), (60000, 75000), (75000, 100000),
            (100000, 125000), (125000, 150000), (150000, 200000), (200000, None))
BRACKET_VARS = tuple(f"B19001_{i:03d}E" for i in range(2, 18))
VARS = (POP, HH, MEDIAN) + BRACKET_VARS
SOURCE = ("U.S. Census Bureau, American Community Survey 5-year estimates {start} to {year}, "
          "by ZIP code tabulation area")

_CACHE = {}
_UNPUBLISHED = set()       # round 684: years that answered 404, so peek follows the same fallback
_LOCK = threading.Lock()


class CensusError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError("redirect refused")


def clear_cache():
    with _LOCK:
        _CACHE.clear()
        _UNPUBLISHED.clear()
        _PLACE_CACHE.clear()


def _zips(zips):
    if not isinstance(zips, (list, tuple)):
        raise CensusError("invalid_input", "The ZIP codes must be a list.")
    out = list(dict.fromkeys(z for z in zips if isinstance(z, str) and ZIP_RE.fullmatch(z)))
    bad = [z for z in zips if not (isinstance(z, str) and ZIP_RE.fullmatch(z))]
    if bad:
        shown = ", ".join(b[:12] if isinstance(b, str) else "(not text)" for b in bad[:5])   # review R648-5
        raise CensusError("invalid_input", f"These are not 5 digit ZIP codes: {shown}.")
    if len(out) > MAX_ZIPS:
        raise CensusError("invalid_input", f"At most {MAX_ZIPS:,} ZIP codes.")
    return out


def _int(v):
    """A Census figure as an int, or None when it is missing or marked as not published (negative)."""
    try:
        n = int(str(v))
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def _request(year, batch, key, opener, timeout=TIMEOUT):
    """(status, rows) for one batch; rows are dicts by variable, keyed by ZCTA."""
    q = {"get": ",".join(VARS), "for": f"{GEO}:{','.join(batch)}"}
    if key:
        q["key"] = key
    url = ACS_URL.format(year=year) + "?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "lms-estimate"})
    with (opener or urllib.request.build_opener(_NoRedirect)).open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        data = resp.read(MAX_REPLY + 1)
    if len(data) > MAX_REPLY:
        raise ValueError("reply too large")
    if status == 204 or not data.strip():
        return status, {}
    doc = json.loads(data.decode("utf-8"))
    if not isinstance(doc, list) or not doc or not isinstance(doc[0], list):
        raise ValueError("not a table")
    head = doc[0]
    if GEO not in head or any(v not in head for v in VARS):
        raise ValueError("columns missing")
    gi = head.index(GEO)
    out = {}
    for row in doc[1:]:
        if isinstance(row, list) and len(row) == len(head) and isinstance(row[gi], str) and row[gi] in batch:
            out[row[gi]] = {v: _int(row[head.index(v)]) for v in VARS}
    return status, out


def _fetch(year, need, key, opener, started):
    """{zcta: row} for every ZCTA in need that Census has; raises CensusError.
    Review R648-2: the error is raised outside the except block, so no chained
    exception (whose URL carries the key) rides along with it. Review R648-3:
    one time budget for the whole summary, and no request waits past it."""
    got = {}
    for i in range(0, len(need), BATCH):
        batch = need[i:i + BATCH]
        for attempt in (1, 2):
            left = BUDGET - (time.monotonic() - started)
            if left <= 0:
                raise CensusError("unavailable", "The Census data service took too long to answer.")
            failed = None
            try:
                _status, rows = _request(year, batch, key, opener, timeout=max(1.0, min(TIMEOUT, left)))
                got.update(rows)
            except urllib.error.HTTPError as exc:
                failed = exc.code
                exc.close()
            except (OSError, ValueError, RecursionError, urllib.error.URLError, http.client.HTTPException):
                failed = "no answer"
            if failed is None:
                break
            if failed == 404:
                raise CensusError("not_published", f"The ACS {year} 5 year figures are not published.")
            if attempt == 1 and failed in (429, 500, 502, 503, "no answer"):
                time.sleep(1)
                continue
            if failed == "no answer":
                raise CensusError("unavailable", "The Census data service did not answer.")
            raise CensusError("unavailable", f"The Census data service answered with an error ({failed}).")
    return got


def _rows(year, zips, key, opener, started):
    """{zcta: row} from the cache and Census; ZIPs Census has no row for are left out."""
    with _LOCK:
        known = {z: _CACHE[(year, z)] for z in zips if (year, z) in _CACHE}
    need = [z for z in zips if z not in known]
    if need:
        fresh = _fetch(year, need, key, opener, started)
        with _LOCK:
            for z in need:
                if len(_CACHE) >= CACHE_MAX:
                    _CACHE.pop(next(iter(_CACHE)))
                _CACHE[(year, z)] = fresh.get(z)   # None: Census has no ZCTA for it; cached as known
        known.update({z: fresh.get(z) for z in need})
    return {z: r for z, r in known.items() if r is not None}


def median_from_brackets(counts):
    """(median, top): the median household income read from the 16 bracket counts
    by linear interpolation inside the bracket holding the middle household;
    (TOP_BRACKET, True) when that is the open top bracket; (None, False) with no households."""
    total = sum(counts)
    if total <= 0:
        return None, False
    half, below = total / 2, 0
    for (lo, hi), n in zip(BRACKETS, counts):
        if below + n >= half and n > 0:
            if hi is None:
                return TOP_BRACKET, True
            return int(round(lo + (half - below) / n * (hi - lo), -2)), False
        below += n
    return TOP_BRACKET, True


def _checked(zips, year):
    """(zips, year) after the same input checks summarize and peek make."""
    zips = _zips(zips)
    year = str(year)
    if not YEAR_RE.fullmatch(year):
        raise CensusError("invalid_input", "The ACS year must be a year such as 2024.")
    if not zips:
        raise CensusError("invalid_input", "There are no ZIP codes to look up.")
    return zips, year


def _fallback_notice(year):
    return f"The ACS {year} 5 year figures are not published yet, so the {int(year) - 1} figures are shown."


def summarize(zips, *, year=ACS_YEAR, key=None, opener=None):
    """The area's population, households and median household income (see the module doc)."""
    zips, year = _checked(zips, year)
    notices = []
    started = time.monotonic()   # review R648-3: one budget, the year fallback included
    fell_back = False
    try:
        rows = _rows(year, zips, key, opener, started)
    except CensusError as exc:
        if exc.code != "not_published":
            raise
        fell_back = True
    if fell_back:
        with _LOCK:
            _UNPUBLISHED.add(year)
        notices.append(_fallback_notice(year))
        year = str(int(year) - 1)
        failed = None
        try:
            rows = _rows(year, zips, key, opener, started)
        except CensusError as exc2:
            failed = str(exc2)
        if failed is not None:
            raise CensusError("unavailable", failed)
    else:
        with _LOCK:
            _UNPUBLISHED.discard(year)   # review R684-2: a year published later is read from then on
    return _summary(year, zips, rows, notices)


def peek(zips, *, year=ACS_YEAR, key=None, opener=None):
    """Round 684: summarize's answer from the cache alone, or None when any ZCTA's
    row is not cached yet (see the module doc). Never a request."""
    zips, year = _checked(zips, year)
    notices = []
    with _LOCK:
        # Review R684-2: the asked year when all its rows are cached; the year before only
        # while the asked year is known not published.
        if year in _UNPUBLISHED and any((year, z) not in _CACHE for z in zips):
            notices.append(_fallback_notice(year))
            year = str(int(year) - 1)
        if any((year, z) not in _CACHE for z in zips):
            return None
        rows = {z: _CACHE[(year, z)] for z in zips}
    return _summary(year, zips, {z: r for z, r in rows.items() if r is not None}, notices)


def _summary(year, zips, rows, notices):
    """The answer from the area's rows ({zcta: row}, Census has a row for each)."""
    missing = [z for z in zips if z not in rows]
    pop = sum(r[POP] for r in rows.values() if r[POP] is not None)
    hh = sum(r[HH] for r in rows.values() if r[HH] is not None)
    # Review R648-4: a bracket Census does not publish is said too, since it moves the median.
    unpublished = sorted(z for z, r in rows.items() if any(r[v] is None for v in (POP, HH) + BRACKET_VARS))
    if len(rows) == 1 and next(iter(rows.values()))[MEDIAN] is not None:
        median, top, method = next(iter(rows.values()))[MEDIAN], False, "the published median for this ZIP code (B19013)"
        if median >= 250000:
            median, top = 250000, True   # Census tops the published median at $250,000+
    else:
        counts = [sum(r[v] for r in rows.values() if r[v] is not None) for v in BRACKET_VARS]
        median, top = median_from_brackets(counts)
        method = ("read from the households in each income bracket summed over the area (B19001), "
                  "by linear interpolation inside the middle bracket")
    if missing:
        notices.append(f"{len(missing):,} ZIP code{'' if len(missing) == 1 else 's'} {'has' if len(missing) == 1 else 'have'} "
                       "no Census figures (a PO box or a ZIP code newer than the 2020 Census), so "
                       f"{'it is' if len(missing) == 1 else 'they are'} left out.")
    if unpublished:
        notices.append(f"Census does not publish some figures for {len(unpublished):,} ZIP "
                       f"code{'' if len(unpublished) == 1 else 's'}; those figures are left out.")
    if median is None and rows:
        notices.append("No households with income figures, so there is no median income.")
    return {"year": year, "dataset": DATASET, "zips_asked": len(zips), "zips_found": len(rows), "zips_missing": missing,
            "population": pop if rows else None, "households": hh if rows else None,
            "median_income": median, "median_top": top, "median_method": method,
            "source": SOURCE.format(start=int(year) - 4, year=year), "notices": notices}


def figures(summary):
    """[(label, text)] for the screen and the printable estimate, in plain words."""
    if not isinstance(summary, dict) or not summary.get("zips_found"):
        return []
    out = []
    for label, k in (("Population", "population"), ("Households", "households")):
        v = summary.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            out.append((label, f"{v:,}"))
    m = summary.get("median_income")
    if isinstance(m, int) and not isinstance(m, bool):
        top = summary.get("median_top") is True
        out.append(("Median household income", f"${m:,} or more" if top else f"${m:,}"))
    return out


def area_zips(geo):
    """Round 649: (zips, places, unsaved) for an estimate's geo block: the ZIP
    codes its figures are summed over; how many place lines (a state, county or
    city) it has, whose figures need that place's own Census code and are not
    summed yet; and how many ZIP or radius lines were saved before lines kept
    their ZIP codes (review R649-2), so the screen can say so. A ZIP radius area
    gives its ZIP codes; an area built from lines gives the ZIP codes of its ZIP
    list and radius lines (pending ones too: they are real ZIP codes, only Google
    has no id for them). A city radius gives none."""
    g = geo if isinstance(geo, dict) else {}
    zr = g.get("zip_radius")
    if isinstance(zr, dict):
        zs = [z.get("zip") for z in zr.get("zips") or [] if isinstance(z, dict)]
        return list(dict.fromkeys(z for z in zs if isinstance(z, str) and ZIP_RE.fullmatch(z)))[:MAX_ZIPS], 0, 0
    a = g.get("area")
    lines = a.get("lines") if isinstance(a, dict) else None
    if not isinstance(lines, list):
        return [], 0, 0
    zs, places, unsaved = [], 0, 0
    for x in lines:
        if not isinstance(x, dict):
            continue
        if x.get("kind") == "place":
            places += 1
        elif isinstance(x.get("zips"), list):
            zs.extend(z for z in x["zips"] if isinstance(z, str) and ZIP_RE.fullmatch(z))
        else:
            unsaved += 1
    return list(dict.fromkeys(zs))[:MAX_ZIPS], places, unsaved


# Round 701 (the owner's decision Nov 6 2026, question 22: "Census figures: yes.
# Each place line gets its own row."): a place line's own figures, read from the
# same ACS 5 year release by the place's Census geography, shown on its own row
# under the ZIP total and never added to it (a county and ZIP codes inside it
# would count the same people twice).
#
# Google's places file has no Census code, so a place is matched by name inside
# its state, as placemap matches its outline: a State by its Census code
# (placemap.STATE_FIPS), a County when the Census NAME is exactly "<name>,
# <state>", a City when the Census NAME is "<name> <kind>, <state>" for one
# incorporated kind (city, town, village, borough, municipality), else for a
# census designated place ("<name> CDP, <state>"). Exactly one match gives
# figures; none or several give a row that says so, never a guess. Congressional
# districts have no row of figures: the places file names the 2026 lines, which
# the ACS does not publish.
#
# Speed: one request per state and kind (all its counties or all its places),
# kept for the life of the process like the ZCTA rows, so a second place in the
# same state, or a repeat area, costs nothing. place_peek never makes a request.
PLACE_TYPES = {"State": "state", "County": "county", "City": "place"}
INCORPORATED = ("city", "town", "village", "borough", "municipality", "city and borough")
MAX_PLACE_LINES = 25          # place lines one area reads (placemap.MAX_PLACES)
PLACE_SOURCE = "U.S. Census Bureau, American Community Survey 5-year estimates {start} to {year}, by state, county and place"
_PLACE_CACHE = {}             # (year, state fips, kind) -> {Census NAME: row}
PLACE_CACHE_MAX = 120


def _state_fips():
    try:   # package local; read lazily so importing this module stays light
        from .placemap import STATE_FIPS
    except ImportError:   # run as a script or from the tests folder
        from placemap import STATE_FIPS
    return STATE_FIPS


def _place_rows(rows):
    """The place rows (dicts from the places file), each once, checked."""
    if not isinstance(rows, (list, tuple)):
        raise CensusError("invalid_input", "The places must be a list.")
    out, seen = [], set()
    for r in rows:
        if not (isinstance(r, dict) and isinstance(r.get("criteria_id"), str) and r["criteria_id"].isdigit()
                and isinstance(r.get("name"), str) and isinstance(r.get("type"), str) and isinstance(r.get("state"), str)):
            raise CensusError("invalid_input", "A place line cannot be read.")
        if r["criteria_id"] not in seen:
            seen.add(r["criteria_id"])
            out.append(r)
    if len(out) > MAX_PLACE_LINES:
        raise CensusError("invalid_input", f"At most {MAX_PLACE_LINES} place lines have figures; this area has {len(out)}.")
    return out


def _place_key(year, r):
    """(year, state fips, kind) the row is read from, or None when it has no Census figures here."""
    kind = PLACE_TYPES.get(r["type"])
    fips = _state_fips().get(r["state"])
    if kind is None or fips is None:
        return None
    return (year, fips, kind)


def _place_request(year, fips, kind, key, opener, timeout):
    """{Census NAME: row} for one state and kind."""
    q = {"get": "NAME," + ",".join(VARS), "for": f"{kind}:{fips if kind == 'state' else '*'}"}
    if kind != "state":
        q["in"] = f"state:{fips}"
    if key:
        q["key"] = key
    url = ACS_URL.format(year=year) + "?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "lms-estimate"})
    with (opener or urllib.request.build_opener(_NoRedirect)).open(req, timeout=timeout) as resp:
        data = resp.read(MAX_REPLY + 1)
    if len(data) > MAX_REPLY:
        raise ValueError("reply too large")
    if not data.strip():
        return {}
    doc = json.loads(data.decode("utf-8"))
    if not isinstance(doc, list) or not doc or not isinstance(doc[0], list):
        raise ValueError("not a table")
    head = doc[0]
    if "NAME" not in head or any(v not in head for v in VARS):
        raise ValueError("columns missing")
    ni = head.index("NAME")
    out = {}
    for row in doc[1:]:
        if isinstance(row, list) and len(row) == len(head) and isinstance(row[ni], str):
            out.setdefault(row[ni], []).append({v: _int(row[head.index(v)]) for v in VARS})
    return out


def _place_fetch(year, need, key, opener, started):
    """{(year, fips, kind): table} for each key in need; raises CensusError, as _fetch does."""
    got = {}
    for k in need:
        for attempt in (1, 2):
            left = BUDGET - (time.monotonic() - started)
            if left <= 0:
                raise CensusError("unavailable", "The Census data service took too long to answer.")
            failed = None
            try:
                got[k] = _place_request(year, k[1], k[2], key, opener, max(1.0, min(TIMEOUT, left)))
            except urllib.error.HTTPError as exc:
                failed = exc.code
                exc.close()
            except (OSError, ValueError, RecursionError, urllib.error.URLError, http.client.HTTPException):
                failed = "no answer"
            if failed is None:
                break
            if failed == 404:
                raise CensusError("not_published", f"The ACS {year} 5 year figures are not published.")
            if attempt == 1 and failed in (429, 500, 502, 503, "no answer"):
                time.sleep(1)
                continue
            if failed == "no answer":
                raise CensusError("unavailable", "The Census data service did not answer.")
            raise CensusError("unavailable", f"The Census data service answered with an error ({failed}).")
    return got


def _match(r, table):
    """(row or None, why) for one place in its state's table: exactly one match, or why not."""
    name, state = r["name"], r["state"]
    if r["type"] == "State":
        hits = table.get(state) or []
    elif r["type"] == "County":
        hits = table.get(f"{name}, {state}") or []
    else:
        hits = [x for kind in INCORPORATED for x in table.get(f"{name} {kind}, {state}") or []]
        if not hits:
            hits = table.get(f"{name} CDP, {state}") or []
    if len(hits) == 1:
        return hits[0], ""
    return None, "many" if hits else "none"


def _place_answer(year, rows, tables, notices):
    lines = []
    for r in rows:
        k = _place_key(year, r)
        label = (f"{r['name']} (state)" if r["type"] == "State" else f"{r['name']}, {r['state']} ({r['type'].lower()})")
        if k is None:
            lines.append({"id": r["criteria_id"], "label": label, "items": [],
                          "note": "The Census survey has no figures for this kind of place."})
            continue
        row, why = _match(r, tables.get(k) or {})
        if row is None:
            lines.append({"id": r["criteria_id"], "label": label, "items": [],
                          "note": ("The Census names more than one place this way, so no figures are shown." if why == "many"
                                   else "The Census has no place by this name, so no figures are shown.")})
            continue
        median, top = row[MEDIAN], False
        if median is not None and median >= 250000:
            median, top = 250000, True
        items = figures({"zips_found": 1, "population": row[POP], "households": row[HH],
                         "median_income": median, "median_top": top})
        lines.append({"id": r["criteria_id"], "label": label, "items": [list(x) for x in items],
                      "note": "" if items else "The Census does not publish figures for this place."})
    return {"year": year, "lines": lines, "notices": notices,
            "source": PLACE_SOURCE.format(start=int(year) - 4, year=year)}


def place_figures(rows, *, year=ACS_YEAR, key=None, opener=None):
    """Round 701: {year, lines: [{id, label, items: [[label, text]], note}], notices, source}
    for an area's place lines, one entry each in the order given (see above). The
    median is the place's own published median (B19013), as for one ZIP code."""
    rows = _place_rows(rows)
    year = str(year)
    if not YEAR_RE.fullmatch(year):
        raise CensusError("invalid_input", "The ACS year must be a year such as 2024.")
    started, notices = time.monotonic(), []
    for attempt in (1, 2):
        keys = list(dict.fromkeys(k for k in (_place_key(year, r) for r in rows) if k is not None))
        with _LOCK:
            tables = {k: _PLACE_CACHE[k] for k in keys if k in _PLACE_CACHE}
        need = [k for k in keys if k not in tables]
        try:
            fresh = _place_fetch(year, need, key, opener, started) if need else {}
        except CensusError as exc:
            if exc.code != "not_published" or attempt == 2:
                raise CensusError("unavailable" if exc.code == "not_published" else exc.code, str(exc))
            with _LOCK:
                _UNPUBLISHED.add(year)
            notices.append(_fallback_notice(year))
            year = str(int(year) - 1)
            continue
        with _LOCK:
            for k, t in fresh.items():
                if len(_PLACE_CACHE) >= PLACE_CACHE_MAX:
                    _PLACE_CACHE.pop(next(iter(_PLACE_CACHE)))
                _PLACE_CACHE[k] = t
        tables.update(fresh)
        return _place_answer(year, rows, tables, notices)


def place_peek(rows, *, year=ACS_YEAR, key=None, opener=None):
    """Round 701: place_figures' answer from the cache alone, or None when a state's
    table is not cached yet. Never a request (key and opener only match the call)."""
    rows = _place_rows(rows)
    year = str(year)
    if not YEAR_RE.fullmatch(year):
        raise CensusError("invalid_input", "The ACS year must be a year such as 2024.")
    notices = []
    with _LOCK:
        def keys(y):
            return [k for k in (_place_key(y, r) for r in rows) if k is not None]
        if year in _UNPUBLISHED and any(k not in _PLACE_CACHE for k in keys(year)):
            notices.append(_fallback_notice(year))
            year = str(int(year) - 1)
        if any(k not in _PLACE_CACHE for k in keys(year)):
            return None
        tables = {k: _PLACE_CACHE[k] for k in keys(year)}
    return _place_answer(year, rows, tables, notices)
