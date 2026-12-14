"""Outlines of an area's place lines (a state, county or city) for the area map
(round 656; the owner's decision Oct 29 item 11, "a ZIP boundary map of the
area ... on screen and in the printable estimate. Public Census data only;
speed first"). Round 651 drew ZIP codes only; an area built from lines
(decision Oct 29 item 8) can also hold states, counties and cities, which the
map left out with a note. This module finds each of those places in the public
Census TIGERweb service by its name and state and returns its outline, in the
same ring form zipmap.draw() takes.

  shapes(rows, *, opener=None, budget=None) ->
    {"shapes": {criteria_id: [ring, ...]}, "names": {criteria_id: label},
     "missing": [criteria_id], "notices": [text], "source": text}
    rows are places.py rows ({criteria_id, name, type, state}); a ring is
    [(lng, lat), ...]. A place the Census has no single match for (a New York
    town is a county subdivision, not a place; two places with one name) is in
    missing with a plain notice, never drawn from a guess.

  peek(rows, *, opener=None, budget=None) -> the same answer shapes would give
    when every row's answer is already in the cache and still fresh (or the
    row is a type the map does not draw), else None. Round 684: it never makes
    a request (opener and budget are taken only so the arguments match), so
    the host's print never waits on the Census. Bad input raises the same
    invalid_input MapError as shapes, before any lookup.

How a place is found, and why:
* Google's geo targets file has no Census code, so the match is by name: a
  State by NAME, a County by NAME inside its state (Google and the Census both
  say "Los Angeles County", "East Baton Rouge Parish"), a City by BASENAME
  inside its state ("Los Angeles"; the Census NAME is "Los Angeles city"),
  incorporated places first, then census designated places. Congressional
  districts are not drawn (their Census layer changes name every Congress).
* The layer ids are read from the service's own layer list by name (LAYERS),
  once per process, instead of hard coding numbers that the Census renumbers.
* The service generalizes each shape on its side (maxAllowableOffset, larger
  for a state than for a city), so a reply stays small.
* Names go into the query only after a strict character check, with single
  quotes doubled; anything else is refused before a request is made.
* Round 657: a city with no exact match gets one second look by a close name
  (a consolidated city's balance such as Nashville or Louisville, "Saint" and
  "St.", "Urban Honolulu"); exactly one match is drawn and a notice names the
  Census place it drew.

Speed: one request per place and layer (places are few; MAX_PLACES a map),
cached for CACHE_S (a day) by the row as looked up, including "the Census has
no match"; the layer list is read again after a day or after any failed
request. TIMEOUT seconds a request, BUDGET for one map (or what the caller has
left, `budget`); a 429 or 5xx is retried once after a second. A shape over the
caps or a cut result is final: not retried, cached as not drawn. A failed
request is never cached and raises zipmap.MapError("unavailable"); the caller
says so plainly.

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

try:
    from . import zipmap as _zipmap
    from . import places as _places
except ImportError:  # run as a script
    import zipmap as _zipmap
    import places as _places

MapError = _zipmap.MapError

SERVICE_URL = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/tigerWMS_Current/MapServer"
LAYERS = {"State": ["States"], "County": ["Counties"],
          "City": ["Incorporated Places", "Census Designated Places"]}
OFFSETS = {"State": 0.01, "County": 0.002, "City": 0.0005}   # degrees; about 1 km, 200 m, 50 m
MAX_PLACES = 25            # place lines one map draws
TIMEOUT = 15
BUDGET = 40
MAX_REPLY = 20_000_000
MAX_RINGS = 3000           # pieces one place may have (Alaska's islands at the state offset)
MAX_POINTS = 250_000
CACHE_MAX = 2000
CLOSE_MIN_S = 10           # round 657: seconds a second look needs left in the budget
CACHE_S = 24 * 3600        # review R656-2: an answer (and the layer list) is kept a day, not for ever
PRECISION = 4
SOURCE = "U.S. Census Bureau, TIGERweb (current states, counties and places)"
ID_RE = re.compile(r"[0-9]{1,12}")
NAME_RE = re.compile(r"[A-Za-z0-9 .,'\-À-ſ]{1,80}")

# USPS state name to its two digit Census (FIPS) code.
STATE_FIPS = {
    "Alabama": "01", "Alaska": "02", "Arizona": "04", "Arkansas": "05", "California": "06", "Colorado": "08",
    "Connecticut": "09", "Delaware": "10", "District of Columbia": "11", "Florida": "12", "Georgia": "13",
    "Hawaii": "15", "Idaho": "16", "Illinois": "17", "Indiana": "18", "Iowa": "19", "Kansas": "20",
    "Kentucky": "21", "Louisiana": "22", "Maine": "23", "Maryland": "24", "Massachusetts": "25",
    "Michigan": "26", "Minnesota": "27", "Mississippi": "28", "Missouri": "29", "Montana": "30",
    "Nebraska": "31", "Nevada": "32", "New Hampshire": "33", "New Jersey": "34", "New Mexico": "35",
    "New York": "36", "North Carolina": "37", "North Dakota": "38", "Ohio": "39", "Oklahoma": "40",
    "Oregon": "41", "Pennsylvania": "42", "Rhode Island": "44", "South Carolina": "45", "South Dakota": "46",
    "Tennessee": "47", "Texas": "48", "Utah": "49", "Vermont": "50", "Virginia": "51", "Washington": "53",
    "West Virginia": "54", "Wisconsin": "55", "Wyoming": "56",
}

_CACHE = {}
_LAYER_IDS = {}            # {"at": monotonic time read, "ids": {name: id}}
_LOCK = threading.Lock()


class _Final(ValueError):
    """Review R656-4: an answer that would be the same on a retry (a shape over the
    caps, a result the service cut): not retried; the place is cached as not drawn."""


def clear_cache():
    with _LOCK:
        _CACHE.clear()
        _LAYER_IDS.clear()


def _open(url, data, opener, timeout):
    req = urllib.request.Request(url, data=data, headers={"Accept": "application/json", "User-Agent": "lms-estimate",
                                                          **({"Content-Type": "application/x-www-form-urlencoded"}
                                                             if data else {})})
    with (opener or urllib.request.build_opener(_zipmap._NoRedirect)).open(req, timeout=timeout) as resp:  # noqa: SLF001
        status = getattr(resp, "status", 200)
        body = resp.read(MAX_REPLY + 1)
    if len(body) > MAX_REPLY:
        raise ValueError("reply too large")
    doc = json.loads(body.decode("utf-8"))
    if status != 200 or not isinstance(doc, dict) or doc.get("error"):
        raise ValueError("an error reply")
    return doc


def _retry(fn, started):
    """fn(timeout) with one retry on a 429, a 5xx or no answer, inside BUDGET."""
    for attempt in (1, 2):
        left = BUDGET - (time.monotonic() - started)
        if left <= 0:
            raise MapError("unavailable", "The Census boundary service took too long to answer.")
        failed = None
        try:
            return fn(max(1.0, min(TIMEOUT, left)))
        except _Final:
            raise
        except urllib.error.HTTPError as exc:
            failed = exc.code
            exc.close()
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError, urllib.error.URLError,
                http.client.HTTPException):
            failed = "no answer"
        if attempt == 1 and failed in (429, 500, 502, 503, 504, "no answer"):
            time.sleep(1)
            continue
        with _LOCK:   # review R656-2: a failure may be a renumbered layer; read the list again next time
            _LAYER_IDS.clear()
        if failed == "no answer":
            raise MapError("unavailable", "The Census boundary service did not answer.")
        raise MapError("unavailable", f"The Census boundary service answered with an error ({failed}).")


def _layer_ids(opener, started):
    """{layer name: id} for the names in LAYERS, from the service's layer list (once a day)."""
    with _LOCK:
        if _LAYER_IDS and time.monotonic() - _LAYER_IDS["at"] < CACHE_S:
            return dict(_LAYER_IDS["ids"])

    def read(timeout):
        doc = _open(SERVICE_URL + "?f=json", None, opener, timeout)
        if not isinstance(doc.get("layers"), list):
            raise ValueError("no layer list")
        want = {n for names in LAYERS.values() for n in names}
        got = {}
        for x in doc["layers"]:
            if isinstance(x, dict) and x.get("name") in want and isinstance(x.get("id"), int) \
                    and not isinstance(x.get("id"), bool) and x["name"] not in got:
                got[x["name"]] = x["id"]
        return got
    got = _retry(read, started)
    if any(n not in got for names in LAYERS.values() for n in names):
        raise MapError("unavailable", "The Census boundary service no longer lists the state, county and place layers.")
    with _LOCK:
        _LAYER_IDS.update(at=time.monotonic(), ids=dict(got))
    return got


