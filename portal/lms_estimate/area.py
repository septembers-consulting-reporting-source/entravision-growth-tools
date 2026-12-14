"""An area built from lines (round 642; the owner's decision Oct 29 item 8: "some
clients will be zip only or a mix between that state, city etc"). Second slice:
the lines and the locations they give, package only; the screen, the forecast on
these locations and the push of pending ZIP codes come next.

A line is one of:
  {"kind": "place", "id": "<Google location id>"}   a state, county, city or
                                                     congressional district from
                                                     places.py
  {"kind": "zips", "zips": ["90012", ...]}           a pasted ZIP list
  {"kind": "radius", "zips": [...], "label": "..."}  the ZIP codes a ZIP radius
                                                     lookup returned (ziplocal or
                                                     zipradius), as ZIP codes

build(lines, places_rows, postal_table) returns
  {"lines": [{kind, label, ids, count, pending}], "location_ids": [...],
   "pending_postal_codes": [...], "notices": [...]}
where every place keeps its own id, ZIP codes become their Google postal code
ids (postal.py), a ZIP Google does not list is pending (never dropped, never
guessed), and an id that two lines give is counted once, in the first.

Round 645: a line "20 mi around 90012" (an address, ZIP or point) is a radius;
parse_lines gives it as {"kind": "radius_request", "radius_mi", "center", "line"}
and the host looks up its ZIP codes into a "radius" line before build.

Round 644: `parse_lines(text, places_rows)` reads the area as a rep types it,
one line each: a place by name ("Texas", "Travis County, TX", "Austin, Texas
(city)") or ZIP codes ("90012, 90013"). A name must match exactly one place in
the places file; a name that fits several asks for the type in brackets, so a
place is never picked by guess. It returns the lines for `build` and the text
with every place written the way the screen shows it.

Stdlib only.
"""
import re

try:
    from . import places as _places
except ImportError:  # run as a script
    import places as _places

ZIP_RE = re.compile(r"^[0-9]{5}\Z")   # ASCII digits only (\d takes other scripts)
MAX_LINES = 50
MAX_ZIPS = 5000          # ZIP codes in all lines together
MAX_LOCATIONS = 9000     # under Google's 10,000 operations in one request, with room for the rest
KINDS = ("place", "zips", "radius")
MAX_TEXT = 12000         # round 644: characters in the typed area
ZIPLIKE_RE = re.compile(r"[0-9\s,;-]+")
TYPE_WORDS = {"state": "State", "county": "County", "city": "City", "congressional district": "Congressional District",
              "district": "Congressional District"}
TYPE_RE = re.compile(r"^(.*?)\s*\(\s*([A-Za-z ]+?)(?:\s+([1-9][0-9]{0,11}))?\s*\)\s*\Z")
_DUPES = {"rows": None, "keys": frozenset()}
# Round 645: a radius as one line, "20 mi around 90012" or "5 miles around 200 N Spring St, Los Angeles".
RADIUS_RE = re.compile(r"^([0-9]{1,3}(?:\.[0-9]{1,2})?)\s*(?:mi|mile|miles)\s+(?:around|from|of)\s+(.+)\Z", re.I)
MAX_RADIUS_LINES = 5     # each radius line is one ZIP radius lookup


class AreaError(ValueError):
    pass


def parse_zips(text):
    """The 5 digit ZIP codes in pasted text (spaces, commas, semicolons, new lines),
    in order, each once; ZIP+4 keeps its 5 digits. Anything else is refused by
    name, so a typo is never silently left out."""
    if not isinstance(text, str):
        raise AreaError("Paste the ZIP codes as text.")
    out, seen, bad = [], set(), []
    for tok in re.split(r"[\s,;]+", text.strip()):
        if not tok:
            continue
        m = re.fullmatch(r"([0-9]{5})(?:-[0-9]{4})?", tok)
        if not m:
            bad.append(tok[:12])
            continue
        if m.group(1) not in seen:
            seen.add(m.group(1))
            out.append(m.group(1))
    if bad:
        raise AreaError(f"These are not ZIP codes: {', '.join(bad[:5])}" + (" and more." if len(bad) > 5 else "."))
    if len(out) > MAX_ZIPS:
        raise AreaError(f"At most {MAX_ZIPS:,} ZIP codes in one area.")
    return out


def _state_of(text):
    """(the name part, the normalised state) when the part after the last comma
    names a state by name or USPS code, else (text, None); the same rule as
    places.search."""
    if "," not in text:
        return text, None
    head, st = text.rsplit(",", 1)
    code = "".join(st.replace(".", " ").split()).upper()
    named = _places._norm(_places.STATE_CODES.get(code, st))
    return (head, named) if named in _places._STATES else (text, None)