def _quote(text):
    if not isinstance(text, str) or not NAME_RE.fullmatch(text):
        raise MapError("invalid_input", "A place name has characters the map cannot look up.")
    return "'" + text.replace("'", "''") + "'"


def _where(row):
    """The query for one place row, or None for a type the map does not draw."""
    kind = row.get("type")
    if kind not in LAYERS:
        return None
    if kind == "State":
        if row.get("name") not in STATE_FIPS:
            return None
        return f"STATE='{STATE_FIPS[row['name']]}'"
    fips = STATE_FIPS.get(row.get("state"))
    if not fips:
        return None
    field = "NAME" if kind == "County" else "BASENAME"
    return f"{field}={_quote(row.get('name'))} AND STATE='{fips}'"


def _query(layer_id, where, offset, opener, started, names=None):
    """{GEOID: rings} for the features matching `where`; round 657: `names`, when a
    dict, is filled with each GEOID's Census NAME (for the close name notice)."""
    q = {"where": where, "outFields": "GEOID,NAME" if names is not None else "GEOID", "returnGeometry": "true", "outSR": "4326",
         "geometryPrecision": str(PRECISION), "maxAllowableOffset": str(offset), "f": "json"}
    data = urllib.parse.urlencode(q).encode("ascii")

    def read(timeout):
        doc = _open(f"{SERVICE_URL}/{int(layer_id)}/query", data, opener, timeout)
        if not isinstance(doc.get("features"), list):
            raise ValueError("no features")
        if doc.get("exceededTransferLimit"):
            raise _Final("a cut result")
        by_geoid = {}
        for f in doc["features"]:
            a = f.get("attributes") if isinstance(f, dict) else None
            if not isinstance(a, dict):
                raise ValueError("a feature without attributes")
            g = a.get("GEOID")
            g = str(g) if isinstance(g, (str, int)) and not isinstance(g, bool) else ""
            if not g:   # review R656-3: never merge features without a code into one place
                raise ValueError("a feature without a GEOID")
            rings = _zipmap._rings(f.get("geometry"))  # noqa: SLF001
            if rings is None:
                raise ValueError("a shape that cannot be read")
            by_geoid.setdefault(g, []).extend(rings)
            if names is not None and isinstance(a.get("NAME"), str):
                names[g] = a["NAME"][:120]
        for rings in by_geoid.values():
            if len(rings) > MAX_RINGS or sum(len(r) for r in rings) > MAX_POINTS:
                raise _Final("a shape larger than a place's")
        return by_geoid
    return _retry(read, started)