def _dupe_keys(rows):
    """(name, state, type) shared by two or more rows, worked out once per rows list.
    The shipped file has 75 (two cities called Greenfield in California, for one)."""
    if _DUPES["rows"] is not rows:
        seen, dup = set(), set()
        for r in rows or ():
            k = (_places._norm(r["name"]), _places._norm(r["state"]), r["type"])
            (dup if k in seen else seen).add(k)
        _DUPES.update(rows=rows, keys=frozenset(dup))
    return _DUPES["keys"]


def line_label(rows, row):
    """How a place is written on a line: places.label, plus its Google id inside
    the brackets when another place has the same name, state and type
    ("Greenfield, California (city 1013855)"), so every place can be typed."""
    text = _places.label(row)
    if (_places._norm(row["name"]), _places._norm(row["state"]), row["type"]) in _dupe_keys(rows):
        text = text[:-1] + f" {row['criteria_id']})"
    return text


def resolve_place(rows, text):
    """The one place a typed name means, or AreaError in plain words: none, or
    several (with up to five of them, written so the rep can paste one back)."""
    t = " ".join(str(text or "").split())
    if not t:
        raise AreaError("Type a place name.")
    if len(t) > _places.MAX_QUERY:
        raise AreaError(f"A place name is at most {_places.MAX_QUERY} characters.")
    typed, types, gid = t, None, None
    m = TYPE_RE.match(t)
    if m and _places._norm(m.group(2)) in TYPE_WORDS:
        t, types, gid = m.group(1), [TYPE_WORDS[_places._norm(m.group(2))]], m.group(3)
    name, state = _state_of(t)
    want = _places._norm(name)
    if not want:
        raise AreaError("Type a place name.")
    hits = [r for r in _places.search(rows, t, types=types, limit=_places.SEARCH_MAX) if _places._norm(r["name"]) == want
            and (state is None or _places._norm(r["state"]) == state) and (gid is None or r["criteria_id"] == gid)]
    if not hits:
        raise AreaError(f"No place named \u201c{typed}\u201d is in the places file.")   # review R644-N3: as typed
    if len(hits) > 1:
        names = "; ".join(line_label(rows, r) for r in hits[:5])
        raise AreaError(f"\u201c{typed}\u201d fits {len(hits)} places: {names}{' and more' if len(hits) > 5 else ''}. "
                        "Type the one you mean as shown.")
    return hits[0]