def _close_where(row):
    """Round 657: the second look for a city the Census has under a longer or
    different name, or None. Only after the exact name found nothing:
    * a consolidated city's balance: "Nashville-Davidson metropolitan
      government (balance)", "Louisville/Jefferson County metro government
      (balance)", "Augusta-Richmond County consolidated government (balance)",
      "Lexington-Fayette urban county": the name followed by "-" or "/", and
      only when the Census NAME says balance or urban county; and NAME
      "<name> city (balance)" or BASENAME "<name> (balance)" (Indianapolis);
    * "Saint" written "St." (Google "Saint Paul", the Census "St. Paul") and back;
    * a census designated place named "Urban <name>" ("Urban Honolulu").
    The name has passed _quote's character check, which allows no LIKE wildcard
    (% or _), so the patterns match only what they say."""
    if row.get("type") != "City":
        return None
    fips = STATE_FIPS.get(row.get("state"))
    name = row.get("name")
    if not fips or not isinstance(name, str):
        return None
    _quote(name)   # the character check (raises on anything odd)
    q = name.replace("'", "''")
    # Review R657-1: a "X-" or "X/" name counts only as a consolidated government's
    # balance or an urban county, never any place that happens to start "X-"
    # (Milton-Freewater, Dover-Foxcroft). Review R657-2: " city" is in NAME only.
    alts = [f"((BASENAME LIKE '{q}-%' OR BASENAME LIKE '{q}/%') AND (NAME LIKE '%(balance)%' OR NAME LIKE '% urban county%'))",
            f"NAME='{q} city (balance)'", f"BASENAME='{q} (balance)'", f"BASENAME='Urban {q}'"]
    if name.startswith("Saint "):
        alts.append(f"BASENAME='St. {q[6:]}'")
    elif name.startswith("St. "):
        alts.append(f"BASENAME='Saint {q[4:]}'")
    return "(" + " OR ".join(alts) + f") AND STATE='{fips}'"


def _find(row, opener, started):
    """(rings or None, why) for one row: rings when the Census has exactly one match.
    Round 657: a city with no exact match gets one second look by a close name
    (_close_where); exactly one match there is drawn and named in a notice."""
    try:
        where = _where(row)
    except MapError:   # a name the query cannot carry safely is looked up nowhere
        return None, "none"
    if where is None:
        return None, "type"
    ids = _layer_ids(opener, started)
    for name in LAYERS[row["type"]]:
        try:
            got = _query(ids[name], where, OFFSETS[row["type"]], opener, started)
        except _Final:
            return None, "large"
        if len(got) == 1:
            return tuple(tuple(r) for r in next(iter(got.values()))), ""
        if len(got) > 1:
            return None, "many"
    try:
        close = _close_where(row)
    except MapError:
        close = None
    # Review R657-3: the second look only with time to spare, so a slow area of many
    # towns never loses the outlines already found to the budget.
    if close is None:
        return None, "none"
    if BUDGET - (time.monotonic() - started) < CLOSE_MIN_S:
        return None, "time"   # never cached: a slow day is not a Census answer
    found, names = {}, {}
    for name in LAYERS["City"]:
        try:
            found.update(_query(ids[name], close, OFFSETS["City"], opener, started, names=names))
        except _Final:
            return None, "large"
    if len(found) == 1:
        g = next(iter(found))
        return tuple(tuple(r) for r in found[g]), "close:" + str(names.get(g) or "")
    return None, "many" if found else "none"


def _rows(rows):
    if not isinstance(rows, (list, tuple)):
        raise MapError("invalid_input", "The places must be a list.")
    out, seen = [], set()
    for r in rows:
        if not (isinstance(r, dict) and isinstance(r.get("criteria_id"), str) and ID_RE.fullmatch(r["criteria_id"])):
            raise MapError("invalid_input", "A place line has no Google location id.")
        if r["criteria_id"] not in seen:
            seen.add(r["criteria_id"])
            out.append(r)
    if len(out) > MAX_PLACES:
        raise MapError("invalid_input", f"The map draws at most {MAX_PLACES} place lines; this area has {len(out)}.")
    return out


def _key(r):
    """Review R656-2: the cache key is the row as looked up, so a corrected name or
    state in a newer places file is looked up again."""
    return (r["criteria_id"], r.get("type"), r.get("name"), r.get("state"))