def parse_lines(text, places_rows):
    """Round 644: the typed area, one line each, as (lines for build, the text
    with each place written as the screen shows it). A line of only digits,
    spaces, commas, semicolons and dashes is a ZIP list; any other line is a
    place name. Blank lines are skipped. Every refusal names its line."""
    if not isinstance(text, str):
        raise AreaError("Type the area as text.")
    if len(text) > MAX_TEXT:
        raise AreaError(f"The area is longer than {MAX_TEXT:,} characters.")
    raw = [x.strip() for x in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    raw = [x for x in raw if x]
    if not raw:
        raise AreaError("Add at least one place or ZIP list to the area.")
    if len(raw) > MAX_LINES:
        raise AreaError(f"At most {MAX_LINES} lines in one area.")
    lines, shown = [], []
    radii = 0
    for n, x in enumerate(raw, 1):
        try:
            rm = RADIUS_RE.match(x)
            if rm:
                # Round 645: a radius line; the host looks up its ZIP codes and turns it
                # into {"kind": "radius", "zips", "label"} before build (build refuses it as is).
                radii += 1
                if radii > MAX_RADIUS_LINES:
                    raise AreaError(f"at most {MAX_RADIUS_LINES} radius lines in one area")
                center = " ".join(rm.group(2).split())
                if len(center) > _places.MAX_QUERY:
                    raise AreaError(f"a radius center is at most {_places.MAX_QUERY} characters")
                miles = float(rm.group(1))
                lines.append({"kind": "radius_request", "radius_mi": miles, "center": center, "line": n})
                shown.append(f"{miles:g} mi around {center}")
            elif ZIPLIKE_RE.fullmatch(x):
                zips = parse_zips(x)
                if not zips:
                    raise AreaError("no ZIP code is on this line.")
                lines.append({"kind": "zips", "zips": zips})
                shown.append(", ".join(zips))
            else:
                if not places_rows:
                    raise AreaError("place names need the places file (data/geo/places_us_<date>.csv); "
                                    "ZIP codes still work")
                row = resolve_place(places_rows, x)
                lines.append({"kind": "place", "id": row["criteria_id"]})
                shown.append(line_label(places_rows, row))
        except AreaError as exc:
            msg = str(exc)
            raise AreaError(f"Line {n}: {msg[:1].lower() + msg[1:]}") from None
    return lines, "\n".join(shown)


def build(lines, places_rows, postal_table):
    """The area from its lines (see the module doc). Raises AreaError in plain words."""
    if not isinstance(lines, (list, tuple)) or not lines:
        raise AreaError("Add at least one place, ZIP list or radius to the area.")
    if len(lines) > MAX_LINES:
        raise AreaError(f"At most {MAX_LINES} lines in one area.")
    postal = postal_table if isinstance(postal_table, dict) else {}
    if places_rows is not None and not (isinstance(places_rows, (list, tuple)) and all(
            isinstance(r, dict) and all(k in r for k in ("criteria_id", "name", "type", "state")) for r in places_rows)):
        raise AreaError("The places file could not be read.")   # review R642-4
    out, ids, pending, seen_zip, notices = [], [], [], set(), []
    taken = set()
    n_zips = 0
    for n, line in enumerate(lines, 1):
        if not isinstance(line, dict) or line.get("kind") not in KINDS:
            raise AreaError(f"Line {n} is not a place, a ZIP list or a radius.")
        if line["kind"] == "place":
            found, missing = _places.by_ids(places_rows or (), [str(line.get("id") or "")])
            if missing or not found:
                raise AreaError(f"Line {n}: that place is not in the places file.")
            row = next(iter(found.values()))
            gid = row["criteria_id"]
            new = gid not in taken
            if new:
                taken.add(gid)
                ids.append(gid)
            else:
                notices.append(f"{line_label(places_rows, row)} is already in the area; it is counted once.")
            out.append({"kind": "place", "label": line_label(places_rows, row), "type": row["type"], "ids": [gid] if new else [],
                        "count": 1, "pending": []})
            continue
        zips = line.get("zips")
        if not isinstance(zips, (list, tuple)) or not all(isinstance(z, str) and ZIP_RE.match(z) for z in zips):
            raise AreaError(f"Line {n}: the ZIP codes must be 5 digits each.")
        n_zips += len(zips)
        if n_zips > MAX_ZIPS:
            raise AreaError(f"At most {MAX_ZIPS:,} ZIP codes in one area.")
        got, waiting, again, mine = [], [], 0, []
        for z in zips:
            if z in seen_zip:
                again += 1
                continue
            seen_zip.add(z)
            mine.append(z)
            gid = postal.get(z)
            if isinstance(gid, str) and _places.ID_RE.match(gid):
                if gid not in taken:
                    taken.add(gid)
                    ids.append(gid)
                    got.append(gid)
            else:
                waiting.append(z)
                pending.append(z)
        label = str(line.get("label") or "").strip()[:120] or (
            "ZIP codes" if line["kind"] == "zips" else "ZIP codes in a radius")
        if again:
            notices.append(f"{label}: {again} ZIP code{'' if again == 1 else 's'} already in the area, counted once.")
        # Round 649: the line keeps its ZIP codes (each once in the area), for the area's Census figures.
        out.append({"kind": line["kind"], "label": label, "ids": got, "count": len(zips) - again, "pending": waiting,
                    "zips": mine})
    if len(ids) > MAX_LOCATIONS:
        raise AreaError(f"The area has {len(ids):,} locations; at most {MAX_LOCATIONS:,} fit in one send.")
    return {"lines": out, "location_ids": ids, "pending_postal_codes": pending, "notices": notices}


def package_geo(area, label=None):
    """The estimate package's geo block for a built area: the locations the
    forecast and the push use, and the lines as the rep built them."""
    if not isinstance(area, dict) or not isinstance(area.get("location_ids"), list):
        raise AreaError("The area is not built.")
    lines = area.get("lines") or []
    if not isinstance(lines, list) or not all(isinstance(x, dict) for x in lines):
        raise AreaError("The area is not built.")   # review R642-4
    text = label or ", ".join(str(x.get("label")) for x in lines[:3]) + (f" and {len(lines) - 3} more" if len(lines) > 3 else "")
    return {"label": text, "location_ids": list(area["location_ids"]),
            "area": {"lines": [dict(x) for x in lines], "pending_postal_codes": list(area.get("pending_postal_codes") or []),
                     "notices": list(area.get("notices") or [])}}