def shapes(rows, *, opener=None, budget=None):
    """The Census outlines of the area's place lines (see the module doc).
    Review R656-1: `budget` (seconds) is what is left of the caller's own time for
    the whole map, so a ZIP read and a place read together never take twice as long."""
    rows = _rows(rows)
    started = time.monotonic()
    if budget is not None:
        started -= BUDGET - max(0.0, min(float(budget), BUDGET))
    hits = []
    for r in rows:
        now = time.monotonic()
        hit = _cached(r, now)
        if hit is None:
            hit = _find(r, opener, started)
            if hit[1] not in ("type", "time"):   # not Census answers: an undrawn type, or no time for the second look
                with _LOCK:
                    _CACHE.pop(_key(r), None)
                    if len(_CACHE) >= CACHE_MAX:
                        _CACHE.pop(next(iter(_CACHE)))
                    _CACHE[_key(r)] = (now, hit)
        hits.append(hit)
    return _answer(rows, hits)


def _cached(r, now):
    """The row's fresh cached answer (rings or None, why), or None when it has none."""
    with _LOCK:
        got = _CACHE.get(_key(r))
    return got[1] if got and now - got[0] < CACHE_S else None


def _no_request(r):
    """Round 684: the answer _find gives a row without any request (a type the map
    does not draw, or a name the query cannot carry); else None."""
    try:
        return (None, "type") if _where(r) is None else None
    except MapError:
        return None, "none"


def peek(rows, *, opener=None, budget=None):
    """Round 684: shapes' answer from the cache alone, or None when any row's answer
    is not cached and fresh (see the module doc). Never a request."""
    rows = _rows(rows)
    now = time.monotonic()
    hits = []
    for r in rows:
        hit = _cached(r, now) or _no_request(r)
        if hit is None:
            return None
        hits.append(hit)
    return _answer(rows, hits)


def _answer(rows, hits):
    """The reply from each row's answer (rings or None, why), in the rows' order."""
    found, names, why, closes = {}, {}, {}, []
    for r, hit in zip(rows, hits):
        cid = r["criteria_id"]
        names[cid] = _places.label(r) if all(isinstance(r.get(k), str) for k in ("name", "type", "state")) else cid
        rings, w = hit
        if rings:
            found[cid] = rings
            if w.startswith("close:"):
                closes.append((names[cid], w[6:]))
        else:
            why[cid] = w
    missing = [r["criteria_id"] for r in rows if r["criteria_id"] not in found]
    notices = []
    for w, text in (("type", "{n} {v} not drawn: the map draws states, counties and cities."),
                    ("none", "{n} {v} no single Census outline under that name (a New York town is a county "
                             "subdivision, not a place), so {it} not on the map."),
                    ("many", "{n} {v} more than one Census place with that name in the state, so {it} not on the map."),
                    ("large", "{n} {v} an outline too large to draw here, so {it} not on the map."),
                    ("time", "{n} {v} not been found in time, so {it} not on the map; try again in a minute.")):
        hit = [names[c] for c in missing if why.get(c) == w]
        if hit:
            one = len(hit) == 1
            shown = ", ".join(hit[:3]) + (f" and {len(hit) - 3} more" if len(hit) > 3 else "")
            verb = ("is" if one else "are") if w == "type" else ("has" if one else "have")
            notices.append(text.format(n=shown, v=verb, it="it is" if one else "they are"))
    for label, census in closes:   # round 657: say which Census place a close name drew
        clean = "".join(c for c in census if c.isalnum() or c in " ,.()-/'")
        notices.append(f"{label} is drawn as the Census place \u201c{clean}\u201d." if clean
                       else f"{label} is drawn from the Census place with the closest name.")
    return {"shapes": found, "names": {c: names[c] for c in found}, "missing": missing,
            "notices": notices, "source": SOURCE}
