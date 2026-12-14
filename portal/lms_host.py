"""Round 319: the LMS search estimate screen, staff only (mission step 2a).

The one portal module that hosts portal/lms_estimate. The package stays self
contained (it imports nothing from here); this module reads its forecast,
category library, push dry run and printable estimate, and draws them inside
the portal's own admin shell.

  GET  /admin/lms-estimate          category search and forecast inputs
  POST /admin/lms-estimate          the plans, the limits and the push preview
  POST /admin/lms-estimate/print    the printable estimate (render.build HTML)
  Round 322: an area picker (center and radius) when data/geo has a city file.
  POST /admin/lms-estimate/suggest  round 321: categories suggested from the website
                                    (match.fetch reads public addresses only)
  GET  /admin/lms-estimate/saved    round 328: the saved estimate list, newest first
  POST /admin/lms-estimate/save     round 328: save the estimate (a new estimate, or a
                                    new version of the one opened); never overwrites
  GET  /admin/lms-estimate?open=<id>[&v=<n>]  round 328: a saved version back in the form
  Round 329: the push preview takes a plan, an account and a bid strategy (still a dry run).
  Round 374: the account is picked from the accounts already under the manager
  account (the stored list from the Google Ads accounts page; no Google call on
  page load), checked again on the server, and never created.
  Round 389: every saved version is Pending until a team member approves it.
  POST /admin/lms-estimate/approve   approve one saved version (who and when kept;
                                     the first approval stands); round 411: a signed in
                                     team member only, never the admin key alone
  Round 571: the area picker's ZIP radius option (Entravision's ZIP radius
  lookup through lms_estimate.zipradius; the key is read on the server only,
  by the package): the ZIP list with the matched address, the printable
  estimate's ZIP lines, and the push preview's "Google ids pending" list
  (the send stays off and no id is guessed).
  Round 390: the push preview opens only on an Approved saved version.
  POST /admin/lms-estimate/push      the preview for a saved version: the server
                                     reads the version and its approval from the
                                     store (push.approved_record) and refuses a
                                     pending one with push.PENDING_MESSAGE

Who sees it: require_admin() (September's staff on the platform's own hosts,
a 404 for everyone else and always on an agency's domain), and the package's
own switch, enabled_for("platform") against LMS_ESTIMATE_ORGS (default
"platform"), so setting LMS_ESTIMATE_ORGS to anything else turns it off.
Nothing here sends anything: the push panel is the package's dry run, and it
only ever targets an account that already exists under the manager account.
"""
import copy
import datetime
import html
import inspect
import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
import uuid   # round 701: write log run ids
from decimal import Decimal   # round 757: typed campaign budgets, in exact cents

try:
    import lms_estimate as _lms
    from lms_estimate import forecast as _forecast, library as _library, push as _push, render as _render
    from lms_estimate import match as _match, geo as _geo, estimates as _estimates
    from lms_estimate import edits as _edits
    from lms_estimate import postal as _postal
    from lms_estimate import places as _places, area as _area
    from lms_estimate import actuals as _actuals
    from lms_estimate import demographics as _demo
    from lms_estimate import zipmap as _zipmap
    from lms_estimate import placemap as _placemap
    from lms_estimate import themes as _themes   # round 810: themed ad groups on the screen
except ImportError:
    from portal import lms_estimate as _lms
    from portal.lms_estimate import (forecast as _forecast, library as _library, push as _push,
                                     render as _render, match as _match, geo as _geo)
    from portal.lms_estimate import estimates as _estimates
    from portal.lms_estimate import edits as _edits
    from portal.lms_estimate import postal as _postal
    from portal.lms_estimate import places as _places, area as _area
    from portal.lms_estimate import actuals as _actuals
    from portal.lms_estimate import demographics as _demo
    from portal.lms_estimate import zipmap as _zipmap
    from portal.lms_estimate import placemap as _placemap
    from portal.lms_estimate import themes as _themes
# Round 607: Entravision's ZIP client is optional to the host. When it leaves
# (with its key), the host's ZIP radius is September's alone, with no code change.
try:
    from lms_estimate import zipradius as _zipradius
except ImportError:
    try:
        from portal.lms_estimate import zipradius as _zipradius
    except ImportError:
        _zipradius = None

# Round 620: the same ZIP radius run inside the package from Entravision's
# ZIP reference file (lms_estimate/data/zip), no key and no hosted service.
# Optional to the host like the client above: it leaves with the package.
try:
    from lms_estimate import ziplocal as _ziplocal
except ImportError:
    try:
        from portal.lms_estimate import ziplocal as _ziplocal
    except ImportError:
        _ziplocal = None

# Round 607 (decisions Oct 28 item 6): September's own ZIP radius (public
# Census data, portal/zip_radius) is the host's fallback, never part of the
# package. It stays when the package leaves; the package never imports it.
try:
    import zip_radius as _sept_zr
except ImportError:
    try:
        from portal import zip_radius as _sept_zr
    except ImportError:   # pragma: no cover - September's module is always shipped with the host
        _sept_zr = None

ORG = "platform"
_LOG = logging.getLogger("lms_host")
PATH = "/admin/lms-estimate"
SAMPLE_PATH = os.path.join(os.path.dirname(os.path.abspath(_lms.__file__)), "data", "ford_dealers_la.json")
SAMPLE_ID = "sample"
PLACEHOLDER_CUSTOMER = "123-456-7890"
MODES = (("both", "Both"), ("regular", "Regular"), ("conservative", "Conservative"))
DEFAULT_TIERS = (2500, 5000, 10000)
MAX_POINTS_TEXT = 20000
MAX_POINTS = 200
MAX_QUERY = 120
# Round 606 (decisions Oct 28 item 4): the category picker shows at most this
# many matches at once, on the page and from the JSON search; typing narrows.
PICK_LIMIT = 50
# Round 631 (decisions Oct 29 item 4, slice 1): one estimate holds up to this many
# categories. The first is `cat`; the others ride in `more` as a comma list of ids.
MAX_CATS = 10
CAT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
MAX_GROUP = 80
MAX_URL = 200
MAX_CENTER = 80
MAX_NAME = 120
MAX_LIST_TEXT = 12000
MAX_LIST = 200
MAX_PHRASE = 80
LANGS = ("English", "Spanish")
MAX_NOTES = 1500
# Review R319-S1: every number is bounded before the forecast or the printable
# estimate sees it (a tier of 999999999999 exhausted memory drawing the chart).
TIER_MIN, TIER_MAX = 500, 1_000_000
ANCHOR_MIN, ANCHOR_MAX = 1, 1_000_000
POINT_BUDGET_MIN, POINT_BUDGET_MAX = 1, 1_000_000
POINT_CLICKS_MIN, POINT_CLICKS_MAX = 0, 10_000_000
FAILED_TTL = 60
RADIUS_MIN, RADIUS_MAX = 1, 500
# Round 571: the area picker's two kinds, and the ZIP radius lookup's methods.
# ZIP_LOOKUP is the lookup function (tests set a fake; None means the package's
# zipradius.lookup, which reads ZIP_API_KEY on the server).
AREA_KINDS = (("city", "City radius"), ("zip", "ZIP radius"), ("places", "Places and ZIP lists"))   # round 644: places
PLACES_LIMIT = 10   # round 644: rows the place search sends back as you type
# Round 649: the area's Census figures. FIGURES_FETCH is the summary function
# (tests set a fake; None means the package's demographics.summarize).
FIGURES_FETCH = None
FIGURES_DOWN = "The Census data service did not answer, so there are no area figures right now. The estimate is not affected."
FIGURES_BUSY = "Area figures are being read for other estimates right now. Try again in a minute."
FIGURES_OLD = "This estimate was saved before area figures were added; get the estimate again to see them."
# Review R649-1: at most two Census reads at once per process, so a few large areas
# never hold every worker thread (each read can take up to demographics.BUDGET seconds).
_FIG_SLOTS = threading.BoundedSemaphore(2)
# Round 652: the area's ZIP boundary map (decision Oct 29 item 11, map slice). MAP_FETCH
# is the shapes function (tests set a fake; None means the package's zipmap.shapes).
# The map has its own two slots, so a slow map never holds up the figures.
MAP_FETCH = None
MAP_DOWN = "The Census boundary service did not answer, so there is no map right now. The estimate is not affected."
MAP_BUSY = "Maps are being drawn for other estimates right now. Try again in a minute."
MAP_WIDTH = 640
MAP_DETAILED = "This area's outlines are too detailed to draw here. The ZIP list is on the Area card."
MAP_OLD = "This estimate was saved before the map was added; get the estimate again to see it."
_MAP_SLOTS = threading.BoundedSemaphore(2)
# Round 656: the outlines of the area's place lines (states, counties, cities).
# PLACE_MAP_FETCH is the shapes function, called as f(rows, budget=seconds left)
# (tests set a fake; None means placemap.shapes).
PLACE_MAP_FETCH = None
PLACE_MAP_DOWN = "The Census did not answer for the place outlines, so only the ZIP codes are drawn."
# Round 684 (circles audit Oct 31 rank 11): the print never waits on the Census. It
# reads the figures and the map through the package's cache only reads (peek), and
# anything not cached yet prints one line while a background thread reads it into
# those caches through the readers above. A substituted reader comes with its own
# cache only read: FIGURES_PEEK, MAP_PEEK and PLACE_MAP_PEEK (None means the
# package's demographics.peek, zipmap.peek and placemap.peek).
FIGURES_PEEK = None
# Round 701 (the owner's decision Nov 6 2026, question 22: "Each place line gets its
# own row"): a place line's own Census figures, on its own row under the ZIP total,
# never added to it. PLACE_FIGURES_FETCH is called as f(rows) and PLACE_FIGURES_PEEK
# as f(rows) (tests set fakes; None means demographics.place_figures and place_peek).
PLACE_FIGURES_FETCH = None
PLACE_FIGURES_PEEK = None
PLACE_FIGURES_DOWN = "The Census did not answer for the place lines, so only the ZIP total is shown."
MAP_PEEK = None
PLACE_MAP_PEEK = None
FIGURES_NOT_READY = "The area figures were not ready; print again in a moment."
MAP_NOT_READY = "The area map was not ready; print again in a moment."
_PRINT_FILLS = {}   # (kind, area) -> the thread filling it; one at a time per key
_PRINT_FILLS_LOCK = threading.Lock()
ZIP_METHODS = (("boundary", "Any part inside the radius"), ("centroid", "Center inside the radius"))
ZIP_LOOKUP = None
NEXT_30 = "Next 30 days"
# Round 328: saved estimates live in the portal's document database, one
# collection for the platform (the screen is staff only). Tests set
# STORE_FACTORY to a function returning any store with the same four methods.
COLLECTION = "lms_estimates"
STORE_FACTORY = None
LIST_LIMIT = 200
FORM_KEYS = ("cat", "more", "points", "pts_src", "mode", "anchor", "name", "prepared_for", "language", "keywords",
             "negatives", "notes", "all_locations", "url", "center", "radius", "area_kind", "zip_method", "area_lines", "tier1", "tier2", "tier3",
             "push_tier", "push_customer", "push_bid", "push_cpc",
             "drop_keywords", "add_headlines", "drop_headlines", "add_descriptions", "drop_descriptions")
# Round 391: edit a saved estimate's keywords and ad copy (owner's decision, Oct 17 2026).
EDIT_KEYS = (("drop_keywords", "Keywords to remove"), ("add_headlines", "Headlines to add"),
             ("drop_headlines", "Headlines to remove"), ("add_descriptions", "Descriptions to add"),
             ("drop_descriptions", "Descriptions to remove"))
# Round 329: the push preview's choices. Sending is not built; these only shape the dry run.
BIDS = (("MAXIMIZE_CLICKS", "Maximize clicks"), ("MANUAL_CPC", "Manual bids"))
CPC_MIN, CPC_MAX = 0.01, 1000
MAX_CUSTOMER = 20
# Round 374 (owner's decision, Oct 16 2026): push only into an account that
# already exists under the manager account; this screen never creates one.
GADS_ACCOUNTS_PATH = "/admin/gads-assignments"
REFRESH_HINT = ("Only accounts listed by the current manager account on its latest refresh count. Refresh the "
                "account list on the Google Ads accounts page, then come back to pick the account.")
ZONE_LABEL = {"efficient": "Efficient", "competitive": "Competitive", "diminishing": "Diminishing returns"}


def problem(exc) -> str:
    """The sentence shown for a refused input; an overflow says so plainly."""
    if isinstance(exc, ArithmeticError):
        return "the numbers are too large to forecast."
    return str(exc)


def esc(v) -> str:
    return html.escape(str(v if v is not None else ""), quote=True)


def enabled() -> bool:
    return _lms.enabled_for(ORG, allow=os.environ.get("LMS_ESTIMATE_ORGS", ORG))


# ------------------------------------------------------------------ inputs

def sample() -> dict:
    with open(SAMPLE_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def sample_points_text(pkg=None) -> str:
    pts = (pkg or sample())["forecast_points"]
    return "\n".join(f"{_plain(p['budget'])}, {_plain(p['clicks'])}" for p in pts)


def _plain(v) -> str:
    f = float(v)
    return str(int(f)) if f.is_integer() else repr(f)


def _number(text, what):
    t = str(text or "").strip().replace("$", "").replace(" ", "")
    if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", t):
        t = t.replace(",", "")
    try:
        v = float(t)
    except ValueError:
        raise ValueError(f"{what} must be a number") from None
    if not math.isfinite(v):
        raise ValueError(f"{what} must be a number")
    return v


def parse_points(text):
    """[{budget, clicks}] from lines of "budget, clicks". Repeats are welcome."""
    text = str(text or "")
    if len(text) > MAX_POINTS_TEXT:
        raise ValueError("The forecast points are too long. Paste at most 200 lines.")
    out = []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p for p in re.split(r"\s*[;\t]\s*|,\s+|\s+", line) if p]
        if len(parts) != 2:
            parts = [p.strip() for p in line.split(",")]
        if len(parts) != 2:
            raise ValueError(f"Line {n} needs a budget and clicks, like 5000, 3049. It reads: {line[:60]}")
        try:
            budget = _number(parts[0], "budget")
            clicks = _number(parts[1], "clicks")
        except ValueError:
            raise ValueError(f"Line {n} needs two numbers, a budget and clicks, like 5000, 3049. "
                             f"It reads: {line[:60]}") from None
        if not POINT_BUDGET_MIN <= budget <= POINT_BUDGET_MAX:
            raise ValueError(f"Line {n}: the budget must be between $1 and $1,000,000.")
        if not POINT_CLICKS_MIN <= clicks <= POINT_CLICKS_MAX:
            raise ValueError(f"Line {n}: clicks must be between 0 and 10,000,000.")
        out.append({"budget": budget, "clicks": clicks})
        if len(out) > MAX_POINTS:
            raise ValueError("Paste at most 200 forecast points.")
    if not out:
        raise ValueError("Paste at least three forecast points, one per line, like 5000, 3049.")
    return out


def read_form(form) -> dict:
    """The raw inputs, kept as typed so the page shows them back."""
    return {
        "cat": str(form.get("cat") or SAMPLE_ID)[:80],
        "more": more_ids(form.get("more"), str(form.get("cat") or SAMPLE_ID)[:80]),
        "points": str(form.get("points") or "")[:MAX_POINTS_TEXT + 1],
        "pts_src": "pasted" if str(form.get("pts_src") or "") == "pasted" else "google",   # round 609
        "tiers": [str(form.get(f"tier{i}") or "").strip()[:20] for i in (1, 2, 3)],
        "mode": str(form.get("mode") or "both") if str(form.get("mode") or "both") in dict(MODES) else "both",
        "anchor": str(form.get("anchor") or "").strip()[:20],
        "name": str(form.get("name") or "").strip()[:MAX_NAME + 1],
        "prepared_for": str(form.get("prepared_for") or "").strip()[:MAX_NAME + 1],
        "language": str(form.get("language") or "English") if str(form.get("language") or "English") in LANGS else "English",
        "keywords": str(form.get("keywords") or "")[:MAX_LIST_TEXT + 1],
        "negatives": str(form.get("negatives") or "")[:MAX_LIST_TEXT + 1],
        "notes": str(form.get("notes") or "").replace("\r\n", "\n")[:MAX_NOTES + 1],   # R324-2: a line break is one character
        "all_locations": "1" if str(form.get("all_locations") or "") == "1" else "",
        "url": str(form.get("url") or "").strip()[:MAX_URL + 1],
        "center": str(form.get("center") or "").strip()[:MAX_CENTER + 1],
        "radius": str(form.get("radius") or "").strip()[:20],
        "area_kind": str(form.get("area_kind")) if str(form.get("area_kind") or "") in ("zip", "places") else "city",
        "area_lines": str(form.get("area_lines") or "").replace("\r\n", "\n")[:_area.MAX_TEXT + 1],   # round 644
        "zip_method": "centroid" if str(form.get("zip_method") or "") == "centroid" else "boundary",
        "estimate_id": _estimate_id(form.get("estimate_id")),
        "_client": _estimates.client_id({"id": str(form.get("client") or "").strip()}),   # round 838: never a form key
        # Round 724 (review R720-3): the saved version an opened page's forms came from.
        "estimate_v": str(form.get("estimate_v") or "") if re.fullmatch(r"[1-9][0-9]{0,5}", str(form.get("estimate_v") or "")) else "",
        "push_tier": str(form.get("push_tier") or "") if str(form.get("push_tier") or "") in ("1", "2", "3") else "",
        "push_customer": str(form.get("push_customer") or "").strip()[:MAX_CUSTOMER],
        "push_bid": str(form.get("push_bid") or "") if str(form.get("push_bid") or "") in dict(BIDS) else "MAXIMIZE_CLICKS",
        "push_cpc": str(form.get("push_cpc") or "").strip()[:12],
        "push_split": "each" if str(form.get("push_split") or "") == "each" else "one",
        "push_split_budgets": _posted_budgets(form),   # round 757: one typed budget for each campaign
        "push_url": str(form.get("push_url") or "").strip()[:MAX_URL + 1],
        **{k: str(form.get(k) or "").replace("\r\n", "\n")[:MAX_LIST_TEXT + 1] for k, _l in EDIT_KEYS},
        # Round 824 (item 7, part 2b, slice 2): the ad groups changed on the screen, as JSON.
        "ad_groups": str(form.get("ad_groups") or "")[:_themes.POSTED_MAX + 1],
    }


def _posted_budgets(form) -> str:
    """Round 757: the typed campaign budgets as the one carried string. The
    preview posts one `push_budget` field for each campaign; they are joined
    with "; " keeping empty slots ("3000; ; 1000"). Every other form carries
    that string as push_split_budgets. A semicolon typed inside one amount
    becomes a colon so it can never shift the amounts after it."""
    vals = form.getlist("push_budget") if hasattr(form, "getlist") else []
    if vals:
        # Review R757-F3: an overlong amount and a value too many are kept (one character and one slot
        # past the limits) so budget_state refuses them by name; nothing is cut down to something usable.
        return "; ".join(str(v or "").strip().replace(";", ":")[:BUDGET_MAXLEN + 1] for v in vals[:MAX_CATS + 1])
    return str(form.get("push_split_budgets") or "").strip()[:MAX_SPLIT_TEXT]


def parse_ids(v) -> list:
    """Round 631: a comma list of category ids, cleaned: only id shaped tokens, no repeats, in order."""
    out = []
    for t in str(v or "").split(",", MAX_CATS * 4)[:MAX_CATS * 4]:   # review R631-6: never a huge list first
        t = t.strip()
        if CAT_ID_RE.fullmatch(t) and t != SAMPLE_ID and t not in out:
            out.append(t)
    return out


def more_ids(v, cat) -> str:
    """Round 631: the categories after the first, at most MAX_CATS - 1. The sample never combines."""
    if not cat or cat == SAMPLE_ID:
        return ""
    return ",".join([t for t in parse_ids(v) if t != cat][:MAX_CATS - 1])


def chosen_ids(inputs) -> list:
    """Round 631: every chosen library category id, the first one first ([] for the sample)."""
    cat = str(inputs.get("cat") or "")
    if not cat or cat == SAMPLE_ID:
        return []
    return [cat] + parse_ids(inputs.get("more"))[:MAX_CATS - 1]


def _estimate_id(v) -> str:
    """Round 328: the saved estimate a form belongs to, or "" (anything else is dropped)."""
    v = str(v or "").strip()
    return v if _estimates.ID_RE.fullmatch(v) else ""


def form_of(inputs) -> dict:
    """Round 328: the form as typed, kept inside the saved package so opening
    it shows the same fields (the points text, the area as typed)."""
    out = {k: inputs[k] for k in FORM_KEYS if k in inputs}
    for i, t in enumerate(inputs["tiers"], 1):
        out[f"tier{i}"] = t
    return out


def inputs_from_saved(form, pkg=None) -> dict:
    """The saved form back through read_form, so every limit applies again."""
    if not isinstance(form, dict):
        raise ValueError("This estimate was saved without its form.")
    out = read_form({k: v for k, v in form.items() if k in FORM_KEYS and isinstance(v, str)})
    if "pts_src" not in form:
        out["pts_src"] = "pasted"   # review R609-3: a version saved before round 609 keeps its pasted points
    if isinstance(pkg, dict):
        # Round 867: a library version saved on the sample's area keeps that choice on every page
        # that shows its form (open, push, send, resolve, record, compare).
        out["_holds_sample"] = pkg.get("library_category") is True and holds_sample_area(pkg.get("geo"))
    return out


def sample_center_text(g=None) -> str:
    """Round 722 (decisions Nov 8 item 2.5): the sample's area center as a place
    name ("90012 (Downtown Los Angeles)"), read from its label, never raw
    coordinates. The words map back to the sample's own point, so its figures
    do not change."""
    g = g or sample()["geo"]
    m = re.fullmatch(r".*?\baround\s+(.+)", str(g.get("label") or ""))
    return m.group(1).strip()[:MAX_CENTER] if m else f"{g['center'][0]}, {g['center'][1]}"


# Review R723-5: the words a version was saved with keep meaning that point even if the
# sample is ever relabeled.
SAMPLE_CENTER_SAVED = ("90012 (downtown los angeles)", 34.060734, -118.23974)


def _sample_point(text):
    """The sample's (lat, lng) when `text` is its place name (any case or spacing), else None."""
    g = sample()["geo"]
    t = " ".join(str(text or "").split()).lower()
    if not t:
        return None
    if t == sample_center_text(g).lower():
        return float(g["center"][0]), float(g["center"][1])
    return (SAMPLE_CENTER_SAVED[1], SAMPLE_CENTER_SAVED[2]) if t == SAMPLE_CENTER_SAVED[0] else None


def fresh_area(inputs, cities) -> None:
    """Round 722 (decisions Nov 8 item 2.5): a category from the library starts
    with no area, never the sample's Downtown LA: city radius with a city file
    (the kind a fresh page always had), else ZIP radius when it is set up, else
    places and ZIP lists; the center and the lines are empty until the rep types them."""
    inputs["center"], inputs["area_lines"] = "", ""
    inputs["area_kind"] = "city" if cities is not None else ("zip" if zip_configured() else "places")


def default_inputs() -> dict:
    g = sample()["geo"]
    return {"cat": SAMPLE_ID, "more": "", "points": sample_points_text(), "pts_src": "google", "tiers": [str(t) for t in DEFAULT_TIERS],
            "mode": "both", "anchor": "", "url": sample()["estimate"].get("url", ""),
            "center": sample_center_text(g), "radius": _plain(g.get("radius_mi", 20)),
            "area_kind": "city", "zip_method": "boundary", "area_lines": "",
            "name": "", "prepared_for": "", "language": "English", "keywords": "", "negatives": "",
            "notes": "", "all_locations": "", "estimate_id": "", "estimate_v": "",
            "push_tier": "", "push_customer": "", "push_bid": "MAXIMIZE_CLICKS", "push_cpc": "", "push_url": "",
            "push_split": "one", "push_split_budgets": "",
            **{k: "" for k, _l in EDIT_KEYS}}


def today_pacific() -> datetime.date:
    """Today in Pacific time, where the owner works; the UTC date without zoneinfo."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("America/Los_Angeles")).date()
    except Exception:  # noqa: BLE001 - no zoneinfo or no tz database: the UTC date
        return datetime.datetime.now(datetime.timezone.utc).date()


def clean_url(text) -> str:
    u = str(text or "").strip()
    if not u:
        raise ValueError("Enter the business website, starting with https://.")
    if len(u) > MAX_URL:
        raise ValueError("The website is longer than 200 characters.")
    parts = urllib.parse.urlsplit(u)
    if not u.lower().startswith(("http://", "https://")) or not parts.netloc \
            or any(ch.isspace() or ord(ch) < 32 for ch in u):
        raise ValueError("The website must be a full address starting with http:// or https://.")
    return u


def optional_url(text) -> str:
    """Round 606 (decisions Oct 28 item 4): the website is optional for picking
    a category, an estimate, saving and approving; "" when blank, else the same
    rules as clean_url. Only the push preview asks for it."""
    return clean_url(text) if str(text or "").strip() else ""


WEBSITE_NEEDED = ("Enter the business website to send: Google needs a final address for the ads, and the ads must "
                  "stay on the business's own website.")


def parse_center(text, cities):
    """(lat, lng, words for the label) from "lat, lng" or a city name in the city file."""
    t = " ".join(str(text or "").split())
    if not t:
        raise ValueError("Enter the area center: a city name or a latitude and longitude.")
    if len(t) > MAX_CENTER:
        raise ValueError("The area center is longer than 80 characters.")
    sp = _sample_point(t)
    if sp is not None:   # round 722: the sample's place name is its own point
        return sp[0], sp[1], sample_center_text()
    m = re.fullmatch(r"(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)", t)
    if m:
        lat, lng = float(m.group(1)), float(m.group(2))
        return lat, lng, f"{lat:g}, {lng:g}"   # review R322-8: the label from the numbers, not as typed
    # Review R322-1: "Pasadena", "Pasadena, California", "Pasadena, CA" and the
    # full "Pasadena, California, United States" all name the same city.
    parts = [p.strip().lower() for p in t.split(",") if p.strip()]
    if not parts:   # round 743: "," alone matched every city
        raise ValueError("Enter a city name for the area center, like Los Angeles, California.")
    named = []
    for r in cities.rows:
        canon = [p.strip().lower() for p in r["canonical_name"].split(",")]
        if canon[:len(parts)] == parts or (len(parts) == 2 and parts == [r["name"].lower(), r["state"].lower()]):
            named.append(r)
    if not named:
        raise ValueError(f"No city called {t} in the city file. Try the name and state, like Los Angeles, California.")
    if len(named) > 1:
        raise ValueError(f"More than one city is called {t}. Add the state, like "
                         f"{', '.join(p.strip() for p in named[0]['canonical_name'].split(',')[:2])}.")
    r = named[0]
    return r["lat"], r["lng"], ", ".join(p.strip() for p in r["canonical_name"].split(","))


def load_postal(log=None):
    """Round 574: {zip: Google id} from data/geo's postal file, parsed once per
    file version; None when there is no file or it cannot be read (every ZIP
    then stays pending, which keeps the push blocked)."""
    try:
        return _postal.cached()
    except _postal.PostalError as exc:
        if log is not None:
            log.warning("lms postal file: %s", exc)
        return None
    except Exception as exc:  # noqa: BLE001 - never a traceback on the page
        if log is not None:
            log.warning("lms postal file failed: %s", type(exc).__name__)
        return None


CENSUS_NOTICE = "ZIPs from public Census data."
CENSUS_FALLBACK_NOTICE = "The ZIP service did not answer, so these ZIPs are from public Census data."
CENSUS_SETUP_NOTICE = "The ZIP service is not set up correctly, so these ZIPs are from public Census data."
REFERENCE_FALLBACK_NOTICE = "The ZIP service did not answer, so these ZIPs are from the ZIP reference file."
REFERENCE_DOWN_NOTICE = "The ZIP reference file could not answer, so these ZIPs are from public Census data."
ZIP_MIN_RADIUS, ZIP_MAX_RADIUS = 0.1, 100   # the same limits in both ZIP radius sources
ZIP_OFF = "ZIP radius is not set up here yet. Use places and ZIP lists, or ask an admin to turn it on."


def _entravision_zip_on() -> bool:
    """Entravision's ZIP radius: its package module and its key (ZIP_API_KEY, by name only)."""
    try:
        return _zipradius is not None and bool(_zipradius.configured())
    except Exception:  # noqa: BLE001 - a broken check never breaks the screen
        return False


def _reference_zip_on() -> bool:
    """Round 620: the package's own ZIP radius: its ZIP reference file is present."""
    try:
        return _ziplocal is not None and bool(_ziplocal.available())
    except Exception:  # noqa: BLE001
        return False


def _september_zip_on() -> bool:
    """September's ZIP radius: its Census Gazetteer file is present."""
    try:
        return _sept_zr is not None and bool(_sept_zr.resolve_source())
    except Exception:  # noqa: BLE001
        return False


def zip_source():
    """Round 607: the one place the ZIP radius source is chosen, as (name, lookup).

    "entravision" when its package and key are present, else "reference"
    (round 620: the same lookup run in the package from its ZIP reference
    file), else "september" (public Census data) when its file is present,
    else (None, None). Tests
    set ZIP_LOOKUP ("test"). The standing rule (Jefe, Oct 28 2026): when the
    Entravision tool leaves, its ZIP radius leaves with it and September's
    takes over, with no code change beyond removing the package."""
    if ZIP_LOOKUP is not None:
        return "test", ZIP_LOOKUP
    if _entravision_zip_on():
        return "entravision", _zipradius.lookup
    if _reference_zip_on():
        return "reference", _ziplocal.lookup
    if _september_zip_on():
        return "september", _sept_zr.lookup
    return None, None


ZIP_ERRORS = tuple(c for c in (getattr(_zipradius, "ZipRadiusError", None), getattr(_sept_zr, "ZipRadiusError", None)) if c)


def zip_configured() -> bool:
    """Round 571: whether a ZIP radius lookup is available. Round 607: either source."""
    return zip_source()[0] is not None


def zip_lookup(center, radius, method):
    """Round 607: the lookup from the chosen source. When Entravision's service is
    not configured or does not answer, September's answers instead and says so on
    the result; a refused input is never retried elsewhere. Round 620: the
    package's ZIP reference file answers before September's, and when it is the
    chosen source and cannot answer for a ZIP or a point, September's answers."""
    name, lookup = zip_source()
    if lookup is None:
        raise ValueError(ZIP_OFF)
    try:
        result = lookup(center, radius, method)
    except ZIP_ERRORS as exc:
        code = getattr(exc, "code", "")
        if name not in ("entravision", "reference") or code not in ("unavailable", "not_configured"):
            raise
        # Round 620: the service falls to the package's ZIP reference file first,
        # which gives the service's own answer (same file, same rules).
        reference_failed = name == "reference"
        if name == "entravision" and _reference_zip_on():
            _LOG.warning("lms zip service %s; using the ZIP reference file", code)
            try:
                result = _ziplocal.lookup(center, radius, method)
                return dict(result, notices=list(result.get("notices") or []) + [REFERENCE_FALLBACK_NOTICE])
            except ZIP_ERRORS as ref_exc:
                # Review R620-B2: only a reference file that cannot answer moves on;
                # a center it refused is refused, never retried on Census ZIPs.
                if getattr(ref_exc, "code", "") not in ("unavailable", "not_configured"):
                    raise ref_exc from None
                reference_failed = True
        if not _september_zip_on():
            raise
        # Review R620-B3: an address the reference file could not place (the Census
        # geocoder is down) would only wait on the same geocoder again.
        if reference_failed and isinstance(center, str) and not re.fullmatch(r"\d{5}(?:-\d{4})?", center.strip()):
            raise
        # Review R607-2: the service's failure is logged by its code only (never
        # the key or the center), so a bad key setting is never invisible.
        _LOG.warning("lms zip %s %s; using Census ZIPs", name, code)
        try:
            result = _sept_zr.lookup(center, radius, method)
        except ZIP_ERRORS:
            raise exc from None   # review R607-3: the service's own error, not the fallback's
        name = ("reference_down" if name == "reference" else
                "setup" if code == "not_configured" else "fallback")
    if isinstance(result, dict) and name in ("september", "fallback", "setup", "reference_down"):
        notice = {"september": CENSUS_NOTICE, "fallback": CENSUS_FALLBACK_NOTICE, "setup": CENSUS_SETUP_NOTICE,
                  "reference_down": REFERENCE_DOWN_NOTICE}[name]
        result = dict(result, notices=list(result.get("notices") or []) + [notice])
    return result


def _geo_block(result, radius, google_ids):
    """The estimate's geo block for a ZIP area: the package's own shape
    (zipradius.package_geo) while its ZIP client is here; the same shape built
    by the host when it has left (round 607, review R607-1)."""
    if _zipradius is not None:
        return _zipradius.package_geo(result, radius, google_ids=google_ids)
    if not isinstance(result, dict) or not isinstance(result.get("zips"), list):
        raise ValueError("The ZIP radius lookup sent a reply that could not be read.")
    loc = result.get("location") or {}
    matched = loc.get("matched_address") or ""
    radius = round(float(radius), 2)
    zips = [dict(z) for z in result["zips"] if isinstance(z, dict)]
    ids = {z: str(i) for z, i in (google_ids or {}).items()
           if isinstance(z, str) and re.fullmatch(r"\d{5}", z) and re.fullmatch(r"[1-9]\d{0,11}", str(i))}
    return {"area": "zip_radius", "center": [loc.get("lat"), loc.get("lng")], "radius_mi": radius,
            "label": f"{radius:g} miles around {matched or 'the center'}",
            "zip_radius": {"matched_address": matched or None, "geocoder": loc.get("geocoder"),
                           "method": result.get("method_applied"), "count": len(zips), "zips": zips,
                           "notices": list(result.get("notices") or []), "data_version": result.get("data_version"),
                           "google_ids": ids}}


def zip_area(inputs):
    """Round 571: the estimate's area from a ZIP radius lookup (the package's
    geo block), or ValueError with a plain message."""
    t = " ".join(str(inputs.get("center") or "").split())
    if not t:
        raise ValueError("Enter the ZIP radius center: an address, a 5 digit ZIP code, or a latitude and longitude.")
    if len(t) > MAX_CENTER:
        raise ValueError("The area center is longer than 80 characters.")
    m = re.fullmatch(r"(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)", t)
    center = _sample_point(t) or ((float(m.group(1)), float(m.group(2))) if m else t)   # round 722
    radius = _number(inputs.get("radius"), "The radius")
    if not ZIP_MIN_RADIUS <= radius <= ZIP_MAX_RADIUS:
        raise ValueError("The ZIP radius must be between 0.1 and 100 miles.")
    try:
        result = zip_lookup(center, radius, inputs.get("zip_method") or "boundary")
        # Round 574: Google location ids from the postal code file (Google's own
        # geo targets list); a ZIP the file does not list stays pending.
        table = load_postal(_LOG)   # review N574-1: a broken file is logged
        ids = _postal.ids_for([z.get("zip") for z in result.get("zips") or [] if isinstance(z, dict)], table) \
            if isinstance(result, dict) else {}
        g = _geo_block(result, radius, ids)
    except ZIP_ERRORS as exc:
        raise ValueError(str(exc)) from None
    if not g["zip_radius"]["zips"]:
        raise ValueError("No ZIP code is inside this radius. Use a larger radius.")
    return g


PLACES_UNREADABLE = "Place search is not available right now, so only ZIP codes can be typed."
PLACES_NONE = "Place search is not set up here yet, so only ZIP codes can be typed."


def load_places(log=None):
    """Round 644: the places rows (states, counties, cities, districts with their
    Google ids) and "" , or (None, why) when there is no file or it cannot be read."""
    try:
        rows = _places.cached()
    except _places.PlacesError as exc:
        if log is not None:
            log.warning("lms places file: %s", exc)
        return None, PLACES_UNREADABLE
    except Exception as exc:  # noqa: BLE001 - never a traceback on the page
        if log is not None:
            log.warning("lms places file failed: %s", type(exc).__name__)
        return None, PLACES_UNREADABLE
    return (rows, "") if rows else (None, PLACES_NONE)


def radius_line(req, method):
    """Round 645: a radius line ("20 mi around 90012") as the ZIP codes a ZIP radius
    lookup returns for it, the same lookup and rules as the ZIP radius kind. ValueError
    names the line; a lookup that finds no ZIP code is refused, never an empty line."""
    n = req.get("line") or "?"
    if not zip_configured():
        raise ValueError(f"Line {n}: {ZIP_OFF}")
    radius = req.get("radius_mi")
    if not isinstance(radius, float) or not ZIP_MIN_RADIUS <= radius <= ZIP_MAX_RADIUS:
        raise ValueError(f"Line {n}: the radius must be between 0.1 and 100 miles.")
    t = str(req.get("center") or "")
    if len(t) > MAX_CENTER:   # review R645-2: the ZIP radius kind's own limit
        raise ValueError(f"Line {n}: the radius center is longer than {MAX_CENTER} characters.")
    m = re.fullmatch(r"(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)", t)
    center = (float(m.group(1)), float(m.group(2))) if m else t
    try:
        result = zip_lookup(center, radius, method)
    except ZIP_ERRORS as exc:
        raise ValueError(f"Line {n}: {exc}") from None
    except ValueError as exc:
        raise ValueError(f"Line {n}: {exc}") from None
    zips = [z["zip"] for z in (result.get("zips") or [] if isinstance(result, dict) else [])
            if isinstance(z, dict) and isinstance(z.get("zip"), str) and re.fullmatch(r"[0-9]{5}", z["zip"])]
    if not zips:
        raise ValueError(f"Line {n}: no ZIP code is inside this radius. Use a larger radius.")
    loc = result.get("location") if isinstance(result.get("location"), dict) else {}
    where = " ".join(str(loc.get("matched_address") or t).split())
    label = f"{radius:g} mi around {where}"[:120]
    # Review R645-1: the lookup's own notices (a fallback source, for one) stay with the area.
    notes = [f"{label}: {x}" for x in (result.get("notices") or []) if isinstance(x, str)][:5]
    return {"kind": "radius", "zips": list(dict.fromkeys(zips)), "label": label, "notes": notes}


def places_area(inputs):
    """Round 644 (the owner's decision Oct 29 item 8): the area as the rep typed it,
    one line each, a place or ZIP codes; each place is its own Google location,
    ZIP codes their postal code ids, and a ZIP Google does not list stays pending.
    The typed text comes back with each place written as the screen shows it."""
    rows, _why = load_places(_LOG)
    try:
        lines, shown = _area.parse_lines(inputs.get("area_lines") or "", rows)
        method = "centroid" if inputs.get("zip_method") == "centroid" else "boundary"
        lines = [radius_line(x, method) if x.get("kind") == "radius_request" else x for x in lines]   # round 645
        built = _area.build(lines, rows, load_postal(_LOG))
        built["notices"] = [n for x in lines for n in x.get("notes") or []] + list(built.get("notices") or [])
        g = _area.package_geo(built)
    except _area.AreaError as exc:
        raise ValueError(str(exc)) from None
    inputs["area_lines"] = shown
    return g


def area_geo(inputs, cities):
    """Round 322: the estimate's area from the picker, or None to keep the sample's.
    Round 571: the ZIP radius option works with or without the city file.
    Round 644: or places and ZIP lists."""
    if inputs.get("area_kind") == "zip":
        return zip_area(inputs)
    if inputs.get("area_kind") == "places":
        return places_area(inputs)
    if cities is None:
        return None
    lat, lng, words = parse_center(inputs["center"], cities)
    radius = _number(inputs["radius"], "The radius")
    if not RADIUS_MIN <= radius <= RADIUS_MAX:
        raise ValueError("The radius must be between 1 and 500 miles.")
    try:
        g = _geo.package_geo(cities, (lat, lng), radius, label=f"{_plain(radius)} miles around {words}")
    except _geo.GeoError as exc:
        raise ValueError(str(exc)[:1].upper() + str(exc)[1:]) from None
    if not g["location_ids"]:
        raise ValueError("No Google city location has its center inside this radius. Use a larger radius.")  # R322-5
    return g


def parse_phrases(text, what, negative=False):
    """Round 323: one keyword or exclusion per line: [x] exact, "x" phrase, bare
    broad (a bare exclusion is exact, like the library's). Each line is stored in
    the spelling the push sends, and repeats of the same text and match type are
    dropped (review R323-2). A stray quote or bracket inside is refused, because
    the printable estimate and the push would read it differently (R323-3)."""
    text = str(text or "")
    if len(text) > MAX_LIST_TEXT:
        raise ValueError(f"The {what} are too long. Enter at most 12,000 characters.")
    out, seen = [], set()
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        t, mt = (_push.parse_negative(line) if negative else _push.parse_keyword(line))
        if any(ch in t for ch in '"[]'):
            raise ValueError(f"Line {n} of the {what} has a quote or bracket inside. Use [text] for exact or \"text\" for phrase.")
        if not t:
            continue
        if len(t) > MAX_PHRASE:
            raise ValueError(f"Line {n} of the {what} is longer than 80 characters.")
        key = (t.lower(), mt)
        if key in seen:
            continue
        seen.add(key)
        if mt == "EXACT" and not negative:
            out.append(f"[{t}]")
        elif mt == "EXACT" and line.startswith("["):
            out.append(f"[{t}]")
        elif mt == "PHRASE":
            out.append(f'"{t}"')
        else:
            out.append(t)
    if len(out) > MAX_LIST:
        raise ValueError(f"Enter at most {MAX_LIST} {what}.")
    return out


def _keyword_key(p):
    t, mt = _push.parse_keyword(p)
    return (t.lower(), mt)


def _plain_text(v, what):
    """R323-6: no control or invisible characters in names that reach the campaign."""
    import unicodedata
    if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in v):
        raise ValueError(f"The {what} has a control or invisible character. Retype it.")
    return v


# Round 866 (HANDOFF question 24, review R723-6): a library category never takes the sample's
# area. The screen stopped offering it in round 722; a form posted by hand with the city kind
# and no city file is now refused here, unless the opened version it came from already holds it.
SAMPLE_AREA_REFUSED = ("Choose an area for this category: a ZIP radius, or places and ZIP lists. "
                       "The sample's area belongs to the sample category only.")


def holds_sample_area(geo) -> bool:
    """Round 866: True when a saved version's area is the sample's own (its location ids and
    center), so an opened version saved that way still opens, prints and reruns."""
    if not isinstance(geo, dict):
        return False
    g = sample()["geo"]
    try:
        return list(geo.get("location_ids") or []) == list(g.get("location_ids") or []) \
            and [float(x) for x in geo.get("center") or []] == [float(x) for x in g.get("center") or []]
    except (TypeError, ValueError):
        return False


def build_package(inputs, category=None, cities=None, saved_geo=None, held_geo=None) -> dict:
    """The estimate package forecast, push and render read. ValueError on bad input.
    Round 571 (review N571-1): `saved_geo` is an opened saved version's own
    area; a ZIP radius version shows the ZIPs it was saved with, with no new
    lookup, so the screen matches what was approved and works without the key.
    Round 866: `held_geo` is the opened version's saved area (or a function that reads
    it, called only when the check needs it), used only to let a version that already
    holds the sample's area keep it (question 24)."""
    if category is not None and cities is None and inputs.get("area_kind") not in ("zip", "places") \
            and not holds_sample_area(saved_geo if saved_geo is not None else
                                      (held_geo() if callable(held_geo) else held_geo)):
        exc = ValueError(SAMPLE_AREA_REFUSED)
        exc.le_area = True   # shown under the area's own field, like every area message
        raise exc
    pkg = sample()
    # Round 626 (decisions Oct 29 item 7): what the sample's own points were run for, so a
    # library category forecast from them says so on screen and in print.
    sample_for = ", ".join(x for x in (pkg["category"].get("name"), pkg["geo"].get("forecast_proxy") or pkg["geo"].get("label")) if x)
    if inputs.get("area_kind") == "zip" and isinstance(saved_geo, dict) and isinstance(saved_geo.get("zip_radius"), dict):
        g = json.loads(json.dumps(saved_geo))
        g.pop("forecast_proxy", None)
    elif inputs.get("area_kind") == "places" and isinstance(saved_geo, dict) and isinstance(saved_geo.get("area"), dict) \
            and isinstance(saved_geo.get("location_ids"), list):
        # Round 644: an opened version shows the locations it was saved with, even if the places file changed since.
        g = json.loads(json.dumps(saved_geo))
        g.pop("forecast_proxy", None)
    else:
        try:
            g = area_geo(inputs, cities)
        except ValueError as exc:
            exc.le_area = True   # UI round 2: the screen repeats an area message under the area's own field
            raise
    if g is not None:
        # Review R322-4: the forecast points still come from Keyword Planner's
        # own area until the forecast client sends this city list, so the
        # printable estimate keeps saying which area the points came from.
        if pkg["geo"].get("forecast_proxy"):
            g["forecast_proxy"] = pkg["geo"]["forecast_proxy"]
        pkg["geo"] = g
    sample_points = pkg["forecast_points"]
    text = inputs["points"]
    if inputs.get("pts_src") != "pasted" and not str(text or "").strip():
        # Round 716 (decisions Nov 8 item 2.1): the box is empty for a library category, so the
        # sample's runs only hold the place until Keyword Planner answers; if it does not, the
        # screen shows no plans (no_own_forecast), never these runs as this category's. For the
        # sample itself (or a category gone from the library, review R716-O3) they are its own runs.
        text = sample_points_text(pkg)
    pkg["forecast_points"] = parse_points(text)
    tiers = []
    for i, t in enumerate(inputs["tiers"], 1):
        if t:
            v = _number(t, f"Budget tier {i}")
            if not TIER_MIN <= v <= TIER_MAX:
                raise ValueError(f"Budget tier {i} must be between $500 and $1,000,000 a month.")
            tiers.append(int(v) if float(v).is_integer() else v)
    if not tiers:
        raise ValueError("Enter at least one monthly budget tier.")
    pkg["tiers"] = tiers
    pkg["forecast_mode"] = inputs["mode"]
    if inputs["anchor"]:
        v = _number(inputs["anchor"], "The linear anchor budget")
        if not ANCHOR_MIN <= v <= ANCHOR_MAX:
            raise ValueError("The linear anchor budget must be between $1 and $1,000,000.")
        pkg["linear_anchor_budget"] = v
    # Review R319-T4: dated today (Pacific) with the website typed here. The
    # sample's forecast month stays only while its own points are used as is.
    pkg["estimate"] = dict(pkg["estimate"], date=today_pacific().isoformat(), url=optional_url(inputs["url"]))
    same_points = [(float(p["budget"]), float(p["clicks"])) for p in sample_points] == \
        [(p["budget"], p["clicks"]) for p in pkg["forecast_points"]]
    unchanged = category is None and same_points
    # Review R626-N1: reordered or trimmed sample lines are still the sample's runs.
    from collections import Counter
    left = Counter((float(p["budget"]), float(p["clicks"])) for p in sample_points)
    left.subtract((float(p["budget"]), float(p["clicks"])) for p in pkg["forecast_points"])
    from_sample = bool(pkg["forecast_points"]) and min(left.values(), default=0) >= 0
    if not from_sample:
        pkg["forecast_points_kind"] = "pasted"
    elif category is not None:   # the sample's own runs are Keyword Planner's for the sample category itself
        pkg["forecast_points_kind"] = "sample"
        pkg["forecast_points_sample"] = sample_for
    pkg["library_category"] = category is not None
    if not unchanged:
        pkg["forecast_period"] = NEXT_30
        pkg["forecast_month"] = NEXT_30
    extras = [x for _i, x in (inputs.get("_extras") or [])] if category is not None else []
    if extras:
        # Round 632 (decisions Oct 29 item 4, slice 2): several categories are one
        # keyword set for the forecast and keyword volumes; each stays an ad group
        # (category["groups"]); negatives that would block another chosen
        # category's keyword are left out and listed.
        category, dropped = _push.merge_groups([category] + extras)
        pkg["negatives_dropped"] = dropped
    if category is not None:
        # A library category has no keyword volumes or Matchcraft reference yet,
        # so the market bid falls back to the package default and the sample's
        # Ford specific fields are dropped. The area stays the sample's.
        pkg["category"] = category
        pkg["keyword_volumes"] = {}
        pkg["category_matches"] = []
        pkg.pop("matchcraft_reference", None)
        pkg["estimate"] = dict(pkg["estimate"], name=(category.get("name") or "Search estimate")
                               + (f" + {len(extras)} more" if extras else ""))
        pkg["estimate"].pop("prepared_for", None)
    # Round 323: the estimate's own details, keywords and exclusions.
    name = inputs.get("name", "")
    if len(name) > MAX_NAME or len(inputs.get("prepared_for", "")) > MAX_NAME:
        raise ValueError("The estimate name and prepared for are at most 120 characters.")
    if name:
        pkg["estimate"]["name"] = _plain_text(name, "estimate name")
    if inputs.get("prepared_for"):
        pkg["estimate"]["prepared_for"] = _plain_text(inputs["prepared_for"], "prepared for name")
    pkg["estimate"]["language"] = inputs.get("language") or "English"
    custom = parse_phrases(inputs.get("keywords"), "keywords")
    have = {_keyword_key(p) for p in pkg["category"]["positives"]}
    custom = [p for p in custom if _keyword_key(p) not in have]
    if custom:
        pkg["category"] = dict(pkg["category"], positives=list(pkg["category"]["positives"]) + custom)
        pkg["custom_keywords"] = custom
    negs = parse_phrases(inputs.get("negatives"), "exclusions", negative=True)
    if negs:
        pkg["estimate_negatives"] = negs
    # Round 391: keywords removed and ad copy added or removed, with the push's own checks.
    for k, label in EDIT_KEYS:
        if len(inputs.get(k, "")) > MAX_LIST_TEXT:
            raise ValueError(f"{label} is at most {MAX_LIST_TEXT:,} characters.")
    cat, summary = _edits.apply(pkg["category"], **{k: inputs.get(k, "") for k, _l in EDIT_KEYS})
    if _edits.changed(summary):
        pkg["category"] = cat
        pkg["estimate_edits"] = summary
        _edits.apply_to(pkg, summary)
    # Round 324: the printable estimate's options.
    notes = inputs.get("notes", "")
    if len(notes) > MAX_NOTES:
        raise ValueError("The notes are at most 1,500 characters.")
    import unicodedata
    if any(unicodedata.category(ch) in ("Cc", "Cf") and ch not in "\n\r\t\u200d\ufe0f" for ch in notes):
        raise ValueError("The notes have a control or invisible character. Retype them.")
    if sum(_render.note_rows(x) for x in notes.splitlines() if x.strip()) > _render.MAX_NOTE_LINES:
        raise ValueError(f"The notes are at most {_render.MAX_NOTE_LINES} lines; a long line counts once for every {_render.NOTE_ROW_CHARS} or so characters.")   # R324-1
    pkg["print_options"] = {"notes": notes.strip(), "all_locations": inputs.get("all_locations") == "1"}
    # Round 824 (item 7, part 2b, slice 2): the ad groups changed on the screen ride along
    # under ADGROUPS_EDITED_KEY until Save stores them (themes.SAVED_KEY); a change that
    # cannot be read says why, never lost without a word.
    if inputs.get("ad_groups"):
        # Review B824-2: a change the server cannot use is left out with a visible line on the
        # card (ADGROUPS_PROBLEMS_KEY), never a page that cannot be built; Save refuses it.
        try:
            cats = _push.ad_groups(pkg)
        except (ValueError, TypeError):
            cats = []
        edited, problems = _themes.posted(cats, inputs["ad_groups"])
        if edited:
            pkg[ADGROUPS_EDITED_KEY] = edited
        if problems:
            pkg[ADGROUPS_PROBLEMS_KEY] = problems[:3]
            # The forms carry on only what could be used, so the next Save goes through.
            inputs["ad_groups"] = json.dumps(edited, ensure_ascii=True, separators=(",", ":")) if edited else ""
    return pkg


# ------------------------------------------------------------------ keyword volumes (round 608)
# Decisions Oct 28 2026 item 7a (Jefe: "just use my token ... we dont need
# entravision"): Keyword Planner historical metrics, read only, through the
# host's own Google Ads connection (its developer token, the agency's Google
# sign in and its manager account). The package never sees a credential: the
# host fetches and passes plain numbers in as keyword_volumes. Never on page
# load: only when the rep asks (Get estimate, print, save), cached per keyword
# set, area, language and Pacific day, and any failure is a plain note with the
# package's default market rate.

VOLUME_FETCH = None     # fn(texts, geo_ids, language_id) -> results; register() sets the real one, tests a fake
VOLUME_TIMEOUT = (5, 15)   # review R608-3: connect, read
VOLUME_FAIL_TTL = 300      # a failed read is remembered this many seconds per key
VOLUME_MAX_IDS = 200       # review R608-4: more locations than this is a plain note, never other ids
VOLUME_MAX_SEARCHES = 10**12
VOLUME_CACHE_MAX = 256
_VOL_LOCK = threading.Lock()
_VOL_CACHE = {}
VOLUMES_NO_AREA = ("Keyword volumes need the area's Google location ids (a city radius from the city file, or ZIP "
                   "codes with their ids), so the default market rate is used.")
VOLUMES_FAILED = "Keyword volumes could not be read from Google Ads, so the default market rate is used."
VOLUMES_OFF = "Keyword volumes are not connected here, so the default market rate is used."
VOLUMES_TOO_MANY = ("This area has more than 200 Google locations, too many for one keyword volume read, so the "
                    "default market rate is used. A smaller radius works.")
_VOL_FAILED = {}
_FAIL_WHY = {}   # round 788: the failed read's short reason per key, kept as long as the failure is
COMPETITION = {"LOW": "Low", "MEDIUM": "Medium", "HIGH": "High"}


def area_geo_ids(geo) -> list:
    """The area's Google location ids: a city radius's city ids, or a ZIP
    area's postal code ids. Never a guess: an area without ids gives []."""
    if not isinstance(geo, dict):
        return []
    zr = geo.get("zip_radius")
    raw = list((zr.get("google_ids") or {}).values()) if isinstance(zr, dict) else list(geo.get("location_ids") or [])
    out = sorted({str(x) for x in raw if re.fullmatch(r"[1-9]\d{0,11}", str(x))}, key=int)
    return out


def keyword_texts(category) -> list:
    """The category's keywords as Keyword Planner reads them: the text, no match encoding, once each."""
    seen, out = set(), []
    for p in (category or {}).get("positives") or []:
        text = _push.parse_keyword(p)[0]
        if text and text.lower() not in seen and _plannable(text):   # round 613: the same limits as the forecast
            seen.add(text.lower())
            out.append(text)
    return out[:1000]


def _micros(v):
    try:
        f = int(str(v)) / 1_000_000
    except (TypeError, ValueError, OverflowError):
        return None
    if not 0 < f <= _push.CPC_BID_MAX:   # review R608-1: the push's own bid ceiling
        return None
    return round(f, 2)



# Round 895 (circles audit Nov 21, rank 13; Jefe's speed rule "never block a page on a slow read"): Keyword
# Planner answers are kept for the Pacific day per process (rounds 608, 609), so Save and Print after Get
# estimate on another worker asked Google again (a split area waits several seconds by design, round 861). The
# host can now plug a shared keep (in the original app one small Firestore document per answer). On a process
# miss the kept answer is read first (one document read, no retries, a short timeout) and checked as strictly
# as a fresh one; only a whole answer is kept (the volumes of a real read, a complete forecast set), written in
# the background so Get estimate never waits on it. No plug, an unread or odd record, or another day: the read
# goes to Google exactly as before, and after a failed keep read this process skips the keep for a few minutes.
# A record holds numbers only: volumes are stored by keyword position in the request (the key fixes the
# keywords), never by keyword text, and forecasts are budget and click figures under a hash.
KEPT_READ = None    # fn(kind, digest) -> {"day", "value"} or None; else the host's _lms_kept_read, asked per call
KEPT_WRITE = None   # fn(kind, digest, record) -> None; else the host's _lms_kept_write, asked per call
KEPT_HOST = None    # set by register(): the app defines its doors after it registers, so they are found per call
KEPT_SCHEMA = 1     # review R895-4: bump whenever parse_volumes or _one_point change what an answer holds
KEPT_MAX_BYTES = 400_000
KEPT_MAX_VOLUMES = 5000
KEPT_MAX_POINTS = 200
KEPT_KINDS = ("v", "f")
KEPT_PAUSE = 300    # review R895-2: seconds this process skips the keep after a failed read
_KEPT_DOWN = {"at": None}


def _kept_door(direct, name):
    if direct is not None:
        return direct
    fn = getattr(KEPT_HOST, name, None) if KEPT_HOST is not None else None
    return fn if callable(fn) else None


def kept_digest(kind, key) -> str:
    import hashlib
    return hashlib.sha256(json.dumps([KEPT_SCHEMA, kind, key], sort_keys=True).encode("utf-8")).hexdigest()


def _norm_text(t) -> str:
    return " ".join(str(t).split()).lower()


def _kept_row(row):
    """One keyword volume row in parse_volumes' shape, or None."""
    if not isinstance(row, dict) or set(row) != {"monthly_searches", "competition", "bid_low", "bid_high"}:
        return None
    n = row["monthly_searches"]
    if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= VOLUME_MAX_SEARCHES:
        return None
    if row["competition"] is not None and row["competition"] not in set(COMPETITION.values()):
        return None
    for b in (row["bid_low"], row["bid_high"]):
        if b is not None and (isinstance(b, bool) or not isinstance(b, (int, float)) or not math.isfinite(b)
                              or not 0 < b <= _push.CPC_BID_MAX):
            return None
    return dict(row)


def _volumes_to_kept(vols, texts):
    """Review R895-3: {text: row} as [[position in texts, row], ...]; None when a row names a keyword
    that was not asked for (then nothing is kept)."""
    where = {}
    for i, t in enumerate(texts):
        where.setdefault(_norm_text(t), i)
    out = []
    for text, row in vols.items():
        i = where.get(text)
        if i is None or _kept_row(row) is None:
            return None
        out.append([i, dict(row)])
    return sorted(out, key=lambda x: x[0]) or None


def _kept_volumes(value, texts):
    """A kept volume answer back in parse_volumes' shape for these texts, or None (never part of one)."""
    if not isinstance(value, list) or not value or len(value) > KEPT_MAX_VOLUMES:
        return None
    out, seen = {}, set()
    for item in value:
        if not isinstance(item, list) or len(item) != 2:
            return None
        i, row = item
        if isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < len(texts) or i in seen:
            return None
        seen.add(i)
        row = _kept_row(row)
        if row is None:
            return None
        out[_norm_text(texts[i])] = row
    return out


def _kept_points(value, budgets, runs):
    """A kept forecast set in _one_point's shape that is complete for these budgets and runs, or None."""
    if not isinstance(value, list) or not value or len(value) > KEPT_MAX_POINTS:
        return None
    asked = {float(b) for b in budgets}
    if len(value) != len(budgets) * runs:   # review R895-5: only a complete set was ever kept
        return None
    out = []
    for p in value:
        if not isinstance(p, dict) or not {"budget", "clicks"} <= set(p) <= {"budget", "clicks", "cpc"}:
            return None
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in p.values()):
            return None
        if float(p["budget"]) not in asked or not 0 <= p["clicks"] <= POINT_CLICKS_MAX:
            return None
        if "cpc" in p and not 0 < p["cpc"] <= _push.CPC_BID_MAX:
            return None
        out.append(dict(p))
    if len({p["budget"] for p in out}) < 3 or not any(p["clicks"] > 0 for p in out):
        return None
    return out


def kept_answer(kind, key, log=None, texts=None, budgets=None, runs=None):
    """Round 895: today's kept answer for this key from the host's shared keep, or None."""
    read = _kept_door(KEPT_READ, "_lms_kept_read")
    if read is None or kind not in KEPT_KINDS:
        return None
    down = _KEPT_DOWN["at"]
    if down is not None and time.monotonic() - down < KEPT_PAUSE:
        return None
    try:
        rec = read(kind, kept_digest(kind, key))
    except Exception as exc:  # noqa: BLE001 - an unread keep is a miss, never an error
        _KEPT_DOWN["at"] = time.monotonic()
        if log is not None:
            log.warning("lms kept answer read failed: %s", type(exc).__name__)
        return None
    if not isinstance(rec, dict) or rec.get("day") != today_pacific().isoformat():
        return None
    try:
        if kind == "v":
            return _kept_volumes(rec.get("value"), list(texts or ()))
        return _kept_points(rec.get("value"), list(budgets or ()), int(runs or 0))
    except Exception:  # noqa: BLE001 - an odd record is a miss
        return None


def _kept_start(fn):
    threading.Thread(target=fn, daemon=True, name="lms-kept-answer").start()


def keep_answer(kind, key, value, log=None, texts=None, budgets=None, runs=None) -> None:
    """Round 895: keep a whole answer in the host's shared keep, in the background. Never raises."""
    write = _kept_door(KEPT_WRITE, "_lms_kept_write")
    if write is None or kind not in KEPT_KINDS:
        return
    try:
        if kind == "v":
            clean = _volumes_to_kept(value, list(texts or ()))
            if clean is not None and _kept_volumes(clean, list(texts or ())) != value:
                clean = None   # kept only when it reads back exactly as it was
        else:
            clean = _kept_points(value, list(budgets or ()), int(runs or 0))
    except Exception:  # noqa: BLE001
        clean = None
    if clean is None:
        return
    rec = {"day": today_pacific().isoformat(), "value": clean}
    if len(json.dumps(rec, separators=(",", ":"))) > KEPT_MAX_BYTES:
        return
    digest = kept_digest(kind, key)

    def run():
        try:
            write(kind, digest, rec)
        except Exception as exc:  # noqa: BLE001 - a failed keep costs only a later read
            if log is not None:
                log.warning("lms kept answer write failed: %s", type(exc).__name__)
    try:
        _kept_start(run)
    except Exception as exc:  # noqa: BLE001
        if log is not None:
            log.warning("lms kept answer start failed: %s", type(exc).__name__)


# Round 993, review N1 option (a): the portal runs 2 workers, and round 895 shares only whole answers. A Save
# that lands on the other worker must still find what Get estimate left: a failed read (the volumes not
# available, a failed forecast) and a partial forecast, each kept as long as this process keeps it
# (VOLUME_FAIL_TTL). They go through the same keep under their own digests ("vx", "fx", "fs"), so they can
# never be read as a whole answer, and the record holds a wall clock time, short reason codes or budget and
# click figures only. They are written in the background on every failure, and read only inside held_only()
# (Save), so Get estimate and print still ask Google exactly as before.
KEPT_NOTES = {"vx": "v", "fx": "f", "fs": "f"}   # note kind -> the keep's door kind (the host's id rule)
KEPT_NOTE_SKEW = 60   # seconds a note's time may run ahead of this clock (two workers' clocks)
_wall = time.time


def _note_why(value):
    if not isinstance(value, list) or len(value) > WHY_MAX:
        return None
    if not all(isinstance(r, str) and _WHY_OK.fullmatch(r) for r in value):
        return None
    return list(value)


def _note_points(value, budgets, runs):
    """A partial forecast as fill_forecast uses one ("enough": three budgets, some clicks), or None."""
    if not isinstance(value, list) or not value or len(value) > min(KEPT_MAX_POINTS, len(budgets) * runs):
        return None
    asked = {float(b) for b in budgets}
    out = []
    for p in value:
        if not isinstance(p, dict) or not {"budget", "clicks"} <= set(p) <= {"budget", "clicks", "cpc"}:
            return None
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in p.values()):
            return None
        if float(p["budget"]) not in asked or not 0 <= p["clicks"] <= POINT_CLICKS_MAX:
            return None
        if "cpc" in p and not 0 < p["cpc"] <= _push.CPC_BID_MAX:
            return None
        out.append(dict(p))
    if len({p["budget"] for p in out}) < 3 or not any(p["clicks"] > 0 for p in out):
        return None
    return out


def _note_clean(kind, value, budgets=None, runs=None):
    if kind == "fs":
        return _note_points(value, list(budgets or ()), int(runs or 0))
    return _note_why(value)


def kept_note(kind, key, log=None, budgets=None, runs=None):
    """Round 993 (N1 a): another worker's failure reasons ("vx", "fx") or partial forecast ("fs") for this
    key, still inside VOLUME_FAIL_TTL, or None. Only ever asked inside held_only()."""
    door = KEPT_NOTES.get(kind)
    read = _kept_door(KEPT_READ, "_lms_kept_read")
    if read is None or door is None:
        return None
    down = _KEPT_DOWN["at"]
    if down is not None and time.monotonic() - down < KEPT_PAUSE:
        return None
    try:
        rec = read(door, kept_digest(kind, key))
    except Exception as exc:  # noqa: BLE001 - an unread keep is a miss
        _KEPT_DOWN["at"] = time.monotonic()
        if log is not None:
            log.warning("lms kept answer read failed: %s", type(exc).__name__)
        return None
    if not isinstance(rec, dict) or rec.get("day") != today_pacific().isoformat():
        return None
    try:
        v = rec.get("value")
        if not isinstance(v, dict) or set(v) != {"at", "data"}:
            return None
        at = v["at"]
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
            return None
        age = _wall() - at
        if not -KEPT_NOTE_SKEW <= age < VOLUME_FAIL_TTL:
            return None
        if v["data"] is None:
            return None   # cleared by a later real answer
        return _note_clean(kind, v["data"], budgets, runs)
    except Exception:  # noqa: BLE001 - an odd record is a miss
        return None


def keep_note(kind, key, data, log=None, budgets=None, runs=None) -> None:
    """Round 993 (N1 a): share a failure's reasons or a partial forecast, in the background. Never raises.
    data None writes the clear marker: a later real answer on any worker ends an older note, even when that
    answer itself cannot be kept whole (review B993-1: a row Google added, or a failed keep write)."""
    door = KEPT_NOTES.get(kind)
    write = _kept_door(KEPT_WRITE, "_lms_kept_write")
    if write is None or door is None:
        return
    if data is None:
        clean = None   # review B993-1 (round 993): a real answer clears the note; kept_note reads it as a miss
    else:
        try:
            clean = _note_clean(kind, data, budgets, runs)
        except Exception:  # noqa: BLE001
            clean = None
        if clean is None:
            return
    rec = {"day": today_pacific().isoformat(), "value": {"at": round(_wall(), 3), "data": clean}}
    if len(json.dumps(rec, separators=(",", ":"))) > KEPT_MAX_BYTES:
        return
    digest = kept_digest(kind, key)

    def run():
        try:
            write(door, digest, rec)
        except Exception as exc:  # noqa: BLE001
            if log is not None:
                log.warning("lms kept answer write failed: %s", type(exc).__name__)
    try:
        _kept_start(run)
    except Exception as exc:  # noqa: BLE001
        if log is not None:
            log.warning("lms kept answer start failed: %s", type(exc).__name__)


def _held_on() -> bool:
    return getattr(_HELD, "on", None) is not None


def parse_volumes(results) -> dict:
    """Google's historical metrics rows to the package's keyword_volumes shape:
    {text: {monthly_searches, competition, bid_low, bid_high}}, keyed by the
    lowercase text. A row that cannot be read is left out, never guessed."""
    out = {}
    for r in results if isinstance(results, list) else []:
        if not isinstance(r, dict) or not isinstance(r.get("text"), str):
            continue
        m = r.get("keywordMetrics") if isinstance(r.get("keywordMetrics"), dict) else {}
        try:
            searches = int(str(m.get("avgMonthlySearches", 0) or 0))
        except ValueError:
            continue
        if searches < 0 or searches > VOLUME_MAX_SEARCHES:
            continue
        out[" ".join(r["text"].split()).lower()] = {
            "monthly_searches": searches,
            "competition": COMPETITION.get(str(m.get("competition") or "").upper()),
            "bid_low": _micros(m.get("lowTopOfPageBidMicros")),
            "bid_high": _micros(m.get("highTopOfPageBidMicros")),
        }
    return out


def fill_volumes(pkg, fetch=None, log=None, include_added=False, retry=False, why=None) -> str:
    """Fill pkg["keyword_volumes"] for a library category from Keyword Planner.
    Returns a note for the screen ("" when filled or not needed).
    Round 613 (R609-10): `include_added` keeps the keywords added for this
    estimate in the market rate, for a forecast Keyword Planner made with them.
    Round 788 (decisions Nov 14 item 1): given a list `why`, a failed read adds its
    short reason (failure_reason's, never a message's words) for the staff page."""
    fetch = fetch if fetch is not None else VOLUME_FETCH
    if pkg.get("keyword_volumes"):
        return ""   # the sample keeps its own
    added = set() if include_added else {_push.parse_keyword(k)[0].lower() for k in pkg.get("custom_keywords") or []}
    # Review R608-8: keywords added for one estimate are not in the forecast, so they stay out of the market rate.
    texts = [t for t in keyword_texts(pkg.get("category")) if t.lower() not in added]
    if not texts:
        return ""
    ids = area_geo_ids(pkg.get("geo"))
    if not ids:
        return VOLUMES_NO_AREA
    if len(ids) > VOLUME_MAX_IDS:
        return VOLUMES_TOO_MANY
    if fetch is None:
        return VOLUMES_OFF
    try:
        lang = _push._language_id((pkg.get("estimate") or {}).get("language") or "English")  # noqa: SLF001
    except ValueError:
        lang = 1000
    key = (tuple(t.lower() for t in texts), tuple(ids), lang, today_pacific().isoformat())
    now = time.monotonic()
    with _VOL_LOCK:
        vols = _VOL_CACHE.get(key)
        failed_at = _VOL_FAILED.get(key)
    if vols is None:
        vols = kept_answer("v", key, log, texts=texts)   # round 895: another worker's answer of today, checked
        if vols is not None:
            with _VOL_LOCK:
                if len(_VOL_CACHE) >= VOLUME_CACHE_MAX:
                    _VOL_CACHE.pop(next(iter(_VOL_CACHE)))
                _VOL_CACHE[key] = vols
                _VOL_FAILED.pop(key, None)
                _FAIL_WHY.pop(("v", key), None)
    if vols is None:
        if failed_at is not None and now - failed_at < VOLUME_FAIL_TTL and not (retry and _retry_due(failed_at, now)):
            _add_why(why, ("v", key))
            return VOLUMES_FAILED   # review R608-3: a failure is not paid for again on print and save
        if _held_on():   # round 993 (N1 a): another worker's failure, as Get estimate left it
            noted = kept_note("vx", key, log)
            if noted is not None:
                if isinstance(why, list):
                    why.extend(r for r in noted if r not in why)
                return VOLUMES_FAILED
        if _held_miss():   # round 993: Save never asks Google
            return VOLUMES_NOT_HELD
        reason = REASON_NO_ROWS
        raw = None
        try:
            raw = fetch(texts, ids, lang)
            vols = parse_volumes(raw)
        except Exception as exc:  # noqa: BLE001 - a failed read is a note, never an error page
            reason = failure_reason(exc)
            if log is not None:
                log.warning("lms keyword volumes failed: %s", reason)   # round 718
            vols = {}
        else:
            # Round 992 (decisions Nov 29 item 4): counts only, never a keyword. A log that cannot
            # take the line never turns a real answer into a failure.
            try:
                if log is not None and callable(getattr(log, "info", None)):
                    log.info("lms keyword volumes read: %s", volume_counts(raw, vols, ids))
            except Exception:  # noqa: BLE001
                pass
        with _VOL_LOCK:
            if vols:   # review R608-2: only a real answer is kept for the day
                if len(_VOL_CACHE) >= VOLUME_CACHE_MAX:
                    _VOL_CACHE.pop(next(iter(_VOL_CACHE)))
                _VOL_CACHE[key] = vols
                _VOL_FAILED.pop(key, None)
                _FAIL_WHY.pop(("v", key), None)
            else:
                if len(_VOL_FAILED) >= VOLUME_CACHE_MAX:
                    _VOL_FAILED.pop(next(iter(_VOL_FAILED)))
                _VOL_FAILED[key] = now
                _keep_why(("v", key), [reason])
        if not vols:
            with _VOL_LOCK:
                shared = list(_FAIL_WHY.get(("v", key)) or [])
            keep_note("vx", key, shared, log)   # round 993 (N1 a): Save on the other worker finds it
            _add_why(why, ("v", key))
            return VOLUMES_FAILED
        keep_answer("v", key, vols, log, texts=texts)   # round 895: a real answer is shared for the day
        keep_note("vx", key, None, log)   # review B993-1: and it ends another worker's failure note
    pkg["keyword_volumes"] = {k: dict(v) for k, v in vols.items()}
    pkg["keyword_volumes_source"] = f"Google Ads Keyword Planner, {today_pacific().isoformat()}"
    return ""


# ------------------------------------------------------------------ held answers only (round 993)
# Circles audit Nov 28, Ready 10 ("save without fill_google on a miss", lms_host.py save route): Save
# re-ran fill_google, and on a cache miss (another worker with no shared keep, a partial answer past its
# few minutes, a new Pacific day) it asked Keyword Planner again, up to the split's 90 s, while the
# person waited on Save, and the saved numbers could differ from the screen they had just read. Inside
# held_only() a read that is not already held (this process's day cache, the shared keep, a partial
# answer still kept, a remembered failure) is never sent: the read returns at once and the block is
# marked missed, and Save refuses with SAVE_NOT_HELD instead of waiting. Get estimate and print are
# unchanged.
SAVE_NOT_HELD = ("Google's figures for this form are no longer held, so they were not asked for again. "
                 "Press Get estimate, then Save")
VOLUMES_NOT_HELD = "Keyword volumes for this form are no longer held."
FORECAST_NOT_HELD = "The forecast for this form is no longer held."
_HELD = threading.local()


class held_only:
    """Round 993: `with held_only() as h:` ... `h.missed` is True when a read was not held."""

    def __enter__(self):
        self._prev = getattr(_HELD, "on", None)
        _HELD.on = self
        self.missed = False
        return self

    def __exit__(self, *exc):
        _HELD.on = self._prev
        return False


def _held_miss() -> bool:
    """Round 993: True (and the block marked missed) when only held answers may be used."""
    h = getattr(_HELD, "on", None)
    if h is None:
        return False
    h.missed = True
    return True


# ------------------------------------------------------------------ ZIP areas without searches (round 992)
# Decisions Nov 29 2026 (Jefe: "make sure the next ship fixes the errors"; live test that evening on
# Dentists - General around 75201): Keyword Planner answered the ZIP areas with keyword rows but no
# searches and no bids, so a ZIP radius over 20 ZIPs gave no plans (item 1), 3 and 12 ZIP lists gave
# no zones, limits or recommendation (item 2), the print said "0 monthly searches" (item 3) and no
# staff reason was shown because nothing had failed (item 5). Every volumes read now logs its counts
# (item 4). The parser keeps every row Google sends with a text (a row without searches reads as 0),
# so the empty answers are Google's own: it gives no ZIP level search figures for these keywords.
REASON_NO_SEARCHES = "no searches in the answer"
VOLUMES_EMPTY = ("Google Ads gave no searches for this area's locations, so the default market rate is used and "
                 "zones, limits and the recommended plan are not available.")
VOLUMES_COUNTY = ("Google Ads gave no searches for this area's ZIP codes, so the searches, the market rate, zones, "
                  "limits and the recommended plan use {county}.")
STAFF_EVEN = "Shared evenly per location: Google gave no ZIP level searches."
COUNTY_MAX = 20   # counties read for one area (lms_google asks them 10 per request, as round 844)


def volume_counts(raw, vols, ids) -> str:
    """Round 992: one volumes read as counts only: locations asked, rows Google returned, rows
    kept by parse_volumes, rows with searches, rows with a bid. Never a keyword's text."""
    rows = len(raw) if isinstance(raw, list) else 0
    vals = [v for v in (vols or {}).values() if isinstance(v, dict)]
    with_s = sum(1 for v in vals if isinstance(v.get("monthly_searches"), int) and v["monthly_searches"] > 0)
    with_b = sum(1 for v in vals if v.get("bid_high") or v.get("bid_low"))
    return (f"locations {len(ids)}, rows {rows}, kept {len(vals)}, with searches {with_s}, "
            f"with a bid {with_b}")


def volumes_usable(vols) -> bool:
    """Round 992: True when at least one keyword has monthly searches above 0."""
    return any(isinstance(v, dict) and isinstance(v.get("monthly_searches"), int)
               and not isinstance(v.get("monthly_searches"), bool) and v["monthly_searches"] > 0
               for v in (vols or {}).values()) if isinstance(vols, dict) else False


_ZIP_OF = {"key": None, "map": None}


def _zips_of_ids(ids, log=None) -> list:
    """Round 992: the ZIP codes among the area's Google ids (the postal file read backwards), in
    area order; [] for an area with no postal code ids (a city, county or state)."""
    table = load_postal(log)
    if not table:
        return []
    with _VOL_LOCK:
        if _ZIP_OF["key"] is not table:
            _ZIP_OF.update(key=table, map={str(v): k for k, v in table.items()})
        back = _ZIP_OF["map"]
    return [back[i] for i in ids if i in back]


def area_counties(ids, log=None) -> list:
    """Round 992 (decisions Nov 29 item 2): [(Google id, "Dallas County, Texas")] for the counties
    that hold the area's ZIP codes: county and state from data/zip's reference file, the Google id
    from the places file. At most COUNTY_MAX, in order of how many of the area's ZIPs each holds.
    [] when the area has no ZIP codes or a file is missing (then nothing else is read)."""
    zips = _zips_of_ids(ids, log)
    if not zips or _ziplocal is None:
        return []
    try:
        ref = _ziplocal.load()
    except Exception as exc:  # noqa: BLE001 - a missing file means no county read
        if log is not None:
            log.warning("lms county read skipped: %s", type(exc).__name__)
        return []
    rows, _why = load_places(log)
    if not rows:
        return []
    counts = {}
    for z in zips:
        rec = (ref.get("by_zip") or {}).get(z)
        if rec and rec.get("state") and rec.get("county"):
            k = (rec["state"].strip().lower(), rec["county"].strip().lower())
            counts[k] = counts.get(k, 0) + 1
    if not counts:
        return []
    index = {}
    for r in rows:
        if r.get("type") == "County":
            index.setdefault((str(r.get("state") or "").strip().lower(), str(r.get("name") or "").strip().lower()), r)
    out = []
    for k, _n in sorted(counts.items(), key=lambda kv: -kv[1]):
        r = index.get(k)
        if r is not None and re.fullmatch(r"[1-9]\d{0,11}", str(r.get("criteria_id"))):
            out.append((str(r["criteria_id"]), f"{r['name']}, {r['state']}"))
        if len(out) >= COUNTY_MAX:
            break
    return out


def county_text(names) -> str:
    """Round 992: "Dallas County, Texas" or "Dallas County, Texas and Collin County, Texas"."""
    names = [str(n) for n in names]
    if len(names) <= 1:
        return "".join(names)
    if len(names) <= 3:
        return ", ".join(names[:-1]) + " and " + names[-1]
    return f"{len(names)} counties ({', '.join(names[:3])} and {len(names) - 3} more)"


def fill_area_volumes(pkg, log=None, include_added=False, retry=False, why=None) -> str:
    """Round 992: fill_volumes, then for a ZIP area whose answer has no searches, one read for the
    counties that hold its ZIP codes (decisions Nov 29 item 2). The county's searches and bids give
    the market rate, zones, limits and the recommended plan; pkg["keyword_volumes_area"] names the
    county so the screen and the print never call them the ZIP area's. An answer with no searches
    adds REASON_NO_SEARCHES for the staff line (item 5)."""
    pkg.pop("keyword_volumes_area", None)
    pkg.pop("keyword_volumes_empty", None)
    w = []
    note = fill_volumes(pkg, log=log, include_added=include_added, retry=retry, why=w)
    if isinstance(why, list):
        why.extend(r for r in w if r not in why)
    vols = pkg.get("keyword_volumes")
    # Review B992-1: Google answering with no rows at all is the same as rows with no searches, not a failure.
    empty = note == VOLUMES_FAILED and bool(w) and all(r == REASON_NO_ROWS for r in w)
    if not empty and (note or not vols or volumes_usable(vols)
                      or not str(pkg.get("keyword_volumes_source") or "").startswith("Google")):
        return note
    if not empty and isinstance(why, list) and REASON_NO_SEARCHES not in why:
        why.append(REASON_NO_SEARCHES)
    if empty:   # read, and nothing in it: printed as not available, never as not read or 0
        pkg["keyword_volumes"] = {}
        pkg["keyword_volumes_empty"] = True
    counties = area_counties(area_geo_ids(pkg.get("geo")), log)
    if counties:
        tmp = {"category": pkg.get("category"), "custom_keywords": pkg.get("custom_keywords"),
               "estimate": pkg.get("estimate"), "geo": {"location_ids": [c for c, _ in counties]}}
        fill_volumes(tmp, log=log, include_added=include_added, retry=retry, why=why)
        got = tmp.get("keyword_volumes")
        if got and volumes_usable(got):
            label = county_text([n for _, n in counties])
            pkg["keyword_volumes"] = {k: dict(v) for k, v in got.items()}
            pkg["keyword_volumes_area"] = label[:200]
            pkg.pop("keyword_volumes_empty", None)
            return VOLUMES_COUNTY.format(county=label)
    return VOLUMES_EMPTY


# ------------------------------------------------------------------ forecast (round 609)
# Decisions Oct 28 2026 item 7b: Keyword Planner forecast metrics, read only,
# through the same host connection as the volumes, replace pasting the points
# for a library category. The paste box stays as the fallback and as a choice
# ("Forecast from"). The package gets plain points ({budget, clicks, cpc}) and
# fits the same curves as before. Never on page load or on opening a saved
# version (that reuses the version's saved points): only Get estimate, print
# and save, cached per request and Pacific day; any failure is a plain note
# and the pasted points are used.

FORECAST_FETCH = None   # fn(spec) -> {"clicks", "cost_micros"} for one budget; register() sets the real one, tests a fake
FORECAST_SOURCES = (("google", "Google Ads Keyword Planner"), ("pasted", "The points pasted below"))
FORECAST_RUNS = 2          # mission: run each budget twice and keep both points
FORECAST_WORKERS = 2       # review R609-2: at most this many reads at once, across every request
_FC_SEM = threading.BoundedSemaphore(FORECAST_WORKERS)
# Review B861-1: a split area's reads (up to 100) take one slot of their own first, so they hold at
# most one of the FORECAST_WORKERS slots and an estimate of 20 locations or fewer always finds one.
_FC_SPLIT_SEM = threading.BoundedSemaphore(1)
FORECAST_DEADLINE = 30     # seconds for the whole set; late answers are dropped
FORECAST_DAYS = 30         # the forecast period Google is asked for, starting tomorrow
DAYS_PER_MONTH = 30.4      # the push's own monthly to daily rule
FORECAST_LADDER = (2500, 5000, 10000)
FORECAST_MAX_BUDGETS = 10
FORECAST_MAX_KEYWORDS = 2000
FORECAST_MAX_NEGATIVES = 5000
_FC_CACHE = {}
_FC_FAILED = {}
_FC_SHORT = {}   # review R609-1: a partial answer, kept only as long as a failure
# Round 716 (decisions Nov 8 item 2.1): each note says only what went wrong.
# What the screen did about it is added by forecast_note(): "the points pasted
# below are used" only when staff pasted this category's own points, otherwise
# "there are no plans yet" (never another category's runs, never "pasted" for
# points nobody pasted).
FORECAST_NO_AREA = ("The forecast needs the area's Google location ids (a city radius from the city file, or ZIP "
                    "codes with their ids).")
FORECAST_FAILED = "The forecast could not be read from Google Ads."
FORECAST_OFF = "The forecast is not connected here."
FORECAST_TOO_MANY = ("This area has more than 200 Google locations, too many for one forecast. A smaller radius works.")
FORECAST_THIN = ("Google Ads answered for fewer than three budgets, too few to fit a curve.")
# Round 860 (Jefe, Nov 18: "when i do zip radius then i get the too many request but if i do the
# same zip code while selecting Places and zip list in the area then it works"): the forecast's
# 400 TOO_MANY is the location list. A ZIP radius sends every ZIP inside it (22 at 3 miles, 134 at
# 20). Tested live Nov 18 on Dentists - General with Places and ZIP lists (Dallas ZIPs from 75201):
# 10, 11 and 20 ZIPs gave plans, 21 and 25 answered 400 TOO_MANY. Google's reference names no
# number; 20 is what it accepts (HANDOFF question 54).
# Round 861 (Jefe, Nov 18: "we can do 20 zips at a time until they do all the locations that they
# want", then "yea so your option 2"): an area of more than FORECAST_GEO_MAX locations is split into
# groups of up to FORECAST_GEO_MAX ids, in area order, and every group is forecast; nothing is
# sampled. Each group is asked at the budget times its share of the area's monthly searches (one
# keyword volumes read per group, cached for the day; the area is the sum of its groups), and the
# groups' clicks and cost are added up per budget. A group with no searches is not asked (its share
# of the budget would be 0). A budget with any group missing is dropped whole, never a partial sum.
# One run per budget (FORECAST_SPLIT_RUNS) keeps the request count down, and the deadline grows by
# FORECAST_SPLIT_STEP seconds per request past FORECAST_SPLIT_FREE, up to FORECAST_SPLIT_DEADLINE_MAX.
FORECAST_GEO_MAX = 20
FORECAST_SPLIT_RUNS = 1
FORECAST_SPLIT_FREE = 14
FORECAST_SPLIT_STEP = 3
FORECAST_SPLIT_DEADLINE_MAX = 90
FORECAST_SAMPLE_FAILED = ("This area has more Google locations than one forecast takes, and the keyword volumes needed "
                          "to share the budget across its groups of locations could not be read.")
FORECAST_NO_KEYWORDS = ("The forecast needs at least one keyword Google accepts (80 characters and 10 words at most).")
BOTH_NO_AREA = ("Keyword volumes and the forecast need the area's Google location ids (a city radius from the city "
                "file, or ZIP codes with their ids), so the default market rate is used.")
NOTE_PASTED = "The points pasted below are used."
NOTE_NO_PLANS = "So there are no plans yet."


def forecast_budgets(pkg) -> list:
    """The monthly budgets Google is asked about: the estimate's tiers, the
    usual ladder and the Conservative cap's quarters (Matchcraft's default
    tiers and the clicks at its cap), at most FORECAST_MAX_BUDGETS."""
    try:
        cap = float(pkg.get("max_budget_cap") or 55000)
    except (TypeError, ValueError):
        cap = 55000.0
    if not math.isfinite(cap) or not TIER_MIN <= cap <= TIER_MAX:
        cap = 55000.0
    want = [float(t) for t in pkg.get("tiers") or [] if isinstance(t, (int, float)) and TIER_MIN <= t <= TIER_MAX]
    want += [float(b) for b in FORECAST_LADDER] + [cap * q for q in (0.25, 0.5, 0.75, 1.0)]
    out = sorted({round(b, 2) for b in want})
    if len(out) > FORECAST_MAX_BUDGETS:   # keep the tiers and the cap, thin the ladder
        keep = {round(float(t), 2) for t in want[:3]} | {round(cap, 2)}
        rest = [b for b in out if b not in keep]
        while len(keep) + len(rest) > FORECAST_MAX_BUDGETS and rest:
            rest.pop(len(rest) // 2)
        out = sorted(keep | set(rest))
    return out


def forecast_period(today=None):
    """(start, end) as dates: FORECAST_DAYS days starting tomorrow (Google
    forecasts only future dates)."""
    start = (today or today_pacific()) + datetime.timedelta(days=1)
    return start, start + datetime.timedelta(days=FORECAST_DAYS - 1)


def _period_text(start, end) -> str:
    def day(d):
        return f"{d.strftime('%B')} {d.day}"
    return f"{day(start)} to {day(end)}, {end.year}" if start.year == end.year else \
        f"{day(start)}, {start.year} to {day(end)}, {end.year}"


def _plannable(text) -> bool:
    """Review R609-6: Google refuses the whole forecast for one keyword over 80
    characters or 10 words, so such a keyword is left out of the forecast."""
    return len(text) <= 80 and len(text.split()) <= 10


def forecast_spec(pkg, ids, lang, start, end) -> dict:
    """The plain request for one category's forecast, without the budget: the
    keywords with their match types exactly as the push sends them, the
    category's and the estimate's negatives, the area's Google ids and the
    language. A host fetch turns it into its own call; nothing here is Google
    specific beyond the names."""
    seen, kws = set(), []
    for p in (pkg.get("category") or {}).get("positives") or []:
        text, mt = _push.parse_keyword(p)
        k = (text.lower(), mt)
        if text and _plannable(text) and k not in seen:
            seen.add(k)
            kws.append({"text": text, "match_type": mt})
    seen, negs = set(), []
    for p in list((pkg.get("category") or {}).get("negatives") or []) + list(pkg.get("estimate_negatives") or []):
        text, mt = _push.parse_negative(p)
        k = (text.lower(), mt)
        if text and _plannable(text) and k not in seen:
            seen.add(k)
            negs.append({"text": text, "match_type": mt})
    return {"keywords": kws[:FORECAST_MAX_KEYWORDS], "negatives": negs[:FORECAST_MAX_NEGATIVES],
            "geo_ids": list(ids), "language_id": lang, "network": "GOOGLE_SEARCH",
            "start": start.isoformat(), "end": end.isoformat()}


def _area_searches(pkg, ids, log=None, retry=False, why=None):
    """Round 860: the area's monthly searches for the category's keywords (the forecast's own,
    added keywords left out), through fill_volumes on a throwaway package so the same day cache
    and failure memory apply. None when the volumes could not be read."""
    tmp = {"category": pkg.get("category"), "custom_keywords": pkg.get("custom_keywords"),
           "estimate": pkg.get("estimate"), "geo": {"location_ids": list(ids)}}
    # review B861-2 (Codex C860-1): the forecast asks the added keywords too, so their searches count here
    fill_volumes(tmp, log=log, include_added=True, retry=retry, why=why)   # the staff reason and a retry go through
    vols = tmp.get("keyword_volumes")
    if not vols:
        return None
    total = 0
    for v in vols.values():
        n = v.get("monthly_searches") if isinstance(v, dict) else None
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            total += n
    return total


def forecast_groups(pkg, ids, log=None, retry=False, why=None):
    """Round 861: [(group ids, share of the area's searches)] for an area of more than
    FORECAST_GEO_MAX locations: every group of up to FORECAST_GEO_MAX ids in area order, groups
    with no searches left out, the shares adding to 1. None when a group's volumes cannot be read
    (then no forecast is asked). Round 992: when every read answered but the area has no searches,
    see forecast_groups_even."""
    got = forecast_groups_even(pkg, ids, log, retry, why)
    return None if got is None or got[1] else got[0]


def forecast_groups_even(pkg, ids, log=None, retry=False, why=None):
    """Round 992 (decisions Nov 29 item 1): (groups, even). As forecast_groups, but when every group's
    read answered and the area has no searches (Google gives no ZIP level searches), each group's
    share is its number of locations (even per location) instead of stopping; even is then True.
    Still never a sample or a scale. None when a read failed (its staff reason and retry stand)."""
    groups = [list(ids[i:i + FORECAST_GEO_MAX]) for i in range(0, len(ids), FORECAST_GEO_MAX)]
    counts = []
    for g in groups:
        w = []
        n = _area_searches(pkg, g, log, retry, w)
        if n is None and w and all(r == REASON_NO_ROWS for r in w):
            n = 0   # Google answered with no rows: the same as no searches
        if n is None:
            if isinstance(why, list):
                why.extend(r for r in w if r not in why)   # the staff reason and the retry
            return None
        counts.append(n)
    total = sum(counts)
    if total <= 0:
        return [(g, len(g) / len(ids)) for g in groups], True
    return [(g, n / total) for g, n in zip(groups, counts) if n > 0], False


def split_deadline(requests) -> int:
    """Round 861: seconds for a split area's whole set of reads."""
    extra = max(0, int(requests) - FORECAST_SPLIT_FREE) * FORECAST_SPLIT_STEP
    return min(FORECAST_SPLIT_DEADLINE_MAX, FORECAST_DEADLINE + extra)


def _share_micros(micros, share) -> int:
    """Round 861: a group's part of a daily budget, whole cents and at least one cent."""
    return max(10_000, int(round(int(micros) * share / 10_000)) * 10_000)


def _sum_answers(answers):
    """Round 861: the groups' answers for one budget added up, or None when any is unreadable."""
    clicks, cost, cost_ok = 0.0, 0, True
    for a in answers:
        if not isinstance(a, dict):
            return None
        try:
            c = float(a.get("clicks"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(c) or c < 0:
            return None
        clicks += c
        try:
            cost += int(str(a.get("cost_micros")))
        except (TypeError, ValueError, OverflowError):
            cost_ok = False
    out = {"clicks": clicks}
    if cost_ok:
        out["cost_micros"] = str(cost)
    return out


def _one_point(budget, answer):
    """One forecast answer to a package point, or None. Clicks over the
    FORECAST_DAYS period are scaled to a 30.4 day month, the same month the
    daily budget was cut from."""
    if not isinstance(answer, dict):
        return None
    try:
        clicks = float(answer.get("clicks"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(clicks) or clicks < 0:
        return None
    clicks = round(clicks * DAYS_PER_MONTH / FORECAST_DAYS, 2)
    if clicks > POINT_CLICKS_MAX:
        return None
    pt = {"budget": int(budget) if float(budget).is_integer() else budget, "clicks": clicks}
    try:
        cost = int(str(answer.get("cost_micros"))) / 1_000_000 * DAYS_PER_MONTH / FORECAST_DAYS
        if clicks > 0 and 0 < cost:
            cpc = round(cost / clicks, 2)
            if 0 < cpc <= _push.CPC_BID_MAX:
                pt["cpc"] = cpc
    except (TypeError, ValueError, OverflowError):
        pass
    return pt


def fill_forecast(pkg, fetch=None, log=None, retry=False, why=None) -> str:
    """Replace pkg["forecast_points"] with Keyword Planner's forecast for a
    library category. Returns a note for the screen ("" when filled).
    Round 788: given a list `why`, a failed read adds its short reasons."""
    fetch = fetch if fetch is not None else FORECAST_FETCH
    ids = area_geo_ids(pkg.get("geo"))
    if not ids:
        return FORECAST_NO_AREA
    if len(ids) > VOLUME_MAX_IDS:
        return FORECAST_TOO_MANY
    if fetch is None:
        return FORECAST_OFF
    try:
        lang = _push._language_id((pkg.get("estimate") or {}).get("language") or "English")  # noqa: SLF001
    except ValueError:
        lang = 1000
    start, end = forecast_period()
    spec = forecast_spec(pkg, ids, lang, start, end)
    if not spec["keywords"]:
        return FORECAST_NO_KEYWORDS   # round 613 (R609-11): never silent
    groups, runs, deadline = None, FORECAST_RUNS, FORECAST_DEADLINE
    budgets = forecast_budgets(pkg)
    even = False
    if len(ids) > FORECAST_GEO_MAX:   # round 861: Google forecasts at most this many locations at once
        got = forecast_groups_even(pkg, ids, log, retry, why)   # round 992: even per location when no searches
        if not got or not got[0]:
            return FORECAST_SAMPLE_FAILED
        groups, even = got
        runs = FORECAST_SPLIT_RUNS
        deadline = split_deadline(len(budgets) * runs * len(groups))
        spec = dict(spec, groups=[g for g, _ in groups], shares=[round(sh, 6) for _, sh in groups])
    import hashlib
    key = hashlib.sha256(json.dumps([spec, budgets, runs], sort_keys=True).encode()).hexdigest()   # R609-5
    now = time.monotonic()
    with _VOL_LOCK:
        pts = _FC_CACHE.get(key)
        failed_at = _FC_FAILED.get(key)
        short = _FC_SHORT.get(key)
    if pts is None:
        # Round 895: another worker's complete set of today, checked; asked before a partial answer of this
        # process (review R895-6), so a complete set ends a partial one.
        pts = kept_answer("f", key, log, budgets=budgets, runs=runs)
        if pts is not None:
            with _VOL_LOCK:
                if len(_FC_CACHE) >= VOLUME_CACHE_MAX:
                    _FC_CACHE.pop(next(iter(_FC_CACHE)))
                _FC_CACHE[key] = pts
                _FC_FAILED.pop(key, None)
                _FC_SHORT.pop(key, None)
                _FAIL_WHY.pop(("f", key), None)
    if pts is None and short is not None and now - short[0] < VOLUME_FAIL_TTL:
        pts = short[1]
    if pts is None and _held_on():   # round 993 (N1 a, review N2): another worker's partial answer first
        pts = kept_note("fs", key, log, budgets=budgets, runs=runs)
    if pts is None:
        if failed_at is not None and now - failed_at < VOLUME_FAIL_TTL and not (retry and _retry_due(failed_at, now)):
            _add_why(why, ("f", key))
            return FORECAST_FAILED
        noted = kept_note("fx", key, log) if _held_on() else None   # round 993 (N1 a): another worker's failure
        if noted is not None:
            if isinstance(why, list):
                why.extend(r for r in noted if r not in why)
            return FORECAST_FAILED
        if _held_miss():   # round 993: Save never asks Google
            return FORECAST_NOT_HELD
        pts, kinds = _run_forecast(fetch, spec, budgets, runs=runs, deadline=deadline)
        if kinds and log is not None:
            log.warning("lms forecast failed: %s", ",".join(sorted(kinds)))
        enough = len({p["budget"] for p in pts}) >= 3 and any(p["clicks"] > 0 for p in pts)
        complete = enough and not kinds and len(pts) == len(budgets) * runs
        with _VOL_LOCK:
            if complete:   # review R609-1: only a full answer is kept for the day
                if len(_FC_CACHE) >= VOLUME_CACHE_MAX:
                    _FC_CACHE.pop(next(iter(_FC_CACHE)))
                _FC_CACHE[key] = pts
                _FC_FAILED.pop(key, None)
                _FC_SHORT.pop(key, None)
                _FAIL_WHY.pop(("f", key), None)
            elif enough:   # used now, and by print and save for a few minutes, then asked again
                if len(_FC_SHORT) >= VOLUME_CACHE_MAX:
                    _FC_SHORT.pop(next(iter(_FC_SHORT)))
                _FC_SHORT[key] = (now, pts)
            else:
                if len(_FC_FAILED) >= VOLUME_CACHE_MAX:
                    _FC_FAILED.pop(next(iter(_FC_FAILED)))
                _FC_FAILED[key] = now
                _keep_why(("f", key), sorted(kinds) or [REASON_THIN if pts else REASON_NO_FORECAST])
        if not enough:
            with _VOL_LOCK:
                shared = list(_FAIL_WHY.get(("f", key)) or [])
            keep_note("fx", key, shared, log)   # round 993 (N1 a): Save on the other worker finds it
            _add_why(why, ("f", key))
            return FORECAST_THIN if pts else FORECAST_FAILED
        keep_note("fx", key, None, log)   # review B993-1: an answer ends another worker's failure note
        if not complete:
            keep_note("fs", key, pts, log, budgets=budgets, runs=runs)   # round 993 (N1 a): the partial answer too
        else:
            keep_note("fs", key, None, log)   # and a complete set ends an older partial one
        if complete:
            keep_answer("f", key, pts, log, budgets=budgets, runs=runs)   # round 895: only a complete set is shared for the day
    pkg["forecast_points"] = [dict(p) for p in pts]
    pkg["forecast_points_source"] = f"Google Ads Keyword Planner, {today_pacific().isoformat()}"
    pkg.pop("forecast_scale", None)   # round 861: a split replaces round 860's scaled sample
    if groups:
        # a record for staff and tests, never said on the page (decision Nov 18 item 3); a silent group counts
        pkg["forecast_split"] = {"groups": -(-len(ids) // FORECAST_GEO_MAX), "of": len(ids)}
        if even:   # round 992: staff only (STAFF_EVEN), never on the client's print
            pkg["forecast_split"]["even"] = True
    else:
        pkg.pop("forecast_split", None)
    pkg["forecast_period"] = _period_text(start, end)
    pkg["forecast_month"] = NEXT_30
    if isinstance(pkg.get("geo"), dict):
        pkg["geo"].pop("forecast_proxy", None)   # the points now come from this area itself
    return ""


def daily_micros(monthly) -> int:
    """Monthly budget to a daily budget in micros, whole cents (Google refuses
    a budget that is not a multiple of 10,000 micros)."""
    return max(1, int(round(float(monthly) / DAYS_PER_MONTH * 100))) * 10_000


# Round 857 (live test Nov 18: every budget of the forecast answered the same 400 TOO_MANY, 20
# requests for one answer, while the volumes read was already short of quota): Google's refusal of
# the request itself, or of the sign in or access, is the same for every budget, so the first one
# stops the set and the reads not yet asked are never sent. A 429 (already tried three times by the
# host's fetch), a 5xx or a timeout can be one request's bad luck, so those do not stop the set.
# Review R857-2: a 400 that names the bidding strategy (the daily budget) can belong to one budget
# alone, such as one under Google's minimum, so it does not stop the set.
_STOPS_SET = re.compile(r"RuntimeError: (?:status 40[013]\b(?!.*(?:bidding_?[sS]trategy|[tT]arget_?[sS]pend)).*"
                        r"|no manager account|no access token|bad account id)")


class _NotAsked(Exception):
    """A forecast read left out because an earlier one was refused (round 857); never a reason."""


def _run_forecast(fetch, spec, budgets, runs=None, deadline=None):
    """Every budget `runs` times (FORECAST_RUNS by default), FORECAST_WORKERS at a time, inside
    `deadline` seconds (FORECAST_DEADLINE by default). Returns (points in budget order, failure kinds).
    Round 857: the first refusal that would be the same for every budget (`_STOPS_SET`)
    stops the set; the reads not yet asked are skipped and add no reason of their own.
    Round 861: a spec with "groups" and "shares" asks every group at the budget times its share
    and adds the groups' answers up; a budget with any group missing is dropped whole."""
    import concurrent.futures as cf
    runs = FORECAST_RUNS if runs is None else runs
    deadline = FORECAST_DEADLINE if deadline is None else deadline
    base = {k: v for k, v in spec.items() if k not in ("groups", "shares")}
    parts = list(zip(spec["groups"], spec["shares"])) if spec.get("groups") else None
    jobs = [(b, run) for b in budgets for run in range(runs)]
    pool = cf.ThreadPoolExecutor(max_workers=FORECAST_WORKERS)
    late = threading.Event()
    refused = threading.Event()

    def one(s):
        if parts is not None:
            with _FC_SPLIT_SEM:   # review B861-1: a split set never holds more than one slot
                return asked(s)
        return asked(s)

    def asked(s):
        with _FC_SEM:   # review R609-2: shared by every request, so Keyword Planner sees at most FORECAST_WORKERS at once
            if late.is_set():   # recheck note: past the deadline, nobody reads the answer, so do not ask
                raise TimeoutError("deadline")
            if refused.is_set():
                raise _NotAsked()
            try:
                return fetch(s)
            except Exception as exc:
                if _STOPS_SET.fullmatch(failure_reason(exc)):
                    refused.set()   # round 857: set here, so a read waiting for the semaphore sees it at once
                raise
    stop_at = time.monotonic() + deadline   # round 855: a host fetch may stop waiting reads by it
    futs = {}
    for b, run in jobs:
        micros = daily_micros(b)
        if parts is None:
            futs[pool.submit(one, dict(base, daily_budget_micros=micros, stop_at=stop_at))] = (b, run, None)
        else:
            for gi, (g, sh) in enumerate(parts):
                futs[pool.submit(one, dict(base, geo_ids=list(g), daily_budget_micros=_share_micros(micros, sh),
                                           stop_at=stop_at))] = (b, run, gi)
    got, kinds = {}, set()
    try:
        for fut in cf.as_completed(futs, timeout=deadline):
            try:
                ans = fut.result()
            except _NotAsked:
                continue   # round 857: never asked, so it says nothing about Google's answer
            except Exception as exc:  # noqa: BLE001 - a failed read is a note, never an error page
                kinds.add(failure_reason(exc))   # round 718: the reason, not only the type
                continue
            got[futs[fut]] = ans
    except cf.TimeoutError:
        kinds.add("Deadline")
    finally:
        late.set()
        pool.shutdown(wait=False, cancel_futures=True)
    out = []
    for b, run in jobs:
        if parts is None:
            ans = got.get((b, run, None))
        else:
            each = [got.get((b, run, gi)) for gi in range(len(parts))]
            ans = None if any(a is None for a in each) else _sum_answers(each)   # never a partial sum
        pt = _one_point(b, ans) if ans is not None else None
        if pt is not None:
            out.append(pt)
    return out, kinds


def same_form(inputs, saved) -> bool:
    """Review R609-4: the posted form is the saved version's form unchanged
    (the push choices aside), so print and save show the saved forecast."""
    form = saved.get("host_form") if isinstance(saved, dict) else None
    if not isinstance(form, dict):
        return False
    mine = form_of(inputs)
    keys = [k for k in FORM_KEYS if k not in PUSH_KEYS and not k.startswith("push_")] + ["tier1", "tier2", "tier3"]
    return all(str(mine.get(k, "")) == str(form.get(k, "")) for k in keys if k != "pts_src")


def same_source(inputs, saved) -> bool:
    """Review R724-1: the saved version used the same forecast source as the posted form, so
    its keyword volumes were read the same way (with the added keywords only for Keyword
    Planner points). A version saved before round 609 counts as pasted, as inputs_from_saved reads it."""
    form = saved.get("host_form") if isinstance(saved, dict) else None
    src = str((form or {}).get("pts_src") or "pasted") if isinstance(form, dict) else ""
    return bool(src) and src == ("pasted" if inputs.get("pts_src") == "pasted" else "google")


def keep_saved_volumes(pkg, saved) -> bool:
    """Round 730 (review C721-1): for print and save from an unchanged saved version, the
    saved keyword volumes as they were, kept even when they were not available (empty or
    missing), so the default market bid and the hidden zones stay. True when kept; False
    means read them (the package already has its own, other categories, or an unreadable value)."""
    if not isinstance(saved, dict) or pkg.get("keyword_volumes") or group_ids(saved) != group_ids(pkg):
        return False
    vols = saved.get("keyword_volumes")
    if saved.get("keyword_volumes_empty") is True and vols == {}:   # round 992: read, with nothing in it
        pkg["keyword_volumes_empty"] = True
    if isinstance(vols, dict) and vols:
        pkg["keyword_volumes"] = json.loads(json.dumps(vols))
        if isinstance(saved.get("keyword_volumes_area"), str):   # round 992: the county the volumes are for
            pkg["keyword_volumes_area"] = saved["keyword_volumes_area"][:200]
        return True
    return vols is None or vols == {}


def fill_google(pkg, inputs, chosen_lib, log=None, saved=None, retry=False, why=None) -> str:
    """Round 609: the volumes and, unless the rep chose the pasted points, the
    forecast, for a library category. One note for the screen. `saved` is the
    saved version the form came from (print and save): unchanged, its own
    Keyword Planner points are shown again instead of asking for today's."""
    if chosen_lib is None or inputs.get("pts_src") == "pasted":
        # Round 724 (review R721-O1): an unchanged saved version on pasted points keeps its own
        # keyword volumes for print and save too, as one on Keyword Planner points does (round 721).
        # Round 730 (review C721-1): saved volumes that were not available stay not available.
        if chosen_lib is not None and saved is not None and same_form(inputs, saved) and same_source(inputs, saved) \
                and keep_saved_volumes(pkg, saved):
            return ""
        return fill_area_volumes(pkg, log=log, why=why)   # round 992
    kept = False
    if saved is not None and same_form(inputs, saved):
        reuse_saved_forecast(pkg, saved)
        # Round 721 (review R720-2): print and save from an unchanged saved version keep its
        # own keyword volumes too, so the market bid, zones and limits match the saved screen.
        # Round 730 (review C721-1): volumes the saved version did not have are not read now either.
        kept = same_source(inputs, saved) and keep_saved_volumes(pkg, saved)   # review R724-1: read the same way
        if kept and str(pkg.get("forecast_points_source") or "").startswith("Google"):
            return ""
        if str(pkg.get("forecast_points_source") or "").startswith("Google"):
            return fill_area_volumes(pkg, log=log, include_added=True, why=why)   # round 992
    fc = fill_forecast(pkg, log=log, retry=retry, why=why)   # round 716: retry asks again for this key only
    # Round 613 (R609-10): Keyword Planner's forecast includes the keywords added
    # for this estimate, so the market rate does too; with the pasted points it does not.
    google = str(pkg.get("forecast_points_source") or "").startswith("Google")
    vol = "" if kept else fill_area_volumes(pkg, log=log, include_added=google, retry=retry, why=why)   # round 992
    if vol == VOLUMES_NO_AREA and fc == FORECAST_NO_AREA:
        return BOTH_NO_AREA
    return " ".join(x for x in (fc, vol) if x)


def several(pkg) -> bool:
    """Round 632: a package made of several categories (one ad group each when sent)."""
    g = ((pkg or {}).get("category") or {}).get("groups") if isinstance((pkg or {}).get("category"), dict) else None
    form = (pkg or {}).get("host_form")
    return ((isinstance(g, list) and len(g) > 1) or (pkg or {}).get("negatives_dropped") is not None
            or bool(isinstance(form, dict) and parse_ids(form.get("more"))))   # review R632-6: a version saved with several


def group_ids(pkg) -> list:
    """Round 632: the ids of a package's categories, in order ([] for one category)."""
    g = ((pkg or {}).get("category") or {}).get("groups") if isinstance((pkg or {}).get("category"), dict) else None
    return [str(x.get("id")) for x in g if isinstance(x, dict)] if isinstance(g, list) else []


def reuse_saved_forecast(pkg, saved) -> None:
    """Opening a saved version never calls Google: a version whose points came
    from Keyword Planner shows those points again."""
    if not isinstance(saved, dict) or not str(saved.get("forecast_points_source") or "").startswith("Google"):
        return
    if str((saved.get("category") or {}).get("id")) != str((pkg.get("category") or {}).get("id")):
        return   # review R609-9: never another category's points
    if group_ids(saved) != group_ids(pkg):
        return   # review R632-2: never one category's points for several, nor the other way
    pts = saved.get("forecast_points")
    if not isinstance(pts, list) or not pts:
        return
    try:
        clean = [{"budget": float(p["budget"]), "clicks": float(p["clicks"])} for p in pts[:MAX_POINTS]]
    except (TypeError, ValueError, KeyError):
        return
    if any(not (math.isfinite(p["budget"]) and math.isfinite(p["clicks"])) for p in clean):
        return
    pkg["forecast_points"] = clean
    pkg["forecast_points_source"] = str(saved["forecast_points_source"])[:80]
    pkg.pop("forecast_scale", None)   # round 861 (decision Nov 18 item 3): round 860's scale note is gone
    if isinstance(saved.get("forecast_split"), dict):   # round 861: a record only, never said on the page
        pkg["forecast_split"] = {k: saved["forecast_split"].get(k) for k in ("groups", "of")}
        if saved["forecast_split"].get("even") is True:   # round 992
            pkg["forecast_split"]["even"] = True
    else:
        pkg.pop("forecast_split", None)
    if isinstance(saved.get("forecast_period"), str):
        pkg["forecast_period"] = saved["forecast_period"][:80]
    if isinstance(pkg.get("geo"), dict):
        pkg["geo"].pop("forecast_proxy", None)


# ------------------------------------------------------------------ send checks (round 612)
# Decisions Oct 28 2026 item 7c: right before the one write, the account is
# read live and every check runs on that fresh answer. Not on the screen yet:
# the send round wires it to the approval popup. SEND_READS is the plug
# ({"accounts", "names", "lists"}); a failed read becomes None, which blocks.

SEND_READS = None
SEND_WRITE = None      # round 615: fn(customer_id, operations, validate_only) -> {state, names, messages}
SEND_READBACK = None   # round 615: fn(customer_id, result, names) -> {resource name: fields}
SEND_LOG_FACTORY = None   # tests pass a fake; the host's own document database otherwise
# Round 701 (decisions Nov 6 item 4): the send also obeys the host's master
# write switch and leaves one write log row per attempt. Both are plugs that
# register() takes from the host, so this file still imports nothing of the
# host's: the original app gives SEPT_WRITE_ENABLED (src.config) and
# its write_log (src.write.audit); an Entravision host plugs in its own.
WRITE_SWITCH = None       # round 701: fn() -> bool, the host's master switch; None means no real send
WRITE_SWITCH_NAME = "no master write switch is connected here"   # round 701: named in the refusal
WRITE_LOG = None          # round 701: fn(row dict), the host's write log; it never decides the send
WRITE_LOG_ACTION = "lms_estimate_push"


def _read_or_none(fn, *args, log=None, what=""):
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001 - a failed read is None, which blocks the send
        if log is not None:
            log.warning("lms send read failed (%s): %s", what, type(exc).__name__)
        return None


RESULTS_READ = None       # round 618: fn(customer_id, campaign, start, end) -> daily rows, read only; register() sets it
TIME_ZONE_READ = None     # round 619: fn(customer_id) -> the account's IANA time zone, read only; register() sets it
URL_FETCH = None          # round 616: fn(url) -> the page, raises _match.FetchError; register() sets fetch_page
URL_CHECK_MAX = 20        # distinct final addresses checked per send
URL_CHECK_BUDGET = 45     # seconds for all of them (review R616-2): the rest is a warning, never a long wait
URL_SOFT_STATUSES = (401, 403, 405, 429)   # a site that turns away robots: a warning, a person checks it


def final_url_findings(result, fetch=None, log=None):
    """Round 616 (HANDOFF section 9, still to build): every distinct final
    address of the ads must load before the send, through the package's safe
    fetch (public addresses only, redirects followed, a time limit). Not found,
    gone, a server error or no answer blocks, because ads to a dead page are
    disapproved or waste the budget; a page that turns robots away (401, 403,
    405, 429) or is not a web page is a warning for a person to check. No
    fetch connected checks nothing."""
    fetch = fetch if fetch is not None else URL_FETCH
    if fetch is None:
        return []
    urls = []
    for op in result.get("operations", []):
        body = (op.get("ad_group_ad_operation") or {}).get("create") or {}
        for u in (body.get("ad") or {}).get("final_urls") or []:
            if isinstance(u, str) and u not in urls:
                urls.append(u)
    out = []
    start = time.monotonic()
    for i, u in enumerate(urls):
        if i >= URL_CHECK_MAX or time.monotonic() - start > URL_CHECK_BUDGET:
            rest = len(urls) - i   # review R616-3: never skipped silently
            out.append({"level": "warn", "code": "final_url_not_confirmed", "where": "ads",
                        "message": f"{rest} more final address{'' if rest == 1 else 'es'} could not be checked here; open "
                                   "them and check they load before turning the ads on"})
            break
        try:
            fetch(u)
            continue
        except _match.FetchError as exc:
            msg = str(exc)
        except Exception as exc:  # noqa: BLE001 - logged by type only
            if log is not None:
                log.warning("lms final url check failed: %s", type(exc).__name__)
            msg = "The website could not be reached."
        m = re.search(r"status (\d{3})", msg)
        msg = msg[:1].lower() + msg[1:]   # review R616-5: one sentence
        soft = (m and int(m.group(1)) in URL_SOFT_STATUSES) or "did not return a web page" in msg
        out.append({"level": "warn" if soft else "block",
                    "code": "final_url_not_confirmed" if soft else "final_url_unreachable", "where": u[:200],
                    "message": (f"the ad's final address could not be confirmed ({msg.rstrip('.')}); open it and check "
                                "it loads before turning the ads on") if soft else
                               (f"the ad's final address does not load ({msg.rstrip('.')}), so nothing is sent; fix the "
                                "address or the website and try again")})
    return out


def live_send_checks(result, customer_id, key, attempts, estimate_date, reads=None, log=None, seen=None):
    """(result to send, findings) for an approved version's build, from live
    reads only (never the stored account list): the account under the
    manager (push.account_findings), never a repeat of a lost create
    (push.resend_findings, checked first so a blocked send reads nothing
    else), the shared negative lists (push.reconcile_shared_lists) and name
    clashes (push.name_clash_findings). Any finding blocks the send.

    Round 639: `seen`, a dict, gets the shared lists exactly as read
    ("lists"), so the several campaign recheck plans them again from the same
    rows (push.merged_findings); never read twice."""
    reads = reads if reads is not None else SEND_READS
    findings = list(_push.resend_findings(attempts, customer_id, key))
    if findings:
        return result, findings
    if not isinstance(reads, dict) or not all(callable(reads.get(k)) for k in ("accounts", "names", "lists")):
        return result, [{"level": "block", "code": "send_reads_off", "where": "account",
                         "message": "the account cannot be read here, so nothing can be sent"}]
    accounts = _read_or_none(reads["accounts"], log=log, what="accounts")
    findings += _push.account_findings(customer_id, accounts)
    if findings:
        return result, findings
    cid = _push._customer_digits(customer_id)  # noqa: SLF001
    lists = _read_or_none(reads["lists"], cid, log=log, what="lists")
    if isinstance(seen, dict):
        seen["lists"] = copy.deepcopy(lists)
    result, more = _push.reconcile_shared_lists(result, lists, estimate_date=estimate_date)
    findings += more
    findings += _push.name_clash_findings(result, _read_or_none(reads["names"], cid, log=log, what="names"))
    if not any(x.get("level") == "block" for x in findings):
        findings += final_url_findings(result, log=log)   # round 616: last, only when nothing else blocks
    return result, findings


# ------------------------------------------------------------------ library

_LIB_LOCK = threading.Lock()
_LIB_CACHE = {"key": None, "lib": None, "error": "", "at": 0.0}
URL_TTL = 600
UNREADABLE = "The category library could not be read."


def fetch_page(url) -> str:
    """The website's HTML through the package's safe fetch. Tests replace this."""
    return _match.fetch(url)


def _lib_key(src):
    if re.match(r"^[a-z][a-z0-9+.-]*://", str(src), re.I):
        return (src, int(time.time() // URL_TTL))
    # Round 568: a folder is every group's newest file, so the key covers each
    # of them; a changed, added or removed group file is a new key.
    out = [src]
    for path in _library.source_files(src):
        try:
            st = os.stat(path)
        except OSError:
            st = None
        out.append((path, st.st_mtime_ns if st else None, st.st_size if st else None))
    return tuple(out)


def load_library(log=None):
    """(library or None, message). None with "" means no library file yet.

    Review R319-S2: one parse at a time per worker (the parse runs inside the
    lock, so a burst of requests reads a 50 MB file once), and a failed load is
    remembered for 60 seconds so a malformed file or a failing URL is not read
    again on every request. A changed file is a new key and is read at once."""
    src = _library.resolve_source()
    if not src:
        return None, ""
    key = _lib_key(src)
    with _LIB_LOCK:
        c = _LIB_CACHE
        if c["key"] == key:
            if c["lib"] is not None:
                return c["lib"], ""
            if c["error"] and time.monotonic() - c["at"] < FAILED_TTL:
                return None, c["error"]
        lib, msg = None, ""
        try:
            lib = _library.load()
        except _library.LibraryError as exc:
            msg = f"{UNREADABLE[:-1]}: {exc}"
        except Exception as exc:  # noqa: BLE001 - R319-T2: logged here, never a traceback on the page
            if log is not None:
                log.warning("lms library load failed: %s: %s", type(exc).__name__, str(exc)[:300])
            msg = UNREADABLE
        c.update(key=key, lib=lib, error=msg, at=time.monotonic())
        return lib, msg


# Round 790 (decisions Nov 14 item 3, the next round of decisions Nov 10 item 9): the Spanish
# library files (round 746), read only when a page asks for Spanish and kept per worker like the
# English library. A changed, added or removed Spanish file is a new key and is read at once.
_ES_LOCK = threading.Lock()
_ES_CACHE = {"key": None, "lib": None, "error": "", "at": 0.0, "ids": {}}
SPANISH_UNREADABLE = "The Spanish library files could not be read, so the English keywords and ads are shown."


def load_spanish_library(log=None):
    """(Spanish library or None, message). None with "" means no Spanish file (or a source
    that is one file or a URL, which has no Spanish). The same lock, failure memory and key
    rules as load_library."""
    src = _library.resolve_source()
    if not src or not isinstance(src, str) or not os.path.isdir(src):
        return None, ""
    out = [src]
    for _root, _date, path in _library.spanish_group_files(src):
        try:
            st = os.stat(path)
        except OSError:
            st = None
        out.append((path, st.st_mtime_ns if st else None, st.st_size if st else None))
    key = tuple(out)
    if len(key) == 1:
        return None, ""
    with _ES_LOCK:
        c = _ES_CACHE
        if c["key"] == key:
            if c["lib"] is not None:
                return c["lib"], ""
            if c["error"] and time.monotonic() - c["at"] < FAILED_TTL:
                return None, c["error"]
        lib, msg = None, ""
        try:
            lib = _library.load_spanish(src)
            if lib is None:   # review R790: the files went between the listing and the read
                msg = SPANISH_UNREADABLE
        except Exception as exc:  # noqa: BLE001 - logged by type and the loader's own words, never a traceback
            if log is not None:
                log.warning("lms spanish library load failed: %s: %s", type(exc).__name__, str(exc)[:300])
            msg = SPANISH_UNREADABLE
        ids = {str(i): i for i in lib.ids()} if lib is not None else {}   # review R790-6: no linear scan per request
        c.update(key=key, lib=lib, error=msg, at=time.monotonic(), ids=ids)
        return lib, msg


def _spanish_category(lib, cid):
    """The Spanish category for an id (text), or None."""
    real = _ES_CACHE.get("ids", {}).get(str(cid)) if _ES_CACHE.get("lib") is lib else None
    if real is None:
        try:
            return find_category(lib, str(cid))
        except KeyError:
            return None
    try:
        return lib.category(real)
    except KeyError:
        return None


_SP_LAST = (None, None)   # review R790-6: the page's one answer, shared by the copy card and the banner


def spanish_copy(pkg, log=None) -> dict:
    """Round 790: what the screen shows for an estimate whose language is Spanish.
    {"state": "off"} for English, the sample or a package that is not a library category;
    {"state": "shown", "positives", "rsa"} when every chosen category has a Spanish set
    (several categories: every Spanish keyword once, the first category's ad, as merge_groups
    does in English; keywords staff added are kept as typed); {"state": "missing", "names"}
    names the chosen categories without one; {"state": "unreadable"} when the files fail.
    Since round 792 "shown" also carries "groups" (one Spanish category per chosen category), which
    spanish_build turns into the package print and the push build from; the saved version and the
    forecast keep the English set."""
    global _SP_LAST
    if not isinstance(pkg, dict) or not pkg.get("library_category") \
            or str((pkg.get("estimate") or {}).get("language") or "").strip().casefold() != "spanish":
        return {"state": "off"}
    last = _SP_LAST
    if last[0] is pkg:
        return last[1]
    out = _spanish_copy(pkg, log)
    _SP_LAST = (pkg, out)
    return out


def _spanish_copy(pkg, log=None) -> dict:
    cat = pkg.get("category") if isinstance(pkg.get("category"), dict) else {}
    groups = cat.get("groups") if isinstance(cat.get("groups"), list) else None
    chosen = [g for g in groups if isinstance(g, dict)] if groups else [cat]
    try:
        lib, msg = load_spanish_library(log)
    except Exception:  # noqa: BLE001 - a folder that cannot be listed is the English set, never an error page
        lib, msg = None, SPANISH_UNREADABLE
    if lib is None and msg:
        return {"state": "unreadable"}
    found, missing = [], []
    for n, g in enumerate(chosen):
        es = _spanish_category(lib, g.get("id")) if lib is not None else None
        # Round 792: the package's own rule (push.copy_missing), for every chosen category (was the first only for
        # the ad), because print and the push build each category's ad group from its own Spanish set.
        if es is None or _push.copy_missing(g, es):   # review R790-3: the ad too
            missing.append(str(g.get("name") or "this category"))
        else:
            found.append(es)
    if missing:
        return {"state": "missing", "names": missing, "several": len(chosen) > 1}
    # Review R790-5: an added keyword shows only while the estimate still has it (edits can remove it).
    left = {_keyword_key(p) for p in cat.get("positives") or []}
    added = [p for p in pkg.get("custom_keywords") or [] if _keyword_key(p) in left]
    positives, seen = [], set()
    for p in [x for es in found for x in es.get("positives") or []] + added:
        text, mt = _push.parse_keyword(p)
        k = (text.lower(), mt)
        if text and k not in seen:
            seen.add(k)
            positives.append(p)
    return {"state": "shown", "positives": positives, "rsa": found[0].get("rsa") or {}, "groups": found}


SPANISH_SHOWN = ("Shown in Spanish from the library's Spanish files. The printable estimate and the push use "
                 "this Spanish set. The forecast was worked out on the English keywords, a saved version keeps the "
                 "English set, and the edit boxes work on the English set.")
SPANISH_EDITS = (" The edits on this estimate changed the English set only, so the printable estimate and the "
                 "push use the English keywords and ads.")
SPANISH_MISSING = "{what} no Spanish keywords and ads yet, so the English set is shown."
# Round 792 (review B4): a saved version records which Spanish set it was saved with (a short digest beside
# the English package, which stays English), and the push uses Spanish only when that is still the set, so a
# send never carries Spanish copy that nobody saw, printed or approved.
SPANISH_SEAL_KEY = "spanish_set"
SPANISH_UNSEALED = ("This version was saved before its Spanish set was what it is now, so the push uses the English "
                    "keywords and ads. Save the estimate again and approve the new version to send it in Spanish.")


def spanish_seal(groups) -> str:
    """Round 792: a short digest of the Spanish categories (keywords, negatives, ads) an estimate uses."""
    import hashlib
    rows = [[g.get("positives"), g.get("negatives"), g.get("rsa")] for g in groups or [] if isinstance(g, dict)]
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:16]


def spanish_build(pkg, log=None, sealed=False):
    """Round 792 (decisions Nov 14 item 3, the next round after the screen): the package the printable
    estimate and the push build from, and a note. With Language Spanish on a library category whose
    chosen categories all have a Spanish set (spanish_copy "shown") and no keyword or ad edits, a new
    package from push.with_copy: the Spanish keywords, negatives and ads, estimate["copy_language"]
    Spanish, the forecast and everything else unchanged. Otherwise the package as given (English) and
    the reason, or "" when Spanish was not asked for. The saved version is never changed: print and
    the push work it out again each time, so they always agree with the screen. `sealed` (the push):
    Spanish only when the package records this very Spanish set (SPANISH_SEAL_KEY, written at save).
    Never raises."""
    try:
        sp = spanish_copy(pkg, log)
    except Exception:  # noqa: BLE001 - the English set, never an error page
        return pkg, SPANISH_UNREADABLE
    if sp["state"] == "off":
        return pkg, ""
    if sp["state"] == "missing":
        return pkg, spanish_missing_text(sp["names"], sp.get("several"))
    if sp["state"] != "shown":
        return pkg, SPANISH_UNREADABLE
    if pkg.get("estimate_edits"):
        return pkg, _push.COPY_EDITS_REFUSED
    if sealed and pkg.get(SPANISH_SEAL_KEY) != spanish_seal(sp.get("groups")):
        return pkg, SPANISH_UNSEALED
    try:
        return _push.with_copy(pkg, sp.get("groups") or [], "Spanish"), ""
    except ValueError as exc:
        if log is not None:
            log.warning("lms spanish build refused: %s", str(exc)[:300])
        return pkg, str(exc)


def spanish_missing_text(names, several=False) -> str:
    """Round 790: the plain line for chosen categories without a Spanish set; with several
    categories chosen it names them (at most three, then how many more)."""
    names = [str(n) for n in names or []]
    if len(names) <= 1 and not several:
        return SPANISH_MISSING.format(what="This category has")
    shown = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    return SPANISH_MISSING.format(what=f"{shown} {'has' if len(names) == 1 else 'have'}")


_WARM_OFF = {"0", "false", "no", "off"}


def warm_wanted() -> bool:
    """Round 680: warm only when the screen is switched on (enabled(), the
    route's own check) and LMS_WARM does not say no. Under the test runner
    (SEPT_TEST_SUITE is set) it is off unless LMS_WARM asks for it, so an
    app import in a suite never parses the library."""
    flag = os.environ.get("LMS_WARM", "").strip().lower()
    if flag in _WARM_OFF:
        return False
    if not flag and "SEPT_TEST_SUITE" in os.environ:
        return False
    try:
        return enabled()
    except Exception:  # noqa: BLE001 - a broken switch means no warm, never a crash
        return False


def warm(log=None):
    """Round 680 (circles audit Oct 31 rank 11): parse the category library
    (about 20 MB) and the places file once, so the first staff visit to
    /admin/lms-estimate is warm (about 13 ms) instead of cold (about 1 s).
    Why here and not in the package: the package lifts out to Entravision, so
    the warm is the host's. A request that arrives mid warm waits on the same
    per worker lock (_LIB_LOCK, places' own lock) and reuses the parse. Every
    error is logged and swallowed: a warm never crashes the process."""
    # Round 893 (circles audit Nov 21, rank 15): the Spanish files are no longer parsed here. They cost each
    # worker about 1.3 s and 73 MB at start, and most workers never show the estimate screen; the first visit
    # to the screen on a worker parses them instead; round 987: once the browser is idle (warm_spanish_now).
    for name, fn in (("library", load_library), ("places", load_places)):
        try:
            fn(log=log)
        except Exception as exc:  # noqa: BLE001 - background warm, logged only
            (log or _LOG).warning("lms warm %s failed: %s: %s", name, type(exc).__name__, str(exc)[:300])


# Round 987: whether this worker has already been asked to warm the Spanish files (by the screen's
# idle script). Once asked, whatever came of it (parsed, no Spanish files, unreadable files), the
# page stops carrying the script, so a worker with no Spanish set never asks again on every view; a
# Spanish estimate still parses on demand (load_spanish_library, its own failure memory).
# Round 893's warm_spanish_soon (a thread started while the page was built) is gone.
_ES_WARM_LOCK = threading.Lock()
_ES_WARM = {"tried": False}


# Round 987 (circles audit Nov 28, Ready 7): the Spanish parse waits until the browser is idle.
# Round 893 started it in a thread while the first visit's page was still being built, so the
# page shared the processor with a 1.3 s parse (first view 46 to 172 ms), and on Cloud Run a
# thread left running after the response gets almost no processor. Now the page carries a few
# bytes of script, only while this worker has no Spanish set in memory, that asks
# SPANISH_WARM_PATH once the browser is idle; that route parses inside its own request (the
# processor is ours until it answers) and answers 204 with no body. Same gate as the screen.
SPANISH_WARM_PATH = PATH + "/warm-spanish"


def spanish_warm_needed() -> bool:
    """True when warming is wanted, this worker has not parsed the Spanish files yet and the
    idle script has not asked on this worker before. No file read: dictionary looks only."""
    try:
        return warm_wanted() and _ES_CACHE.get("lib") is None and not _ES_WARM["tried"]
    except Exception:  # noqa: BLE001 - never costs the page
        return False


def spanish_warm_tag(ak="") -> str:
    """The idle script for the screen, or "" when nothing is needed. It asks once, never
    retries, and ignores the answer; the page never waits on it."""
    if not spanish_warm_needed():
        return ""
    url = (json.dumps(SPANISH_WARM_PATH + _q(ak), ensure_ascii=True)
           .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))
    return ("<script>(function(){if(!window.fetch)return;function go(){fetch(" + url
            + ",{credentials:'same-origin',cache:'no-store'}).catch(function(){});}"
            "if('requestIdleCallback' in window){requestIdleCallback(go,{timeout:3000});}"
            "else{setTimeout(go,800);}})();</script>")


def warm_spanish_now(log=None) -> bool:
    """Parse the Spanish files in this request when warming is wanted (load_spanish_library
    keeps them per worker and reuses them; a parse already running is waited on through its
    lock). True when it parsed or found them parsed. Logged, never raised."""
    try:
        if not warm_wanted():
            return False
        with _ES_WARM_LOCK:
            _ES_WARM["tried"] = True   # review R987-1: asked once per worker, whatever comes of it
        lib, _msg = load_spanish_library(log=log)
        return lib is not None
    except Exception as exc:  # noqa: BLE001 - a warm never fails a request
        (log or _LOG).warning("lms warm spanish library failed: %s: %s", type(exc).__name__, str(exc)[:300])
        return False


def start_warm(log=None):
    """Round 680: start warm() in one daemon thread when warm_wanted(); the
    thread is returned (None when off). It never blocks startup or a request.
    Gunicorn here does not preload, so each worker imports the app and warms
    its own cache."""
    try:
        if not warm_wanted():
            return None
        t = threading.Thread(target=warm, args=(log,), daemon=True, name="lms-warm")
        t.start()
        return t
    except Exception as exc:  # noqa: BLE001 - never crash startup
        (log or _LOG).warning("lms warm did not start: %s", type(exc).__name__)
        return None


_GEO_LOCK = threading.Lock()
_GEO_CACHE = {"key": None, "cities": None, "error": ""}
GEO_UNREADABLE = "City radius is not available right now."


def load_cities(log=None):
    """(cities or None, message), once per worker per file version (round 322)."""
    try:
        path = _geo.resolve_source()
    except Exception:  # noqa: BLE001
        path = None
    if path is None:
        try:
            _geo.load()
        except _geo.GeoError as exc:
            if log is not None:   # round 722: the reason goes to the log, staff see plain words
                log.warning("lms city file: %s", str(exc)[:300])
            return None, GEO_UNREADABLE
        return None, ""
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        key = (path, None, None)
    with _GEO_LOCK:
        c = _GEO_CACHE
        if c["key"] == key:
            return c["cities"], c["error"]
        cities, msg = None, ""
        try:
            cities = _geo.load(path)
        except _geo.GeoError as exc:
            if log is not None:   # round 722
                log.warning("lms city file: %s", str(exc)[:300])
            msg = GEO_UNREADABLE
        except Exception as exc:  # noqa: BLE001 - logged, never a traceback on the page
            if log is not None:
                log.warning("lms city file load failed: %s: %s", type(exc).__name__, str(exc)[:300])
            msg = GEO_UNREADABLE
        c.update(key=key, cities=cities, error=msg)
        return cities, msg


def find_category(lib, cat_id):
    if lib is None or not cat_id or cat_id == SAMPLE_ID:
        return None
    for cid in lib.ids():
        if str(cid) == cat_id:
            return lib.category(cid)
    raise KeyError(cat_id)


# ------------------------------------------------------------------ drawing

CSS = """<style>
.le{max-width:1100px}
.le h1{margin-bottom:4px}
.le .card{padding:18px}
.le h2{font-size:1.05rem;margin-bottom:8px}
.le-lede{color:var(--muted);max-width:720px}
.le-grid{display:grid;grid-template-columns:minmax(0,1fr);gap:20px;align-items:start}
.le label{display:block;color:var(--muted);font-weight:600;margin:12px 0 4px}
.le input[type=text],.le input[type=search],.le select,.le textarea{width:100%;max-width:100%;font:inherit;
 color:var(--text);background:var(--surface);border:1px solid var(--border2);border-radius:8px;padding:8px 10px}
.le textarea.le-short{min-height:96px}
.le label.le-check{display:flex;gap:8px;align-items:center;min-height:32px;font-weight:500;color:var(--text);font-size:.85rem}
.le textarea{min-height:190px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.82rem;resize:vertical}
.le-row{display:flex;gap:8px;align-items:stretch;flex-wrap:wrap}
.le-row input{flex:1 1 180px;min-width:0}
.le-row .btn{margin-top:0}
.le-tiers{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
.le-two{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:0 12px}
.le-hint{font-size:.78rem;color:var(--muted);margin-top:4px}
.le-signin{color:var(--le-primary,var(--accent));font-weight:600;text-decoration:underline;text-underline-offset:2px}
.le-cats{list-style:none;padding:0;margin:10px 0 0}
#le-hits .le-cats{max-height:360px;overflow-y:auto;overscroll-behavior:contain;border:1px solid var(--le-line);border-radius:10px}
.le-suggest{margin-top:12px}.le-suggest summary{cursor:pointer;font-size:.85rem;color:var(--muted);font-weight:600}
.le-cities{columns:3 12rem;padding-left:18px;margin:10px 0 0;font-size:.85rem}
.le-cities small{color:var(--muted)}
.le-scroll{max-height:320px;overflow:auto;margin-top:10px}
.le-zips{width:100%;border-collapse:collapse;font-size:.85rem}
.le-area.le-js[data-kind=places] .le-rad,.le-area.le-js:not([data-kind=places]) .le-pl{display:none}
.le-area.le-js:not([data-kind=zip]) .le-zmw,.le-area.le-js[data-kind=city][data-sample] .le-rad{display:none}
.le-padd{display:flex;gap:8px}.le-padd input{flex:1;min-width:0}
.le-zips .num{text-align:right;font-variant-numeric:tabular-nums}
.le-figl{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px 16px;margin:10px 0}
.le{--map-fill:var(--le-soft);--map-line:var(--le-muted);--map-ring:var(--le-primary);--map-text:var(--le-ink)}
.le-map svg{display:block;width:100%;height:auto;max-height:70vh;margin:8px 0}
.le-map .z{fill:var(--map-fill);stroke:var(--map-line);stroke-width:.7;stroke-linejoin:round}.le-map .z:hover{fill:var(--le-line)}
.le-map .r{fill:none;stroke:var(--map-ring);stroke-width:1.6;stroke-dasharray:6 4}.le-map .c{fill:var(--map-ring)}
.le-map .p{fill:var(--le-soft);fill-opacity:.55;stroke:var(--map-ring);stroke-width:1.2;stroke-linejoin:round}
.le-map text{font:600 10px sans-serif;fill:var(--map-text);text-anchor:middle;dominant-baseline:middle;paint-order:stroke;stroke:var(--le-card);stroke-width:2.5px;pointer-events:none}
.le-figl dt{color:var(--muted);font-size:.85rem}.le-figl dd{margin:0;font-size:1.25rem;font-weight:600;font-variant-numeric:tabular-nums}
.le-figt{margin:10px 0 0;font-weight:600}.le-figp td.num{font-variant-numeric:tabular-nums;white-space:nowrap}
@media (max-width:560px){.le-figp thead{display:none}.le-figp tr{display:block;padding:6px 0;border-bottom:1px solid var(--border)}
 .le-figp td{display:block;border:0;padding:2px 8px}.le-figp td:first-child{font-weight:600}.le-figp td.num{text-align:left}
 .le-figp td.num::before{content:attr(data-k) ": ";color:var(--muted)}}
.le-zips th,.le-zips td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--border)}
.le-zipline{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.82rem;word-break:break-word}
.le-cats a{display:flex;flex-wrap:wrap;align-items:center;gap:2px 10px;min-height:44px;padding:8px 12px;
 border-bottom:1px solid var(--le-line);color:var(--text);text-decoration:none;overflow-wrap:anywhere}
.le-cats small,.le-path{display:block;color:var(--muted);font-size:.76rem;overflow-wrap:anywhere}
.le-chosen{background:var(--inset);border-radius:8px;padding:10px 12px;margin-top:10px;overflow-wrap:anywhere;border-left:3px solid var(--le-primary)}
.le-note{background:var(--t-info);border:1px solid var(--t-info-bd);border-radius:8px;padding:10px 12px;margin-top:10px;overflow-wrap:anywhere}
.le-err{background:var(--t-err);border:1px solid var(--t-err-bd);color:var(--t-err-ink);border-radius:8px;
 padding:10px 12px;margin-top:16px;overflow-wrap:anywhere}
.le-warn{background:var(--t-warn,#fff4d6);border:1px solid var(--t-warn-bd,#e8c25a);color:var(--t-warn-ink,#5c4300);
 border-radius:8px;padding:10px 12px;margin:6px 0 12px;overflow-wrap:anywhere}
.le-plans{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:16px;margin-top:6px}
.le-plan{border:1px solid var(--border);position:relative;min-width:0}
.le-badge{display:inline-block;font-weight:700;background:var(--le-primary);color:var(--le-on);border-radius:999px;padding:2px 9px}
.le-budget{font-size:1.25rem;font-weight:700}
.le-budget span{font-size:.8rem;color:var(--muted);font-weight:500}
.le-plan dt{color:var(--muted)}
.le-plan dd{margin:0;text-align:right;font-weight:600}
.z-efficient{color:var(--pos)} .z-competitive{color:var(--warn)} .z-diminishing{color:var(--neg)}
.le-facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px;margin-top:6px}
.le-facts div{background:var(--inset);border-radius:8px;padding:10px 12px}
.le-facts b{display:block;font-size:1.05rem}
.le-facts span{color:var(--muted);font-size:.8rem}
.le-pre{background:var(--inset);border-radius:8px;padding:10px 12px;max-height:360px;overflow:auto;
 font-size:.76rem;line-height:1.45;white-space:pre;margin-top:8px}
.le-dry{display:inline-block;font-size:.74rem;font-weight:700;color:var(--t-warn-ink);background:var(--t-warn);
 border:1px solid var(--t-warn-bd);border-radius:999px;padding:2px 9px}
.le-actions{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.le-actions form{margin:0}
.le-dialog{margin:auto;inset:0;box-sizing:border-box;width:min(520px,calc(100vw - 32px));max-width:none;border:1px solid var(--le-line);border-radius:12px;padding:18px;background:var(--le-card);color:inherit}
.le-dialog::backdrop{background:rgba(0,0,0,.45)}
.le-head{display:flex;gap:12px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.le-head .btn{margin-top:0}
.le-fs{border:0;padding:0;margin:8px 0 0;display:flex;gap:6px 16px;flex-wrap:wrap}
.le-fs legend{font-size:.8rem;color:var(--muted);font-weight:600;margin-bottom:4px;padding:0}
.le-counts{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:6px 16px;margin-top:10px;font-size:.86rem}
.le-counts dt{color:var(--muted);font-size:.76rem}
.le-counts dd{margin:0 0 6px;font-weight:600}
.le-ready{display:inline-block;font-size:.78rem;font-weight:700;border-radius:999px;padding:3px 10px}
.le-ready.ok{background:var(--t-ok,var(--inset));color:var(--pos);border:1px solid var(--pos)}
.le-ready.no{background:var(--t-err);color:var(--t-err-ink);border:1px solid var(--t-err-bd)}
.le-checks ul{list-style:none;padding:0;margin:8px 0 0}
.le-checks li{padding:6px 0;border-bottom:1px solid var(--border);overflow-wrap:anywhere;font-size:.86rem}
.le-checks li small{display:block;color:var(--muted)}
.le-checks li.blk b{color:var(--neg)} .le-checks li.wrn b{color:var(--warn)}
.le .btn[disabled]{opacity:.55;cursor:not-allowed}
.le-saved a{color:var(--le-ink,var(--text));text-decoration:underline;text-decoration-color:var(--le-primary,var(--accent));
 text-underline-offset:2px}
.le-saved a:focus-visible,.le-confirm a:focus-visible{outline:2px solid var(--le-primary,var(--accent));outline-offset:2px;border-radius:2px}
.st-valid{color:var(--pos)} .st-expired{color:var(--neg)} .st-undated{color:var(--muted)}
.le-appr{display:inline-block;font-size:.74rem;font-weight:700;border-radius:999px;padding:2px 9px;border:1px solid}
.le-appr.ap-approved{color:var(--pos);border-color:var(--pos);background:var(--t-ok,var(--inset))}
.le-appr.ap-pending{color:var(--t-warn-ink);border-color:var(--t-warn-bd);background:var(--t-warn)}
.le-vers{list-style:none;padding:0;margin:10px 0 0;font-size:.85rem}
.le-vers li{display:flex;gap:8px;flex-wrap:wrap;align-items:center;padding:6px 0;border-bottom:1px solid var(--border)}
.le-vers li.on{font-weight:600}
.le-vers small{color:var(--muted)}
.le-vbar{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;margin:0 0 12px;font-size:.85rem}
.le-vbar-h{color:var(--muted);font-weight:600}
.le-vhead .le-actions{justify-content:space-between}.le-vhead h2{margin:0}.le-vhead .le-hint{margin:4px 0 0}.le-vhead .le-vbar,.le-vhead .le-vhr{margin:12px 0 0}.le-vhr *{margin:0}
.le-vbar ul{list-style:none;display:flex;flex-wrap:wrap;gap:6px;margin:0;padding:0}
.le-vbar a,.le-vbar .on{display:inline-block;padding:4px 10px;border:1px solid var(--border);border-radius:999px;text-decoration:none;color:inherit;min-height:28px;line-height:20px}
.le-vbar .on{font-weight:700;border-color:currentColor}
.le-vbar small{color:var(--muted);font-weight:400}
.le-vbar .ap-approved small{color:var(--pos)}
.le-sentl li{display:block}
.le-sentl li>*{display:block;margin-top:2px}
.le-cmpform{margin-top:6px}
.le-cmp{border-collapse:collapse;width:100%;font-size:.9rem}
.le-cmp th,.le-cmp td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--border);white-space:nowrap}
.le-cmp th[scope=row]{white-space:normal;min-width:7em}
.le-v-within{color:var(--pos)}
.le-v-above,.le-v-below{font-weight:600}
.le-edit{margin-top:12px;border:1px solid var(--border);border-radius:8px;padding:8px 12px}
.le-edit summary,.le .card details summary{cursor:pointer;font-weight:600;font-size:.86rem}
.le-kwlist{list-style:none;padding:0;margin:6px 0 10px;font-size:.84rem;columns:2 16rem}
.le-kwlist li{padding:2px 0;overflow-wrap:anywhere;break-inside:avoid}
.le-kwlist small{color:var(--muted)}
/* round 629: theme tokens live here only; THEMES picks the set */
.le{--le-primary:var(--accent);--le-accent:var(--accent);--le-soft:var(--inset);--le-ink:var(--text);
 --le-muted:var(--muted);--le-line:var(--border);--le-card:var(--surface);--le-on:#fff;
 --le-done:var(--pos);--le-adlink:#1a0dab}
:root[data-theme="dark"] .le:not([data-theme=entravision]){--le-adlink:#8ab4f8}
.le[data-theme=entravision]{--le-primary:#910e95;--le-accent:#c800b4;--le-soft:rgba(145,14,149,.08);
 --le-ink:#372d37;--le-muted:#5f5a5f;--le-line:rgba(145,14,149,.12);--le-card:#fff;--le-on:#fff;--le-done:#0078a8;--le-adlink:#1a0dab;
 font-family:Poppins,"Segoe UI",sans-serif}
.le .le-steps{display:flex;list-style:none;padding:0;margin:12px 0 16px}
.le-steps a{display:flex;align-items:center;gap:8px;color:var(--le-muted);font-size:.84rem;font-weight:600;text-decoration:none}
.le-steps .n{border-radius:50%;display:grid;place-items:center}
.le-steps .on a{color:var(--le-primary)}
.le-steps .on .n{background:var(--le-primary);color:var(--le-on)}
.le-steps .done .n{background:var(--le-done);color:var(--le-on)}
.le-step{scroll-margin-top:12px}
.le-sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.le :focus{scroll-margin-bottom:96px}
.le-pickcard form{display:block}
.le-pickcard .le-js-on .le-row .btn{display:none}
.le-cats li:last-child a{border-bottom:0}
.le-cats a:hover{background:var(--le-soft)}
.le-cats a.on{background:var(--le-soft);box-shadow:inset 3px 0 0 var(--le-primary)}
.le-cats a small{display:inline}
.le-cats a small:first-of-type{flex:1 1 60%}
.le-adv{margin-top:14px;border:1px solid var(--le-line);border-radius:10px;padding:0 12px}
.le-adv>summary{cursor:pointer;font-weight:600;font-size:.88rem;padding:10px 0}
.le-adv[open]{padding-bottom:12px}
.le-bar{position:sticky;bottom:0;z-index:20;margin:16px 0 0;border:1px solid var(--le-line);border-radius:12px;background:var(--le-card);
 box-shadow:0 -4px 16px rgba(0,0,0,.06)}
.le-bar .in{padding:10px 16px;display:flex;align-items:center;gap:16px}
.le-bar dl{display:flex;gap:18px;flex:1;min-width:0;margin:0;overflow:hidden;font-size:.76rem;color:var(--le-muted)}
.le-bar dl div{min-width:0}
.le-bar dd{margin:0;color:var(--le-ink);font-weight:600;font-size:.86rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:280px}
.le-bar .btn{margin:0;flex:none}
.le-bar .btn,.le-go{background:var(--le-primary);color:var(--le-on);border-color:var(--le-primary)}
@media (max-width:700px){.le-bar .hide-sm{display:none}.le-bar dd{max-width:200px}
 .le-steps a{font-size:.76rem;gap:6px}}
@media (max-width:420px){.le-xs{display:none}}
@media print{.le-bar,.le-steps,.le-preview{display:none}}
.le-preview{margin-top:10px}
.le-chips{list-style:none;padding:0;margin:0;display:flex;flex-wrap:wrap;gap:6px}
.le-chips li{font-size:.8rem;border:1px solid var(--le-line);border-radius:6px;padding:2px 8px;overflow-wrap:anywhere;max-width:100%}
.le-chips i{font-style:normal;color:var(--le-muted);margin-left:2px}
.le-lines li{background:var(--le-soft);border-color:transparent}
.le-ad{border:1px solid var(--le-line);border-radius:10px;padding:10px 12px;background:var(--le-card)}
.le-ad-sp{font-size:.74rem;color:var(--le-muted);overflow-wrap:anywhere}
.le-ad-h{color:var(--le-adlink);font-size:1.02rem;margin:2px 0;overflow-wrap:anywhere}
.le-ad-d{font-size:.84rem;color:var(--le-muted);overflow-wrap:anywhere}
.le-negs{margin-top:12px}.le-negs summary{cursor:pointer;font-size:.84rem;font-weight:600;color:var(--le-primary)}
.le-negl{margin-top:8px;max-height:220px;overflow:auto}
.le-tablewrap{overflow-x:auto;max-width:100%}
.le-split{border-collapse:collapse;width:100%;font-size:14px}
.le-split th,.le-split td{padding:6px 8px;border-bottom:1px solid var(--le-line);text-align:left}
.le-split .r{text-align:right;white-space:nowrap}
.le-btab{max-width:680px}.le-btab th{font-weight:600;vertical-align:top}.le-btab td{vertical-align:top}
.le-btab tbody th label{display:block;font-weight:600;color:var(--text);overflow-wrap:anywhere;padding-top:8px}
.le-btab tbody th small{display:block;font-weight:400;color:var(--muted)}
.le-bwrap{display:flex;align-items:center;gap:6px;max-width:220px}
.le .le-bwrap input.le-bud{min-height:44px;min-width:0;flex:1 1 auto;text-align:right;font-variant-numeric:tabular-nums}
.le input[aria-invalid=true],.le textarea[aria-invalid=true]{border-color:var(--t-err-bd);box-shadow:0 0 0 2px var(--t-err)}
.le-berr{color:var(--t-err-ink);font-size:.8rem;margin:4px 0 0;max-width:220px}.le-berr:empty{display:none}
.le-bday{padding-top:18px!important;font-variant-numeric:tabular-nums}
.le-btab tfoot th,.le-btab tfoot td{border-bottom:0;padding-top:10px}
.le-bstat{border-radius:8px;padding:10px 12px;margin:10px 0;font-weight:600;overflow-wrap:anywhere;
 background:var(--t-info);border:1px solid var(--t-info-bd)}
.le-bstat.ok{background:var(--surface);border-color:var(--border2)}
@media (max-width:560px){.le-btab thead{display:none}.le-btab,.le-btab tbody,.le-btab tfoot{display:block;width:100%}
 .le-btab{max-width:none}.le-btab tr{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:2px 10px;padding:10px 0;border-bottom:1px solid var(--le-line)}
 .le-btab tr>*{display:block;border-bottom:0;padding:0}.le-btab tbody th{grid-column:1/-1}
 .le-btab tbody th label{padding-top:0}.le-bwrap,.le-berr{max-width:none}
 .le-bday{padding-top:12px!important}.le-btab tfoot tr{border-bottom:0}.le-btab tfoot td:last-child{display:none}}
.le-picked{list-style:none;padding:0;margin:6px 0;display:flex;flex-wrap:wrap;gap:6px}
.le-picked li{display:flex;align-items:center;gap:8px;max-width:100%;border:1px solid var(--le-line);border-radius:999px;
 padding:3px 4px 3px 12px;background:var(--le-card);font-size:.84rem;overflow-wrap:anywhere}
.le-picked small{color:var(--le-muted)}
.le-x{display:inline-grid;place-items:center;border-radius:50%;border:0;padding:0;
 color:var(--le-muted);text-decoration:none;font-size:1.05rem;line-height:1}
.le-x:hover,.le-x:focus-visible{background:var(--le-soft);color:var(--le-primary)}
.le-tabs{margin-top:10px;display:flex;flex-wrap:wrap;gap:4px 6px;position:relative}
.le-tr{position:absolute;opacity:0;width:1px;height:1px}
.le-tl{cursor:pointer;font-size:.8rem;font-weight:600;padding:5px 10px;border:1px solid var(--le-line);border-radius:8px;
 margin:0;max-width:100%;overflow-wrap:anywhere;color:var(--le-muted)}
.le-tr:checked+.le-tl{color:var(--le-primary);border-color:var(--le-primary);background:var(--le-soft)}
.le-tr:focus-visible+.le-tl{outline:2px solid var(--le-primary);outline-offset:2px}
.le-tp{display:none;flex:1 0 100%;min-width:0}
#le-tab-1:checked~.le-tp1,#le-tab-2:checked~.le-tp2,#le-tab-3:checked~.le-tp3,#le-tab-4:checked~.le-tp4,#le-tab-5:checked~.le-tp5,#le-tab-6:checked~.le-tp6,#le-tab-7:checked~.le-tp7,#le-tab-8:checked~.le-tp8,#le-tab-9:checked~.le-tp9,#le-tab-10:checked~.le-tp10{display:block}
.le-many-note{margin:0 0 10px}
.le-grouplist{margin:6px 0 0;padding-left:18px}.le-grouplist small{color:var(--le-muted)}
.le-drop{margin-top:10px}.le-drop summary{cursor:pointer;font-weight:600;font-size:.86rem}
.le-drop ul{margin:6px 0 0;padding-left:18px;max-height:240px;overflow:auto;font-size:.84rem;overflow-wrap:anywhere}
@media print{.le-tabs,.le-many .le-x{display:none}}
</style>"""


def _money(v, dec=0) -> str:
    return f"${v:,.{dec}f}"


def _clicks(v) -> str:
    # Round 743: under 100 clicks the nearest 10 turned a small market into "0" and a
    # range into "30 to 30"; small figures round to the nearest 1.
    return f"{_forecast.round_to(v, 10 if abs(v) >= 100 else 1):,}"


PUSH_KEYS = ("push_tier", "push_customer", "push_bid", "push_cpc", "push_url", "push_split", "push_split_budgets")
# Round 636: one campaign per category (the owner's decision Oct 29 item 11), shown on the preview; round 639 sends it.
# Round 757 (the owner, Nov 10 2026): the account manager types every campaign's monthly budget.
BUDGET_MAXLEN = 14
MAX_SPLIT_TEXT = (MAX_CATS + 1) * (BUDGET_MAXLEN + 3)   # each amount one character past the limit, one slot too many, and the separators
BUDGETS_HINT = "Type a monthly budget for each campaign, then press Update preview."
BUDGETS_CHANGED = ("You changed a budget. Press Update preview to check the new amounts. Check with Google and Send come "
                   "back once the preview shows them.")
BUDGETS_GATE = ("Check with Google and Send open once every campaign has a budget and together they are exactly "
                "the plan, to the cent.")
LISTS_UNREAD_BLOCK = {"level": "block", "code": "lists_not_read_by_checks", "where": "shared lists",
                      "message": "the live checks did not read the account's negative lists, so nothing was sent"}
SPLIT_SENDS = ("All campaigns go to Google Ads in one request, paused: either every campaign is created or none is. "
               "Every check runs again on the live account right before the send.")


def _hidden(inputs, csrf, push=True, client=True) -> str:
    fields = [("csrf", csrf), ("cat", inputs["cat"]), ("more", inputs.get("more", "")), ("points", inputs["points"]), ("pts_src", inputs.get("pts_src", "google")),
              ("mode", inputs["mode"]), ("anchor", inputs["anchor"]), ("url", inputs["url"]), ("center", inputs["center"]),
              ("radius", inputs["radius"]), ("area_kind", inputs.get("area_kind", "city")), ("area_lines", inputs.get("area_lines", "")),
              ("zip_method", inputs.get("zip_method", "boundary")), ("name", inputs["name"]), ("prepared_for", inputs["prepared_for"]),
              ("language", inputs["language"]), ("keywords", inputs["keywords"]), ("negatives", inputs["negatives"]),
              ("notes", inputs["notes"]), ("all_locations", inputs["all_locations"]),
              ("estimate_id", inputs.get("estimate_id", "")), ("estimate_v", inputs.get("estimate_v", ""))] + [(f"tier{i}", t) for i, t in enumerate(inputs["tiers"], 1)] \
        + [(k, inputs.get(k, "")) for k, _l in EDIT_KEYS] + [("ad_groups", inputs.get("ad_groups", ""))]   # round 824
    if push:
        fields += [(k, inputs.get(k, "")) for k in PUSH_KEYS]
    cid = _estimates.client_id({"id": inputs.get("_client")})
    if client and cid:   # review R838-1: the chosen client rides with every rebuilt page (the Save form has its own field)
        fields.append(("client", cid))
    return "".join(f"<input type='hidden' name='{esc(k)}' value='{esc(v)}'>" for k, v in fields)


def shown_points(inputs) -> str:
    """Round 716 (decisions Nov 8 item 2.1): the sample's runs are never shown in the
    points box for another category; it starts empty and staff paste their own."""
    text = inputs.get("points", "")
    if inputs.get("cat") != SAMPLE_ID and inputs.get("pts_src") != "pasted" and sample_points_only(text):
        return ""
    return text


def _q(ak, sep="?") -> str:
    """Review R319-T3: the admin key on every action and link, as other admin pages carry it."""
    return f"{sep}k={_url(ak)}" if ak else ""


def _key_field(ak) -> str:
    return f"<input type='hidden' name='k' value='{esc(ak)}'>" if ak else ""


def suggest_form(inputs, csrf, ak="") -> str:
    """Round 321: the website suggests categories (POST, so a link can never start a fetch)."""
    return (f"<form method='post' action='{esc(PATH + '/suggest' + _q(ak))}' data-turbo='false'>"
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
            "<label for='le-surl'>Suggest from the website</label><div class='le-row'>"
            f"<input id='le-surl' type='text' inputmode='url' name='url' value='{esc(inputs['url'])}' "
            f"maxlength='{MAX_URL}' placeholder='https://www.example.com' autocomplete='off'>"
            "<button class='btn' type='submit'>Suggest</button></div>"
            "<p class='le-hint'>Reads the home page and ranks library categories by how well its words match.</p></form>")


def suggestions_list(sugs, inputs, ak="") -> str:
    if sugs is None:
        return ""
    if not sugs:
        return ("<p class='le-hint' role='status'>No category matched the website closely enough. "
                "Find it by name above instead.</p>")
    items = []
    for s in sugs:
        on = " on" if str(s["id"]) == inputs["cat"] else ""
        href = f"{PATH}?cat={_url(str(s['id']))}&url={_url(inputs['url'])}{_q(ak, '&')}"
        ready = "ready" if s["ready"] else "not selectable in LMS"
        items.append(f"<li><a class='{on.strip()}' href='{esc(href)}'>{esc(s['name'])}"
                     f"<small>{esc(' > '.join(s['path'][:-1]))}</small>"
                     f"<small>{round(s['sim'] * 100)}% match, {ready}</small></a></li>")
    return ("<p class='le-hint' role='status'>Suggested from the website, best match first.</p>"
            "<ul class='le-cats le-sugs'>" + "".join(items) + "</ul>")


def _hit_item(c, q="", g="", ak="", on=False, have=None) -> str:
    """One picker row (round 606): a plain link that picks the category. Round 631:
    with library categories already chosen, the link adds this one to them (have=)."""
    have = list(have or [])   # the whole list: a pick already in it changes nothing, so the first stays first
    href = (f"{PATH}?" + (f"q={_url(q)}&" if q else "") + f"cat={_url(str(c['id']))}"
            + (f"&have={_url(','.join(have))}" if have else "")
            + (f"&g={_url(g)}" if g else "") + _q(ak, "&"))
    ready = "ready" if c["ready"] else "not selectable in LMS"
    return (f"<li><a class='{'on' if on else ''}' href='{esc(href)}'>{esc(c['name'])}"
            f"<small>{esc(' > '.join(c['path'][:-1]))}</small>"
            f"<small>{int(c['keywords'])} keywords, {int(c['negatives'])} negatives, {ready}</small></a></li>")


def _hits_note(total, shown) -> str:
    if total > shown:
        return f"Showing {shown:,} of {total:,}. Type more words to narrow."
    return f"{total:,} {'category' if total == 1 else 'categories'}."


PICK_JS = """<script>
(function(){
var f=document.getElementById('le-pick');if(!f||f.dataset.on)return;f.dataset.on='1';if(window.fetch)f.classList.add('le-js-on');
var q=document.getElementById('le-q'),g=document.getElementById('le-g'),out=document.getElementById('le-hits'),
 src=f.getAttribute('data-src'),page=f.getAttribute('action'),k=f.getAttribute('data-k')||'',cur=f.getAttribute('data-cat')||'',have=(f.getAttribute('data-have')||'').split(',').filter(Boolean),
 t=0,ctl=null,cache={},want='',bad=false;
function esc(v){return String(v).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function draw(d,qv,gv){
 if(!d.items.length){out.innerHTML=(qv||gv)?"<p class='le-hint' role='status'>No category matches every word. Try fewer words.</p>":"";return;}
 var h=[],i,c,href,hv;
 for(i=0;i<d.items.length;i++){c=d.items[i];
  hv=have;
  href=page+'?'+(qv?'q='+encodeURIComponent(qv)+'&':'')+'cat='+encodeURIComponent(c.id)+(hv.length?'&have='+encodeURIComponent(hv.join(',')):'')+(gv?'&g='+encodeURIComponent(gv):'')+(k?'&k='+encodeURIComponent(k):'');
  h.push("<li><a class='"+(String(c.id)===cur?'on':'')+(have.indexOf(String(c.id))>0?'on':'')+"' href='"+esc(href)+"'>"+esc(c.name)+"<small>"+esc(c.path.slice(0,-1).join(' > '))+"</small><small>"+
   c.keywords+' keywords, '+c.negatives+' negatives, '+(c.ready?'ready':'not selectable in LMS')+'</small></a></li>');}
 out.innerHTML="<p class='le-hint' role='status'>"+esc(d.note)+"</p><ul class='le-cats'>"+h.join('')+'</ul>';
}
function run(){
 var qv=q.value.trim(),gv=g?g.value:'',key=qv.toLowerCase()+'|'+gv;
 want=key;if(ctl){ctl.abort();ctl=null;}
 if(cache[key]){draw(cache[key],qv,gv);return;}
 if(!qv&&!gv){draw({items:[]},'','');return;}
 ctl=window.AbortController?new AbortController():null;
 var u=src+(src.indexOf('?')<0?'?':'&')+'q='+encodeURIComponent(qv)+'&g='+encodeURIComponent(gv);
 fetch(u,{credentials:'same-origin',signal:ctl?ctl.signal:undefined,headers:{'Accept':'application/json'}})
  .then(function(r){if(!r.ok)throw 0;return r.json();})
  .then(function(d){bad=false;f.classList.add('le-js-on');cache[key]=d;if(want===key)draw(d,qv,gv);})
  .catch(function(e){if(want===key&&!(e&&e.name==='AbortError')){bad=true;f.classList.remove('le-js-on');out.innerHTML="<p class='le-hint' role='status'>The search could not load. Press Search to try again.</p>";}});
}
q.addEventListener('input',function(){clearTimeout(t);t=setTimeout(run,120);});
if(g)g.addEventListener('change',run);
f.addEventListener('submit',function(e){if(!window.fetch||bad)return;e.preventDefault();clearTimeout(t);run();});
})();
</script>"""


def category_section(lib, lib_msg, q, chosen, inputs, hits, ak="", csrf="", sugs=None, g="") -> str:
    """Round 606 (decisions Oct 28 item 4): the category picker comes first.
    Every category can be found by typing (name, path and group words), and the
    groups can be browsed. With script, it filters as you type through the
    small JSON search (PATH + "/categories"); without, the GET form below
    does the same search. Never the whole library in the page."""
    have = chosen_ids(inputs)
    extras = [(i, x) for i, x in (inputs.get("_extras") or []) if i in have]
    out = ["<section class='card le-pickcard' aria-labelledby='le-cat'><h2 id='le-cat'>1. Category</h2>"]
    if lib is None:
        out.append(f"<p class='le-err' role='alert'>{esc(lib_msg)}</p>" if lib_msg else
                   "<p class='le-note'>No category library yet. Ask an admin to add it.</p>")
    else:
        st = lib.stats()
        groups = lib.group_counts()
        opts = "".join(f"<option value='{esc(name)}'{' selected' if name == g else ''}>{esc(name)} ({n:,})</option>"
                       for name, n in groups)
        out.append(f"<form id='le-pick' method='get' action='{PATH}' data-turbo='false' role='search' "
                   f"data-src='{esc(PATH + '/categories' + _q(ak))}' data-k='{esc(ak)}' data-cat='{esc(inputs['cat'])}' "
                   f"data-have='{esc(','.join(have))}'>"
                   f"{_key_field(ak)}"
                   + (f"<input type='hidden' name='cat' value='{esc(have[0])}'>"
                      f"<input type='hidden' name='have' value='{esc(','.join(have))}'>" if have else "")
                   + "<label for='le-q'>Find a category</label><div class='le-row'>"
                   f"<input id='le-q' type='search' name='q' value='{esc(q)}' maxlength='{MAX_QUERY}' "
                   "placeholder='Type a business type, like plumber or ford dealers' autocomplete='off' "
                   "aria-controls='le-hits' aria-describedby='le-q-h'>"
                   "<button class='btn' type='submit'>Search</button></div>"
                   + (f"<label for='le-g'>Browse a group</label><select id='le-g' name='g' aria-controls='le-hits'>"
                      f"<option value=''>All {len(groups)} groups</option>{opts}</select>" if len(groups) > 1 else "")
                   + f"<p class='le-hint' id='le-q-h'>{st['categories']:,} categories, {st['keywords']:,} keywords"
                   + (f" in {st['groups']} groups" if st.get("groups", 1) > 1 else "")
                   + (f"; {st['quarantined']:,} held back for a library check"   # round 722: no developer text
                      if st.get("quarantined") else "")
                   + (f", exported {esc(str(st['exported'])[:10])}" if st.get("exported") else "")
                   + ". Ready ones first.</p></form>")
        items = (hits or {}).get("items") or []
        total = int((hits or {}).get("total") or 0)
        body = ""
        if (q or g) and not items:
            body = "<p class='le-hint' role='status'>No category matches every word. Try fewer words.</p>"
        elif items:
            body = (f"<p class='le-hint' role='status'>{esc(_hits_note(total, len(items)))}</p><ul class='le-cats'>"
                    + "".join(_hit_item(c, q, g, ak, str(c["id"]) in have, have) for c in items) + "</ul>")
        out.append(f"<div id='le-hits' aria-live='polite'>{body}</div>")
        out.append(PICK_JS)
    c = chosen
    sample_note = " (sample)" if inputs["cat"] == SAMPLE_ID else ""
    if extras:
        out.append(chosen_chips([(inputs["cat"], c)] + extras, q, g, ak))
        out.append(preview_tabs([(inputs["cat"], c)] + extras, inputs))
    else:
        # UI round 2: one compact row (the name, where it sits, its counts) and a link back to the search.
        again = ""
        if lib is not None:
            again = (f"<span class='le-path'>Pick another above to add it, up to {MAX_CATS}.</span>"
                     f"<a class='le-chg' href='#le-q'{HERE}>Add another</a>" if inputs["cat"] != SAMPLE_ID else
                     f"<a class='le-chg' href='#le-q'{HERE}>Change</a>")
        out.append("<div class='le-chosen le-one'><span class='le-path'>Chosen category</span><b>" + esc(c["name"]) + esc(sample_note) + "</b>"
                   f"<span class='le-path'>{esc(' > '.join(c['path'][:-1]))}</span>"
                   f"<span class='le-path'>{len(c['positives'])} keywords, {len(c['negatives'])} negatives, "
                   f"{len(c['rsa']['headlines'])} headlines</span>" + again + "</div>")
        out.append(category_preview(c, inputs))
    if lib is not None and inputs["cat"] != SAMPLE_ID:
        out.append(f"<p class='le-hint'><a class='le-usesample' href='{esc(PATH + '?cat=' + SAMPLE_ID + _q(ak, '&'))}'>"
                   "Use the sample category instead</a></p>")
    if lib is not None:
        # The website helper stays, optional, below the picker.
        if csrf:
            out.append("<details class='le-suggest'" + (" open" if sugs is not None else "") + "><summary>Optional: suggest from the website</summary>"
                       + suggest_form(inputs, csrf, ak) + "</details>")
        out.append(suggestions_list(sugs, inputs, ak))
    out.append("</section>")
    return "".join(out)


def match_of(kw) -> tuple:
    """Round 630: a library keyword and its match type, read by the push's own parser."""
    text, mt = _push.parse_keyword(kw)
    return text, mt.lower()


def _site(url) -> str:
    import urllib.parse
    u = str(url or "").strip().lstrip("/")
    if "://" not in u and re.match(r"[A-Za-z][A-Za-z0-9+.-]*:(?!\d)", u):
        return "www.yourwebsite.com"   # review R630-5: a scheme that is not the web (javascript:, mailto:)
    try:
        parts = urllib.parse.urlsplit(u if "://" in u else "https://" + u)
        host = (parts.hostname or "") if parts.scheme in ("http", "https") else ""   # review R630-5
    except ValueError:
        host = ""
    return host or "www.yourwebsite.com"


PREVIEW_KEYWORDS = 12   # UI round 2: keyword chips the preview shows before "Show all"


PREVIEW_HINT = "<p class='le-hint'>The library's set for this category. Change it under Edit keywords and ad copy in step 2.</p>"


def category_preview(c, inputs, pid="le-preview", hint=True) -> str:
    """Round 630 (decisions Oct 29 item 3, Jefe: "if i select an option i need to be
    able to see right away what the headlines and keywords etc are"). The picked
    category's keywords with their match type, a Google style ad, every headline and
    description, and the negatives one click away. Drawn by the server with the page
    the pick opens, so it needs no script and only that one category's set is sent."""
    try:
        heads, descs = _push._first_rsa(c.get("rsa"))  # noqa: SLF001 - the push's own reading of an ad
    except (AttributeError, TypeError):   # review R630-6: a malformed ad shows as none, never an error page
        heads, descs = [], []
    kws = [match_of(k) for k in c.get("positives") or []]
    negs = [str(n) for n in c.get("negatives") or []]
    ad = ""
    if heads:
        ad = ("<h3>Ad preview</h3><div class='le-ad'><div class='le-ad-sp'>Sponsored &middot; "
              f"{esc(_site(inputs.get('url') or ''))}</div>"
              f"<div class='le-ad-h'>{esc(' | '.join(heads[:3]))}</div>"
              + (f"<div class='le-ad-d'>{esc(descs[0])}</div>" if descs else "") + "</div>")
    def block(title, items, cls=""):
        if not items:
            return f"<h3>{title} (0)</h3><p class='le-hint'>None in this category.</p>"
        if cls:   # UI round 2: headlines and descriptions stay closed, with their count on the line
            return (f"<details class='le-pd'><summary><h3>{title} ({len(items)})</h3></summary>"
                    f"<ul class='le-chips{cls}'>{''.join(items)}</ul></details>")
        # UI round 2: the first PREVIEW_KEYWORDS keywords in the open, the rest behind one line.
        more = (f"<details class='le-more'><summary>Show all {len(items):,}</summary>"
                f"<ul class='le-chips'>{''.join(items[PREVIEW_KEYWORDS:])}</ul></details>" if len(items) > PREVIEW_KEYWORDS else "")
        return f"<h3>{title} ({len(items)})</h3><ul class='le-chips'>{''.join(items[:PREVIEW_KEYWORDS])}</ul>{more}"
    # Round 722 (decisions Nov 8 item 2.5): a space before the match type, so the text reads "plumbers exact".
    chips = [f"<li>{esc(k)} <i><span class='sr-only le-sr'>match </span>{w}</i></li>" for k, w in kws]
    hl = [f"<li>{esc(h)}</li>" for h in heads]
    dl = [f"<li>{esc(d)}</li>" for d in descs]
    neg = ("<details class='le-negs'><summary>" + f"{len(negs):,} negative{'' if len(negs) == 1 else 's'}, see all</summary>"
           "<ul class='le-chips le-negl'>" + "".join(f"<li>{esc(n)}</li>" for n in negs) + "</ul></details>"
           if negs else "<p class='le-hint'>No negatives in this category.</p>")
    return (f"<div class='le-preview' id='{esc(pid)}'>" + ad
            + block("Keywords", chips) + block("Headlines", hl, " le-lines") + block("Descriptions", dl, " le-lines")
            + neg
            + (PREVIEW_HINT if hint else "")
            + "</div>")


def _cat_href(ids, q="", g="", ak="") -> str:
    """Round 631: the page with exactly these categories chosen (the sample when none)."""
    if not ids:
        return PATH + "?" + (f"q={_url(q)}&" if q else "") + f"cat={SAMPLE_ID}" + (f"&g={_url(g)}" if g else "") + _q(ak, "&")
    # Review R631-1: the whole list goes in have, and cat is its first, which the
    # page reads as already chosen; so the order never changes.
    return (f"{PATH}?" + (f"q={_url(q)}&" if q else "") + f"cat={_url(ids[0])}"
            + (f"&have={_url(','.join(ids))}" if ids[1:] else "") + (f"&g={_url(g)}" if g else "") + _q(ak, "&"))


def chosen_chips(picks, q="", g="", ak="") -> str:
    """Round 631 (decisions Oct 29 item 4): every chosen category as a chip with a
    remove link (plain links, no script). Each becomes its own ad group."""
    ids = [i for i, _c in picks]
    items = []
    for i, c in picks:
        rest = [x for x in ids if x != i]
        # The link keeps the first chosen first, so removing a later pick never reorders the rest.
        items.append(f"<li><b>{esc(c.get('name', ''))}</b>"
                     f"<small>{len(c.get('positives') or [])} keywords, {len(c.get('negatives') or [])} negatives</small>"
                     f"<a class='le-x' href='{esc(_cat_href(rest, q, g, ak))}' aria-label='Remove {esc(c.get('name', ''))}'>"
                     "<span aria-hidden='true'>&times;</span></a></li>")
    full = len(picks) >= MAX_CATS
    return ("<div class='le-chosen le-many'><span class='le-path'>Chosen categories, "
            f"{len(picks)} of {MAX_CATS}</span><ul class='le-picked'>" + "".join(items) + "</ul>"
            + ("<span class='le-path'>That is the most one estimate holds. Remove one to add another.</span>" if full else
               "<span class='le-path'>Pick another above to add it. Each category becomes its own ad group.</span>")
            + "</div>")


def preview_tabs(picks, inputs) -> str:
    """Round 631: one tab per chosen category over the round 630 preview. Radio
    tabs drawn by the server, so they switch with no script; the newest pick is open."""
    n = len(picks)
    names = [str(c.get("name", "")) for _i, c in picks]

    def where(c):   # review R631-8: two categories with one name are told apart for a screen reader
        if names.count(str(c.get("name", ""))) < 2:
            return ""
        return f"<span class='le-sr'> ({esc(' > '.join((c.get('path') or [])[:-1]))})</span>"
    radios = "".join(f"<input type='radio' class='le-tr' name='le-tab' id='le-tab-{k}'{' checked' if k == n else ''}>"
                     f"<label for='le-tab-{k}' class='le-tl'>{esc(c.get('name', ''))}{where(c)}</label>"
                     for k, (_i, c) in enumerate(picks, 1))
    panels = "".join(f"<div class='le-tp le-tp{k}'>"
                     + category_preview(c, inputs, "le-preview" if k == n else f"le-preview-{k}", hint=False) + "</div>"
                     for k, (_i, c) in enumerate(picks, 1))
    # UI round 2: the closing line is the same for every tab, so it is printed once, under them.
    return f"<div class='le-tabs' role='group' aria-label='Preview of each chosen category'>{radios}{panels}</div>{PREVIEW_HINT}"


def many_note(inputs) -> str:
    """Round 631, slice 1, and round 632, slice 2: several categories are chosen.
    The forecast and keyword volumes cover all of their keywords; the printable
    estimate and the send, one ad group per category, are the next slice, and the
    screen says so plainly."""
    extra = parse_ids(inputs.get("more"))
    if not extra or inputs.get("cat") == SAMPLE_ID:
        return ""
    # UI round 2: the short line in the open, the rest behind one disclosure.
    return ("<p class='le-note le-many-note' role='note'>"
            f"{len(extra) + 1} categories chosen, one ad group each. The forecast and keyword volumes cover all of "
            "their keywords together.</p>"
            "<details class='le-how'><summary>How several categories work</summary>"
            "<p class='le-hint'>The printable estimate has a keywords page and an ads page per ad group. "
            "Once approved, the send makes one paused campaign with one ad group per category. "
            "Under Edit keywords and ad copy, a removed keyword leaves every ad group; added keywords, headlines and "
            "descriptions go to the first ad group.</p></details>")


def groups_section(pkg) -> str:
    """Round 632: with several categories, which ones the estimate covers and the
    negatives left out because they would block another category's keyword."""
    groups = (pkg.get("category") or {}).get("groups") or []
    if len(groups) < 2:
        return ""
    rows = "".join(f"<li><b>{esc(g.get('name', ''))}</b> <small>{len(g.get('positives') or [])} keywords, "
                   f"{len(g.get('negatives') or [])} negatives</small></li>" for g in groups)
    dropped = pkg.get("negatives_dropped") or []
    drop = ""
    if dropped:
        items = "".join(f"<li><code>{esc(d.get('negative', ''))}</code> from {esc(d.get('from', ''))} would block "
                        f"<code>{esc(d.get('blocks', ''))}</code> in {esc(d.get('of', ''))}</li>" for d in dropped)
        drop = (f"<details class='le-drop'><summary>{len(dropped):,} negative{'' if len(dropped) == 1 else 's'} left out "
                "because they would block another category's keyword</summary>"
                f"<ul>{items}</ul></details>")
    else:
        drop = "<p class='le-hint'>No negative blocks another chosen category's keyword.</p>"
    planned = len(forecast_spec(pkg, [], 0, today_pacific(), today_pacific())["keywords"])   # review R632-5
    vols = len(keyword_texts(pkg.get("category")))
    texts = {t.lower() for t in (_push.parse_keyword(p)[0] for p in (pkg.get("category") or {}).get("positives") or [])
             if t and _plannable(t)}
    cut = (f" Keyword volumes and the market bid read the first {vols:,} keywords, the limit for one read."
           if len(texts) > vols else "")
    return ("<section class='card le-groups' aria-labelledby='le-grp'><h2 id='le-grp'>Categories in this estimate</h2>"
            f"<p class='le-hint'>{len(groups)} categories, one ad group each when sent. The plans above are "
            f"forecast on all {planned:,} keywords together.{cut}</p>"
            f"<ul class='le-grouplist'>{rows}</ul>{drop}</section>")


def places_json(q) -> dict:
    """Round 644: up to PLACES_LIMIT places for a typed name, as the area lines write them."""
    rows, why = load_places(_LOG)
    if rows is None:
        return {"items": [], "note": why}
    hits = _places.search(rows, q, limit=PLACES_LIMIT) if len(q.strip()) >= 2 else []
    return {"items": [{"id": r["criteria_id"], "label": _area.line_label(rows, r), "type": r["type"]} for r in hits]}


def search_json(lib, q, g) -> dict:
    """Round 606: the picker's JSON answer, small on purpose."""
    if lib is None:
        return {"total": 0, "items": [], "note": "No category library yet."}
    total, items = lib.find(q, g, limit=PICK_LIMIT)
    return {"total": total, "items": items, "note": _hits_note(total, len(items))}


def _url(v) -> str:
    import urllib.parse
    return urllib.parse.quote(str(v), safe="")


# UI round 2: a link to a place in this same page is left to the browser. Without this mark Turbo
# answers the press by loading the page again with a GET, which drops what was typed and, after
# Get estimate, the result itself (seen in Chromium on the step links, which now carry it too).
HERE = " data-turbo='false'"

# UI round 2 (the UI plan, round 758): the server's own sentence is repeated under the field it
# names. The sentences are the ones build_package raises, unchanged; this only says where they go.
TIER_ERR = re.compile(r"Budget tier ([123]) must be ")
NO_TIER_ERR = "Enter at least one monthly budget tier."
CENTER_ERRS = ("Enter the area center", "Enter the ZIP radius center", "The area center is longer",
               "Enter a city name for the area center", "No city called ", "More than one city is called ")
RADIUS_ERRS = ("The radius must be ", "The ZIP radius must be ", "No ZIP code is inside this radius",
               "No Google city location has its center inside this radius")
ERR_FIELD_ID = {"tier1": "le-t1", "tier2": "le-t2", "tier3": "le-t3", "center": "le-center", "radius": "le-radius",
                "area_lines": "le-lines"}


def field_errors(exc, inputs) -> dict:
    """{field: sentence} for a refused estimate: a tier, the area center, the radius or the
    places box. Empty when the sentence names none of them, and the line at the top of the
    page is then the only one."""
    msg = problem(exc)
    m = TIER_ERR.match(msg)
    if m:
        return {f"tier{m.group(1)}": msg}
    if msg == NO_TIER_ERR:
        return {"tier1": msg}
    if getattr(exc, "le_area", False):
        if inputs.get("area_kind") == "places":
            return {"area_lines": msg}
        if msg.startswith(CENTER_ERRS):
            return {"center": msg}
        if msg.startswith(RADIUS_ERRS):
            return {"radius": msg}
    return {}


def _err_attr(errors, key, also="") -> str:
    """aria-invalid and aria-describedby for a field in error; `also` is a hint the field already names."""
    if not errors or key not in errors:
        return f" aria-describedby='{also}'" if also else ""
    return f" aria-invalid='true' aria-describedby='le-e-{key}{' ' + also if also else ''}'"


def _err_line(errors, key) -> str:
    return f"<p class='le-ferr' id='le-e-{key}'>{esc(errors[key])}</p>" if errors and key in errors else ""


def error_line(error, errors=None) -> str:
    """The one line at the top of the page; with a field in error it links to the field."""
    if not error:
        return ""
    link = "".join(f" <a href='#{ERR_FIELD_ID[k]}'{HERE}>Show the field</a>" for k in list(errors or {})[:1] if k in ERR_FIELD_ID)
    if link:   # round 765: the sentence ends before its link, with one full stop whether or not the server wrote one
        error = str(error).rstrip().rstrip(":;,").rstrip()
        if not error.rstrip("\"')]").endswith((".", "!", "?")):
            error += "."
    return f"<p class='le-err' role='alert'>{esc(error)}{link}</p>"


def area_fields(inputs, cities, geo_msg, area, ak="", errors=None) -> str:
    """Round 322: center and radius. Round 571: a kind (city radius or ZIP
    radius) and the ZIP method. Without the ZIP key and without a city file
    the sample's area stays, as before; plain HTML, no script (speed first)."""
    zip_on = zip_configured()
    # Review N571-2: a saved ZIP radius estimate opened while the key is off
    # keeps its kind (selected, not disabled), so Get estimate or Save says the
    # key is not set instead of quietly switching to another area.
    keep_zip = inputs.get("area_kind") == "zip"
    _rows, places_msg = load_places(_LOG)   # round 644: places and ZIP lists need no city file or ZIP key
    if cities is None and not zip_on and not keep_zip:
        why = esc(geo_msg) if geo_msg else "City radius is not set up here yet."
        # Review R644-B1: no radius fields that would do nothing; the sample's area or places and ZIP lists.
        pk = inputs.get("area_kind") == "places"
        # Round 722 (decisions Nov 8 item 2.5): a library category is never offered the sample's area
        # (only a version that already holds it keeps the option, so opening it changes nothing).
        # Round 867 (review note of round 866): and only when the version is known to hold it, so a
        # hand posted city kind (refused since round 866) is not shown back as a choice.
        sample_ok = inputs.get("cat", SAMPLE_ID) == SAMPLE_ID or (not pk and inputs.get("_holds_sample") is True)
        pk = pk or not sample_ok
        lead = (f"<p class='le-hint'>Area: {esc(area)} (the sample's). {why} {esc(ZIP_OFF)}</p>" if sample_ok else
                f"<p class='le-hint'>{why} {esc(ZIP_OFF)}</p>")
        return (lead + f"<div class='le-area' data-kind='{'places' if pk else 'city'}'><label for='le-kind'>Area</label>"
                "<select id='le-kind' name='area_kind'>"
                + (f"<option value='city'{'' if pk else ' selected'}>The sample's area ({esc(area)})</option>" if sample_ok else "")
                + f"<option value='places'{' selected' if pk else ''}>"
                "Places and ZIP lists</option></select>" + places_fields(inputs, places_msg, ak, errors) + "</div>")
    kind = inputs.get("area_kind") if inputs.get("area_kind") in dict(AREA_KINDS) else "city"
    city_label = "City radius" if cities is not None else f"The sample's area ({area})"
    # Round 722: without a city file the city option is the sample's area, so a library
    # category does not get it (unless a version already holds it).
    # Round 867: "a version already holds it" is known, not guessed from the posted kind.
    city_ok = cities is not None or inputs.get("cat", SAMPLE_ID) == SAMPLE_ID or \
        (kind == "city" and inputs.get("_holds_sample") is True)
    if not city_ok and kind == "city":
        kind = "zip" if zip_on else "places"   # round 867: the kind shown is one the form offers
    zip_label = "ZIP radius" if zip_on else "ZIP radius (not set up here yet)"
    kinds = ((f"<option value='city'{' selected' if kind == 'city' else ''}>{esc(city_label)}</option>" if city_ok else "")
             + f"<option value='zip'{' selected' if kind == 'zip' else ''}{'' if zip_on or keep_zip else ' disabled'}>{esc(zip_label)}</option>"
             f"<option value='places'{' selected' if kind == 'places' else ''}>Places and ZIP lists</option>")
    methods = "".join(f"<option value='{v}'{' selected' if v == inputs.get('zip_method', 'boundary') else ''}>{esc(label)}</option>"
                      for v, label in ZIP_METHODS)
    city_hint = (f"City radius counts Google cities whose center is inside ({len(cities):,} cities in the city file)."
                 if cities is not None else
                 f"{esc(geo_msg) if geo_msg else 'City radius is not set up here yet.'}")
    # Round 722 (decisions Nov 8 item 2.5): the ZIP method shows only for ZIP radius (and the center
    # and radius not for the sample's own area); with no script everything stays visible.
    return (f"<div class='le-area' data-kind='{esc(kind)}'{'' if cities is not None else ' data-sample'}><div class='le-two'>"
            f"<div><label for='le-kind'>Area</label><select id='le-kind' name='area_kind'>{kinds}</select></div>"
            f"<div class='le-zmw'><label for='le-zm'>ZIP method</label><select id='le-zm' name='zip_method'>{methods}</select></div></div>"
            "<div class='le-two le-rad'>"
            "<div><label for='le-center'>Area center</label>"
            f"<input id='le-center' type='text' name='center' value='{esc(inputs['center'])}' maxlength='{MAX_CENTER}' "
            f"placeholder='Los Angeles, California, a ZIP code or 34.06, -118.24' autocomplete='off'{_err_attr(errors, 'center')}>"
            f"{_err_line(errors, 'center')}</div>"
            "<div><label for='le-radius'>Radius in miles</label>"
            f"<input id='le-radius' type='text' inputmode='decimal' name='radius' value='{esc(inputs['radius'])}' maxlength='6'"
            f"{_err_attr(errors, 'radius')}>{_err_line(errors, 'radius')}</div></div>"
            f"<p class='le-hint le-rad'>{city_hint} ZIP radius takes an address, a ZIP code or a point, up to 100 miles.</p>"
            + places_fields(inputs, places_msg, ak, errors) + "</div>")


PLACES_JS = """<script>(function(){var w=document.querySelector('.le-area'),k=document.getElementById('le-kind'),
b=document.getElementById('le-padd'),q=document.getElementById('le-pq'),l=document.getElementById('le-plist'),
t=document.getElementById('le-lines'),a=document.getElementById('le-padd-go');if(!w||!k)return;w.classList.add('le-js');
k.addEventListener('change',function(){w.setAttribute('data-kind',k.value);});
if(!b||!q||!l||!t||!a||!window.fetch)return;b.hidden=false;var tm=0,n=0;
q.addEventListener('input',function(){clearTimeout(tm);var v=q.value.trim();if(v.length<2)return;tm=setTimeout(function(){
var m=++n;fetch(b.getAttribute('data-src')+(b.getAttribute('data-src').indexOf('?')<0?'?':'&')+'q='+encodeURIComponent(v),
{credentials:'same-origin'}).then(function(r){return r.ok?r.json():{items:[]};}).then(function(d){if(m!==n)return;
l.textContent='';(d.items||[]).forEach(function(x){var o=document.createElement('option');o.value=x.label;l.appendChild(o);});
}).catch(function(){});},150);});
function add(){var v=q.value.trim();if(!v)return;t.value=(t.value.replace(/\\s+$/,'')+(t.value.trim()?'\\n':'')+v);q.value='';
k.value='places';w.setAttribute('data-kind','places');q.focus();}
a.addEventListener('click',add);q.addEventListener('keydown',function(e){if(e.key==='Enter'){e.preventDefault();add();}});
})();</script>"""


def places_fields(inputs, places_msg="", ak="", errors=None) -> str:
    """Round 644 (the owner's decision Oct 29 item 8): the area as lines, one per
    line: a state, county, city or congressional district, or ZIP codes. Plain
    text works with no script; with script a search box adds a place as you type
    (read from the places file on the server, ten rows at most, never the file in the page)."""
    hint = ("One per line: a state, county, city or district (\u201cTravis County, TX\u201d), ZIP codes "
            "(\u201c90012, 90013\u201d) or a radius (\u201c20 mi around 90012\u201d, sent as its ZIP codes). "
            "Each place is its own Google location.")
    return ("<div class='le-pl'>"
            "<div id='le-padd' hidden data-src='" + esc(PATH + "/places" + _q(ak)) + "'><label for='le-pq'>Add a place</label>"
            "<div class='le-padd'><input id='le-pq' type='search' list='le-plist' maxlength='100' autocomplete='off' "
            "placeholder='Type a state, county or city'><datalist id='le-plist'></datalist>"
            "<button class='btn' type='button' id='le-padd-go'>Add</button></div></div>"
            "<label for='le-lines'>Places and ZIP codes</label>"
            f"<textarea id='le-lines' class='le-short' name='area_lines' spellcheck='false' maxlength='{_area.MAX_TEXT}' "
            f"{_err_attr(errors, 'area_lines', 'le-lines-h').strip()}>{esc(inputs.get('area_lines', ''))}</textarea>"
            f"{_err_line(errors, 'area_lines')}<p class='le-hint' id='le-lines-h'>{hint}{(' ' + esc(places_msg)) if places_msg else ''}</p></div>"
            + PLACES_JS)


ADVANCED_KEYS = ("language", "url", "pts_src", "points", "keywords", "negatives", "mode", "anchor", "notes", "all_locations")


def advanced_open(inputs) -> bool:
    """Round 629: the Advanced panel opens by itself when something in it differs
    from a fresh page, so nothing a rep typed or a saved estimate holds is hidden."""
    d = default_inputs()
    for k in ADVANCED_KEYS:
        v, dv = str(inputs.get(k, "")).strip(), str(d.get(k, "")).strip()
        if k in ("language", "pts_src", "mode"):
            if v != dv:
                return True
        elif v and v != dv:   # an empty box is not a choice (a library pick starts with no website)
            return True
    return False


# Round 756 (the owner's decision Nov 10 2026, item 5): until an estimate is built
# from Spanish keywords and ads, choosing Spanish only sets the campaign's
# language target. The screen says so where the language is chosen and above the
# plans; the print and the push preview's checks say the same (render.language_text,
# push.language_findings). Nothing is blocked. The wording and the rule for when
# it applies are the package's (push.english_copy_target), so they lift out with it.
LANG_HINT = ("With {language}, the keywords and ads come from the library's {language} set on the screen, in print "
             "and in the push when every chosen category has one and there are no keyword or ad edits; otherwise "
             "they stay in English and {language} sets only the language target.")
LANG_JS = ("<script>(function(){var s=document.getElementById('le-lang'),h=document.getElementById('le-lang-h');"
           "if(!s||!h)return;function f(){var v=s.value,e=v==='English';h.hidden=e;"
           "h.textContent=e?'':h.getAttribute('data-t').split('{language}').join(v);}"
           "s.addEventListener('change',f);f();})();</script>")


def language_hint(inputs) -> str:
    """The line under the Language field: shown when the language is not English,
    and kept in step with the field by LANG_JS. Without scripts it shows what
    the server last read. For English it is hidden and empty, so the field's
    description says nothing (review R756-1)."""
    lang = inputs.get("language") or "English"
    off = lang == "English"
    return (f"<p class='le-hint le-lang-h' id='le-lang-h' data-t='{esc(LANG_HINT)}'{' hidden' if off else ''}>"
            + ("" if off else esc(LANG_HINT.format(language=lang))) + "</p>")


def language_warning(pkg) -> str:
    """The banner above the plans when the estimate targets another language
    with the English keywords and ads, else nothing."""
    name = _push.english_copy_target(pkg)
    if not name:
        return ""
    if spanish_copy(pkg, _LOG)["state"] == "shown":   # round 790: the screen shows the Spanish set
        if pkg.get("estimate_edits"):   # round 792: the edits were made on the English set
            return ("<p class='le-warn' role='alert' id='le-lang-warn'><b>The Spanish keywords and ads are shown below, "
                    "but this estimate has edits.</b> The edits were made on the English set, so the printable estimate "
                    "and the push use the English keywords and ads, and the campaign would show English ads to people "
                    "who use Google in Spanish. Nothing is blocked.</p>")
        return ("<p class='le-note' role='status' id='le-lang-warn'><b>Spanish keywords and ads.</b> The printable "
                "estimate and the push use the Spanish set shown below (the push from a version saved and approved "
                "with it). The forecast was worked out on the English keywords.</p>")
    return (f"<p class='le-warn' role='alert' id='le-lang-warn'><b>{esc(name)} is the language target only.</b> "
            f"The keywords and ads in this estimate are in English, so the campaign would show English ads to people "
            f"who use Google in {esc(name)}. The printable estimate and the push preview say the same. "
            "Nothing is blocked.</p>")


def inputs_section(inputs, csrf, area, ak="", cities=None, geo_msg="", error="", errors=None) -> str:
    """Round 629 (decisions Oct 29 item 5): step 2, Area and budget. Only what a
    rep needs is in the open: the name, who it is for, the area and the budget
    tiers. Language, website, the forecast source, the pasted points, keywords and
    exclusions to add, the mode, the anchor and the notes sit under one Advanced
    panel, closed unless one of them is set. Field names and ids are unchanged."""
    # UI round 2: a dollar sign in front of each tier, and a refused tier says so under its own box.
    tiers = "".join(f"<div><label for='le-t{i}'>Tier {i}</label><div class='le-money'><span aria-hidden='true'>$</span>"
                    f"<input id='le-t{i}' type='text' inputmode='decimal' "
                    f"name='tier{i}' value='{esc(t)}' maxlength='12'{_err_attr(errors, f'tier{i}')}></div>"
                    f"{_err_line(errors, f'tier{i}')}</div>"
                    for i, t in enumerate(inputs["tiers"], 1))
    srcs = "".join(f"<option value='{v}'{' selected' if v == inputs.get('pts_src', 'google') else ''}>{label}</option>"
                   for v, label in FORECAST_SOURCES)
    modes = "".join(f"<option value='{v}'{' selected' if v == inputs['mode'] else ''}>{label}</option>"
                    for v, label in MODES)
    adv = advanced_open(inputs) or bool(error)   # review R629-1: an error may name a field in the panel
    return ("<section class='card' aria-labelledby='le-in'><h2 id='le-in'>2. Area and budget</h2>"
            f"<form method='post' action='{esc(PATH + _q(ak))}' id='le-inform' data-turbo='false'>"
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'><input type='hidden' name='cat' value='{esc(inputs['cat'])}'>"
            + (f"<input type='hidden' name='more' value='{esc(inputs['more'])}'>" if inputs.get("more") else "")
            + many_note(inputs)
            + (f"<input type='hidden' name='estimate_id' value='{esc(inputs['estimate_id'])}'>" if inputs.get("estimate_id") else "")
            + (f"<input type='hidden' name='client' value='{esc(_estimates.client_id({'id': inputs.get('_client')}))}'>"
               if _estimates.client_id({"id": inputs.get("_client")}) else "")   # review R838-1
            + "".join(f"<input type='hidden' name='{k}' value='{esc(inputs.get(k, ''))}'>" for k in PUSH_KEYS if inputs.get(k))
            + (f"<input type='hidden' name='ad_groups' value='{esc(inputs['ad_groups'])}'>" if inputs.get("ad_groups") else "") +   # round 824: kept on Get estimate (the editor adds it)
            "<div class='le-two'>"
            "<div><label for='le-for'>Prepared for</label>"
            f"<input id='le-for' type='text' name='prepared_for' value='{esc(inputs['prepared_for'])}' maxlength='{MAX_NAME}' "
            "placeholder='Business name' autocomplete='off'></div>"
            "<div><label for='le-name'>Estimate name</label>"
            f"<input id='le-name' type='text' name='name' value='{esc(inputs['name'])}' maxlength='{MAX_NAME}' "
            "placeholder='The category name' autocomplete='off'></div></div>"
            + area_fields(inputs, cities, geo_msg, area, ak, errors) +
            "<label>Monthly budget tiers</label>"
            f"<div class='le-tiers'>{tiers}</div>"
            + tier_sets()
            + edit_fields(inputs) +
            f"<details class='le-adv' id='le-adv'{' open' if adv else ''}><summary>Advanced. Forecast inputs, language, "
            "website and notes</summary>"
            "<div class='le-two'>"
            "<div><label for='le-lang'>Language</label><select id='le-lang' name='language' aria-describedby='le-lang-h'>"
            + "".join(f"<option value='{v}'{' selected' if v == inputs['language'] else ''}>{v}</option>" for v in LANGS)
            + "</select>" + language_hint(inputs) + "</div>"
            "<div><label for='le-url'>Website (optional)</label>"
            f"<input id='le-url' type='text' inputmode='url' name='url' value='{esc(inputs['url'])}' maxlength='{MAX_URL}' "
            "placeholder='https://www.example.com' autocomplete='off'>"
            "<p class='le-hint'>The ad's final address. The push preview asks for it if empty.</p></div></div>"
            "<div class='le-two'>"
            "<div><label for='le-kw'>Keywords to add (optional)</label>"
            f"<textarea id='le-kw' class='le-short' name='keywords' spellcheck='false' aria-describedby='le-kw-h'>{esc(inputs['keywords'])}</textarea></div>"
            "<div><label for='le-neg'>Exclusions to add (optional)</label>"
            f"<textarea id='le-neg' class='le-short' name='negatives' spellcheck='false' aria-describedby='le-kw-h'>{esc(inputs['negatives'])}</textarea></div></div>"
            "<p class='le-hint' id='le-kw-h'>One per line. [exact], \"phrase\", plain words are broad; "
            "exclusions without brackets or quotes are exact.</p>"
            "<label for='le-src'>Forecast from</label>"
            f"<select id='le-src' name='pts_src' aria-describedby='le-src-h'>{srcs}</select>"
            "<p class='le-hint' id='le-src-h'>Keyword Planner for this area, or the points below when it cannot answer.</p>"
            "<label for='le-pts'>Keyword Planner forecast points (fallback)</label>"
            f"<textarea id='le-pts' name='points' spellcheck='false' aria-describedby='le-pts-h'>{esc(shown_points(inputs))}</textarea>"
            "<p class='le-hint' id='le-pts-h'>One line per run: monthly budget, clicks. Two runs per budget give the range.</p>"
            "<div class='le-two'>"
            f"<div><label for='le-mode'>Mode</label><select id='le-mode' name='mode'>{modes}</select></div>"
            "<div><label for='le-anchor'>Linear anchor budget (optional)</label>"
            f"<input id='le-anchor' type='text' inputmode='decimal' name='anchor' value='{esc(inputs['anchor'])}' "
            "maxlength='12' placeholder='Smallest forecast budget'></div></div>"
            "<label for='le-notes'>Notes for the printable estimate (optional)</label>"
            f"<textarea id='le-notes' class='le-short' name='notes' maxlength='{MAX_NOTES}'>{esc(inputs['notes'])}</textarea>"
            "<label class='le-check'><input type='checkbox' name='all_locations' value='1'"
            f"{' checked' if inputs['all_locations'] == '1' else ''}> List every city in the printable estimate</label>"
            "<p class='le-hint'>Notes (up to 22 lines) and the city or ZIP list (up to 120) each print on their own page.</p>"
            "</details>"
            "<div class='le-actions' style='margin-top:14px'><button class='btn le-go' type='submit'>Get estimate</button>"
            "<span class='le-hint' id='le-wait' role='status' hidden>Reading Keyword Planner. This can take up to 30 seconds, or up to 90 for an area of more than 20 locations.</span>"
            "<span class='le-hint le-kbd' id='le-kbd' hidden>Ctrl or Command with Enter works from any field.</span></div>"
            "</form>" + SPEED_JS + LANG_JS + FORM_JS + "</section>")


def edit_fields(inputs) -> str:
    """Round 391: remove keywords, add or remove headlines and descriptions."""
    open_ = any(inputs.get(k) for k, _l in EDIT_KEYS)
    boxes = "".join(f"<div><label for='le-{k}'>{esc(label)}</label>"
                    f"<textarea id='le-{k}' class='le-short' name='{k}' spellcheck='false' aria-describedby='le-ed-h'>"
                    f"{esc(inputs.get(k, ''))}</textarea></div>" for k, label in EDIT_KEYS)
    return (f"<details class='le-edit'{' open' if open_ else ''}><summary>Edit keywords and ad copy</summary>"
            f"<div class='le-two'>{boxes}</div>"
            "<p class='le-hint' id='le-ed-h'>One per line. Copy a keyword to remove exactly as listed under Keywords and ad "
            "copy, with its brackets or quotes. Headlines are at most 30 characters with no exclamation mark, descriptions "
            "at most 90; the ad keeps 3 to 15 headlines and 2 to 4 descriptions. Save makes a new version, which starts "
            "pending.</p></details>")


# Round 1047 (the owner, Dec 9 2026): three responsive search ads per ad group; the copy here is ad 1.
COPY_VARIANTS_NOTE = ("Each ad group sends this ad as ad 1, plus up to two variants made from these headlines and descriptions, "
                      "led by lines about what the customer gets and the ad group's own keywords. The push preview "
                      "lists every ad.")


def copy_section(pkg) -> str:
    """Round 391: what the estimate pushes, so a keyword or a line of copy can be copied into an edit box.
    Round 790: with Spanish chosen, the Spanish keywords and ads from the library, said plainly
    (`spanish_copy`); a category without a Spanish set says so and shows the English set."""
    cat = pkg.get("category") or {}
    sp = spanish_copy(pkg, _LOG)
    lang_note, title = "", "Keywords and ad copy"
    if sp["state"] == "shown":
        cat = dict(cat, positives=sp["positives"], rsa=sp["rsa"])
        title = "Keywords and ad copy, in Spanish"
        lang_note = SPANISH_SHOWN + (SPANISH_EDITS if pkg.get("estimate_edits") else "")
    elif sp["state"] == "missing":
        lang_note = spanish_missing_text(sp["names"], sp.get("several"))
    elif sp["state"] == "unreadable":
        lang_note = SPANISH_UNREADABLE
    lang_note = f"<p class='le-note le-es' role='status'>{esc(lang_note)}</p>" if lang_note else ""
    heads, descs = _push._first_rsa(cat.get("rsa"))  # noqa: SLF001 - the push's own reading of an ad
    kws = "".join(f"<li><code>{esc(k)}</code></li>" for k in cat.get("positives") or [])
    hs = "".join(f"<li>{esc(h)} <small>{len(h)}/30</small></li>" for h in heads)
    ds = "".join(f"<li>{esc(d)} <small>{len(d)}/90</small></li>" for d in descs)
    ed = pkg.get("estimate_edits") or {}
    note = ""
    if ed:
        bits = []
        for key, one, many in (("keywords_removed", "keyword removed", "keywords removed"),
                               ("headlines_added", "headline added", "headlines added"),
                               ("headlines_removed", "headline removed", "headlines removed"),
                               ("descriptions_added", "description added", "descriptions added"),
                               ("descriptions_removed", "description removed", "descriptions removed")):
            n = len(ed.get(key) or [])
            if n:
                bits.append(f"{n} {one if n == 1 else many}")
        google = str(pkg.get("forecast_points_source") or "").startswith("Google")
        clicks = ((" The clicks above are Keyword Planner's forecast for the keywords that stay." if google else
                   " The clicks above come from the forecast points as pasted, which Keyword Planner worked out for the "
                   "keyword set you ran; after removing keywords, run Keyword Planner again and paste the new points.")
                  + " The market bid is worked out over the keywords that stay." if ed.get("keywords_removed") else
                  " Ad copy does not change the forecast.")   # review R391 optional 6; round 609
        note = "<p class='le-note' role='status'>Edited: " + esc(", ".join(bits)) + "." + clicks + "</p>"
    return (f"<section class='card' aria-labelledby='le-copy'><h2 id='le-copy'>{esc(title)}</h2>" + lang_note + note +
            f"<details><summary>Keywords ({len(cat.get('positives') or [])})</summary><ul class='le-kwlist'>{kws}</ul></details>"
            f"<details><summary>Headlines ({len(heads)})</summary><ul class='le-kwlist'>{hs}</ul></details>"
            f"<details><summary>Descriptions ({len(descs)})</summary><ul class='le-kwlist'>{ds}</ul></details>"
            f"<p class='le-hint'>{esc(COPY_VARIANTS_NOTE)}</p></section>")


# Round 810 (decisions Nov 10 item 7, part 2a): the themed ad groups round 807's
# engine suggests, shown on the estimate screen. Read only: the grouping is worked
# out on each draw from the keywords the push would send for each category
# (push.ad_groups, so edits are honoured) and is never stored or sent yet; the
# printable estimate and the push still build one ad group per category until the
# rep's grouping is saved (the next rounds). Server drawn, no script: the first
# PREVIEW_KEYWORDS keywords of a group are open, the rest behind "Show all".
# Round 995 (decisions Nov 30, items 2 and 3): Save marks every new version themed, so the
# push sends these groups; a version saved before keeps one ad group per category.
ADGROUPS_SEND_TAIL = ("When you save, the push sends these ad groups. A version saved before themed ad groups still sends "
                      "one ad group per category, and the printable estimate lists the keywords by category for now.")
ADGROUPS_NOTE = ("Suggested by theme from the keywords each category sends. Each ad group gets the category's "
                 "negatives, and the forecast stays at campaign level. " + ADGROUPS_SEND_TAIL)
ADGROUPS_SPANISH = (" Grouped on the English keywords. The push groups the Spanish keywords it sends by theme too, so its "
                    "preview can differ.")   # review N995-2
# Round 820 (item 7, part 2b, slice 1): a saved version keeps its grouping
# (themes.SAVED_KEY on the estimate), so an opened version shows the groups it was
# saved with, brought in line with its keywords; Save carries them to the new version.
ADGROUPS_SAVED_NOTE = ("Ad groups your team changed are saved with this version; any others are suggested by theme from "
                       "the keywords each category sends. Each ad group gets the category's negatives, and the forecast "
                       "stays at campaign level. " + ADGROUPS_SEND_TAIL)


# Round 824 (item 7, part 2b, slice 2): the ad groups a person changed on the screen and
# has not saved yet, on the package build_package returns (never stored: Save moves them
# to themes.SAVED_KEY and drops this key).
ADGROUPS_EDITED_KEY = "_ad_groups_edited"
ADGROUPS_PROBLEMS_KEY = "_ad_groups_problems"   # review B824-2: changes left out, said on the card
ADGROUPS_LEFT_OUT = "These ad group changes could not be used and are left out: "
ADGROUPS_CHANGED_NOTE = ("Ad groups you changed here are kept with every button on this page and saved when you save a "
                         "new version; any others are suggested by theme or were saved earlier. Each ad group gets the "
                         "category's negatives, and the forecast stays at campaign level. " + ADGROUPS_SEND_TAIL)


def _edited(pkg) -> dict:
    got = pkg.get(ADGROUPS_EDITED_KEY) if isinstance(pkg, dict) else None
    return got if isinstance(got, dict) else {}


def adgroups_sources(pkg, keys=False) -> list:
    """Round 820: (category name, grouping, source) for each category the estimate sends,
    in the push's order; source is "saved" (the version's stored grouping, reconciled) or
    "suggested", and (round 824) "changed" for a grouping changed on the screen and not
    saved yet that differs from the suggestion. With keys=True each item also carries the
    category's key (themes.category_key), "" when it has none. Raises nothing: an
    unreadable estimate gives []."""
    try:
        cats = _push.ad_groups(pkg)
    except (ValueError, TypeError, AttributeError, KeyError):
        return []
    edited = _edited(pkg)
    try:
        got = _themes.groupings(cats, {**_themes.stored(pkg), **edited})
    except Exception:  # noqa: BLE001 - one category the engine cannot read must not hide the rest
        got = []
        for c in cats:
            try:
                got += _themes.groupings([c])
            except Exception:  # noqa: BLE001 - left out, never an error page
                _LOG.warning("lms: themed ad groups could not be suggested for one category")
    out = []
    for c, grouping, source in got:
        kws = _themes._keywords_of(c)  # noqa: SLF001 - the engine's own reading of a category's keywords
        if _themes.check(grouping, kws):
            continue
        key = _themes.category_key(c)
        if source == "saved" and key in edited:
            source = "suggested" if grouping == _themes.suggest(kws, str(c.get("name") or "")) else "changed"
        item = (str(c.get("name") or ""), grouping, source)
        out.append(item + (key,) if keys else item)
    return out


def adgroups_for(pkg) -> list:
    """Round 810: (category name, grouping) for each category the estimate sends, in
    the push's order (round 820: the saved grouping when the version has one)."""
    return [(name, g) for name, g, _src in adgroups_sources(pkg)]


def adgroups_to_save(pkg, previous=None) -> dict:
    """Round 820: the groupings a new version is saved with, {category id: grouping}:
    the earlier version's (`previous`, its package) reconciled to the keywords each
    category sends now, else suggested. {} when nothing can be worked out."""
    try:   # round 824: what was changed on the screen wins over the earlier version
        return _themes.for_save(_push.ad_groups(pkg), _themes.stored(previous), _edited(pkg))
    except Exception as exc:  # noqa: BLE001 - the grouping never stops a save
        _LOG.warning("lms: ad groups not saved: %s", type(exc).__name__)
        return {}


def carry_saved_adgroups(pkg, previous=None) -> dict:
    """Round 836 (Codex C824-1): a package built again from a saved version (Rerun for
    today, Get estimate on an opened version, an opened version rebuilt from its inputs)
    keeps that version's stored groupings, brought in line with the keywords each category
    sends now (themes.for_save: a removed keyword leaves its group, a new one joins the
    default group, a grouping equal to the suggestion is not kept). So the card says
    "saved" and the editor starts from the saved names, and a category posted in full
    after an edit holds them. An untouched version stores nothing and the package gets
    nothing (round 820). Returns pkg; never raises."""
    try:
        kept = _themes.for_save(_push.ad_groups(pkg), _themes.stored(previous))
        if kept and isinstance(pkg.get("estimate"), dict):
            pkg["estimate"][_themes.SAVED_KEY] = kept
    except Exception as exc:  # noqa: BLE001 - the grouping never stops an estimate
        _LOG.warning("lms: saved ad groups not carried: %s", type(exc).__name__)
    return pkg


def _adgroup_card(g, gid, level=3) -> str:
    """Round 810: one ad group as a tile of the existing .le-facts grid (no new rules: the
    estimator sheet's byte budget, rounds 776 and 780). The name is a heading by role, so the
    tile keeps the grid's own look."""
    kws = [match_of(k) for k in g.get("keywords") or []]
    chips = [f"<li>{esc(k)} <i><span class='sr-only le-sr'>match </span>{w}</i></li>" for k, w in kws]
    more = (f"<details class='le-more'><summary>Show all {len(chips):,}</summary>"
            f"<ul class='le-chips'>{''.join(chips[PREVIEW_KEYWORDS:])}</ul></details>" if len(chips) > PREVIEW_KEYWORDS else "")
    n = len(chips)
    return (f"<div class='le-ag'><b role='heading' aria-level='{level}' id='{gid}'>{esc(g.get('name', ''))}</b>"
            f"<span>{n:,} keyword{'' if n == 1 else 's'}. {esc(g.get('why') or '')}</span>"
            f"<ul class='le-chips' style='margin-top:8px'>{''.join(chips[:PREVIEW_KEYWORDS])}</ul>{more}</div>")


# Round 824 (decisions Nov 10 item 7, part 2b, slice 2): the editing screen. With script on,
# "Edit ad groups" turns each category's tiles into an editor with the engine's five edits
# (themes.apply): select keywords and move them, make a new group from them, rename, merge,
# remove an empty group, and Undo. Every change is written as one JSON object into the
# hidden ad_groups field every form of the page carries, so Get estimate, print and Save
# keep it; Save stores it (themes.for_save) and the server checks it again
# (themes.posted). Nothing is fetched: the editor works on the card's own JSON. Its few
# rules ride here, not in the main sheet (its byte budget, rounds 776 and 780).
ADGROUPS_EDIT_CSS = ("<style>.le-agtool{display:flex;flex-wrap:wrap;gap:8px;align-items:end;margin:8px 0}"
                     ".le-agtool label,.le-agrow{display:flex;flex-wrap:wrap;gap:6px;align-items:center}"
                     ".le-agx ul{max-height:260px;overflow:auto}.le-agx li label{display:flex;gap:6px;align-items:center;cursor:pointer}"
                     ".le-agx .le-agn{width:100%;font-weight:600}.le-agrow{margin-top:8px}"
                     ".le-agx select,.le-agtool select,.le-agtool input{max-width:100%}"
                     ".le-agst:empty{display:none}.le-agbar:not([hidden]){display:flex;flex-wrap:wrap;gap:8px;align-items:center}</style>")
ADGROUPS_EDIT_JS = r"""<script>(function(){
var D=document.getElementById('le-agdata'),S=D&&D.closest('section');if(!S||S.dataset.ag)return;S.dataset.ag='1';
var F=Array.from(document.querySelectorAll('input[name=ad_groups]'));
if(!F.some(function(f){return f.form&&/\/save(\?|$)/.test(f.form.getAttribute('action')||'')}))return;
var I=document.getElementById('le-inform');if(I&&!I.querySelector('input[name=ad_groups]')){var h=document.createElement('input');h.type='hidden';h.name='ad_groups';h.value=F[0].value;I.appendChild(h);F.push(h)}
var d;try{d=JSON.parse(D.textContent)}catch(e){return}
var C=d.cats,U=[],P0=F[0].value,P={},Z={},bar=S.querySelector('.le-agbar'),eb=bar.querySelector('.le-agedit');
var ub=document.createElement('button');ub.type='button';ub.className='btn ghost';ub.textContent='Undo';ub.hidden=true;ub.disabled=true;
var st=document.createElement('span');st.className='le-hint le-agst';st.setAttribute('role','status');
bar.appendChild(ub);bar.appendChild(st);bar.hidden=false;
try{P=JSON.parse(P0)||{}}catch(e){P={}}C.forEach(function(c){Z[c.k]=JSON.stringify(c.g)});
var HID=/[\p{Cc}\p{Cf}\p{Co}\p{Cs}\p{Cn}\p{Zl}\p{Zp}\u115f\u1160\u3164\uffa0]/u;
function E(t){return String(t).replace(/[&<>"']/g,function(c){return'&#'+c.charCodeAt(0)+';'})}
function N(t){return String(t==null?'':t).split(/\s+/).filter(Boolean).join(' ')}
function K(t){return N(t).normalize('NFKC').toLowerCase().replace(/\u00df/g,'ss').replace(/\u03c2/g,'\u03c3')}
function say(m){st.textContent=m}
function cp(g){return JSON.parse(JSON.stringify(g))}
function write(){var o={},n=0;C.forEach(function(c){if(JSON.stringify(c.g)!==Z[c.k]||Object.prototype.hasOwnProperty.call(P,c.k)){o[c.k]=c.g;n++}});var v=U.length&&n?JSON.stringify(o):P0;F.forEach(function(f){f.value=v})}
function nameErr(g,n,own){n=N(n);if(!n)return'An ad group needs a name.';if(Array.from(n).length>d.nmax)return'A name is at most '+d.nmax+' characters.';
if(HID.test(n))return'The name has a hidden character.';for(var i=0;i<g.groups.length;i++){if(i!==own&&K(g.groups[i].name)===K(n))return'Another ad group is called '+g.groups[i].name+'.'}return''}
function commit(ci,g,m,foc){U.push(JSON.stringify(C.map(function(c){return c.g})));C[ci].g=g;write();draw(foc);ub.disabled=false;say(m+' Save to keep it in a new version.')}
function picked(b){return Array.from(b.querySelectorAll('.le-agx input[type=checkbox]:checked')).map(function(x){return x.value})}
function move(g,keys,to){var set={};keys.forEach(function(k){set[k]=1});var got=[];
g.groups.forEach(function(x){x.keywords=x.keywords.filter(function(k){if(set[k]){got.push(k);return false}return true})});g.groups[to].keywords=g.groups[to].keywords.concat(got);return got.length}
function opts(g,skip){return g.groups.map(function(x,i){return i===skip?'':'<option value="'+i+'">'+E(x.name)+'</option>'}).join('')}
function block(ci){var c=C[ci],g=c.g,n=g.groups.length,many=C.length>1,h='';
if(many)h+='<h3 class="le-agc">'+E(c.n)+': '+n+' ad group'+(n===1?'':'s')+'</h3>';
h+='<div class="le-agtool"><label>Move selected to <select class="le-agto">'+opts(g,-1)+'</select></label><button type="button" class="btn ghost" data-a="move">Move</button>'
+'<label>New group <input class="le-agnew" maxlength="'+d.nmax+'" autocomplete="off"></label><button type="button" class="btn ghost" data-a="new">Make group from selected</button></div><div class="le-facts le-ags">';
g.groups.forEach(function(x,i){var m=x.keywords.length,dft=i===g['default'];
h+='<div class="le-ag le-agx" data-i="'+i+'" role="group" aria-label="'+E(x.name)+'"><input class="le-agn" value="'+E(x.name)+'" aria-label="Name of ad group '+(i+1)+'" maxlength="'+d.nmax+'" autocomplete="off">'
+'<span>'+m+' keyword'+(m===1?'':'s')+'.'+(dft?' Default group: new keywords join it.':'')+'</span><ul class="le-chips" style="margin-top:8px">'
+x.keywords.map(function(k){return'<li><label><input type="checkbox" value="'+E(k)+'">'+E(k)+'</label></li>'}).join('')+'</ul>';
if(n>1)h+='<p class="le-agrow">'+(dft?'':'<label>Merge into <select class="le-aginto">'+opts(g,i)+'</select></label><button type="button" class="btn ghost" data-a="merge">Merge</button>')
+(!m&&!dft?'<button type="button" class="btn ghost" data-a="remove">Remove</button>':'')+'</p>';h+='</div>'});
return h+'</div>'}
function blk(ci){return S.querySelector('.le-agb[data-agk="'+CSS.escape(C[ci].k)+'"]')}
function draw(foc){C.forEach(function(c,ci){var b=blk(ci);if(b)b.innerHTML=block(ci)});
if(foc){var b=blk(foc[0]),t=b&&(b.querySelector(foc[1])||b.querySelector('.le-agto'));if(t)t.focus()}}
eb.addEventListener('click',function(){eb.hidden=true;ub.hidden=false;draw([0,'.le-agto']);say('Tick keywords, then move them or make a new group. Rename a group in its name box.')});
ub.addEventListener('click',function(){var s=U.pop();if(!s)return;JSON.parse(s).forEach(function(g,i){C[i].g=g});write();draw();ub.disabled=!U.length;say('Undone.')});
S.addEventListener('click',function(e){var a=e.target.closest('button[data-a]');if(!a)return;var b=a.closest('.le-agb'),ci=-1;
C.forEach(function(c,i){if(c.k===b.dataset.agk)ci=i});if(ci<0)return;var g=cp(C[ci].g),act=a.dataset.a,keys=picked(b);
if(act==='move'){var to=+b.querySelector('.le-agto').value;if(!keys.length)return say('Choose at least one keyword.');
var k=move(g,keys,to);return commit(ci,g,'Moved '+k+' keyword'+(k===1?'':'s')+' to '+g.groups[to].name+'.',[ci,'[data-a=move]'])}
if(act==='new'){var nm=b.querySelector('.le-agnew').value;if(g.groups.length>=d.max)return say('At most '+d.max+' ad groups.');
var er=nameErr(g,nm,-1);if(er)return say(er);if(!keys.length)return say('Choose at least one keyword.');
g.groups.push({name:N(nm),theme:'',why:'Made by hand.',keywords:[]});move(g,keys,g.groups.length-1);return commit(ci,g,'Made '+N(nm)+'.',[ci,'[data-a=new]'])}
var i=+a.closest('.le-agx').dataset.i;
if(act==='merge'){var j=+a.closest('.le-agx').querySelector('.le-aginto').value,from=g.groups[i].name;if(i===g['default']||i===j)return;
g.groups[j].keywords=g.groups[j].keywords.concat(g.groups[i].keywords);g.groups.splice(i,1);if(g['default']>i)g['default']--;
return commit(ci,g,'Merged '+from+' into '+g.groups[j>i?j-1:j].name+'.',[ci,'.le-agto'])}
if(act==='remove'){if(i===g['default']||g.groups[i].keywords.length)return;var nm2=g.groups[i].name;g.groups.splice(i,1);if(g['default']>i)g['default']--;return commit(ci,g,'Removed '+nm2+'.',[ci,'.le-agto'])}});
S.addEventListener('change',function(e){var t=e.target;if(!t.classList||!t.classList.contains('le-agn'))return;var b=t.closest('.le-agb'),ci=-1;
C.forEach(function(c,x){if(c.k===b.dataset.agk)ci=x});if(ci<0)return;var g=cp(C[ci].g),i=+t.closest('.le-agx').dataset.i,er=nameErr(g,t.value,i);
if(er){t.value=g.groups[i].name;return say(er)}if(N(t.value)===g.groups[i].name)return;var was=g.groups[i].name;g.groups[i].name=N(t.value);commit(ci,g,'Renamed '+was+' to '+g.groups[i].name+'.',[ci,'.le-agx[data-i="'+i+'"] .le-agn'])});
})();</script>"""


def adgroups_section(pkg) -> str:
    """Round 810: the Ad groups card. Empty when no category has keywords.
    Round 824: with script on, an Edit ad groups button turns the card into the editor
    (ADGROUPS_EDIT_JS); without script the card reads as before."""
    srcs = [(name, gr, src, key) for name, gr, src, key in adgroups_sources(pkg, keys=True) if _themes.buildable(gr)]
    found = [(name, gr) for name, gr, _src, _k in srcs]
    if not found:
        return ""
    kinds = {src for _n, _g, src, _k in srcs}
    total = sum(len(_themes.buildable(gr)) for _n, gr in found)
    blocks, data = [], []
    for ci, (name, gr, _src, key) in enumerate(srcs, 1):
        built = [g for g in gr["groups"] if g["keywords"]]
        level = 4 if len(found) > 1 else 3   # review N810-1: no skipped heading level under the card's h2
        cards = "".join(_adgroup_card(g, f"le-ag-{ci}-{gi}", level) for gi, g in enumerate(built, 1))
        head = (f"<h3 class='le-agc'>{esc(name or 'Category')}: {len(built)} ad group{'' if len(built) == 1 else 's'}"
                "</h3>" if len(found) > 1 else "")
        kattr = f" data-agk='{esc(key)}'" if key else ""
        blocks.append(f"<div class='le-agb'{kattr}>{head}<div class='le-facts le-ags'>{cards}</div></div>")
        if key:
            data.append({"k": key, "n": name or "Category", "g": gr})
    spanish = ""
    try:
        if spanish_copy(pkg, _LOG).get("state") == "shown":
            spanish = ADGROUPS_SPANISH
    except Exception:  # noqa: BLE001 - the note is optional
        spanish = ""
    word = ("changed, not saved yet" if kinds == {"changed"} else "saved" if kinds == {"saved"}
            else "suggested" if kinds == {"suggested"} else "changed, saved or suggested" if "changed" in kinds
            else "saved or suggested")
    lead = f"{total:,} ad group{'' if total == 1 else 's'} {word}. "   # review N820-7: a mix says so
    note = (ADGROUPS_CHANGED_NOTE if "changed" in kinds else ADGROUPS_NOTE if kinds == {"suggested"}
            else ADGROUPS_SAVED_NOTE)
    edit = ""
    if data:
        blob = json.dumps({"max": _themes.GROUPS_MAX, "nmax": _themes.NAME_MAX, "cats": data},
                          ensure_ascii=True, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        edit = (f"<p class='le-agbar' hidden><button type='button' class='btn ghost le-agedit'>Edit ad groups</button></p>"
                f"<script type='application/json' id='le-agdata'>{blob}</script>" + ADGROUPS_EDIT_CSS + ADGROUPS_EDIT_JS)
    probs = pkg.get(ADGROUPS_PROBLEMS_KEY) if isinstance(pkg, dict) else None
    warn = (f"<p class='le-note' role='alert'>{esc(ADGROUPS_LEFT_OUT + ' '.join(str(x) for x in probs[:3]))}</p>"
            if isinstance(probs, list) and probs else "")
    return ("<section class='card le-adg' aria-labelledby='le-adg'><h2 id='le-adg'>Ad groups</h2>"
            f"<p class='le-hint'>{esc(lead + note + spanish)}</p>" + warn + edit + "".join(blocks) + "</section>")


# ---------------------------------------------------------------------------
# Round 744: the budget explorer (interactive what if) and faster entry.
# The explorer reads the same fitted curve the plans came from (forecast.plan's
# model) and answers any budget in the browser with the same arithmetic as
# forecast.py: clicks, the likely range, cost per click, the cost of the next
# click, the zone and leads at a rate the rep sets. It never asks Google, saves
# nothing and sends nothing; "Use as tier" only fills the step 2 form, and the
# plans change when the rep presses Get estimate. With the default market bid
# (round 716) it shows no zone, no limits and no cost of the next click.
EXPLORER_MAX = 500000
EXPLORER_STEP = 50


def _limit_budget(f, key) -> float:
    """Round 859 (HANDOFF question 26): a limit's budget, or 0 when there is none above the
    floor of the search (the forecast flags it none_above_floor), so no band or marker is
    drawn as if the floor were a limit."""
    lim = f.get(key) or {}
    if lim.get("none_above_floor"):
        return 0.0
    v = lim.get("budget")
    return float(v) if v is not None else 0.0


def explorer_data(pkg, f) -> dict:
    m = f["model"]
    default_bid = _render.market_is_default(pkg)
    tiers = [float(t["budget"]) for t in f["tiers"]]
    eff, comp = _limit_budget(f, "efficient_limit"), _limit_budget(f, "competitive_limit")
    tested = [float(b) for b in (m.get("budgets_tested") or [])]
    # The window: past the largest plan and, when zones are shown, past the competitive
    # limit, so the plans are not crowded into a corner by one far forecast run. Without
    # zones, out to the largest budget that was actually forecast.
    top = max([max(tiers) * 1.5, 2000.0] + ([comp * 1.15] if not default_bid else tested[-1:]))
    hi = int(min(EXPLORER_MAX, math.ceil(top / 1000.0) * 1000))
    pts = []
    for p in (pkg.get("forecast_points") or [])[:60]:
        try:
            b, c = float(p["budget"]), float(p["clicks"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(b) and math.isfinite(c):
            pts.append([round(b, 2), round(c, 2)])
    # Review F3: only an efficient tier is called recommended here. Round 859 (question 26)
    # removed the first tier fallback from the forecast itself; the zone check stays.
    rec = next((i for i, t in enumerate(f["tiers"]) if t.get("recommended") and t.get("zone") == "efficient"), None)
    return {"curve": m["curve"], "params": [float(v) for v in m["params"]],
            "low": float(m["low_ratio"]), "high": float(m["high_ratio"]),
            "bid": None if default_bid else float(f["market_bid"]),
            "eff": None if default_bid else eff, "comp": None if default_bid else comp,
            "tiers": tiers, "rec": None if default_bid else rec, "mode": f["mode"],
            "anchor": float(f["conservative"]["linear_anchor"]), "div": float(f["conservative"]["divisor"]),
            "min": _forecast.MIN_BUDGET, "max": hi, "step": EXPLORER_STEP, "points": pts,
            "google": str(pkg.get("forecast_points_source") or "").startswith("Google"),
            "rates": [float(r) for r in (pkg.get("lead_rates") or _forecast.DEFAULT_LEAD_RATES)]}


def explorer_section(pkg, f, inputs) -> str:
    d = explorer_data(pkg, f)
    start = d["tiers"][d["rec"] if d["rec"] is not None else 0]
    start = float(min(max(start, d["min"]), d["max"]))
    rate = d["rates"][len(d["rates"]) // 2] * 100 if d["rates"] else 5.0
    # A plan above the window cannot be shown at its own budget, so its jump is off
    # and says why (review F2), never a figure for some other budget under its name.
    jumps = "".join((f"<button type='button' class='le-bxj' data-b='{esc(b)}'>Plan {i} <span>{_money(b)}</span></button>"
                     if b <= d["max"] else
                     f"<button type='button' class='le-bxj' disabled>Plan {i} <span>{_money(b)}, above {_money(d['max'])}</span></button>")
                    for i, b in enumerate(d["tiers"], 1))
    # Round 859 (review B859-1): a limit with no budget above the floor (0 here) gets no jump,
    # never a "$0" button under the screen's "None above $500".
    if d["eff"] is not None and d["eff"] > 0:
        jumps += f"<button type='button' class='le-bxj' data-b='{esc(d['eff'])}'>Efficient limit <span>{_money(d['eff'])}</span></button>"
    if d["comp"] is not None and d["comp"] > 0:
        jumps += f"<button type='button' class='le-bxj' data-b='{esc(d['comp'])}'>Competitive limit <span>{_money(d['comp'])}</span></button>"
    use = "".join(f"<button type='button' class='btn ghost le-bxu' data-t='{i}'>Tier {i}</button>"
                  for i in range(1, len(d["tiers"]) + 1))
    zone_rows = ("" if d["bid"] is None else
                 "<div><dt>Cost of the next click</dt><dd id='le-bxmc'></dd></div>"
                 "<div><dt>Zone</dt><dd id='le-bxz'></dd></div>")
    cons_row = "<div><dt>Conservative</dt><dd id='le-bxcons'></dd></div>" if d["mode"] == "both" else ""
    legend = ("<span><i class='ln'></i>Expected</span><span><i class='bd'></i>" + ("Conservative range" if d["mode"] == "conservative" else "Likely range") + "</span>"
              + (f"<span><i class='dt'></i>{'Google forecast runs' if d['google'] else 'Entered forecast points'}</span>")
              + "<span><i class='pl'></i>Your plans</span>"
              + ("" if d["bid"] is None else "<span><i class='ze'></i>Efficient</span><span><i class='zc'></i>Competitive</span>"
                                             "<span><i class='zd'></i>Diminishing returns</span>"))
    return ("<section class='card le-bx' id='le-bx' aria-labelledby='le-bxh' hidden "
            f"data-m='{esc(json.dumps(d, separators=(',', ':')))}'>"
            "<div class='le-bxhead'><h2 id='le-bxh'>Budget explorer</h2>"
            "<span class='le-hint'>Try any budget. Nothing changes until you use it as a tier and get the estimate again.</span></div>"
            "<div class='le-bxgrid'>"
            "<div class='le-bxchart'><svg id='le-bxsvg' viewBox='0 0 640 340' role='img' "
            "aria-label='Expected clicks a month by monthly budget'></svg>"
            f"<div class='le-bxleg'>{legend}</div></div>"
            "<div class='le-bxside'>"
            "<label for='le-bxn'>Monthly budget</label>"
            f"<div class='le-bxbud'><span aria-hidden='true'>$</span><input id='le-bxn' type='text' inputmode='decimal' value='{start:g}' "
            "maxlength='12' autocomplete='off' aria-describedby='le-bxbh'></div>"
            f"<input id='le-bxb' type='range' min='{d['min']}' max='{d['max']}' step='{d['step']}' value='{start:g}' "
            "aria-label='Monthly budget slider'>"
            f"<p class='le-hint' id='le-bxbh'>{_money(d['min'])} to {_money(d['max'])}. Arrow keys move {_money(d['step'])}.</p>"
            f"<div class='le-bxjumps' role='group' aria-label='Jump to'>{jumps}</div>"
            "<div class='le-bxbig'><b id='le-bxc'></b><span id='le-bxcl'></span></div>"
            "<dl class='le-bxout' id='le-bxout'>"
            + ("" if d["mode"] == "conservative" else   # Conservative mode shows no Regular figure (round 319)
               "<div><dt>Likely range</dt><dd id='le-bxr'></dd></div>") +
            "<div><dt>Cost per click</dt><dd id='le-bxcpc'></dd></div>"
            + cons_row + zone_rows +
            "</dl>"
            "<label for='le-bxrate'>Clicks that become leads</label>"
            f"<div class='le-bxrate'><input id='le-bxrate' type='range' min='1' max='20' step='0.5' value='{rate:g}'>"
            "<output id='le-bxrv' for='le-bxrate'></output></div>"
            "<dl class='le-bxout'><div><dt>Leads a month</dt><dd id='le-bxl'></dd></div>"
            "<div><dt>Cost per lead</dt><dd id='le-bxcpl'></dd></div></dl>"
            "</div></div>"
            "<h3 class='le-bxh3'>Against your plans</h3>"
            "<div class='le-scroll' tabindex='0' role='region' aria-label='Against your plans'><table class='le-zips le-bxcmp'><thead><tr><th>Plan</th><th class='num'>Budget</th>"
            f"<th class='num'>{'Clicks, high end' if d['mode'] == 'conservative' else 'Clicks'}</th><th class='num'>Budget change</th><th class='num'>Click change</th>"
            "<th class='num'>Each extra click</th></tr></thead><tbody id='le-bxcmp'></tbody></table></div>"
            f"<div class='le-bxuse'><span>Use this budget as</span>{use}"
            "<span class='le-bxnote' id='le-bxnote' role='status'></span>"
            "<button class='btn le-go' type='submit' form='le-inform' id='le-bxgo' hidden>Get estimate</button></div>"
            "</section>" + EXPLORER_JS)


# edge(p): where the cost of the next click crosses a price inside the window (the bands use the zone's own rule).
EXPLORER_JS = r"""<script>
(function(){
var S=document.getElementById('le-bx');if(!S||S.dataset.on)return;S.dataset.on='1';
var D;try{D=JSON.parse(S.getAttribute('data-m'));}catch(e){return;}
function $(i){return document.getElementById(i);}
var svg=$('le-bxsvg'),rng=$('le-bxb'),box=$('le-bxn'),rate=$('le-bxrate'),NS='http://www.w3.org/2000/svg';
if(!svg||!rng||!box||!svg.createSVGPoint)return;
function clicksAt(b){b=+b;return D.curve==='power'?D.params[0]*Math.pow(b,D.params[1]):D.params[0]*Math.log1p(b/D.params[1]);}
function marginal(b){var h=Math.max(1e-6,b<1000?Math.min(1,b/2):b*1e-3),lo=Math.max(b-h,0),dc=clicksAt(b+h)-clicksAt(lo);return dc>0?(b+h-lo)/dc:Infinity;}
function consHigh(b){return b>=D.anchor?clicksAt(b):clicksAt(D.anchor)*b/D.anchor;}
var CM=D.mode==='conservative';
function edge(p){if(marginal(D.min)>p)return 0;if(marginal(XM)<=p)return XM;var lo=D.min,hi=XM,i,m;for(i=0;i<60;i++){m=(lo+hi)/2;if(marginal(m)>p)hi=m;else lo=m;}return lo;}
function zone(b){var mc=marginal(b);return mc<=D.bid?'efficient':mc<=2*D.bid?'competitive':'diminishing';}
var ZL={efficient:'Efficient',competitive:'Competitive',diminishing:'Diminishing returns'};
function money(v,d){if(!isFinite(v))return 'unknown';return '$'+(+v).toLocaleString('en-US',{minimumFractionDigits:d||0,maximumFractionDigits:d||0});}
function rnd(v){var s=Math.abs(v)>=100?10:1;return (s*Math.round(v/s)).toLocaleString('en-US');}
function signed(v,f){return (v>0?'+':v<0?'−':'')+f(Math.abs(v));}
function el(n,a,t){var e=document.createElementNS(NS,n);for(var k in a)e.setAttribute(k,a[k]);if(t!=null)e.textContent=t;return e;}
var W=640,H=340,L=54,R=14,T=16,B=36,PW=W-L-R,PH=H-T-B,XM=D.max,small=null;
function size(){var s=(svg.getBoundingClientRect().width||640)<470;if(s===small)return false;small=s;W=s?360:640;H=s?300:340;L=s?46:54;PW=W-L-R;PH=H-T-B;svg.setAttribute('viewBox','0 0 '+W+' '+H);return true;}
var YM=Math.max(clicksAt(XM)*D.high,1);D.points.forEach(function(p){if(p[0]<=XM&&p[1]>YM)YM=p[1];});YM*=1.06;
function X(b){return L+PW*b/XM;}function Y(c){return T+PH*(1-c/YM);}
function nice(v){var p=Math.pow(10,Math.floor(Math.log10(v))),f=v/p;return (f<1.5?1:f<3.5?2:f<7.5?5:10)*p;}
function path(fn){var s='',n=96,i,b;for(i=0;i<=n;i++){b=XM*i/n;s+=(i?'L':'M')+X(b).toFixed(1)+' '+Y(fn(b)).toFixed(1);}return s;}
function short(v){return v>=1000?'$'+(v/1000).toLocaleString('en-US',{maximumFractionDigits:1})+'k':'$'+v;}
function draw(){
 while(svg.firstChild)svg.removeChild(svg.firstChild);
 if(D.bid!=null){var e=edge(D.bid),c=Math.max(edge(2*D.bid),e);
  svg.appendChild(el('rect',{x:X(0),y:T,width:Math.max(X(e)-X(0),0),height:PH,'class':'ze'}));
  if(c>e)svg.appendChild(el('rect',{x:X(e),y:T,width:X(c)-X(e),height:PH,'class':'zc'}));
  if(XM>c)svg.appendChild(el('rect',{x:X(c),y:T,width:X(XM)-X(c),height:PH,'class':'zd'}));}
 var ys=nice(YM/4),v;for(v=0;v<=YM;v+=ys){svg.appendChild(el('line',{x1:L,x2:W-R,y1:Y(v),y2:Y(v),'class':'gr'}));
  svg.appendChild(el('text',{x:L-8,y:Y(v)+4,'class':'ax r'},v.toLocaleString('en-US')));}
 var xs=nice(XM/(small?3:5));for(v=0;v<=XM;v+=xs){svg.appendChild(el('text',{x:X(v),y:H-B+18,'class':'ax m'},short(v)));}
 svg.appendChild(el('text',{x:W-R,y:H-4,'class':'ax r'},'Monthly budget'));
 var up='',dn='',n=64,i,b;for(i=0;i<=n;i++){b=XM*i/n;up+=(i?'L':'M')+X(b).toFixed(1)+' '+Y(CM?consHigh(b):clicksAt(b)*D.high).toFixed(1);}
 for(i=n;i>=0;i--){b=XM*i/n;dn+='L'+X(b).toFixed(1)+' '+Y(CM?consHigh(b)/D.div:clicksAt(b)*D.low).toFixed(1);}
 svg.appendChild(el('path',{d:up+dn+'Z','class':'band'}));
 svg.appendChild(el('path',{d:path(CM?consHigh:clicksAt),'class':'curve'}));
 D.points.forEach(function(p){if(p[0]<=XM)svg.appendChild(el('circle',{cx:X(p[0]),cy:Y(Math.min(p[1],YM)),r:3,'class':'run'}));});
 D.tiers.forEach(function(t,i){if(t>XM)return;var g=el('g',{'class':'tier'+(D.rec===i?' rec':'')});
  var ty=Y(CM?consHigh(t):clicksAt(t));g.appendChild(el('line',{x1:X(t),x2:X(t),y1:ty,y2:T+PH}));g.appendChild(el('circle',{cx:X(t),cy:ty,r:5}));
  g.appendChild(el('text',{x:X(t),y:ty-10,'class':'ax m b'},'Plan '+(i+1)));svg.appendChild(g);});
 mk=el('g',{'class':'mark'});mk.appendChild(el('line',{y1:T,y2:T+PH}));mk.appendChild(el('circle',{r:7}));svg.appendChild(mk);
}
var mk,cur=+rng.value;
function lim(b){return Math.min(Math.max(b,D.min),D.max);}
function clamp(b){return lim(Math.round(b/D.step)*D.step);}
function show(b,from){
 cur=b;if(from!=='range')rng.value=b;if(from!=='box')box.value=b.toLocaleString('en-US',{maximumFractionDigits:2});
 var c=clicksAt(b),hi=consHigh(b),lo=hi/D.div,r=(+rate.value)/100,cons=D.mode==='conservative';
 $('le-bxc').textContent=cons?rnd(lo)+' to '+rnd(hi):rnd(c);
 $('le-bxcl').textContent=cons?'click range a month (Conservative)':'expected clicks a month';
 var rr=$('le-bxr');if(rr)rr.textContent=rnd(c*D.low)+' to '+rnd(c*D.high);
 var per=cons?hi:c;$('le-bxcpc').textContent=per>0?money(b/per,2):'unknown';
 if($('le-bxcons'))$('le-bxcons').textContent=rnd(lo)+' to '+rnd(hi);
 if(D.bid!=null){var z=zone(b),zz=$('le-bxz');$('le-bxmc').textContent=money(marginal(b),2);zz.textContent=ZL[z];zz.className='z-'+z;S.setAttribute('data-zone',z);}
 var base=cons?lo:c,leads=base*r;$('le-bxrv').textContent=(+rate.value)+'%';
 $('le-bxl').textContent=cons?Math.round(lo*r).toLocaleString('en-US')+' to '+Math.round(hi*r).toLocaleString('en-US'):Math.round(leads).toLocaleString('en-US');
 $('le-bxcpl').textContent=cons?(lo*r>=0.5?money(b/(hi*r),0)+' to '+money(b/(lo*r),0):'unknown'):(leads>=0.5?money(b/leads,0):'unknown');
 var tb=$('le-bxcmp');tb.textContent='';
 D.tiers.forEach(function(t,i){var tc=cons?consHigh(t):clicksAt(t),db=b-t,dcl=(cons?hi:c)-tc,tr=document.createElement('tr');
  function td(x,n){var e=document.createElement(n?'td':'th');if(n)e.className='num';else e.scope='row';e.textContent=x;tr.appendChild(e);}
  td('Plan '+(i+1)+(D.rec===i?' (recommended)':''),0);td(money(t),1);td(rnd(tc),1);
  td(db?signed(db,money):'same',1);td(db?signed(dcl,rnd):'same',1);
  td(db&&Math.abs(dcl)>=0.5?money(db/dcl,2):'',1);tb.appendChild(tr);});
 if(mk){mk.setAttribute('transform','translate('+X(b).toFixed(1)+' 0)');mk.lastChild.setAttribute('cy',Y(cons?hi:c).toFixed(1));}
}
function parse(s){var v=parseFloat(String(s).replace(/[$,\s]/g,''));return isFinite(v)?v:NaN;}
rng.addEventListener('input',function(){show(+rng.value,'range');});
box.addEventListener('input',function(){var v=parse(box.value);if(v>=D.min&&v<=D.max)show(v,'box');});
box.addEventListener('change',function(){var v=parse(box.value);show(lim(isFinite(v)?v:cur));});
box.addEventListener('keydown',function(e){if(e.key==='Enter'){e.preventDefault();box.blur();}
 else if(e.key==='ArrowUp'||e.key==='ArrowDown'){e.preventDefault();show(clamp(cur+(e.key==='ArrowUp'?1:-1)*D.step*(e.shiftKey?10:1)));}});
rate.addEventListener('input',function(){show(cur);});
S.addEventListener('click',function(e){var t=e.target.closest?e.target.closest('button'):null;if(!t)return;
 if(t.classList.contains('le-bxj')){show(lim(+t.getAttribute('data-b')));rng.focus();}
 else if(t.classList.contains('le-bxu')){var n=t.getAttribute('data-t'),inp=document.getElementById('le-t'+n);if(!inp)return;
  inp.value=String(cur);inp.dispatchEvent(new Event('input',{bubbles:true}));inp.classList.add('le-changed');
  $('le-bxnote').textContent='Tier '+n+' is now '+money(cur)+'. Get the estimate to update the plans.';$('le-bxgo').hidden=false;}});
function at(e){var p=svg.createSVGPoint();p.x=e.clientX;p.y=e.clientY;var m=svg.getScreenCTM();if(!m)return cur;
 return clamp((p.matrixTransform(m.inverse()).x-L)/PW*XM);}
var drag=false;
svg.addEventListener('pointerdown',function(e){drag=true;try{svg.setPointerCapture(e.pointerId);}catch(x){}show(at(e));e.preventDefault();});
svg.addEventListener('pointermove',function(e){if(drag)show(at(e));});
['pointerup','pointercancel'].forEach(function(n){svg.addEventListener(n,function(){drag=false;});});
S.hidden=false;size();draw();show(lim(+box.value.replace(/,/g,'')||cur));
window.addEventListener('resize',function(){if(size()){draw();show(cur);}});
})();
</script>"""


# Round 744: faster entry in step 2. Quick budget sets fill the three tiers, Ctrl or
# Command with Enter gets the estimate from any field, and the button says it is
# working (a Keyword Planner read can take up to 30 seconds) and takes one press.
TIER_SETS = ((1000, 2500, 5000), (2500, 5000, 10000), (5000, 10000, 20000), (10000, 25000, 50000))


def tier_sets() -> str:
    return ("<div class='le-sets' id='le-sets' hidden role='group' aria-label='Quick budget sets'><span>Quick sets</span>"
            + "".join(f"<button type='button' class='le-bxj' data-set='{','.join(str(v) for v in s)}'>"
                      f"{' / '.join(_money(v) for v in s)}</button>" for s in TIER_SETS)
            + "</div>")


SPEED_WAIT_MS = (FORECAST_SPLIT_DEADLINE_MAX + 5) * 1000   # round 861: a little past the longest read, a split area's included
# A load the person stopped, or one that never answered, leaves the page in place: the one press
# guard lets go a little after the longest Keyword Planner wait, and at once on a return through
# the browser's back button (the pageshow listener at the end of the script).
SPEED_JS = r"""<script>
(function(){var WAIT_MS=__WAIT__;
var f=document.getElementById('le-inform');if(!f||f.dataset.fast)return;f.dataset.fast='1';
var sets=document.getElementById('le-sets');
if(sets){sets.hidden=false;sets.addEventListener('click',function(e){var b=e.target.closest?e.target.closest('button[data-set]'):null;if(!b)return;
 b.getAttribute('data-set').split(',').forEach(function(v,i){var t=document.getElementById('le-t'+(i+1));if(t){t.value=v;t.classList.add('le-changed');}});});}
f.addEventListener('keydown',function(e){if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)){e.preventDefault();
 if(f.requestSubmit)f.requestSubmit();else f.submit();}});
var kb=document.getElementById('le-kbd');if(kb)kb.hidden=false;
var sent=false,timer=0;
function free(){sent=false;clearTimeout(timer);
 var bs=document.querySelectorAll('.le-busy');for(var i=0;i<bs.length;i++){bs[i].removeAttribute('aria-busy');bs[i].classList.remove('le-busy');bs[i].textContent='Get estimate';}
 var n=document.getElementById('le-wait');if(n)n.hidden=true;}
f.addEventListener('submit',function(e){if(sent){e.preventDefault();return;}sent=true;
 var bs=document.querySelectorAll("button[form='le-inform'],#le-inform button.le-go");
 for(var i=0;i<bs.length;i++){bs[i].setAttribute('aria-busy','true');bs[i].classList.add('le-busy');bs[i].textContent='Getting the estimate';}
 var n=document.getElementById('le-wait');if(n)n.hidden=false;
 timer=setTimeout(free,WAIT_MS);});
window.addEventListener('pageshow',function(e){if(e.persisted&&document.getElementById('le-inform')===f)free();});
})();
</script>"""


SPEED_JS = SPEED_JS.replace("__WAIT__", str(SPEED_WAIT_MS))

# UI round 2 (the UI plan, round 758): the folded steps open for a step link and for the explorer's
# Use as tier, so the tier that was just set is in view. With no script the summary line opens them.
# Round 765: the steps open above the Use as tier button just pressed, so the script puts the button
# back where it was on the screen, at once and again on the next two frames (no browser's scroll
# anchoring is counted on). The Edit button takes the keyboard from the line and says open or closed.
FORM_JS = ("<script>(function(){var F=document.getElementById('le-fold');if(!F||F.dataset.on)return;F.dataset.on=1;"
           "var B=F.querySelector('summary button');function s(){B.setAttribute('aria-expanded',F.open);}"
           "if(B){B.tabIndex=0;B.parentNode.tabIndex=-1;s();F.addEventListener('toggle',s);"
           "B.addEventListener('click',function(e){e.preventDefault();F.open=!F.open;s();});}"
           "document.addEventListener('click',function(e){"
           "var t=e.target.closest(\".le-bxu,a[href='#le-s1'],a[href='#le-s2']\");if(!t||F.open)return;"
           "var y=t.getBoundingClientRect().top,n=t.matches('.le-bxu')?3:0;F.open=!0;"
           "(function k(){if(n-->0){scrollBy({top:t.getBoundingClientRect().top-y,behavior:'instant'});"
           "requestAnimationFrame(k);}})();});})();</script>")


EXPLORER_CSS = """
.le-bxhead{display:flex;gap:6px 14px;align-items:baseline;flex-wrap:wrap}.le-bxhead h2{margin:0}
.le-bxgrid{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(250px,1fr);gap:20px;margin-top:12px;align-items:start}
@media (max-width:820px){.le-bxgrid{grid-template-columns:minmax(0,1fr)}}
.le-bxchart svg{display:block;width:100%;height:auto;touch-action:none;cursor:ew-resize;border:1px solid var(--le-line);border-radius:10px;background:var(--le-card)}
.le-bxchart .gr{stroke:var(--le-line);stroke-width:1}
.le-bxchart .ax{font:500 11px system-ui,sans-serif;fill:var(--le-muted)}.le-bxchart .ax.r{text-anchor:end}.le-bxchart .ax.m{text-anchor:middle}
.le-bxchart .ax.b{font-weight:700;fill:var(--le-ink)}
.le-bxchart .ze{fill:var(--pos);fill-opacity:.09}.le-bxchart .zc{fill:var(--warn);fill-opacity:.1}.le-bxchart .zd{fill:var(--neg);fill-opacity:.08}
.le-bxchart .band{fill:var(--le-primary);fill-opacity:.14;stroke:none}
.le-bxchart .curve{fill:none;stroke:var(--le-primary);stroke-width:2.5;stroke-linecap:round}
.le-bxchart .run{fill:var(--le-card);stroke:var(--le-muted);stroke-width:1.5}
.le-bxchart .tier line{stroke:var(--le-muted);stroke-width:1;stroke-dasharray:3 3}
.le-bxchart .tier circle{fill:var(--le-card);stroke:var(--le-ink);stroke-width:2}
.le-bxchart .tier.rec circle{fill:var(--le-primary);stroke:var(--le-primary)}
.le-bxchart .mark line{stroke:var(--le-ink);stroke-width:1.5}
.le-bxchart .mark circle{fill:var(--le-ink);stroke:var(--le-card);stroke-width:3}
.le-bxleg{display:flex;flex-wrap:wrap;gap:4px 14px;margin-top:8px;color:var(--le-muted)}
.le-bxleg span{display:inline-flex;align-items:center;gap:6px}
.le-bxleg i{display:inline-block;width:14px;height:10px;border-radius:2px}
.le-bxleg .ln{height:3px;background:var(--le-primary)}.le-bxleg .bd{background:var(--le-primary);opacity:.25}
.le-bxleg .dt{width:8px;height:8px;border-radius:50%;border:1.5px solid var(--le-muted)}
.le-bxleg .pl{width:9px;height:9px;border-radius:50%;border:2px solid var(--le-ink)}
.le-bxleg .ze{background:var(--pos);opacity:.3}.le-bxleg .zc{background:var(--warn);opacity:.3}.le-bxleg .zd{background:var(--neg);opacity:.3}
.le-bxside label:first-child{margin-top:0}
.le-bxbud{display:flex;align-items:center;gap:6px;font-size:1.5rem;font-weight:700}
.le .le-bxbud input{font-size:1.5rem;font-weight:700;padding:4px 10px;font-variant-numeric:tabular-nums}
.le-bx input[type=range]{display:block;width:100%;height:24px;margin:6px 0 5px;accent-color:var(--le-primary)}
.le-bxjumps,.le-sets{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;align-items:center}
.le-sets>span{font-size:.78rem;color:var(--le-muted);font-weight:600}
.le-bxj{font:inherit;font-weight:600;color:var(--le-ink);background:var(--le-soft);border:1px solid var(--le-line);
 border-radius:999px;padding:4px 10px;cursor:pointer}
.le-bxj span{font-weight:500;color:var(--le-muted);margin-left:2px}
.le-bxj:hover{border-color:var(--le-primary)}
.le-bxbig{margin-top:14px;padding-top:12px;border-top:1px solid var(--le-line)}
.le-bxbig b{display:block;font-size:2rem;line-height:1.1;font-variant-numeric:tabular-nums}
.le-bxbig span{font-size:.78rem;color:var(--le-muted)}
.le-bxout{display:grid;gap:4px;margin:10px 0 0;font-size:.86rem}
.le-bxout div{display:flex;justify-content:space-between;gap:12px}
.le-bxout dt{color:var(--le-muted)}.le-bxout dd{margin:0;font-weight:600;font-variant-numeric:tabular-nums;text-align:right}
.le-bxrate{display:flex;align-items:center;gap:10px}.le-bxrate input[type=range]{margin:6px 0 -4px;flex:1}
.le-bxrate output{font-weight:700;min-width:3.2em;text-align:right;font-variant-numeric:tabular-nums}
.le-bxh3{font-size:.74rem;text-transform:uppercase;letter-spacing:.04em;color:var(--le-muted);margin:18px 0 0}
.le-bxcmp th,.le-bxcmp td{padding:6px 8px;border-bottom:1px solid var(--le-line);text-align:left;white-space:nowrap}
.le-bxcmp thead th{font-size:.74rem;color:var(--le-muted);font-weight:600}
.le-bxuse{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:14px;font-size:.84rem}
.le-bxuse>span:first-child{color:var(--le-muted);font-weight:600}.le-bxuse .btn{margin:0}
.le-bxnote{color:var(--le-ink);font-weight:600}
.le input.le-changed{border-color:var(--le-primary);box-shadow:0 0 0 2px var(--le-soft)}
.le .btn.le-busy{opacity:.75;cursor:progress}
.le .btn.le-busy::after{content:'';width:12px;height:12px;border-radius:50%;border:2px solid currentColor;border-right-color:transparent;
 animation:le-spin .7s linear infinite}
@keyframes le-spin{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.le .btn.le-busy::after{animation:none}}
.le-plan[data-zone]{border-top-width:4px}
.le-plan[data-zone=efficient]{border-top-color:var(--pos)}.le-plan[data-zone=competitive]{border-top-color:var(--warn)}
.le-plan[data-zone=diminishing]{border-top-color:var(--neg)}
.le-meter{position:relative;height:6px;border-radius:3px;background:var(--inset);margin-top:12px;overflow:hidden}
.le-meter i{position:absolute;inset:0 auto 0 0;border-radius:3px;background:var(--muted)}
.le-plan[data-zone=efficient] .le-meter i{background:var(--pos)}.le-plan[data-zone=competitive] .le-meter i{background:var(--warn)}
.le-plan[data-zone=diminishing] .le-meter i{background:var(--neg)}
.le-meter u{position:absolute;top:0;bottom:0;width:2px;background:var(--text);opacity:.55}
.le-meterl{display:flex;justify-content:space-between;color:var(--muted);margin-top:3px}
.le-bxuse [hidden],.le-sets[hidden],#le-wait[hidden],#le-kbd[hidden],.le-bx[hidden]{display:none}
.le-kbd{margin-left:auto}
@media (max-width:700px){.le-kbd{display:none}}
@media print{.le-bx,.le-sets{display:none}}
"""

CSS = CSS.replace("</style>", EXPLORER_CSS + "</style>")

# UI round 1 (the UI plan, section 4): the shared foundation (type, focus, targets, motion), the
# stepper and the result. Kept last in the sheet: these rules win by order, not by weight.
UI_CSS = """
.le{--le-fs-xs:.75rem;--le-fs-sm:.8125rem;--le-fs-xl:1.25rem;--le-fs-num:2.25rem;
 --le-r1:8px;--le-r2:12px;--le-tap:40px;--le-shadow:0 6px 16px rgba(16,24,40,.1);--le-fast:120ms}
@media (pointer:coarse){.le{--le-tap:44px}}
.le .le-hint,.le label{font-size:var(--le-fs-sm)}
.le-chips i,.le-meterl,.le-cats a small,.le-path,.le-saved small,.le-picked small,.le-bxleg,.le-bxj,.le-pn,.le-badge,.le-steps .n{font-size:var(--le-fs-xs)}
.le .btn{font-size:var(--le-fs-sm);min-height:var(--le-tap);border-radius:var(--le-r1)}
.le select,.le input[type=text],.le input[type=search]{min-height:var(--le-tap)}
.le input[type=radio]:not(.le-tr),.le input[type=checkbox]{width:18px;height:18px;flex:none;accent-color:var(--le-primary)}
.le .card details>summary{padding:8px 0}
.le-x{min-width:32px;height:32px}
.le :focus-visible{outline:2px solid var(--le-primary);outline-offset:2px}
.le .btn,.le-steps a,.le-cats a,.le-bxj{transition:background-color var(--le-fast),border-color var(--le-fast),box-shadow var(--le-fast)}
.le-steps li{display:flex;align-items:center;min-width:0}
.le-steps li+li::before{content:'';flex:none;width:28px;height:2px;margin:0 4px;background:var(--le-line)}
.le-steps li.done+li::before{background:var(--le-done)}
.le-steps a{padding:6px 8px;min-height:var(--le-tap);border-radius:var(--le-r1);white-space:nowrap}
.le-steps a:hover{background:var(--le-soft)}
.le-steps .n{width:24px;height:24px;border:1.5px solid var(--le-line);background:var(--le-card)}
.le-steps .on .n,.le-steps .done .n{border-color:transparent}
.le-rhead{display:flex;flex-wrap:wrap;gap:12px 16px;align-items:flex-start;justify-content:space-between;margin-bottom:12px}
.le .le-rhead h2{margin:0;font-size:var(--le-fs-xl)}
.le-rsub{margin:2px 0 0;color:var(--le-muted);font-size:var(--le-fs-sm);overflow-wrap:anywhere}
.le-ract .btn{margin:0}
#le-savef{display:flex;gap:10px;align-items:center}
.le .le-cli{display:flex;gap:8px;align-items:center;margin:0;flex:1}.le .le-cli input{width:11em;min-width:0;flex:1}
@media (max-width:560px){.le-rhead{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 12px;align-items:center;margin-bottom:8px}
 .le-rhead>div:first-child,.le-ract{display:contents}.le-ract>form+form{grid-area:1/2}.le-rsub,#le-savef{grid-column:1/-1}.le-rsub{margin:0}#le-savef{margin-top:4px}}
.le-acthint{margin-top:12px}
.le-plan{display:flex;flex-direction:column;border-radius:var(--le-r2);padding:16px}
.le-plan.rec{border-color:var(--le-primary);box-shadow:0 0 0 1px var(--le-primary) inset,var(--le-shadow)}
.le-ptop{display:flex;align-items:center;justify-content:space-between;gap:8px;min-height:24px;margin-bottom:4px}
.le-pn{font-weight:700;color:var(--le-muted)}
.le-budget,.le-big,.le-plan dd{font-variant-numeric:tabular-nums}
.le-big{font-size:var(--le-fs-num);font-weight:700;line-height:1.1;margin-top:8px}
.le-plan dl{flex:1;margin-top:12px;padding-top:8px;border-top:1px solid var(--le-line);font-size:var(--le-fs-sm)}
.le-plan dl>div{display:flex;justify-content:space-between;gap:12px;padding:3px 0}
.le-res .le-plan{animation:le-rise .16s ease-out both}
.le-res .le-plan:nth-child(2){animation-delay:40ms}.le-res .le-plan:nth-child(3){animation-delay:80ms}
@keyframes le-rise{from{opacity:0;transform:translateY(6px)}}
.le-bar .btn:not(:last-child){background:var(--le-card);color:var(--le-ink);border-color:var(--le-line)}
@media (max-width:700px){.le-steps li+li::before{width:10px;margin:0 2px}.le-steps a{padding:6px 4px}
 .le-plan{display:grid;grid-template-columns:minmax(0,1fr) auto;column-gap:12px;align-items:end;padding:12px 14px}
 .le-ptop,.le-plan dl,.le-meter,.le-plan>.le-hint{grid-column:1/-1}
 .le-big{grid-area:2/2;margin:0;font-size:1.75rem;text-align:right}
 .le-plan>.le-hint{margin:0;text-align:right}
 .le-plan dl{margin-top:8px;padding-top:4px}
 .le-plan dl>div{padding:1px 0}
 .le-meter{margin-top:8px}
 .le-meterl{display:none}
 .le-bar[data-res] dl,.le-bar .btn:nth-last-child(3){display:none}.le-bar[data-res] .btn{flex:1}}
@media (prefers-reduced-motion:reduce){.le{--le-fast:0s}.le-res .le-plan{animation:none}}
@media print{.le-ract,.le-acthint{display:none}}
.le-inputs>summary{display:flex;align-items:center;gap:4px 24px;min-height:var(--le-tap);margin-bottom:12px;padding:6px 16px;
 border:1px solid var(--le-line);border-radius:var(--le-r2);background:var(--le-card);cursor:pointer;list-style:none}
.le-inputs>summary::-webkit-details-marker,.le-inputs:not([data-res])>summary,.le-inputs[open] .le-fe1,.le-inputs:not([open]) .le-fe2{display:none}
.le-fp{min-width:0;font-size:var(--le-fs-sm);overflow-wrap:anywhere}
.le-fp small{display:block;color:var(--le-muted);font-size:var(--le-fs-xs);white-space:nowrap}
.le .le-fedit{margin:0 0 0 auto;pointer-events:none}
.le-chg{position:relative;margin-left:auto;font-size:var(--le-fs-sm);font-weight:600;color:var(--le-ink);text-decoration:underline}
.le-preview h3{font-size:var(--le-fs-sm);color:var(--le-muted);margin:12px 0 6px}
.le-preview summary h3{display:inline;margin:0}
.le-one{display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 12px}
.le-how{margin:-4px 0 10px}
.le-money{display:flex;align-items:center;font-weight:600;color:var(--le-muted)}
.le-money span{width:24px;margin-right:-24px;text-align:center;z-index:1;pointer-events:none}
.le .le-money input{min-width:0;padding-left:24px}
.le-sets .le-bxj{min-height:var(--le-tap);padding:4px 14px;background:var(--le-card);font-size:var(--le-fs-sm)}
.le-ferr{margin:4px 0 0;color:var(--t-err-ink);font-size:var(--le-fs-sm)}
.le-err a{color:inherit;font-weight:600}
@media (max-width:700px){.le-inputs>summary{display:grid;grid-template-columns:1fr 44px;gap:2px 8px;padding:6px 12px}
 .le-fp{display:flex;align-items:baseline;gap:6px}.le .le-fedit{grid-area:1/2/4;align-self:center;min-height:44px;margin:0;padding:0}
 .le-sets>span{flex:1 0 100%}.le-sets .le-bxj{flex:1 0 40%;white-space:nowrap}
 .le-preview h3+.le-chips:has(+.le-more:not([open]))>li:nth-child(n+7),.le-picked small{display:none}}
.le-chg::before{content:"";position:absolute;inset:-3px 0}.le-usesample{padding:5px 0}
"""
# Round 909: tap targets at 390 px, written into the rules they change where it can be (the sheet is
# at its byte budget; it grows by 153 bytes). "Change" and "Add another" (.le-chg) were 19.5 px, so
# an empty layer 3 px above and below takes the tap (25.5 px) and the link's box stays put. "Use the
# sample category instead" (.le-usesample) was 16 px; inline padding makes it 26 px without moving a
# line. The budget explorer's two sliders (.le-bx input[type=range]) were 16 px tall; each is 24 px
# now with its middle where it was. The budget slider sat alone on a line that, with the strut's
# leading, was 35 px; as a block with 6 px above and 5 px below it is 35 px too. The leads slider
# sits in a flex row (.le-bxrate), so 6 px above and 4 px given back below keep its 26 px margin box.
# Its old margin:0 never applied (the .le-bx rule was more specific), so 10 px above was its real
# margin. Nothing under either slider moves.

CSS = CSS.replace("</style>", UI_CSS + "</style>")

# Round 776: the saved list's own rules, only on the saved list page (the estimate page never
# shows that table), so the main sheet gives bytes back. After CSS, so these win by order.
SAVED_CSS = "<style>" + "\n".join((
    '.le-saved{width:100%;border-collapse:collapse;font-size:.86rem;margin-top:6px}',
    '.le-saved th{text-align:left;color:var(--muted);font-weight:600;font-size:.76rem;padding:8px;border-bottom:1px solid var(--border)}',
    '.le-saved td{padding:10px 8px;border-bottom:1px solid var(--border);vertical-align:top;overflow-wrap:anywhere}',
    '.le-saved td a{font-weight:600}',
    '.le-del{margin:0;text-align:right}.le-del .btn{margin:0;padding:4px 10px;white-space:nowrap}',
    '.le-pills{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0 4px}.le-pills a{display:inline-flex;align-items:center;gap:6px;min-height:var(--le-tap);padding:0 14px;border:1px solid var(--le-line);border-radius:99px;color:var(--le-ink);text-decoration:none}',
    '.le-pills [aria-current]{background:var(--le-primary);border-color:var(--le-primary);color:var(--le-on)}.le-crow .card{margin:0}',
    '.le-confirm .le-row{gap:12px;align-items:center;margin-top:10px}.le-confirm{scroll-margin:100px 0 30vh}',
    '.le-confirm a{color:var(--le-ink,var(--text));text-decoration:underline;text-underline-offset:2px;font-weight:600}',
    '.le-saved small{display:block;color:var(--muted)}',
    '@media (max-width:700px){.le-saved thead{display:none}.le-saved,.le-saved tbody{display:block}',
    '.le-saved tr{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:2px 8px;border:1px solid var(--border);border-radius:10px;padding:8px 10px;margin-bottom:8px}',
    '.le-saved td{grid-column:1/-1;border:0;padding:0}.le-saved td:first-child{grid-column:1}.le-saved .le-st{grid-area:1/2;text-align:right}',
    ".le-saved td[data-l]::before{content:attr(data-l)': ';color:var(--muted);font-size:.72rem;font-weight:600}.le-saved td:first-child::before,.le-saved td.le-st::before{content:none}.le-saved .le-crow td{grid-column:1/-1}.le-saved tr.le-crow{border:0;padding:0}}",
)) + "</style>"

# Round 809 (circles audit Nov 14 rank 3): the main sheet (CSS, with EXPLORER_CSS and UI_CSS
# last in it, about 28 KB) went inline on every page, never cached. The same text is now
# portal/static/lms-estimate.css, which the portal's _page_assets links in the head with
# ?v=ASSET_VERSION, so app.py keeps it a year and a changed static file changes the version.
# The constants stay the rules' source; tests/test_round809.py fails when the file and
# sheet_text() differ. The print view (render.build) has its own inline sheet, untouched.
SHEET_FILE = "lms-estimate.css"


def sheet_text() -> str:
    """Round 809: the main sheet without its style tags, the static file's exact text."""
    return CSS[len("<style>"):-len("</style>")]



def results_section(pkg, f, inputs, csrf, ak="") -> str:
    mode = f["mode"]
    cards = []
    # Round 716 (decisions Nov 8 item 2.2): zones, limits, the cost of the next click and
    # the Recommended tier all compare against the market bid; with the default bid
    # (keyword volumes not read, or no keyword with a bid and searches) they are not shown.
    default_bid = _render.market_is_default(pkg)
    for i, t in enumerate(f["tiers"], 1):
        c = t["conservative"]
        rows = []
        head = ""
        if mode in ("both", "regular"):
            head = (f"<div class='le-big'>{_clicks(t['clicks'])}</div>"
                    "<div class='le-hint'>expected clicks a month (Regular)</div>")
            rows.append(("Likely range", f"{_clicks(t['clicks_low'])} to {_clicks(t['clicks_high'])}"))
            rows.append(("Cost per click", _money(t["cpc"], 2)))
        if mode in ("both", "conservative"):
            cons = f"{_clicks(c['low'])} to {_clicks(c['high'])}"
            if mode == "conservative":
                head = f"<div class='le-big'>{cons}</div><div class='le-hint'>click range a month (Conservative)</div>"
                rows.append(("Cost per click", _money(t["budget"] / c["high"], 2) if c["high"] else "unknown"))
            else:
                rows.append(("Conservative", cons))
            if c["linear"]:
                rows.append(("Low end", "straight line below the anchor"))
            if not c["allowed"]:
                rows.append(("Allowed", f"no, outside $500 to {_money(f['conservative']['cap'])}"))
        if not default_bid:
            rows.append(("Cost of the next click", _money(t["marginal_cpc"], 2)))
            rows.append(("Zone", f"<b class='z-{esc(t['zone'])}'>{esc(ZONE_LABEL.get(t['zone'], t['zone']))}</b>"))
        # Round 744: leads at the package's lowest and highest rate (the print's own
        # scenarios), the zone on the card's edge, and where the budget sits against the limits.
        leads = sorted(l["leads"] for l in (t.get("leads") or []))
        rates = sorted(float(l["rate"]) for l in (t.get("leads") or []))
        if leads and mode != "conservative":
            rows.append((f"Leads at {rates[0] * 100:g}% to {rates[-1] * 100:g}%",
                         f"{round(leads[0]):,} to {round(leads[-1]):,}"))
        dl = "".join(f"<div><dt>{esc(k)}</dt><dd>{v if k == 'Zone' else esc(v)}</dd></div>" for k, v in rows)
        rec = bool(t["recommended"]) and not default_bid
        badge = "<span class='le-badge'>Recommended</span>" if rec else ""
        meter = zone_attr = ""
        if not default_bid:
            zone_attr = f" data-zone='{esc(t['zone'])}'"
            comp_l = _limit_budget(f, "competitive_limit")
            comp_b = comp_l or 1.0
            eff_b = _limit_budget(f, "efficient_limit")
            span = max(comp_b * 1.15, 1.0)
            fill = min(float(t["budget"]) / span, 1.0) * 100
            # Round 859 (review note): a limit with no budget above the floor draws no marker.
            marks = "".join(f"<u style='left:{min(b / span, 1.0) * 100:.1f}%'></u>" for b in (eff_b, comp_l) if b > 0)
            meter = (f"<div class='le-meter' aria-hidden='true'><i style='width:{fill:.1f}%'></i>"
                     f"{marks}</div>"
                     "<div class='le-meterl' aria-hidden='true'><span>$0</span><span>Efficient and competitive limits</span></div>")
        cards.append(f"<article class='le-plan{' rec' if rec else ''}' aria-label='Plan {i}'{zone_attr}>"
                     f"<div class='le-ptop'><span class='le-pn'>Plan {i}</span>{badge}</div>"
                     f"<div class='le-budget'>{_money(t['budget'])} <span>a month</span></div>{head}<dl>{dl}</dl>{meter}</article>")
    eff, comp = f["efficient_limit"], f["competitive_limit"]
    bid_note = ("default, no keyword volumes for this category yet" if not _render.volumes_read(pkg) else
                "default, no keyword has both a bid and searches" if _render.market_is_default(pkg) else
                (f"volume weighted top of page bid in {_render.volumes_area(pkg)}" if _render.volumes_area(pkg) else
                 "volume weighted top of page bid"))   # review R626-B2; round 992: the county when it is the county's
    # Round 859 (HANDOFF question 26): a limit with no budget above the floor says so.
    floor = _money(_forecast.MIN_BUDGET)
    eff_fact = (f"<div><b>None above {floor}</b><span>Efficient limit: even at {floor} a month the next click costs more "
                f"than the market bid, so no plan is marked as recommended</span></div>" if eff.get("none_above_floor") else
                f"<div><b>{_money(eff['budget'])} a month</b><span>Efficient limit, about {_clicks(eff['clicks'])} clicks</span></div>")
    comp_fact = (f"<div><b>None above {floor}</b><span>Competitive limit: even at {floor} a month the next click costs "
                 f"more than twice the market bid</span></div>" if comp.get("none_above_floor") else
                 f"<div><b>{_money(comp['budget'])} a month</b><span>Competitive limit, about {_clicks(comp['clicks'])} clicks</span></div>")
    facts = (eff_fact + comp_fact +
             f"<div><b>{_money(f['market_bid'], 2)}</b><span>Market bid ({esc(bid_note)})</span></div>")
    if default_bid:
        why = ("keyword volumes were not read for these keywords" if not _render.volumes_read(pkg) else
               "Google gave no monthly searches for this area" if not _render.volumes_usable(pkg) else   # round 992
               "no keyword has both a top of page bid and searches")
        limits = ("<h2 style='margin-top:18px'>Limits</h2>"
                  "<p class='le-hint' id='le-no-zones'>Zones, limits, the cost of the next click and a recommended plan "
                  f"are not available: they compare each plan with Google's market bid, and {esc(why)}.</p>")
    else:
        limits = ("<h2 style='margin-top:18px'>Limits</h2>"
                  f"<div class='le-facts'>{facts}</div>"
                  "<p class='le-hint'>Efficient: one more click costs no more than the market bid. Competitive: up to twice it. "
                  "Beyond that, extra budget buys clicks at diminishing returns.</p>")
    # UI round 1: Save and Print sit in the card's head, in the first view; the hint goes last.
    who = " ".join(str(inputs.get("prepared_for") or inputs.get("name") or "").split())
    kws = len((pkg.get("category") or {}).get("positives") or [])
    sub = ", ".join(x for x in (who, f"{kws:,} keyword{'' if kws == 1 else 's'}", str(pkg.get("forecast_period") or "")) if x)
    return ("<section class='card le-res' aria-labelledby='le-res'><div class='le-rhead'>"
            f"<div><h2 id='le-res'>Plans</h2><p class='le-rsub'>{esc(sub)}</p></div>"
            "<div class='le-actions le-ract'>"
            f"<form method='post' action='{esc(PATH + '/save' + _q(ak))}' data-turbo='false' id='le-savef' data-once>{_hidden(inputs, csrf, client=False)}{_fresh_field(inputs)}"
            + client_field(inputs, ak) +   # round 838
            "<button class='btn le-go' type='submit'>Save estimate</button></form>"
            f"<form method='post' action='{esc(PATH + '/print' + _q(ak))}' target='_blank' data-turbo='false'>{_hidden(inputs, csrf)}{_fresh_field(inputs)}"
            "<button class='btn ghost' type='submit'>Print view</button></form></div></div>"
            + planner_warning(pkg, inputs) + language_warning(pkg) +
            f"<div class='le-plans'>{''.join(cards)}</div>"
            + limits +
            f"<p class='le-hint' id='le-fc-src'>{esc(forecast_source_line(pkg))}</p>"
            "<p class='le-hint le-acthint'>Print view opens the printable estimate in a new tab; print it to save a PDF. "
            + ("Save adds a new version of this saved estimate; earlier versions are kept."
               if inputs.get("estimate_id") else "Save adds it to the saved estimates.") + "</p>"
            "</section>" + explorer_section(pkg, f, inputs))


def _fresh_field(inputs) -> str:
    """Round 721 (review R721-1): Print and Save under a Get estimate result (a rerun of
    a saved version included) print and save what that screen shows, today's read,
    never the saved version's figures."""
    return "<input type='hidden' name='fresh' value='1'>" if inputs.get("_fresh") else ""


def forecast_source_line(pkg) -> str:
    """Round 609: where the clicks came from, in one line."""
    pts = pkg.get("forecast_points") or []
    budgets = len({float(p["budget"]) for p in pts if isinstance(p, dict) and "budget" in p})
    src = str(pkg.get("forecast_points_source") or "")
    if src.startswith("Google"):
        # Round 861 (decision Nov 18 item 3): no sentence about groups or scaling; a forecast made of
        # groups of 20 gives the numbers one request over the whole area would, so there is nothing to explain.
        return (f"Forecast: {src} ({len(pts)} runs over {budgets} budgets, "
                f"{pkg.get('forecast_period') or NEXT_30}).")
    if _render.basis(pkg) == "sample" and pkg.get("library_category"):   # round 626
        return (f"Forecast: sample Keyword Planner runs for {pkg.get('forecast_points_sample') or 'the sample category'}, "
                f"not this category ({len(pts)} runs over {budgets} budgets).")
    return f"Forecast: the pasted points ({len(pts)} runs over {budgets} budgets)."


# Round 626 (decisions Oct 29 item 7): the printable estimate is client facing, so a
# library category is never printed on the sample's runs for another category.
PRINT_NEEDS_FORECAST = ("The printable estimate needs this category's own forecast. Right now the plans come from the "
                        "sample Keyword Planner runs for {sample}, which are a different category. To print, either add the "
                        "area's Google location ids (the geo targets file) so Keyword Planner can forecast this category, or "
                        "paste this category's own Keyword Planner runs under Forecast points and choose the pasted points.")




def print_blocked(pkg) -> str:
    """The plain reason a printable estimate is refused, or empty when it can print."""
    if pkg.get("library_category") and _render.basis(pkg) == "sample":
        return PRINT_NEEDS_FORECAST.format(sample=pkg.get("forecast_points_sample") or "the sample category")
    try:   # review R634-4: never print a shape the send would refuse
        _push.ad_groups(pkg)
    except (ValueError, TypeError) as exc:
        return f"{exc} Open the estimate again and save a new version."
    return ""


# Review R608 and R609: a failure is logged by its type, never its words. Round 718 keeps
# only the Google client's own fixed reasons: a status with Google's error code enum, or
# one of its fixed sentences. Any other message (which could carry a token) stays out.
# Round 818: a bare status word may carry the field its BadRequest names (lms_google._FIELD).
# Round 844: up to three field paths, joined by ", " (lms_google.FIELDS_MAX).
_FIELD_PATH = r"[a-z][A-Za-z_]{0,40}(?:\[[0-9]{1,4}\])?(?:\.[a-z][A-Za-z_]{0,40}(?:\[[0-9]{1,4}\])?){0,7}"
# Round 854: a Google Ads error code may carry its fields too, each with an optional size limit
# (lms_google.error_place): "status 400 TOO_MANY field campaign.geo_target_constants limit 10".
_PLACE = r"%s(?: limit [1-9][0-9]{0,4})?" % _FIELD_PATH
_REASON = re.compile(r"status [0-9]{3}( [A-Z][A-Z_]{2,59}( field %s(?:, %s){0,2})?)?"
                     r"|no manager account|no access token|bad account id" % (_PLACE, _PLACE), re.ASCII)


def failure_reason(exc) -> str:
    """Round 718 (decisions Nov 8 item 2): the log line for a failed Google read names
    why, so the owner can read the cause in the service log ("RuntimeError: status 403
    DEVELOPER_TOKEN_NOT_APPROVED", "RuntimeError: no manager account"). Only the Google
    client's own fixed reasons are kept (`_REASON`); anything else is logged by its type
    alone, as before."""
    msg = str(exc)
    if isinstance(exc, RuntimeError) and _REASON.fullmatch(msg):
        return f"{type(exc).__name__}: {msg}"
    return type(exc).__name__


# Round 788 (decisions Nov 14 item 1): the staff page names why Google Ads did not answer.
# The reason is failure_reason's (a status with Google's bare error code enum, one of the
# client's fixed sentences, or an exception type), or one of these fixed words; never a
# message's words, a token or an id. Only the staff estimate page shows it (require_admin);
# print, save and every client facing page never do.
STAFF_REASON = "Reason (staff only): "   # review R788-4: not always something Google Ads said
REASON_NO_ROWS = "no keyword rows in the answer"
REASON_NO_FORECAST = "no usable forecast in the answer"
REASON_THIN = "answers for fewer than three budgets"
WHY_MAX = 3
# Review R788-1: an exception type name (it must end like one), RuntimeError with the client's own
# fixed reason, the deadline, or the fixed words. A bare word of any other shape (a token) never passes.
_WHY_OK = re.compile(r"(?:[A-Z][A-Za-z0-9]{0,50}(?:Error|Exception|Exit|Interrupt|Timeout)|RuntimeError: (?:%s)"
                     r"|Deadline|%s|%s|%s|%s)" % (_REASON.pattern, re.escape(REASON_NO_ROWS),
                                                 re.escape(REASON_NO_FORECAST), re.escape(REASON_THIN),
                                                 re.escape(REASON_NO_SEARCHES)), re.ASCII)   # round 992
ACCESS_LEVEL_FIX = ("Google allows this only on test accounts. The access level now belongs to the Google Cloud "
                    "project that owns the agency Google sign in: Google Cloud Console, Google Ads API, Overview. "
                    "Keyword Planner on real accounts needs Basic access or higher there (Explorer does not include "
                    "it), and Basic needs the project's branding verified first.")
INVALID_REQUEST_FIX = ("Google refused the request itself, not the access level; the field it names is the place "
                       "to look.")
# What to change, only for the causes whose fix is certain. Anything else shows the reason alone.
WHY_FIX = {
    # Round 818 (decisions Nov 15): since Sept 9 2026 the access level belongs to the Google Cloud
    # project that owns the sign in, not to the developer token in API Center.
    "DEVELOPER_TOKEN_NOT_APPROVED": ACCESS_LEVEL_FIX,
    "CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION": ACCESS_LEVEL_FIX,
    "USER_PERMISSION_DENIED": ("The Google sign in saved on Credentials cannot reach the manager account saved there. "
                               "Sign in on Credentials with a Google user that has access to that manager account."),
    "no manager account": "No valid 10 digit manager account id is saved on Credentials.",
    "no access token": "The agency Google sign in on Credentials gave no access token. Sign in again there.",
}


def _keep_why(key, reasons) -> None:
    """Remember a failed read's reasons as long as the failure itself is remembered.
    Called with _VOL_LOCK held (the failure is recorded under it), so it takes no lock."""
    _FAIL_WHY.pop(key, None)   # review R788-5: a failure seen again moves to the newest place
    if len(_FAIL_WHY) >= 2 * VOLUME_CACHE_MAX:
        _FAIL_WHY.pop(next(iter(_FAIL_WHY)))
    _FAIL_WHY[key] = [r for r in reasons if isinstance(r, str) and _WHY_OK.fullmatch(r)][:WHY_MAX]


def _add_why(why, key) -> None:
    if isinstance(why, list):
        with _VOL_LOCK:
            got = list(_FAIL_WHY.get(key) or [])
        why.extend(r for r in got if r not in why)


def staff_reason(why) -> str:
    """Round 788: the plain line the staff page adds after the failure sentence, or ""."""
    out = []
    for r in why if isinstance(why, list) else []:
        if not isinstance(r, str) or not _WHY_OK.fullmatch(r):
            continue   # never anything but the fixed shapes
        r = r.split(": ", 1)[1] if r.startswith("RuntimeError: ") else r
        if r not in out:
            out.append(r)
    out = out[:WHY_MAX]
    if not out:
        return ""
    fixes = []
    for r in out:
        if r.startswith("status ") and " field " in r:
            code, fix = "", INVALID_REQUEST_FIX
        else:
            code = r.rsplit(" ", 1)[-1] if r.startswith("status ") else r
            fix = WHY_FIX.get(code)
        if fix and fix not in fixes:
            fixes.append(fix)
    return STAFF_REASON + "; ".join(out) + "." + "".join(" " + f for f in fixes)


def no_own_forecast(pkg) -> bool:
    """Round 716 (decisions Nov 8 item 2.1): a library category whose clicks would come
    from the sample's runs for another category (Keyword Planner did not answer and no
    points were pasted for this category). Then the screen shows no plans, no Recommended
    tier, no Print view and no Save; print and save refuse it too."""
    return bool((pkg or {}).get("library_category")) and _render.basis(pkg) == "sample"


def forecast_note(note, pkg) -> str:
    """Round 716: the Google note plus what the screen did about it, in one line."""
    note = str(note or "").strip()
    if not note or not (pkg or {}).get("library_category"):
        return note
    if no_own_forecast(pkg):
        return f"{note} {NOTE_NO_PLANS}"
    if _render.basis(pkg) == "pasted":
        return f"{note} {NOTE_PASTED}"
    return note


def sample_points_only(text) -> bool:
    """Round 716: the text holds only the sample's own runs (reordered or trimmed
    lines count, review R626-N1), so the box is shown empty for another category."""
    try:
        pts = parse_points(text)
    except ValueError:
        return False
    from collections import Counter
    left = Counter((float(p["budget"]), float(p["clicks"])) for p in sample()["forecast_points"])
    left.subtract((p["budget"], p["clicks"]) for p in pts)
    return min(left.values(), default=0) >= 0


RETRY_MIN_GAP = 15   # seconds: a retry sooner than this after the last failed read waits it out


def _retry_due(failed_at, now) -> bool:
    """Round 716 (review R716-B2): the retry asks Google again for this request's own key
    only, and not within RETRY_MIN_GAP of its last failed read. Other keys, and partial
    answers kept so print and save match the screen (R609-1), are never touched."""
    return failed_at is not None and now - failed_at >= RETRY_MIN_GAP


NO_PLANS_SAVED = ("For this version the plans would come from the sample Keyword Planner runs for {sample}, "
                  "a different category, so they are not shown.")   # review R716-O4: true also when its own forecast is not reused
NO_PLANS_SAVE = ("there are no plans yet. Keyword Planner did not give this category a forecast and no points were "
                 "pasted for it")


def no_plans_section(pkg, inputs, csrf, ak="", reason="") -> str:
    """Round 716 (decisions Nov 8 item 2.1): instead of plans priced from another
    category, say why and offer one retry. No Recommended tier, no Print view, no Save.
    Review R716-O2: with "the points below" chosen, Keyword Planner was never asked, so the
    card says the points are the sample's; the retry always asks Keyword Planner."""
    why = esc(reason) + " " if reason else ""
    if inputs.get("pts_src") == "pasted":
        what = ("The points below are the sample's runs for another category, not this category's own, so there "
                "is nothing to work the plans out from.")
    else:
        what = ("Keyword Planner gave no forecast for this category and no points were pasted for it, so there is "
                "nothing to work the plans out from.")
    return ("<section class='card' aria-labelledby='le-res'><h2 id='le-res'>Plans</h2>"
            "<p class='le-warn' role='alert'><b>No plans yet.</b> " + why + what + "</p>"
            "<div class='le-actions' style='margin-top:14px'>"
            f"<form method='post' action='{esc(PATH + _q(ak))}' data-turbo='false'>{_hidden(dict(inputs, pts_src='google'), csrf)}"
            "<input type='hidden' name='retry' value='1'>"
            "<button class='btn' type='submit'>Try Keyword Planner again</button></form>"
            "<span class='le-hint'>Or paste this category's own Keyword Planner runs under Forecast points and "
            "choose the points below.</span></div></section>")


def planner_warning(pkg, inputs) -> str:
    """Round 626: a banner when Keyword Planner was chosen but its forecast was not used."""
    if not pkg.get("library_category") or inputs.get("pts_src") == "pasted" or _render.basis(pkg) == "google":
        return ""
    what = ("the sample Keyword Planner runs for " + (pkg.get("forecast_points_sample") or "the sample category")
            + ", not this category" if _render.basis(pkg) == "sample" else "the points pasted below")
    bid = ("" if pkg.get("keyword_volumes") else
           " The market bid is the default rate, because Google gave no searches for this area."
           if _render.volumes_read(pkg) else   # round 992
           " The market bid is the default rate, because keyword volumes were not read.")
    return ("<p class='le-warn' role='alert'><b>Keyword Planner was chosen but not used.</b> These plans come from "
            + esc(what) + "." + esc(bid) + " The printable estimate says the same.</p>")


def _suggested_bid(pkg):
    """Round 583: the package's suggested manual bid, or None; never raises."""
    try:
        return _push.suggested_cpc_bid(pkg)
    except Exception:   # noqa: BLE001 - a suggestion must never break the preview
        return None


def _cpc(text):
    """The manual bid in dollars, or None when blank (preflight then says it is missing)."""
    if not str(text or "").strip():
        return None
    v = _number(text, "The cost per click bid")
    if not CPC_MIN <= v <= CPC_MAX:
        raise ValueError("The cost per click bid must be between $0.01 and $1,000.")
    return v


COUNT_LABELS = (("ad_groups", "Ad groups"), ("keywords", "Keywords"), ("shared_sets", "Shared negative lists"),
                ("shared_negatives", "Negatives in those lists"), ("campaign_negatives", "Campaign negatives"),
                ("rsas", "Responsive search ads"), ("location_criteria", "Location targets"),
                ("language_criteria", "Language targets"))


def stored_accounts(read_doc, log=None):
    """Round 374: the accounts under the manager account, as the Google Ads
    accounts page stored them on its last explicit refresh (customer_client
    rows: id, name, status, currency, manager). A list of dicts, or None when
    the list was never read (no reader, no document, no accounts, no manager
    id or no refresh time, or a read that failed). This reads the stored
    document only; it never calls Google.

    Review R374-B1: the refresh adds rows and never deletes them, so a row
    counts only when the current manager listed it on the latest refresh (its
    "mcc" is the document's mcc_id and its "seen_stamp" is the document's
    refreshed_at). An account unlinked since, a previous manager's account and
    a row stored before round 374 (no tags) are left out, so they are refused
    as not under the manager until a refresh lists them again.

    Round 376 (Codex C374-1): two refreshes in the same second share a stamp,
    so a row dropped by the second would still match. Every refresh now also
    writes its own "refresh_id" and tags its rows "seen_refresh"; when the
    document has a refresh_id a row counts only with that exact id (the stamp
    is then display only). A document written before round 376 has no
    refresh_id and keeps the stamp rule until its next refresh."""
    if not callable(read_doc):
        return None
    try:
        doc = read_doc() or {}
    except Exception as exc:  # noqa: BLE001 - an unreadable document is a list not read
        if log is not None:
            log.warning("lms account list read failed: %s", type(exc).__name__)
        return None
    if not isinstance(doc, dict):
        return None
    accounts = doc.get("accounts")
    mcc = _acct_digits(doc.get("mcc_id"))
    stamp = str(doc.get("refreshed_at") or "").strip()
    if not accounts or not isinstance(accounts, (dict, list)) or not mcc or not stamp:
        return None
    rows = list(accounts.values()) if isinstance(accounts, dict) else list(accounts)
    rid = str(doc.get("refresh_id") or "").strip()
    if rid:
        return [dict(a) for a in rows if isinstance(a, dict)
                and _acct_digits(a.get("mcc")) == mcc and str(a.get("seen_refresh") or "").strip() == rid]
    return [dict(a) for a in rows if isinstance(a, dict)
            and _acct_digits(a.get("mcc")) == mcc and str(a.get("seen_stamp") or "").strip() == stamp]


def _acct_digits(v) -> str:
    try:
        return _push._customer_digits(v)  # noqa: SLF001 - the package's own account id rule
    except ValueError:
        return ""


def _acct_fmt(d) -> str:
    return f"{d[:3]}-{d[3:6]}-{d[6:]}" if len(d) == 10 else d


def offered_accounts(accounts):
    """Round 374: the accounts the picker offers: enabled, not a manager, sorted by name.
    [(digits, label)]; the label is "name, 123-456-7890"."""
    out = []
    for a in accounts or []:
        d = _acct_digits(a.get("id"))
        if not d or _push.account_findings(d, [a]):
            continue
        name = " ".join(str(a.get("name") or "").split()) or "Unnamed account"
        out.append((name.lower(), d, f"{name}, {_acct_fmt(d)}"))
    out.sort()
    seen, rows = set(), []
    for _k, d, label in out:
        if d not in seen:
            seen.add(d)
            rows.append((d, label))
    return rows


# Round 839 (item 11 wiring, Round A part 2; the owner's decision Nov 15 D1): an estimate that
# belongs to a client pushes only into that client's Google Ads account. The client is read from
# the approved version's package (never the form), its account from the client record in the
# signed in staff member's workspace (gads_customer_id, or gads.customer_id). The stored list is
# kept whole so every round 374 check reads exactly as before; the picker shows only the client's
# account and the server blocks any other. No client on the estimate changes nothing.
class ClientAccounts(list):
    """The stored account list, unchanged, carrying the estimate's client as `client`:
    {"id", "name", "found", "ids"} (ids a frozenset of 10 digit ids, empty when none)."""
    client = None


def with_client(accounts, client):
    """`accounts` narrowed to `client` for the picker and the checks, or as it was when
    there is no client or the list was never read (account_findings blocks that already)."""
    if not client or accounts is None:
        return accounts
    out = ClientAccounts(list(accounts.values()) if isinstance(accounts, dict) else list(accounts))
    out.client = client
    return out


def _client_of(accounts):
    c = getattr(accounts, "client", None)
    return c if isinstance(c, dict) else None


def client_account_findings(posted, accounts) -> list:
    """The block when the posted account is not the estimate's client's account. Empty
    when the estimate has no client or no account is posted yet (NOT_CHOSEN covers that)."""
    c = _client_of(accounts)
    d = _acct_digits(posted)
    if c is None or not str(posted or "").strip() or (d and d in c["ids"]):
        return []
    name = c["name"]
    if not c.get("signed_in", True):
        msg = (f"this estimate belongs to {name}; sign in with your team account so its client record can be read, "
               "no account can be used until then")
    elif not c["found"]:
        msg = (f"this estimate belongs to {name}, which is not one of your workspace's clients here, so no account "
               "can be used")
    elif not c["ids"]:
        msg = (f"this estimate belongs to {name}, whose client record has no Google Ads account yet, so no account "
               "can be used")
    else:
        msg = f"this account is not the client's Google Ads account; this estimate belongs to {name}"
    return [{"level": "block", "code": "account_not_client", "message": msg, "where": "account"}]


def _account_control(inputs, accounts, ak) -> str:
    """The Google Ads account control: a pick list of the offered accounts when
    the list was read, else the text field with a hint to refresh the list."""
    refresh = (f"<a href='{esc(GADS_ACCOUNTS_PATH + _q(ak))}'>Google Ads accounts page</a>")
    if accounts is None:
        return ("<div><label for='le-acct'>Google Ads account</label>"
                f"<input id='le-acct' type='text' inputmode='numeric' name='push_customer' value='{esc(inputs['push_customer'])}' "
                f"maxlength='{MAX_CUSTOMER}' placeholder='{PLACEHOLDER_CUSTOMER}' autocomplete='off' aria-describedby='le-acct-h'>"
                "<p class='le-hint' id='le-acct-h'>The accounts under the manager account have not been read yet. "
                f"Refresh the account list on the {refresh}, then pick the account here.</p>{ACCOUNT_TAIL}</div>")
    posted = _acct_digits(inputs.get("push_customer"))
    rows = offered_accounts(accounts)
    c = _client_of(accounts)
    if c is not None:   # round 839: only the estimate's client's account
        rows = [(d, label) for d, label in rows if d in c["ids"]]
    opts = ["<option value=''" + ("" if posted in {d for d, _ in rows} else " selected") + ">Choose an account</option>"]
    opts += [f"<option value='{esc(_acct_fmt(d))}'{' selected' if d == posted else ''}>{esc(label)}</option>" for d, label in rows]
    if c is not None:
        who = esc(c["name"])
        hint = (f"This estimate belongs to {who}, so only the client's Google Ads account is listed."
                if rows else
                f"This estimate belongs to {who}. Sign in with your team account to see the client's Google Ads "
                "account." if not c.get("signed_in", True) else
                f"This estimate belongs to {who}, which is not one of your workspace's clients here, so no account "
                "is listed." if not c["found"] else
                f"This estimate belongs to {who}, whose client record has no Google Ads account yet. Add it on the "
                f"client's page, then come back to pick it." if not c["ids"] else
                f"This estimate belongs to {who}. Its Google Ads account is not an enabled account under the manager "
                f"account on the latest list; refresh the account list on the {refresh}.")
    else:
        hint = ("Only enabled accounts that already exist under the manager account are listed; this screen never "
                f"creates an account. A new account shows here after a refresh on the {refresh}."
                if rows else
                "No enabled account is under the manager account yet. Create it there, then refresh the account list "
                f"on the {refresh}.")
    return ("<div><label for='le-acct'>Google Ads account</label>"
            f"<select id='le-acct' name='push_customer' aria-describedby='le-acct-h'>{''.join(opts)}</select>"
            f"<p class='le-hint' id='le-acct-h'>{hint}</p>{ACCOUNT_TAIL}</div>")


# Round 1046 (live test Dec 8 2026): picking an account did nothing on screen until Update preview, so the
# preview kept the placeholder account and its blocking check with no word why. Now the moment the account
# field differs from the page as the server wrote it, a line under it says to press Update preview; putting
# it back hides the line. The script only shows and hides; the server still checks the posted account.
ACCOUNT_CHANGED = "Press Update preview to check this account."
ACCOUNT_JS = ("<script>(function(){var a=document.getElementById('le-acct'),n=document.getElementById('le-acct-chg');"
              "if(!a||!n||a.dataset.chg)return;a.dataset.chg='1';"
              # compared with the server's default state, as STALE_JS does (review R758-1)
              "function changed(){if(a.options){var d=0;for(var k=0;k<a.options.length;k++){"
              "if(a.options[k].defaultSelected){d=k;break;}}return a.selectedIndex!==d;}"
              "return a.value!==a.defaultValue;}"
              "function run(){n.hidden=!changed();}"
              "a.addEventListener('input',run);a.addEventListener('change',run);"
              "window.addEventListener('pageshow',run);run();})();</script>")
ACCOUNT_TAIL = f"<p class='le-warn' id='le-acct-chg' role='status' hidden>{html.escape(ACCOUNT_CHANGED)}</p>" + ACCOUNT_JS


def _push_action(path, ak, rec=None) -> str:
    """Round 1046 (live test Dec 8 2026): a push form's address names its saved version, so a GET of the
    same address (a reload, Back, a restored tab) can open that version again instead of a 405. The POST
    still reads the version from the form only; the address is never trusted for it."""
    eid = _estimate_id((rec or {}).get("id"))
    v = str((rec or {}).get("version") or "").strip()
    q = f"?open={_url(eid)}&v={v}" if eid and re.fullmatch(r"[1-9][0-9]{0,5}", v) else ""
    return PATH + path + q + _q(ak, "&" if q else "?")


def _cpc_hint(suggested) -> str:
    """Round 583: the suggested manual bid under the bid field, or why there is none."""
    if suggested:
        return (f"Suggested: ${suggested:,.2f}, the volume weighted top of page bid in this market. "
                "The bid is yours to choose; nothing fills it in for you.")
    return "No suggested bid: this estimate has no keyword volumes yet. Enter your own bid."


def _site_control(inputs, saved_site) -> str:
    """Round 606: the website, asked for here only when the saved version has none."""
    if saved_site:
        return (f"<div><label>Website</label><p class='le-hint' style='margin-top:0'>{esc(saved_site)}, from the saved "
                "version.</p></div>")
    return ("<div><label for='le-purl'>Business website (needed to send)</label>"
            f"<input id='le-purl' type='text' inputmode='url' name='push_url' value='{esc(inputs.get('push_url', ''))}' "
            f"maxlength='{MAX_URL}' placeholder='https://www.example.com' autocomplete='off' aria-describedby='le-purl-h'>"
            "<p class='le-hint' id='le-purl-h'>The ads' final address. It must be the business's own website.</p></div>")


def _split_control(inputs, groups, themed=False) -> str:
    """Round 636: with several categories, one campaign (one ad group per category,
    the default) or one campaign per category. Round 757: no budget field here;
    each campaign's own budget field is in the campaigns table (budget_table).
    With one campaign chosen, budgets typed before ride along unseen."""
    if len(groups) < 2:
        return ""
    each = inputs.get("push_split") == "each"
    keep = ("" if each or not inputs.get("push_split_budgets") else
            f"<input type='hidden' name='push_split_budgets' value='{esc(inputs.get('push_split_budgets'))}'>")
    one = ("One campaign, with each category's themed ad groups" if themed   # round 995
           else f"One campaign, one ad group per category ({len(groups)} ad groups)")
    return ("<fieldset class='le-fs'><legend>Campaigns</legend>"
            f"<label class='le-check'><input type='radio' name='push_split' value='one'{'' if each else ' checked'}> "
            f"{one}</label>"
            f"<label class='le-check'><input type='radio' name='push_split' value='each'{' checked' if each else ''}> "
            f"One campaign per category ({len(groups)} campaigns, you type each budget)</label>{keep}</fieldset>")


def split_values(text, count) -> list:
    """Round 757: the carried budgets string ("3000; ; 1000") as one typed value
    for each campaign, exactly as typed, "" for a campaign with no budget yet."""
    return (_split_parts(text) + [""] * count)[:count]


def _split_parts(text) -> list:
    return [x.strip()[:BUDGET_MAXLEN + 1] for x in str(text or "")[:MAX_SPLIT_TEXT].split(";")]


_AMOUNT = re.compile(r"([0-9]{1,3}(,[0-9]{3})+|[0-9]{1,9})(\.[0-9]{1,2})?")


def _amt(d) -> str:
    return _money(d, 0 if d == d.to_integral_value() else 2)   # cents show whenever there are any


def budget_line(plan, left, missing, errors) -> str:
    """Round 757: where the typed budgets stand against the plan, in one plain line."""
    if left > 0:
        line = f"{_amt(left)} of the {_amt(plan)} plan is still to assign."
    elif left < 0:
        line = f"{_amt(-left)} over the {_amt(plan)} plan."
    elif missing or errors:   # review R757-F4: "add up" is said only when every campaign has a usable budget
        line = f"The amounts read so far come to the {_amt(plan)} plan."
    else:
        line = f"The budgets add up to the {_amt(plan)} plan."
    if missing:
        line += f" {missing} campaign{' has' if missing == 1 else 's have'} no budget."
    if errors:
        line += f" {errors} amount{' needs' if errors == 1 else 's need'} fixing."
    return line


def budget_state(tier, count, text) -> dict:
    """Round 757: push.budget_status for the typed budgets, plus "raw" (each
    value as typed) and "line" (budget_line). Only plain amounts in ASCII
    digits reach the package ("1500", "1,500.50", "$2,500"); anything else is
    an error on its own field, never a guess."""
    raw = split_values(text, count)
    clean = []
    for v in raw:
        # Review R757-F3: one leading dollar sign and the spaces around the amount are all that is
        # set aside; a space or a sign inside it, or an amount past the field's length, is an error.
        t = v.strip()
        t = t[1:].strip() if t.startswith("$") else t
        clean.append("" if not t else t if _AMOUNT.fullmatch(t) and len(v) <= BUDGET_MAXLEN else "x")
    st = dict(_push.budget_status(tier, count, clean))
    st["raw"] = raw
    st["line"] = budget_line(st["plan"], st["left"], len(st["missing"]), len(st["errors"]))
    if any(x for x in _split_parts(text)[count:]):   # only a made up post can do this; never guess which to drop
        st["ready"] = False
        st["line"] += " More budgets were posted than there are campaigns."
    return st


BUDGET_JS = r"""<script>
(function(){var t=document.getElementById('le-btab'),s=document.getElementById('le-bstat');
if(!t||!s)return;var plan=parseInt(t.getAttribute('data-plan'),10),tot=document.getElementById('le-btot');
var ins=t.querySelectorAll('input.le-bud');if(!ins.length||!(plan>0))return;
var BAD='Type an amount in dollars, like 1500 or 1,500.50.',LOW='A campaign budget must be above zero.';
function money(c){var d=Math.floor(c/100),r=c%100,x=String(d).replace(/\B(?=(\d{3})+$)/g,',');
return '$'+x+(r?'.'+(r<10?'0':'')+r:'');}
function money2(c){var d=Math.floor(c/100),r=c%100;return '$'+String(d).replace(/\B(?=(\d{3})+$)/g,',')+'.'+(r<10?'0':'')+r;}
function read(v){var x=String(v).replace(/^ +| +$/g,'');if(x.charAt(0)==='$')x=x.slice(1).replace(/^ +/,'');if(!x)return {c:null,e:''};
if(!/^([0-9]{1,3}(,[0-9]{3})+|[0-9]{1,9})(\.[0-9]{1,2})?$/.test(x))return {c:null,e:BAD};
x=x.replace(/,/g,'');var p=x.split('.'),f=((p[1]||'')+'00').slice(0,2),c=parseInt(p[0],10)*100+parseInt(f,10);
if(!(c>0))return {c:null,e:LOW};if(c>10000000000)return {c:null,e:BAD};return {c:c,e:''};}
function say(el,x){if(el&&el.textContent!==x)el.textContent=x;}
function run(show){var sum=0,miss=0,bad=0;
for(var i=0;i<ins.length;i++){var n=ins[i],r=read(n.value),d=document.getElementById(n.id+'-d'),e=document.getElementById(n.id+'-e');
if(r.c!==null)sum+=r.c;else if(r.e)bad++;else miss++;
say(d,r.c!==null?money2(Math.floor((r.c*10+152)/304))+' a day':'-');
if(e&&(!r.e||show===n)){say(e,r.e);}
if(r.e&&e&&e.textContent){n.setAttribute('aria-invalid','true');}else{n.removeAttribute('aria-invalid');}}
var left=plan-sum,line=left>0?money(left)+' of the '+money(plan)+' plan is still to assign.':
left<0?money(-left)+' over the '+money(plan)+' plan.':(miss||bad)?'The amounts read so far come to the '+money(plan)+' plan.':
'The budgets add up to the '+money(plan)+' plan.';
if(miss)line+=' '+miss+' campaign'+(miss===1?' has':'s have')+' no budget.';
if(bad)line+=' '+bad+' amount'+(bad===1?' needs':'s need')+' fixing.';
say(s,line);say(tot,money(sum));
s.className='le-bstat '+(left===0&&!miss&&!bad?'ok':'no');
var ch=false;for(var k=0;k<ins.length;k++){if(ins[k].value!==ins[k].getAttribute('value'))ch=true;}
var bs=document.getElementById('le-bsend'),bc=document.getElementById('le-bchg');if(bs)bs.hidden=ch;if(bc)bc.hidden=!ch;}
for(var j=0;j<ins.length;j++){ins[j].addEventListener('input',function(){run(null);});
ins[j].addEventListener('change',function(ev){run(ev.target);});}
})();</script>"""


def budget_table(groups, st, counts=None) -> str:
    """Round 757: the campaigns table of one campaign per category. One row for
    each category: its name (the field's label), its keywords, its monthly
    budget field (empty until the account manager types it; the value comes
    back exactly as typed), the daily amount for what is typed, and the field's
    error under it. A total row and the status line. The fields belong to the
    preview form (form='le-pushf'), so Update preview posts them."""
    rows = []
    for i, g in enumerate(groups):
        n = i + 1
        c = st["cents"][i]
        err = st["errors"].get(i, "")
        kw = counts[i] if counts else len(g.get("positives") or [])
        day = f"{_money(_push._daily_budget(Decimal(c) / 100), 2)} a day" if c is not None else "-"  # noqa: SLF001
        rows.append(
            f"<tr><th scope='row'><label for='le-b{n}'>{esc(g.get('name'))}<span class='le-sr'> monthly budget in dollars"
            f"</span></label><small>{int(kw):,} keyword{'' if kw == 1 else 's'}</small></th>"
            f"<td class='le-bcell'><span class='le-bwrap'><span aria-hidden='true'>$</span><input class='le-bud' id='le-b{n}' "
            f"type='text' inputmode='decimal' name='push_budget' form='le-pushf' maxlength='{BUDGET_MAXLEN}' autocomplete='off' "
            f"value='{esc(st['raw'][i])}' aria-describedby='le-b{n}-e le-b{n}-d'{' aria-invalid=' + chr(39) + 'true' + chr(39) if err else ''}>"
            f"</span><p class='le-berr' id='le-b{n}-e' role='alert'>{esc(err)}</p></td>"
            f"<td class='r le-bday' id='le-b{n}-d'>{day}</td></tr>")
    return (f"<p id='le-bstat' class='le-bstat {'ok' if st['ready'] else 'no'}' role='status' aria-live='polite'>{esc(st['line'])}</p>"
            f"<div class='le-tablewrap'><table class='le-split le-btab' id='le-btab' data-plan='{int(st['plan'] * 100)}'>"
            "<thead><tr><th scope='col'>Campaign</th><th scope='col'>Monthly budget</th>"
            "<th scope='col' class='r'>Daily budget</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody>"
            f"<tfoot><tr><th scope='row'>Total</th><td><b id='le-btot'>{_amt(st['assigned'])}</b> of the "
            f"{_amt(st['plan'])} plan</td><td></td></tr></tfoot></table></div>"
            "<div class='le-actions' style='margin-top:10px'><button class='btn' type='submit' form='le-pushf'>Update preview"
            "</button><span class='le-hint' style='margin-top:0'>A daily budget is the monthly budget divided by 30.4.</span></div>"
            + BUDGET_JS)


def _push_controls(inputs, f, chosen, csrf, ak, filled, accounts=None, saved=None, suggested=None, saved_site=None,
                   groups=(), default_bid=False, themed=False) -> str:
    radios = []
    for i, t in zip(filled, f["tiers"]):
        rec = " (recommended)" if t["recommended"] and not default_bid else ""   # round 716 (R716-B3)
        radios.append(f"<label class='le-check'><input type='radio' name='push_tier' value='{i}'"
                      f"{' checked' if i == chosen else ''}> {_money(t['budget'])} a month{rec}</label>")
    bids = "".join(f"<option value='{v}'{' selected' if v == inputs['push_bid'] else ''}>{label}</option>" for v, label in BIDS)
    # Round 390: the preview form names the saved version only; the server reads
    # that version and its approval from the store, never the typed fields.
    return (f"<form method='post' action='{esc(_push_action('/push', ak, saved))}' data-turbo='false' id='le-pushf' class='le-pushform'>"
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
            f"<input type='hidden' name='estimate_id' value='{esc((saved or {}).get('id', ''))}'>"
            f"<input type='hidden' name='version' value='{esc((saved or {}).get('version', ''))}'>"
            + "<fieldset class='le-fs'><legend>Plan</legend>" + "".join(radios) + "</fieldset>"
            + _split_control(inputs, groups, themed)
            + _account_control(inputs, accounts, ak)
            + ("" if saved_site is None else _site_control(inputs, saved_site)) +
            f"<div><label for='le-bid'>Bidding</label><select id='le-bid' name='push_bid'>{bids}</select></div>"
            "<div><label for='le-cpc'>Cost per click bid (manual bidding only)</label>"
            f"<input id='le-cpc' type='text' inputmode='decimal' name='push_cpc' value='{esc(inputs['push_cpc'])}' maxlength='12' "
            f"placeholder='{esc(f'Suggested {suggested:.2f}' if suggested else 'For example 2.50')}' aria-describedby='le-cpc-h'>"
            f"<p class='le-hint' id='le-cpc-h'>{esc(_cpc_hint(suggested))}</p></div>"
            "<button class='btn' type='submit'>Update preview</button></form>")


NOT_CHOSEN = {"level": "block", "code": "account_not_chosen",
              "message": "no Google Ads account is chosen yet; the preview uses a placeholder account",
              "where": "account"}


def account_checks(posted, accounts):
    """Round 374: the account findings for the preview, from the posted value
    (never trusting the pick list) checked against the stored list."""
    if not str(posted or "").strip():
        return [dict(NOT_CHOSEN)] + (_push.account_findings(PLACEHOLDER_CUSTOMER, None) if accounts is None else [])
    return _push.account_findings(posted, accounts) + client_account_findings(posted, accounts)   # round 839


PUSH_HEAD = ("<section class='card' aria-labelledby='le-push'><h2 id='le-push'>Push preview (dry run)</h2>")
UNSAVED_PUSH = ("Save the estimate first. Every saved version starts pending; once a team member approves it, "
                "the push preview opens here.")
EDITED_PUSH = ("These changes are not saved yet. Save them as a new version; once a team member approves it, "
               "the push preview opens here.")


def push_locked(message) -> str:
    """Round 390: the push panel when there is no approved saved version to push.
    Round 780: it carries no Approve form; the version header holds the page's one."""
    return (PUSH_HEAD + f"<p class='le-note' role='status'>{esc(message)}</p>"
            + "<p class='le-hint'>The push preview and sending use only an approved saved version, checked again on the "
              "server each time.</p></section>")


def push_section(rec, inputs=None, csrf="", ak="", accounts=None, can_send=True, hide_send=False) -> str:
    """Round 390: the preview for one saved version, only when it is approved.
    `rec` is what push.approved_record returned (read fresh from the store);
    anything else is refused here too, so a caller can never skip the gate."""
    try:
        _push.require_approved(rec)
    except _push.NotApproved as exc:
        return push_locked(str(exc))
    pkg = rec["package"]
    if not isinstance(pkg, dict):
        return PUSH_HEAD + "<p class='le-err' role='alert'>The preview could not be built: the saved version cannot be read.</p></section>"
    try:
        f = _forecast.plan(pkg)
    except (ValueError, ArithmeticError) as exc:
        return PUSH_HEAD + f"<p class='le-err' role='alert'>The preview could not be built: {esc(problem(exc))}</p></section>"
    return _push_preview(pkg, f, inputs, csrf, ak, accounts, rec, can_send, hide_send)


def _no_site_finding(x) -> bool:
    """Review R606-2: only the findings the missing website itself causes (an ad
    with an empty final address, or no business website to check against); a
    category's own bad or off site final address still shows."""
    msg = str(x.get("message") or "")
    return ((x.get("code") == "final_url_off_site" and msg.startswith("the estimate has no website address"))
            or (x.get("code") == "bad_final_url" and msg.endswith(("got ['']", "got []"))))


def push_plan(pkg, f, inputs=None, accounts=None, rec=None) -> dict:
    """Round 615: the build and its checks for one saved version and the rep's
    choices, shared by the preview and the send so both see exactly the same
    operations and findings. Returns {inputs, filled, chosen, saved_site, pkg,
    result, findings, error}; `error` is a plain sentence when the build
    itself failed (then result is None)."""
    inputs = inputs or default_inputs()
    pkg, spanish_note = spanish_build(pkg, _LOG, sealed=True)   # round 792: the Spanish set it was saved with
    tiers = f["tiers"]
    # Review R329-2: a plan is the form's own tier number (1 to 3), so an empty
    # tier never shifts the choice onto another budget. build_package keeps the
    # filled tiers in form order, which is the order of f["tiers"].
    filled = [i for i, t in enumerate(inputs.get("tiers") or [], 1) if t][:len(tiers)]
    if len(filled) != len(tiers):
        filled = list(range(1, len(tiers) + 1))
    by_number = dict(zip(filled, tiers))
    rec_i = next((i for i, t in by_number.items() if t["recommended"]), filled[0])
    chosen = int(inputs["push_tier"]) if inputs.get("push_tier") and int(inputs["push_tier"]) in by_number else rec_i
    tier = by_number[chosen]
    customer = inputs.get("push_customer") or PLACEHOLDER_CUSTOMER
    # Round 606: a version saved without a website takes it here, for this
    # preview only (the saved version is never changed). Missing or not a full
    # address is one plain blocking check, never an error page.
    saved_site = str((pkg.get("estimate") or {}).get("url") or "").strip()
    site_finding = None
    if not saved_site:
        try:
            typed = optional_url(inputs.get("push_url"))
        except ValueError as exc:
            typed, site_finding = "", {"level": "block", "code": "website_invalid", "message": str(exc), "where": "website"}
        if typed:
            pkg = dict(pkg, estimate=dict(pkg.get("estimate") or {}, url=typed))
        elif site_finding is None:
            site_finding = {"level": "block", "code": "website_missing", "message": WEBSITE_NEEDED, "where": "website"}
    out = {"inputs": inputs, "filled": filled, "chosen": chosen, "saved_site": saved_site, "pkg": pkg,
           "result": None, "findings": [], "error": "", "spanish_note": spanish_note}
    try:
        cpc = _cpc(inputs.get("push_cpc")) if inputs.get("push_bid") == "MANUAL_CPC" else None
        try:
            _push._customer_digits(customer)  # noqa: SLF001 - the package's own account id rule
        except ValueError:
            raise ValueError("The Google Ads account must be 10 digits, like 123-456-7890.") from None
        # Round 634 (several categories, slice 3): one ad group per category, with the
        # estimate's edits applied exactly as the printable estimate shows them.
        # Round 995: a version saved themed sends its themed ad groups (push.push_groups);
        # the preview, Check with Google and Send all build from this one plan.
        result = _push.build_operations(pkg, tier["budget"], customer, bid_strategy=inputs.get("push_bid") or "MAXIMIZE_CLICKS",
                                        categories=_push.push_groups(pkg),
                                        extra_negatives=pkg.get("estimate_negatives") or (), cpc_bid=cpc)
        findings = (_push.approval_findings(rec) + _push.preflight(pkg, result)
                    + account_checks(inputs.get("push_customer"), accounts))
        if site_finding is not None:
            # One plain check in place of the final address checks it causes.
            findings = [site_finding] + [x for x in findings if not _no_site_finding(x)]
    except (ValueError, ArithmeticError) as exc:
        out["error"] = problem(exc)
        return out
    out.update(result=result, findings=findings)
    return out


SEND_LIVE_ENV = "LMS_PUSH_LIVE"
# Round 701 (decisions Nov 6 item 4): each refusal names its switch.
SEND_OFF_HINT = ("Sending is off here (LMS_PUSH_LIVE) until the owner turns it on for his first live push. Check with "
                 "Google works now and creates nothing.")
MASTER_OFF_HINT = ("Sending is off service wide ({name}), so nothing can be sent to Google Ads. Check with Google "
                   "works now and creates nothing.")
NOT_READY_HINT = "Fix the blocking checks above first. Nothing is sent while any check blocks."
SEND_NEEDS_SIGN_IN = "Sign in with your team account to check or send an estimate."


def push_live_on() -> bool:
    """Round 615: the real Send is on only when the host's deploy settings say
    so (LMS_PUSH_LIVE=1), which only the owner sets. Check with Google, which
    creates nothing, does not need it."""
    return os.environ.get(SEND_LIVE_ENV, "").strip() == "1"


def master_on() -> bool:
    """Round 701 (decisions Nov 6 item 4): the host's master write switch
    (WRITE_SWITCH, set by register; the original app reads SEPT_WRITE_ENABLED
    through src.config). Not connected, or a switch that cannot be read, is
    off: fail closed."""
    try:
        return WRITE_SWITCH is not None and WRITE_SWITCH() is True
    except Exception:  # noqa: BLE001 - an unreadable switch is off
        return False


def push_off_reason() -> str:
    """Round 701 (decisions Nov 6 item 4): "" when a real send may go, else the
    plain sentence naming the switch that is off. Both must be on:
    LMS_PUSH_LIVE (the owner's own switch for this send) and the master
    switch. Checked before any read or write, so a refused send makes no
    network call."""
    if not push_live_on():
        return SEND_OFF_HINT
    if not master_on():
        return MASTER_OFF_HINT.format(name=WRITE_SWITCH_NAME)
    return ""


def write_log_status(mode, state) -> str:
    """Round 701 (decisions Nov 6 item 4): the write log status for one
    attempt, in the words the portal's other sends use. A send: done is
    APPLIED, Google's refusal REFUSED, a lost answer UNKNOWN, anything stopped
    before the write REFUSED. Check with Google creates nothing: VALIDATED,
    VALIDATE_ERROR when Google refused or did not answer the check, REFUSED
    when a check stopped it first."""
    if mode == "check":
        return {"validated": "VALIDATED", "blocked": "REFUSED"}.get(state, "VALIDATE_ERROR")
    return {"done": "APPLIED", "rejected": "REFUSED", "unknown": "UNKNOWN"}.get(state, "REFUSED")


def write_log_row(*, run_id, mode, by, customer_id, rec, out) -> dict:
    """Round 701 (decisions Nov 6 item 4): one write log row for one attempt:
    the run id, the client (this screen's own, there is no client record),
    who, what (the action, the estimate version and the mode), the account,
    the outcome and Google's resource names on a done send. Ids and counts
    only: no keyword, ad text or token."""
    state = str((out or {}).get("state") or "blocked")
    status = write_log_status(mode, state)
    names = [str(x) for x in (out or {}).get("names") or [] if x] if state == "done" else []
    codes = [str(x.get("code") or "") for x in (out or {}).get("findings") or []
             if isinstance(x, dict) and x.get("level") == "block"][:20]
    said = [str(x) for x in (out or {}).get("messages") or [] if x][:3]
    if state == "done":
        message = f"Sent to Google Ads, paused: {len(names):,} items."
    elif state == "validated":
        message = "Google checked the send; nothing was created."
    elif state == "rejected":
        message = ("Google refused the check: " if mode == "check" else "Google refused the send: ") + "; ".join(said)
    elif state == "unknown":
        message = ("Google did not answer the check; nothing was created." if mode == "check" else
                   "Google Ads did not answer, so it is not known whether the items were created. Not sent again.")
    else:
        message = "Not sent: " + (", ".join(c for c in codes if c) or "stopped before the send") + "."
    rec = rec if isinstance(rec, dict) else {}
    return {"run_id": run_id, "client": "_lms:" + ORG, "customer_id": str(customer_id or ""),
            "action": WRITE_LOG_ACTION, "status": status, "actor": str(by or "")[:200],
            "resource_names": names, "message": message[:500],
            "payload": {"mode": mode, "state": state, "estimate_id": str(rec.get("id") or ""),
                        "version": str(rec.get("version") or ""), "items": len(names), "codes": codes}}


RESOLVE_FOUND = {"created": ("OBSERVED", "A person checked Google Ads after the lost answer: the items are in the account."),
                 "nothing": ("ABSENT", "A person checked Google Ads after the lost answer: nothing was created.")}


def settle_row(*, run_id, settles, by, customer_id, rec, found) -> dict:
    """Round 727 (circles audit Nov 7, rank 17): the write log row a person's resolve
    leaves after a lost answer. It carries the lost send's own run id when the send
    log kept it (so that UNKNOWN row is settled, OBSERVED or ABSENT as the portal's
    other sends settle theirs), else a new one naming nothing. Ids only: the note the
    person typed stays in the send log, never here."""
    status, message = RESOLVE_FOUND[found]
    rec = rec if isinstance(rec, dict) else {}
    return {"run_id": run_id, "client": "_lms:" + ORG, "customer_id": str(customer_id or ""),
            "action": WRITE_LOG_ACTION, "status": status, "actor": str(by or "")[:200],
            "resource_names": [], "message": message,
            "payload": {"mode": "resolve", "state": found, "estimate_id": str(rec.get("id") or ""),
                        "version": str(rec.get("version") or ""), "settles": str(settles or ""), "items": 0,
                        "codes": []}}


SETTLE_UNLOGGED = ("The write log could not record this check, so it still shows the lost send as not "
                   "known. Please tell the team and give them this run: {run}.")


def settle_unlogged_note(run_id) -> str:
    """Round 742 (decisions Nov 10 item 4, HANDOFF question 25, review note R729-1):
    the note a resolve shows when its settle row did not reach the write log (the log
    failed, the row could not be built, or no log is connected). The resolve itself
    stands. Only the run id is shown: it is the lost send's own (or the new one), the
    same id the team looks up in the write log; never the typed note or a reason."""
    run = re.sub(r"[^a-z0-9_]", "", str(run_id or ""))[:40]
    return f"<p class='le-warn' role='alert'>{esc(SETTLE_UNLOGGED.format(run=run))}</p>"


def log_attempt(row, log=None) -> bool:
    """Round 701 (decisions Nov 6 item 4): hand the row to the host's write log
    (WRITE_LOG). Never raises and never changes the send's answer; False when
    no log is connected or it failed (logged by type only). Review N701-3: the
    row may be given as a function, built inside the same guard."""
    if callable(row):
        try:
            row = row()
        except Exception as exc:  # noqa: BLE001 - the record never decides the send
            if log is not None:
                log.warning("lms send write log row failed: %s", type(exc).__name__)
            return False
    if WRITE_LOG is None:
        if log is not None:
            log.warning("lms send: no write log connected, run %s not logged", row.get("run_id"))
        return False
    try:
        WRITE_LOG(dict(row))
        return True
    except Exception as exc:  # noqa: BLE001 - the record never decides the send
        if log is not None:
            log.warning("lms send write log failed: %s", type(exc).__name__)
        return False


def _send_fields(inputs, rec, csrf) -> str:
    keep = "".join(f"<input type='hidden' name='{k}' value='{esc(inputs.get(k) or '')}'>" for k in PUSH_KEYS)
    return (f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
            f"<input type='hidden' name='estimate_id' value='{esc(rec.get('id', ''))}'>"
            f"<input type='hidden' name='version' value='{esc(rec.get('version', ''))}'>" + keep)


def push_summary(result) -> str:
    s = result["summary"]
    total = len(result["operations"])
    cid = result["customer_id"]
    camps = s.get("campaigns") if isinstance(s.get("campaigns"), list) else []
    many = f"{len(camps)} campaigns, " if len(camps) > 1 else ""   # round 639: one campaign per category
    return (f"Up to {total:,} items, all paused, in account {cid[:3]}-{cid[3:6]}-{cid[6:]}: {many}"
            f"{_money(s['daily_budget'], 2)} a day in all, {int(s['counts'].get('keywords', 0)):,} keywords."
            if many else
            f"Up to {total:,} items, all paused, in account {cid[:3]}-{cid[3:6]}-{cid[6:]}: "
            f"{_money(s['daily_budget'], 2)} a day, {int(s['counts'].get('keywords', 0)):,} keywords.")


def confirm_card(result, inputs, rec, csrf, ak, dialog=False, builds=False) -> str:
    """Round 615: the approval step before the one write. A <dialog> with
    script, the same card as its own page without it. The server sends only
    with confirm=yes from this card, and checks everything again.
    Round 849 (review R849-T2): with the agency's build switch on, the same
    card drafts a build for review instead, in its own words.
    Round 852 (Codex C849-1): the card names the action it approves (`action`,
    draft or send) and its plan digest binds it, so a draft approval can never
    authorize a live send, nor a send approval a draft."""
    action = ACTION_DRAFT if builds else ACTION_SEND
    if builds:
        head, hint = "Draft a build for review?", f"From {version_label(rec)}. {BUILD_NOTE}"
        tick, button = "I approve drafting these items, paused, as a build for review", "Draft the build"
    else:
        head = "Send to Google Ads?"
        hint = (f"From {version_label(rec)}. Everything is created paused; nothing serves until a person turns it on in "
                "Google Ads. Every check runs again on the live account right before the send.")
        tick, button = "I approve creating these items, paused, in this account", "Send now"
    inner = (f"<h2 id='le-confirm-h'>{esc(head)}</h2>"
             f"<p>{esc(push_summary(result))}</p>"
             f"<p class='le-hint'>{esc(hint)}</p>"
             f"<form method='post' action='{esc(_push_action('/push/send', ak, rec))}' data-turbo='false'>" + _send_fields(inputs, rec, csrf)
             + "<input type='hidden' name='mode' value='send'>"
             + f"<input type='hidden' name='action' value='{action}'>"
             + f"<input type='hidden' name='plan' value='{esc(plan_digest(result, rec, action))}'>"
             f"<label class='le-check'><input type='checkbox' name='confirm' value='yes' required> {esc(tick)}</label>"
             f"<div class='le-actions' style='margin-top:10px'><button class='btn' type='submit'>{esc(button)}</button>"
             + ("<button class='btn ghost' type='button' value='cancel' data-close>Cancel</button>" if dialog else
                "") + "</div></form>")
    if dialog:
        return f"<dialog id='le-confirm' class='le-dialog' aria-labelledby='le-confirm-h'>{inner}</dialog>"
    return f"<section class='card' aria-labelledby='le-confirm-h'>{inner}</section>"


# ---- Round 849 (campaign management survey round 12; owner decision Nov 15, D5): the switch.
# A per agency switch, off by default and set by hand (the host's `_lms_build_route_on(email)`,
# like gads_account_create_send). Off, or a host without it, or an estimate with no client: the
# Send is exactly today's. On, for an estimate that belongs to a client: Check with Google and
# Send now draft a build through campaign management's entry (the host's `_lms_build_entry`)
# and link to its review page; SEND_WRITE is never called and nothing reaches Google Ads but the
# entry's validate only check. While both paths exist each reads the other's record first
# (survey 5.3 step 6): the old path refuses when a drafted build exists for the same estimate
# version and account (`_lms_build_held`); the new path refuses while the account's send log
# ends in an open send (sending or unknown). The build's key is the estimate version and the
# account, so one version drafts one build per account.
BUILD_NOTE = ("Sending now drafts a build for review on the client's Manage page. Nothing is sent to Google Ads "
              "from this step.")
BUILD_HELD = ("A build is already drafted for this estimate version and account, so nothing was sent. Open it on "
              "the client's Manage page, or save a new version of the estimate.")
BUILD_HELD_UNREAD = ("Whether a build is waiting for this estimate version and account could not be read, so "
                     "nothing was sent. Try again in a moment.")
BUILD_SEND_OPEN = ("This account's last send from the estimator has no clear answer yet, so no build was drafted. "
                   "Settle that send first.")
BUILD_LOG_UNREAD = "The account's send log could not be read, so no build was drafted. Try again in a moment."
BUILD_KEY_REUSED = ("A different build was already drafted for this estimate version and account, so nothing was "
                    "stored. Save a new version of the estimate to draft a different build.")
BUILD_FAILED = "The build could not be drafted just now, so nothing was stored. Try again in a moment."
BUILD_REVIEW_RE = re.compile(r"^/c/[a-z0-9][a-z0-9_-]{0,63}/manage/builds/b_[0-9a-f]{20}$")


BUILD_SWITCH = None   # set by register(): the agency's switch for the signed in team member, read per request
BUILD_SWITCH_WHO = None   # round 985: set by register(): (email, the host's switch reader), the cache key
# Round 985 (circles audit Nov 28, Ready 5): the switch's answer for the screen, kept per email for a
# minute, so an opened estimate stops streaming every agency on each render. Display only: the send
# paths call build_route_on fresh, so a switch turned off still stops a send at once.
SWITCH_TTL = 60.0
SWITCH_CACHE_MAX = 512
_SWITCH_CACHE: dict = {}
_SWITCH_LOCK = threading.Lock()


def _switch_cached(who):
    """(found, answer) for this email when kept less than SWITCH_TTL ago. Never raises."""
    if not who:
        return False, False
    with _SWITCH_LOCK:
        hit = _SWITCH_CACHE.get(who)
    if hit and time.monotonic() - hit[0] < SWITCH_TTL:
        return True, hit[1]
    return False, False


def _switch_keep(who, on):
    if not who:
        return
    with _SWITCH_LOCK:
        if len(_SWITCH_CACHE) >= SWITCH_CACHE_MAX and who not in _SWITCH_CACHE:
            now = time.monotonic()
            for k in [k for k, v in _SWITCH_CACHE.items() if now - v[0] >= SWITCH_TTL]:
                del _SWITCH_CACHE[k]
            if len(_SWITCH_CACHE) >= SWITCH_CACHE_MAX:
                _SWITCH_CACHE.pop(next(iter(_SWITCH_CACHE)))
        _SWITCH_CACHE[who] = (time.monotonic(), bool(on))


def builds_on_for(rec) -> bool:
    """Round 849 (review R849-T2): True when this version's Check and Send draft a build: the
    version belongs to a client and the switch (BUILD_SWITCH, from register) says on."""
    slug = estimate_client(rec) if isinstance(rec, dict) else ""
    if not slug or slug == "?" or BUILD_SWITCH is None:
        return False
    # Round 889 (circles audit Nov 21, rank 3): an opened estimate asks twice per render (the send
    # controls and the version header), and each ask finds the staff member's agency. Keep the answer
    # for the rest of this request only, so the agency is found once. The send paths never read this:
    # they call build_route_on fresh, so a switch turned off still stops a send at once.
    memo = _request_memo()
    if memo is not None and BUILDS_ON_KEY in memo:
        return memo[BUILDS_ON_KEY]
    try:
        email, reader = BUILD_SWITCH_WHO() if callable(BUILD_SWITCH_WHO) else ("", None)
        email = str(email or "").strip().lower()
        who = (email, reader) if email and callable(reader) else None
        hash(who)
    except Exception:  # noqa: BLE001 - no key: read the switch, keep nothing
        who = None
    found, on = _switch_cached(who)
    if not found:
        try:
            on = BUILD_SWITCH() is True
            _switch_keep(who, on)   # round 985: only an answer is kept; an error is off and never kept
        except Exception:  # noqa: BLE001 - an unreadable switch is off
            on = False
    if memo is not None:
        memo[BUILDS_ON_KEY] = on
    return on


BUILDS_ON_KEY = "builds_on"


def _request_memo():
    """Round 889: a dict kept on flask.g for this request only, or None outside a request."""
    try:
        from flask import g, has_request_context
    except ImportError:   # pragma: no cover - the host always has Flask
        return None
    if not has_request_context():
        return None
    memo = g.get("_lms_request_memo")
    if not isinstance(memo, dict):
        memo = {}
        g._lms_request_memo = memo
    return memo


def build_route_strict(host, email) -> bool:
    """Round 985 (QA T985-1): build_route_on for the screen's kept answer only: an error from the host's
    switch reader reaches the caller (builds_on_for shows it as off and never keeps it), where
    build_route_on would answer False and the False would be kept a minute. The send paths keep
    build_route_on."""
    hook = getattr(host, "_lms_build_route_on", None)
    if not callable(hook) or not email:
        return False
    return hook(email) is True


def build_route_on(host, email) -> bool:
    """Round 849: True only when the host's switch says exactly True for this signed in team
    member's agency. No hook, no email, an odd answer or an error is off: today's Send."""
    hook = getattr(host, "_lms_build_route_on", None)
    if not callable(hook) or not email:
        return False
    try:
        return hook(email) is True
    except Exception:  # noqa: BLE001 - an unreadable switch is off
        return False


def build_key(estimate_id, version, customer_id) -> str:
    """Round 849: the build's idempotency key, one per estimate version and account."""
    return f"lms:{estimate_id}:v{int(version)}:{re.sub(r'[^0-9]', '', str(customer_id or ''))}"


def build_source(approved) -> dict:
    """Round 849: the build document's source, from the approved record read from the store."""
    return {"estimate_id": str(approved.get("id") or ""), "version": int(approved.get("version")),
            "approved_by": str(approved.get("approved_by") or ""), "approved_at": str(approved.get("approved_at") or "")}


def build_result_section(res, csrf="", ak="") -> str:
    """Round 849: what drafting a build came to, in plain words, with the link to its review page.
    Round 856: a drafted build also offers "Send this build", which only opens the build send card."""
    st = res.get("state") if isinstance(res, dict) else ""
    url = str(res.get("review_url") or "") if isinstance(res, dict) else ""
    link = (f"<p><a class='btn' href='{esc(url)}' data-turbo-frame='_top'>Open the build</a></p>"
            if BUILD_REVIEW_RE.fullmatch(url) else "")
    checks = [x for x in (res.get("checks") or []) if isinstance(x, dict)] if isinstance(res, dict) else []
    items = "".join(
        f"<li class='{'blk' if x.get('level') == 'block' else 'warn'}'><b>{'Blocking' if x.get('level') == 'block' else 'Note'}</b> "
        f"{esc(x.get('message', ''))} <small>{esc(x.get('where', ''))}</small></li>" for x in checks[:50])
    if st == "drafted":
        drafts = [d for d in (res.get("drafts") or []) if isinstance(d, dict)]
        checked = bool(drafts) and all(d.get("validated") is True for d in drafts)
        html_ = SEND_HEAD.format(title="Build drafted: nothing was sent") + (
            "<p role='status'>The build waits on the client's Manage page for review. Nothing was sent to Google Ads.</p>")
        html_ += "<p class='le-hint'>" + ("Google checked the whole build and found nothing wrong."
                                          if checked else "Google has not checked this build yet.") + "</p>"
    else:
        html_ = SEND_HEAD.format(title="Build refused: nothing was stored or sent") + (
            "<p role='status'>The build could not be drafted. Fix what is listed and try again. When the estimate "
            "itself has to change, save a new version first.</p>")
    if items:
        html_ += "<ul class='le-checks'>" + items + "</ul>"
    acct = res.get("account") if isinstance(res, dict) and isinstance(res.get("account"), dict) else {}
    bid, bslug = str(res.get("build_id") or "") if isinstance(res, dict) else "", str(acct.get("client_slug") or "")
    if st == "drafted" and csrf and link and re.fullmatch(r"b_[0-9a-f]{20}", bid) \
            and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", bslug):
        link += build_send_button(bslug, bid, csrf, ak)   # round 856
    return html_ + link + "</section>"


def build_block_section(code, message, where="build") -> str:
    """Round 849: one blocking line in the send result's shape."""
    return push_result_section({"state": "blocked", "findings": [{"level": "block", "code": code, "message": message,
                                                                  "where": where}]})


# ---- Round 856 (campaign management survey round 10 part 2b; contract review/round853/PART2B-CONTRACT.md;
# risk R3): the build send. A drafted build is sent by a signed in staff member, under the agency's build
# switch, while LMS_PUSH_LIVE and the master switch are on: one mutate through the estimator's writer, the read
# back (rounds 850, 851), one send state record (build_sends) and one write log row. Its own card, action
# send_build, whose digest covers the build id, the document digest, the account and the action, so a draft
# card or an estimator send card never matches it. Nothing here runs on page load.
ACTION_SEND_BUILD = "send_build"
BUILD_SEND_LOG_ACTION = "lms_build_send"   # the write log action of a build send
SEND_BUILD_PATH = "/push/send-build"
RESOLVE_BUILD_PATH = "/push/resolve-build"
# Round 1046 (live test Dec 8 2026): every POST only push page also answers a GET, with a redirect.
PUSH_GET_PATHS = ("/push", "/push/send", SEND_BUILD_PATH, RESOLVE_BUILD_PATH, "/push/resolve", "/push/record",
                  "/push/compare")
# Review R1046-1: "This reload sent nothing", never "Nothing was sent": a reload of a page after a real send must not
# read as if that send did not happen. Review R1046-2: the Update preview advice only on an approved version.
PUSH_REOPENED = "That page only comes from pressing a button, so the reload opened this estimate again. This reload sent nothing."
PUSH_REOPENED_PREVIEW = "Press Update preview to check your choices."
PUSH_REOPEN = ("That page only comes from pressing a button, so a reload cannot show it. This reload sent nothing. Open "
               "the approved version from Saved estimates, then press Update preview.")
# Open question for Jefe (contract, "Open questions"): does a sent build also leave a row in the estimator's
# send log (a sent_by_build row), so the old Send refuses for that version and account? Not decided, so not
# built. This switch is the one seam: it stays False and `sent_by_build_row` writes nothing while it is.
SENT_BY_BUILD_ROW = False

BUILD_SEND_WORDS = {
    "sign_in": SEND_NEEDS_SIGN_IN,
    "switch_off": ("The agency's build switch is off or could not be read, so nothing was sent. Builds are sent "
                   "only while it is on."),
    "bad_build": "That is not a build of a client, so nothing was sent.",
    "cm_off": "Sending a build is not connected here, so nothing was sent.",
    "build_unread": "The build could not be read just now, so nothing was sent. Try again in a moment.",
    "build_missing": "There is no drafted build with that id for this client, so nothing was sent.",
    "plan_changed": ("The build changed since you confirmed it, so nothing was sent. Review it and confirm again."),
    "action_changed": ("This card did not approve sending this build, so nothing was sent. Open the build's own "
                       "send card and confirm again."),
    "compile_failed": "The build could not be turned into a request, so nothing was sent.",
    "not_approved": "The estimate version behind this build is not approved now, so nothing was sent.",
    "estimate_unread": "The estimate behind this build could not be read, so nothing was sent.",
    "estimate_other_client": ("The estimate behind this build belongs to another client, so nothing was sent."),
    "client_not_yours": ("This client or account is not in your agency's workspace, so nothing was sent."),
    "client_unread": ("The client's record could not be read from the live store, so nothing was sent. Try again "
                      "in a moment."),
    "send_log_unread": "The account's send log could not be read, so nothing was sent. Try again in a moment.",
    "send_open": ("This account's last send from the estimator has no clear answer yet, so nothing was sent. "
                  "Settle that send first."),
    "write_log_unread": "The write log could not be read for this account, so nothing was sent. Try again later.",
    "write_log_open": ("The write log shows a send to this account with no clear answer yet, so nothing was sent. "
                       "Settle it first."),
    "build_send_unread": "The build sends for this account could not be read, so nothing was sent.",
    "build_send_open": ("A build send to this account has no clear answer yet, so nothing was sent. A person must "
                        "check the account in Google Ads and record it first."),
    "already_sent": "This build was already sent or is being sent, so nothing was sent again.",
    "claim_failed": "The send could not be started just now, so nothing was sent. Try again in a moment.",
    "switch_changed": ("A switch turned off right before the send, so nothing was sent. This build stays closed. "
                       "To send these items, save a new version of the estimate and draft its build; drafting the "
                       "same version again finds this same build."),
}
BUILD_SEND_TEXT = {
    "done": ("Build sent to Google Ads, paused", "Everything was created paused and the read back matched. Nothing "
             "serves until a person turns it on in Google Ads."),
    "rejected": ("Build not sent: nothing was created", "Nothing was created in Google Ads. Fix what is listed, "
                 "then draft and send a new build."),
    "unknown": ("No clear answer: check Google Ads", "It is not known whether every item was created as sent. This "
                "account takes no other build send until a person checks it in Google Ads and records it."),
    "blocked": ("Build not sent", "A check stopped the send, so nothing was sent."),
}
# Round 894 (circles audit Nov 21, rank 12; the Nov 7 audit's S1a): the estimator's own Send of an estimate
# that names a client asks that client's write switch, its own Google Ads account and the whole account fence,
# as the build entry does (campaign_management.build.accept.client_checks). The record is read fresh from the
# live store (host._lms_build_send_client, never the sheet), the fence through campaign management's host
# object (host._lms_build_cm().write_refusal). A host without either door, an unread record or a fence that
# cannot answer refuses: fail closed. Check with Google, which creates nothing, is unchanged.
CLIENT_SEND_TRUTHY = frozenset({"true", "yes", "y", "1"})   # src/write/guards.py guard 1's own set
CLIENT_SEND_WORDS = {
    "client_unread": ("The client's record could not be read from the live store, so nothing was sent. Try again "
                      "in a moment."),
    "client_not_opted_in": ("Changes are off for this client, so nothing was sent. Reporting access does not turn "
                            "changes on."),
    "account_not_client": "This account is not the client's Google Ads account, so nothing was sent.",
}


def client_send_findings(host, slug, customer_id, log=None) -> list:
    """Round 894: [] when the estimate's client may take this send, else one block finding."""
    def block(code, words=None):
        return [{"level": "block", "code": code, "message": words or CLIENT_SEND_WORDS[code], "where": "account"}]
    strict = getattr(host, "_lms_build_send_client", None)
    door = getattr(host, "_lms_build_cm", None)
    if not slug or not callable(strict) or not callable(door):
        return block("client_unread")
    try:
        client = strict(slug)
    except Exception as exc:  # noqa: BLE001 - an unread record is never a yes
        if log is not None:
            log.warning("lms send client read failed: %s", type(exc).__name__)
        return block("client_unread")
    if not isinstance(client, dict) or client.get("client_slug") not in (None, slug):
        return block("client_unread")
    if str(client.get("write_enabled") or "").strip().lower() not in CLIENT_SEND_TRUTHY:
        return block("client_not_opted_in")
    own = "".join(c for c in str(client.get("gads_customer_id") or "") if c.isdigit())
    if not own or own != "".join(c for c in str(customer_id or "") if c.isdigit()):
        return block("account_not_client")
    try:
        cm = door()
        why = cm.write_refusal(client, "gads", own) if cm is not None else None
    except Exception as exc:  # noqa: BLE001 - a fence that cannot answer is closed
        if log is not None:
            log.warning("lms send fence failed: %s", type(exc).__name__)
        why = None
    if why is None:
        return block("client_unread")
    if why:
        why = " ".join(str(why).split())[:600]
        return block("write_refused", why if "Nothing was sent" in why else why.rstrip(".") + ". Nothing was sent.")
    return []


# Round 894 (circles audit Nov 21, rank 11): a build send is judged by the same src/write guards every other
# Google create runs for its content, on exactly the operations it sends: each campaign budget is a positive
# amount (guard 2, and a budget create of 0 is refused too), every campaign, ad group and ad is created paused
# (guard 3), and each ad group's responsive search ad keeps Google's headline and description limits (guard 4,
# per ad group as round 766 judges a Search build). Permission (the master switch, the client's write switch,
# its account and the fence) is already asked in step 6. Keyword criteria are not passed to guard 3: they are
# created ENABLED under their paused ad group, as the estimator's own push creates them, and serve nothing
# until a person turns the ad group on. A guard that cannot judge refuses.
BUILD_GUARD_SERVING = ("campaign_operation", "ad_group_operation", "ad_group_ad_operation")
# The kinds campaign_management.build.compile makes (its ALLOWED_OPERATIONS), copied so this file imports
# nothing of campaign management; any other kind cannot be judged here and is refused.
BUILD_GUARD_KINDS = frozenset({
    "campaign_budget_operation", "campaign_operation", "campaign_criterion_operation", "ad_group_operation",
    "ad_group_criterion_operation", "shared_set_operation", "shared_criterion_operation",
    "campaign_shared_set_operation", "ad_group_ad_operation",
})
BUILD_GUARD_WORDS = {
    "guard_unread": "The safety checks could not judge this build, so nothing was sent.",
    "not_paused": "A campaign, ad group or ad in this build is not created paused, so nothing was sent.",
    "budget_not_positive": "A campaign budget in this build is not a positive amount, so nothing was sent.",
}


def build_guard_findings(host, client, slug, customer_id, operations, log=None) -> list:
    """Round 894: [] when the build's operations pass guards 2 to 4, else one block finding. The guards
    module is the host's plug (host._lms_write_guards), so this file still imports nothing of the host."""
    def block(code, words=None):
        return [{"level": "block", "code": code, "message": words or BUILD_GUARD_WORDS[code], "where": "build"}]
    try:
        _guards = host._lms_write_guards()  # noqa: SLF001
        if _guards is None:
            raise RuntimeError("no guards")
    except Exception as exc:  # noqa: BLE001 - no guards here: closed
        if log is not None:
            log.warning("lms build guards import failed: %s", type(exc).__name__)
        return block("guard_unread")
    try:
        who = dict(client or {}, client_slug=slug)
        budgets, serving, names, groups = [], [], {}, []
        made = {"campaign_operation": set(), "shared_set_operation": set()}
        # Round 894 review R894-1 and R894-2: only the kinds the compile makes, every serving create PAUSED
        # exactly, and every child under a parent created in this same request (so a keyword created
        # ENABLED always sits under a paused ad group of this build). Anything else cannot be judged.
        parent = {"ad_group_operation": ("campaign", "campaign_operation"),
                  "campaign_criterion_operation": ("campaign", "campaign_operation"),
                  "campaign_shared_set_operation": ("campaign", "campaign_operation"),
                  "shared_criterion_operation": ("shared_set", "shared_set_operation"),
                  "ad_group_criterion_operation": ("ad_group", "ad_group_operation"),
                  "ad_group_ad_operation": ("ad_group", "ad_group_operation")}
        for op in operations:
            if not isinstance(op, dict) or len(op) != 1:
                raise ValueError("an operation is not one create")
            kind, body = next(iter(op.items()))
            create = body.get("create") if isinstance(body, dict) else None
            if kind not in BUILD_GUARD_KINDS or not isinstance(create, dict) or set(body) != {"create"}:
                raise ValueError("an operation is not a create of a kind the build makes")
            if kind in parent:
                field_, of = parent[kind]
                there = names if of == "ad_group_operation" else made[of]
                if str(create.get(field_) or "") not in there:
                    raise ValueError("an item is not under a parent created in this build")
            if kind in made:
                made[kind].add(str(create.get("resource_name") or ""))
            if kind == "campaign_budget_operation":
                amount = create.get("amount_micros")
                if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
                    return block("budget_not_positive")
                budgets.append(amount)
            if kind in BUILD_GUARD_SERVING:
                if create.get("status") != "PAUSED":
                    return block("not_paused")
                serving.append(op)
            if kind == "ad_group_operation":
                names[str(create.get("resource_name") or "")] = str(create.get("name") or "")
            if kind == "ad_group_ad_operation":
                rsa = (create.get("ad") or {}).get("responsive_search_ad") if isinstance(create.get("ad"), dict) \
                    else None
                if not isinstance(rsa, dict):
                    raise ValueError("an ad is not a responsive search ad")
                texts = {}
                for key, field_type in (("headlines", "HEADLINE"), ("descriptions", "DESCRIPTION")):
                    items = rsa.get(key)
                    if not isinstance(items, list) or any(
                            not isinstance(x, dict) or not isinstance(x.get("text"), str) for x in items):
                        raise ValueError("an ad's texts are not a list of texts")
                    texts[field_type] = [x["text"] for x in items]
                groups.append({"name": names.get(str(create.get("ad_group") or ""), ""), "assets": texts})
        if not budgets or not groups:
            raise ValueError("a build with no budget or no ad")
        for amount in budgets:
            _guards.assert_positive_budget(_guards.WriteRequest(client=who, action="create_search",
                                                                customer_id=str(customer_id), budget_micros=amount,
                                                                dry_run=False))
        _guards.assert_created_paused(_guards.WriteRequest(client=who, action="create_search",
                                                           customer_id=str(customer_id), operations=serving,
                                                           dry_run=False))
        _guards.assert_asset_shape(_guards.WriteRequest(client=who, action="create_search",
                                                        customer_id=str(customer_id), asset_groups=groups,
                                                        dry_run=False))
    except _guards.WriteRefused as exc:
        why = " ".join(str(exc).split())[:800]
        return block("guard_refused", why if "Nothing was sent" in why else why.rstrip(".") + ". Nothing was sent.")
    except Exception as exc:  # noqa: BLE001 - a guard that cannot judge refuses
        if log is not None:
            log.warning("lms build guards failed: %s", type(exc).__name__)
        return block("guard_unread")
    return []


RESOLVE_FOUND_BUILD = {"created": ("OBSERVED", "A person checked Google Ads after an unclear build send: the "
                                               "items are in the account."),
                       "nothing": ("ABSENT", "A person checked Google Ads after an unclear build send: nothing "
                                             "was created.")}


class _GuardRefused(Exception):
    """Round 856: the guard before the one mutate refused (a switch changed); nothing was sent."""


def build_send_digest(build_id, document_digest, customer_id, action=ACTION_SEND_BUILD) -> str:
    """Round 856: what the person confirmed on the build send card, bound to the build id, the build
    document's digest, the account and the action. Any other action raises, so no other card's digest
    can be made here."""
    import hashlib
    if action != ACTION_SEND_BUILD:
        raise ValueError("unknown action")
    raw = json.dumps({"kind": "build_send", "build": str(build_id), "doc": str(document_digest),
                      "cid": str(customer_id), "a": action}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def build_send_off_reason() -> str:
    """Round 856 (contract step 3): "" when both live switches are on, else words naming both."""
    if push_live_on() and master_on():
        return ""
    off = [n for n, on in ((SEND_LIVE_ENV, push_live_on()), (WRITE_SWITCH_NAME, master_on())) if not on]
    return (f"A build is sent only while {SEND_LIVE_ENV} and the master switch ({WRITE_SWITCH_NAME}) are both on. "
            f"Off now: {' and '.join(off)}. Nothing was sent.")


def sent_by_build_row(**_kw):
    """Round 856: the seam for the open question (SENT_BY_BUILD_ROW). Writes nothing and returns None
    while the switch is off, which it is until Jefe decides."""
    if not SENT_BY_BUILD_ROW:
        return None
    raise NotImplementedError("the sent_by_build row waits on Jefe's decision")


def write_log_open(rows) -> bool:
    """Round 856 (contract step 7): True when the rows hold a run with an UNKNOWN row and no row that
    settles it (OBSERVED or ABSENT). Odd rows count as open."""
    runs = {}
    for r in rows or []:
        if not isinstance(r, dict):
            return True
        runs.setdefault(str(r.get("run_id") or ""), set()).add(str(r.get("status") or ""))
    return any("UNKNOWN" in st and not st & {"OBSERVED", "ABSENT"} for st in runs.values())


def write_log_open_runs(rows):
    """Round 864 (Codex C856-1): the run ids that write_log_open counts as open (an UNKNOWN row and no
    OBSERVED or ABSENT row), or None when a row is odd, so nothing can be matched to it."""
    runs = {}
    for r in rows or []:
        if not isinstance(r, dict):
            return None
        runs.setdefault(str(r.get("run_id") or ""), set()).add(str(r.get("status") or ""))
    return {run for run, st in runs.items() if run and "UNKNOWN" in st and not st & {"OBSERVED", "ABSENT"}}


def build_write_log_row(*, run_id, by, slug, customer_id, build_id, state, names=(), codes=(), messages=()):
    """Round 856 (contract step 11, round 701): one write log row for one build send, under its run id,
    for the build's own client. Ids and counts only."""
    status = {"done": "APPLIED", "rejected": "REFUSED", "unknown": "UNKNOWN"}.get(state, "REFUSED")
    names = [str(x) for x in names if x] if state == "done" else []
    message = {"done": f"Build sent to Google Ads, paused: {len(names):,} items.",
               "rejected": "Build not sent: nothing was created.",
               "unknown": "Build send with no clear answer; not sent again."}.get(state, "Build not sent.")
    return {"run_id": run_id, "client": str(slug), "customer_id": str(customer_id or ""),
            "action": BUILD_SEND_LOG_ACTION, "status": status, "actor": str(by or "")[:200],
            "resource_names": names, "message": message,
            "payload": {"mode": "send_build", "state": state, "build_id": str(build_id), "items": len(names),
                        "codes": [str(c) for c in codes][:20], "said": [str(m)[:300] for m in messages][:3]}}


def _build_hidden(slug, build_id, csrf) -> str:
    return (f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
            f"<input type='hidden' name='slug' value='{esc(slug)}'>"
            f"<input type='hidden' name='build_id' value='{esc(build_id)}'>")


def build_send_button(slug, build_id, csrf, ak) -> str:
    """Round 856: the way to the build send card from a drafted build's result. It only opens the card."""
    return (f"<form method='post' action='{esc(PATH + SEND_BUILD_PATH + _q(ak))}' data-turbo='false' "
            f"class='le-actions'>" + _build_hidden(slug, build_id, csrf)
            + "<button class='btn ghost' type='submit'>Send this build</button></form>")


def build_send_card(rec, ops_count, csrf, ak) -> str:
    """Round 856: the build send's own confirmation card (action send_build)."""
    cid = str(rec.get("customer_id") or "")
    bid, slug, digest = rec["build_id"], rec["client_slug"], rec["document_digest"]
    return ("<section class='card' aria-labelledby='le-sendb-h' id='le-sendb'>"
            "<h2 id='le-sendb-h'>Send this build to Google Ads?</h2>"
            f"<p>{int(ops_count):,} items, all paused, in account {esc(_dashed(cid))} for {esc(slug)}.</p>"
            "<p class='le-hint'>Everything is created paused; nothing serves until a person turns it on in Google "
            "Ads. Every check runs again right before the send, and what was created is read back.</p>"
            f"<form method='post' action='{esc(PATH + SEND_BUILD_PATH + _q(ak))}' data-turbo='false'>"
            + _build_hidden(slug, bid, csrf)
            + f"<input type='hidden' name='doc' value='{esc(digest)}'>"
            + f"<input type='hidden' name='action' value='{ACTION_SEND_BUILD}'>"
            + f"<input type='hidden' name='plan' value='{esc(build_send_digest(bid, digest, cid))}'>"
            "<label class='le-check'><input type='checkbox' name='confirm' value='yes' required> I approve creating "
            "these items, paused, in this account</label>"
            "<div class='le-actions' style='margin-top:10px'><button class='btn' type='submit'>Send the build</button>"
            "</div></form></section>")


def build_resolve_form(slug, build_id, csrf, ak) -> str:
    """Round 856: a person records what they found after an unclear build send; it unlocks the account."""
    return (f"<form method='post' action='{esc(PATH + RESOLVE_BUILD_PATH + _q(ak))}' data-turbo='false' "
            "class='le-pushform'>" + _build_hidden(slug, build_id, csrf)
            + "<div><label for='le-resb-note'>What you found in Google Ads</label>"
            "<input id='le-resb-note' type='text' name='note' maxlength='300' required "
            "placeholder='For example: nothing was created'></div>"
            "<fieldset class='le-fs le-found'><legend>In the account</legend>"
            "<label class='le-check'><input type='radio' name='found' value='nothing' required> Nothing was created</label>"
            "<label class='le-check'><input type='radio' name='found' value='created'> The campaign is there</label></fieldset>"
            # Round 984 (circles audit Nov 28, Ready 4): the ids open each campaign's launch follow up.
            "<div><label for='le-resb-camps'>If the campaign is there, its campaign id (more than one: commas)</label>"
            "<input id='le-resb-camps' type='text' name='campaigns' maxlength='1100' inputmode='numeric' "
            "autocomplete='off' placeholder='For example: 21474836470'></div>"
            "<label class='le-check'><input type='checkbox' name='confirm' value='yes' required> I checked this account in "
            "Google Ads</label><button class='btn' type='submit'>Record and unlock</button></form>")


def build_send_section(state, findings=(), messages=(), names=(), resolve_html="") -> str:
    """Round 856: what one build send came to, in plain words, in the send result's shape."""
    st = state if state in BUILD_SEND_TEXT else "blocked"
    title, line = BUILD_SEND_TEXT[st]
    out = SEND_HEAD.format(title=esc(title)) + f"<p role='status'>{esc(line)}</p>"
    blocks = [x for x in findings if isinstance(x, dict) and x.get("level") == "block"]
    if blocks:
        out += "<ul class='le-checks'>" + "".join(
            f"<li class='blk'><b>Blocking</b> {esc(x.get('message', ''))} <small>{esc(x.get('where', ''))}</small></li>"
            for x in blocks[:20]) + "</ul>"
    msgs = [m for m in messages if m]
    if msgs:
        out += "<ul>" + "".join(f"<li>{esc(m)}</li>" for m in msgs[:5]) + "</ul>"
    if st == "done":
        camp = next((n for n in names if "/campaigns/" in n), "")
        out += f"<p class='le-hint'>{len(names):,} items created" + (f"; campaign {esc(camp)}" if camp else "") + ".</p>"
    return out + resolve_html + "</section>"


CONFIRM_JS = """<script>
(function(){var b=document.getElementById('le-send-open'),d=document.getElementById('le-confirm');
if(!b||!d||typeof d.showModal!=='function')return;
b.addEventListener('click',function(e){e.preventDefault();d.showModal();});
d.querySelectorAll('[data-close]').forEach(function(x){x.addEventListener('click',function(){d.close();});});
})();</script>"""


# Round 758 (review R757, there since round 615): Check with Google and Send carry the
# choices last posted (plan, campaigns, account, website, bidding), not what the fields
# show now. The moment a choice in the preview form differs from the page as it came,
# the send controls hide and a line says to press Update preview; putting the choice
# back shows them again. The script only hides and shows; the server still reads the
# saved version, runs every check and compares the plan on every send. The campaign
# budget fields have their own line (round 757).
STALE_NOTE = ("You changed a choice above. Press Update preview to check it again. Check with Google and Send come back "
              "once the preview shows it.")
STALE_JS = ("<script>(function(){var f=document.getElementById('le-pushf'),c=document.getElementById('le-sendc'),"
            "n=document.getElementById('le-stale');if(!f||!c||!n||!f.elements)return;"
            # Review R758-1: compared with the page as the server wrote it (the default state of every
            # field), never with what the fields held when the script ran, so a browser that puts typed
            # values back after a reload or a step back cannot make an edited form look untouched.
            "function changed(){for(var i=0;i<f.elements.length;i++){var e=f.elements[i];"
            "if(!e.name||e.type==='hidden'||/(^| )le-bud( |$)/.test(e.className))continue;"   # the budget fields have their own line
            "if(e.type==='radio'||e.type==='checkbox'){if(e.checked!==e.defaultChecked)return true;}"
            # a select with no option marked shows its first one: that is its default, not a change
            "else if(e.options){var d=0;for(var k=0;k<e.options.length;k++){"
            "if(e.options[k].defaultSelected){d=k;break;}}if(e.selectedIndex!==d)return true;}"
            "else if(e.value!==e.defaultValue)return true;}return false;}"
            "function run(){var ch=changed();c.hidden=ch;n.hidden=!ch;}"
            "f.addEventListener('input',run);f.addEventListener('change',run);"
            "window.addEventListener('pageshow',run);run();})();</script>")
STALE_TAIL = f"<p class='le-warn' id='le-stale' role='status' hidden>{html.escape(STALE_NOTE)}</p>" + STALE_JS


def push_send_controls(result, ready, inputs, rec, csrf, ak, can_send=True) -> str:
    """Round 615: Check with Google (validate only, creates nothing) and Send
    (the approval popup). Both post to /push/send; the server reads the version
    and its approval from the store again and runs every check again."""
    if not can_send:
        return (f"<div class='le-actions' style='margin-top:12px'><p class='le-hint'>{esc(SEND_NEEDS_SIGN_IN)}"
                f"{sign_in_link(rec)}</p></div>")   # round 719
    if not ready:
        return ("<div class='le-actions' style='margin-top:12px'><button class='btn' type='button' disabled "
                "aria-describedby='le-send-h'>Send to Google Ads</button>"
                f"<span class='le-hint' id='le-send-h'>{esc(NOT_READY_HINT)}</span></div>")
    builds = builds_on_for(rec)   # round 849 (review R849-T2): the controls say what the server will do
    off = "" if builds else push_off_reason()   # round 701 (decisions Nov 6 item 4): both switches, the reason named
    live = not off
    check = (f"<form method='post' action='{esc(_push_action('/push/send', ak, rec))}' data-turbo='false'>" + _send_fields(inputs, rec, csrf)
             + "<input type='hidden' name='mode' value='check'><button class='btn ghost' type='submit'>"
             + ("Check with Google and draft a build" if builds else "Check with Google (creates nothing)") + "</button></form>")
    if live:
        send = (f"<form method='post' action='{esc(_push_action('/push/send', ak, rec))}' data-turbo='false'>" + _send_fields(inputs, rec, csrf)
                + "<input type='hidden' name='mode' value='confirm'><button class='btn' id='le-send-open' type='submit'>"
                + ("Draft a build for review" if builds else "Send to Google Ads") + "</button></form>")
        return ("<div id='le-sendc'><div class='le-actions' style='margin-top:12px'>" + check + send + "</div>"
                + confirm_card(result, inputs, rec, csrf, ak, dialog=True, builds=builds) + CONFIRM_JS + "</div>" + STALE_TAIL)
    return ("<div id='le-sendc'><div class='le-actions' style='margin-top:12px'>" + check
            + "<button class='btn' type='button' disabled aria-describedby='le-send-h'>Send to Google Ads</button>"
            f"<span class='le-hint' id='le-send-h'>{esc(off)}</span></div></div>" + STALE_TAIL)


def _negs_txt(n) -> str:
    return "no negatives list" if not n else f"{n:,} negative{'' if n == 1 else 's'} in its list"


def _owners(pkg) -> dict:
    """Round 995 (review N995-1): {themed ad group name: its category's name} for the
    groups the one campaign build sends, {} when none or unreadable."""
    try:
        return {str(g.get("name")): str(g.get(_push.THEMED_KEY)) for g in _push.push_groups(pkg)
                if isinstance(g.get(_push.THEMED_KEY), str)}
    except (ValueError, TypeError):
        return {}


def push_groups_section(result, themed=False, owners=None) -> str:
    """Round 634: with several ad groups, each one as it would be created: its
    name, keywords, negatives in its shared list and the ad's final address.
    Read from the build itself, so it shows exactly what would be sent."""
    ops = result.get("operations") or []
    groups, order, lists = {}, [], {}
    for op in ops:
        kind, b = _push._kind_and_body(op)  # noqa: SLF001 - the push's own reading of an operation
        if kind == "ad_group":
            groups[b.get("resource_name")] = {"name": b.get("name"), "kw": 0, "url": ""}
            order.append(b.get("resource_name"))
        elif kind == "ad_group_criterion" and b.get("ad_group") in groups:
            groups[b["ad_group"]]["kw"] += 1
        elif kind == "ad_group_ad" and b.get("ad_group") in groups:
            groups[b["ad_group"]]["url"] = ((b.get("ad") or {}).get("final_urls") or [""])[0]
        elif kind == "shared_set":
            lists[b.get("resource_name")] = {"name": b.get("name"), "n": 0}
        elif kind == "shared_criterion" and b.get("shared_set") in lists:
            lists[b["shared_set"]]["n"] += 1
    if len(order) < 2:
        return ""
    by_name = {str(v["name"]): v["n"] for v in lists.values()}

    def negs(name) -> str:
        n = by_name.get(name + " negatives")
        if n is not None or not themed:
            return _negs_txt(n or 0)
        # Round 995: a themed group is covered by its category's list ("<category> negatives"),
        # which sits on the campaign. Review N995-1: the category comes from the build's own
        # ad groups (push.THEMED_KEY on push.push_groups), never from the group's name.
        own = (owners or {}).get(name) or ""
        if not own or own + " negatives" not in by_name:
            return _negs_txt(0)
        c = by_name[own + " negatives"]
        return f"{c:,} negative{'' if c == 1 else 's'} in the {own} list"
    rows = "".join(
        f"<li><b>{esc(groups[r]['name'])}</b> <small>{groups[r]['kw']:,} keyword{'' if groups[r]['kw'] == 1 else 's'}, "
        f"{esc(negs(str(groups[r]['name'])))}, ad to {esc(groups[r]['url'])}</small></li>"
        for r in order)
    lead = (f"{len(order)} ad groups in one paused campaign: each category's themed ad groups, as the Ad groups card "
            "shows them. Each keeps its category's ad (with two variants led by what the customer gets) and final address, "
            "and the category's negatives list covers all its groups. A keyword removed for the estimate leaves every "
            "ad group." if themed else
            f"{len(order)} ad groups in one paused campaign, one per category. A keyword removed for "
            "the estimate leaves every ad group; added keywords and ad copy edits are in the first; a keyword in two "
            "categories runs once, in the first ad group that has it.")
    return ("<h2 style='margin-top:16px'>Ad groups</h2>"
            f"<p class='le-hint'>{lead}</p>"
            f"<ul class='le-grouplist'>{rows}</ul>")


# Round 1052 (the owner, Dec 9 2026): ads 2 and 3 lead with what the customer gets, not keyword echoes.
ADS_LEAD = ("Each ad group gets up to three responsive search ads, all paused. Ad 1 is the category's ad; ads 2 "
            "and 3 are variants of it, led by lines about what the customer gets and the ad group's own keywords. "
            "All of an ad group's ads share its final address and display paths.")


def push_ads_section(result) -> str:
    """Round 1047 (the owner, Dec 9 2026: three RSAs per ad group): every ad the build would create, by ad
    group, as "Ad 1", "Ad 2", "Ad 3" with its headlines and descriptions. Read only, read from the build's
    own operations, so it shows exactly what would be sent. Closed by default, no script."""
    groups, order = {}, []
    for op in result.get("operations") or []:
        kind, b = _push._kind_and_body(op)  # noqa: SLF001 - the push's own reading of an operation
        if kind == "ad_group":
            groups[b.get("resource_name")] = {"name": b.get("name"), "ads": []}
            order.append(b.get("resource_name"))
        elif kind == "ad_group_ad" and b.get("ad_group") in groups:
            rsa = (b.get("ad") or {}).get("responsive_search_ad") or {}
            groups[b["ad_group"]]["ads"].append(([str(h.get("text", "")) for h in rsa.get("headlines") or []],
                                                 [str(d.get("text", "")) for d in rsa.get("descriptions") or []]))
    rows = []
    for rn in order:
        g = groups[rn]
        if not g["ads"]:
            continue
        ads = "".join(
            f"<p style='margin:8px 0 0'><b>Ad {i}</b> <small>{len(hs)} headline{'' if len(hs) == 1 else 's'}, "
            f"{len(ds)} description{'' if len(ds) == 1 else 's'}</small></p>"
            f"<ul class='le-kwlist'>{''.join(f'<li>{esc(h)}</li>' for h in hs)}</ul>"
            f"<ul class='le-kwlist'>{''.join(f'<li>{esc(d)}</li>' for d in ds)}</ul>"
            for i, (hs, ds) in enumerate(g["ads"], 1))
        n = len(g["ads"])
        rows.append(f"<details><summary>{esc(g['name'])}: {n} ad{'' if n == 1 else 's'}</summary>{ads}</details>")
    if not rows:
        return ""
    return ("<h2 style='margin-top:16px'>Ads</h2>" f"<p class='le-hint'>{esc(ADS_LEAD)}</p>" + "".join(rows))


def _groups_or_none(pkg) -> list:
    """Round 636: the ad groups of an estimate with several categories, [] otherwise or when unreadable."""
    try:
        g = _push.ad_groups(pkg)
    except (ValueError, TypeError):
        return []
    return g if len(g) > 1 else []


def split_plan(pp, f, inputs, accounts, rec) -> dict:
    """Round 639: the one campaign per category build and its checks, shared by
    the preview and the send so both see exactly the same request: the plan's
    budget split between the categories (push.build_campaigns), the campaigns
    as one request (push.merge_campaigns), and every check: the website, the
    approval, the whole build (push.campaigns_findings), the request as built
    (push.merged_findings) and the account. Returns {built, result, findings,
    error}; `error` is a plain sentence when the build failed."""
    out = {"built": None, "result": None, "findings": [], "error": "", "groups": [], "budgets": None}
    tiers = dict(zip(pp["filled"], f["tiers"]))
    tier = tiers[pp["chosen"]]["budget"]
    pkg = pp["pkg"]
    try:
        # Round 757: the account manager's typed budgets, or nothing is built. An
        # unready set (one missing, one unreadable, a cent off the plan) stops here,
        # for the preview and for the send alike.
        groups = _push.ad_groups(pkg)
        st = budget_state(tier, len(groups), inputs.get("push_split_budgets"))
        out.update(groups=groups, budgets=st)
        if not st["ready"]:
            out["error"] = f"The campaign budgets are not ready. {st['line']} {BUDGETS_HINT}"
            return out
        cpc = _cpc(inputs.get("push_cpc")) if inputs.get("push_bid") == "MANUAL_CPC" else None
        built = _push.build_campaigns(pkg, tier, inputs.get("push_customer") or PLACEHOLDER_CUSTOMER,
                                      bid_strategy=inputs.get("push_bid") or "MAXIMIZE_CLICKS",
                                      budgets=[Decimal(c) / 100 for c in st["cents"]], cpc_bid=cpc)
        merged = _push.merge_campaigns(built)
    except (ValueError, ArithmeticError) as exc:
        msg = problem(exc)
        out["error"] = msg[:1].upper() + msg[1:]
        return out
    site = [x for x in pp["findings"] if x.get("code") in ("website_missing", "website_invalid")]   # review N636-4
    findings = site + (_push.approval_findings(rec) + _push.campaigns_findings(built)
                       + _push.merged_findings(built, merged) + account_checks(inputs.get("push_customer"), accounts))
    if site:
        findings = site + [x for x in findings[len(site):] if not _no_site_finding(x)]
    out.update(built=built, result=merged, findings=findings)
    return out


def split_section(pkg, f, pp, inputs, accounts, rec, csrf="", ak="", can_send=True, hide_send=False) -> str:
    """Round 636: the preview of one campaign per category (the owner's decision
    Oct 29 item 11). Round 757 (the owner, Nov 10 2026): the account manager
    types every campaign's monthly budget in the campaigns table; nothing fills
    one in. Until every campaign has a budget and together they are exactly the
    plan, nothing is built: no checks, no Check with Google, no Send, and the
    status line says why. Round 639: an approved version that passes every
    check offers Check with Google and Send, for all campaigns in one request."""
    sp = split_plan(pp, f, inputs, accounts, rec)
    h2 = "<h2 style='margin-top:16px'>One campaign per category</h2>"
    st, groups = sp["budgets"], sp["groups"]
    if st is None:
        return h2 + f"<p class='le-err' role='alert'>{esc(sp['error'])}</p>"
    n = len(groups)
    if not st["ready"]:
        each = "each with its category's themed ad groups" if _push.structure_themed(pkg) else "one ad group each"   # round 995
        return (h2 + f"<p class='le-hint'>{n} paused campaigns, {each}. You type each campaign's monthly budget; "
                f"together they must be exactly the {_amt(st['plan'])} plan. In its own campaign a category keeps all of "
                "its own negatives.</p>" + budget_table(groups, st)
                + f"<p class='le-note' id='le-bwhy'>{esc(BUDGETS_HINT)} {esc(BUDGETS_GATE)}</p>")
    if sp["error"]:
        return h2 + budget_table(groups, st) + f"<p class='le-err' role='alert'>{esc(sp['error'])}</p>"
    built, findings = sp["built"], sp["findings"]
    table = budget_table(groups, st, [int(c["result"]["summary"]["counts"].get("keywords", 0)) for c in built["campaigns"]])
    blocks = [x for x in findings if x["level"] == "block"]
    warns = [x for x in findings if x["level"] == "warn"]
    ready = not blocks
    badge = ("<span class='le-ready ok'>Ready to send</span>" if ready else
             f"<span class='le-ready no'>Not ready: {len(blocks)} blocking check{'' if len(blocks) == 1 else 's'}</span>")
    items = "".join(f"<li class='{'blk' if x['level'] == 'block' else 'wrn'}'><b>{'Blocking' if x['level'] == 'block' else 'Warning'}</b> "
                    f"{esc(x['message'])} <small>{esc(x['where'])}</small></li>" for x in blocks + warns)
    listing = "\n\n".join(_push.dry_run_text(c["result"], [], account_checked=True, approval_checked=True)
                           for c in built["campaigns"])
    carry = dict(inputs, push_url="") if pp["saved_site"] else inputs   # a saved website is never replaced
    if hide_send:
        send = ("<p class='le-hint' style='margin-top:12px'>The answer to this send is above. Open the estimate again to "
                "check or send another version.</p>")
    elif rec is None:
        send = ""
    else:
        send = (f"<p class='le-note' role='status' style='margin-top:12px'>{esc(SPLIT_SENDS)}</p>"
                + push_send_controls(sp["result"], ready, carry, rec, csrf, ak, can_send=can_send))
    each = "each with its category's themed ad groups" if _push.structure_themed(pkg) else "one ad group each"   # review B995-3
    return (h2 + f"<p class='le-hint'>{len(built['campaigns'])} paused campaigns, {each}. The {_money(built['plan'])} "
            "plan is split as typed. In its own campaign a category keeps all of its own negatives. Change a budget and "
            "press Update preview to check it again.</p>" + table +
            # Review R757-F2: the checks and the send below belong to the budgets as last posted. The moment a
            # budget field differs from them the script hides this block and shows the note, so a send can
            # never carry amounts other than the ones on the screen.
            f"<p class='le-warn' id='le-bchg' role='status' hidden>{esc(BUDGETS_CHANGED)}</p><div id='le-bsend'>"
            + push_ads_section(sp["result"]) +   # round 1047: every ad of every campaign
            "<h2 style='margin-top:16px'>Checks</h2>"
            f"<div class='le-checks'>{badge}" + (f"<ul>{items}</ul>" if items else "<p class='le-hint'>No findings.</p>")
            + "</div>" + send
            + "<details style='margin-top:12px'><summary>Every operation, campaign by campaign</summary>"
            f"<pre class='le-pre' tabindex='0' aria-label='Dry run listing'>{esc(listing)}</pre></details></div>")


def _push_preview(pkg, f, inputs=None, csrf="", ak="", accounts=None, rec=None, can_send=True, hide_send=False) -> str:
    """Round 329: the preview MISSION asks for before anything is sent: the plan,
    the account and the bidding chosen here, everything that would be created,
    and the checks. Nothing is sent from the preview itself.

    Round 374: `accounts` is the stored list of accounts under the manager
    account (None when it was never read). The account is checked against it
    with push.account_findings; a placeholder or unlisted account is not ready.
    Round 615: the build and checks come from push_plan (shared with the send),
    and a ready preview of an approved version offers Check with Google and Send."""
    pp = push_plan(pkg, f, inputs, accounts, rec)
    inputs, pkg = pp["inputs"], pp["pkg"]
    head = (PUSH_HEAD + "<p><span class='le-dry'>dry run, nothing is sent</span> Everything below is what would be created, "
            "all paused, in the account you choose.</p>"
            + (f"<p class='le-hint'>From {esc(version_label(rec))}.</p>" if rec else "")
            + (f"<p class='le-note le-es' role='status'>{esc(pp['spanish_note'])}</p>" if pp.get("spanish_note") else "")
            + _push_controls(inputs, f, pp["chosen"], csrf, ak, pp["filled"], accounts, rec, suggested=_suggested_bid(pkg),
                             groups=_groups_or_none(pkg), default_bid=_render.market_is_default(pkg),
                             saved_site=pp["saved_site"], themed=_push.structure_themed(pkg)))
    if pp["error"]:
        return head + f"<p class='le-err' role='alert'>The preview could not be built: {esc(pp['error'])}</p></section>"
    if inputs.get("push_split") == "each" and _groups_or_none(pkg):
        return head + split_section(pkg, f, pp, inputs, accounts, rec, csrf, ak, can_send=can_send,
                                    hide_send=hide_send) + "</section>"
    result, findings = pp["result"], pp["findings"]
    text = _push.dry_run_text(result, findings, account_checked=True, approval_checked=True)
    s = result["summary"]
    name = next((op["campaign_operation"]["create"].get("name", "") for op in result["operations"]
                 if "campaign_operation" in op), "")
    acct = f"{result['customer_id'][:3]}-{result['customer_id'][3:6]}-{result['customer_id'][6:]}"
    placeholder = " (placeholder)" if not inputs.get("push_customer") else ""
    facts = (f"<div><b>{esc(name)}</b><span>Campaign, Google Search only</span></div>"
             f"<div><b>{_money(s['daily_budget'], 2)} a day</b><span>{_money(s['monthly_budget'])} a month divided by 30.4</span></div>"
             f"<div><b>{esc(dict(BIDS).get(s['bid_strategy'], s['bid_strategy']))}</b><span>Bidding</span></div>"
             f"<div><b>{esc(acct)}</b><span>Account{placeholder}</span></div>")
    counts = "".join(f"<dt>{esc(label)}</dt><dd>{int(s['counts'].get(key, 0)):,}</dd>" for key, label in COUNT_LABELS)
    statuses = ", ".join(x.lower() for x in s["statuses"])
    blocks = [x for x in findings if x["level"] == "block"]
    warns = [x for x in findings if x["level"] == "warn"]
    ready = not blocks
    badge = ("<span class='le-ready ok'>Ready to send</span>" if ready else
             f"<span class='le-ready no'>Not ready: {len(blocks)} blocking check{'' if len(blocks) == 1 else 's'}</span>")
    items = "".join(f"<li class='{'blk' if x['level'] == 'block' else 'wrn'}'><b>{'Blocking' if x['level'] == 'block' else 'Warning'}</b> "
                    f"{esc(x['message'])} <small>{esc(x['where'])}</small></li>" for x in blocks + warns)
    checks = (f"<div class='le-checks'>{badge}"
              + (f"<ul>{items}</ul>" if items else "<p class='le-hint'>No findings.</p>")
              + (f"<p class='le-hint'>{esc(REFRESH_HINT)}</p>"
                 if accounts is None or any(x["code"] == "account_not_under_manager" for x in findings) else "")
              + "<p class='le-hint'>Checked again right before a send, on the live account: the account under the manager, "
                "names already used there and its negative lists.</p></div>")
    carry = dict(inputs, push_url="") if pp["saved_site"] else inputs   # a saved website is never replaced
    send = ("<p class='le-hint' style='margin-top:12px'>The answer to this send is above. Open the estimate again to "
            "check or send another version.</p>" if hide_send else
            push_send_controls(result, ready and isinstance(rec, dict), carry, rec or {}, csrf, ak, can_send))
    return (head + "<h2 style='margin-top:16px'>What would be created</h2>"
            f"<div class='le-facts'>{facts}</div>"
            f"<dl class='le-counts'>{counts}<dt>Status</dt><dd>{esc(statuses)}</dd></dl>"
            + pending_section(result) + push_groups_section(result, _push.structure_themed(pkg), _owners(pkg))
            + push_ads_section(result) +
            "<h2 style='margin-top:16px'>Checks</h2>" + checks + send
            + "<details style='margin-top:12px'><summary>Every operation, in the order it would be sent</summary>"
            f"<pre class='le-pre' tabindex='0' aria-label='Dry run listing'>{esc(text)}</pre></details></section>")


SEND_HEAD = "<section class='card' aria-labelledby='le-sent' id='le-send-result'><h2 id='le-sent'>{title}</h2>"
STATE_TEXT = {
    "validated": ("Google checked it: ready", "Google Ads checked the whole request and found nothing wrong. Nothing was created."),
    "done": ("Sent to Google Ads, paused", "Everything was created paused. Nothing serves until a person turns it on in Google Ads."),
    "rejected": ("Google refused it: nothing was created", "Google Ads refused the whole request, so nothing was created. "
                 "Fix what Google names below, save a new version and send again."),
    "unknown": ("No clear answer: check Google Ads", "Google Ads did not give a clear answer, so the send may have gone "
                "through. This account takes no other send until a person checks it in Google Ads and records it below."),
    "blocked": ("Not sent", "A check blocked the send, so nothing was sent."),
}
LOCK_CODES = ("answer_lost", "send_in_flight")
RESOLVE_WAIT = ("A send to this account may still be waiting on its answer. Ten minutes after it started, a team member "
                "who checked the account in Google Ads can record what they found here and unlock it.")
PLAN_CHANGED = ("the plan changed since you confirmed it (the estimate, the account or the live checks), so nothing was "
                "sent; review it and confirm again")


ACTION_SEND, ACTION_DRAFT = "send", "draft"
ACTION_CHANGED = ("what this step would do changed since you confirmed it (the agency's build switch changed or could "
                  "not be read), so nothing was sent and no build was drafted; review it and confirm again")


def plan_digest(result, rec, action=ACTION_SEND) -> str:
    """Review R615-S3: what the person confirmed, bound to what is sent: the
    version and every operation of the build, before the live checks.
    Round 852 (Codex C849-1): and the action approved, send or draft, so the
    same build approved as a draft never matches a send, or the reverse."""
    import hashlib
    if action not in (ACTION_SEND, ACTION_DRAFT):
        raise ValueError("unknown action")
    raw = json.dumps({"id": rec.get("id"), "v": rec.get("version"), "ops": result.get("operations"),
                      "cid": result.get("customer_id"), "a": action}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def resolve_form(customer_id, rec, csrf, ak) -> str:
    """Round 615: a person records that they checked the account in Google Ads
    after an unclear send; it unlocks the account for a new send."""
    return (f"<form method='post' action='{esc(PATH + '/push/resolve' + _q(ak))}' data-turbo='false' class='le-pushform'>"
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
            f"<input type='hidden' name='estimate_id' value='{esc(rec.get('id', ''))}'>"
            f"<input type='hidden' name='version' value='{esc(rec.get('version', ''))}'>"
            f"<input type='hidden' name='push_customer' value='{esc(customer_id)}'>"
            "<div><label for='le-res-note'>What you found in Google Ads</label>"
            "<input id='le-res-note' type='text' name='note' maxlength='300' required placeholder='For example: nothing was created'></div>"
            # Round 727: what the person found settles the lost send's write log row.
            "<fieldset class='le-fs le-found'><legend>In the account</legend>"
            "<label class='le-check'><input type='radio' name='found' value='nothing' required> Nothing was created</label>"
            "<label class='le-check'><input type='radio' name='found' value='created'> The campaign is there</label></fieldset>"
            "<label class='le-check'><input type='checkbox' name='confirm' value='yes' required> I checked this account in Google Ads</label>"
            "<button class='btn' type='submit'>Record and unlock</button></form>")


def _dashed(cid) -> str:
    d = re.sub(r"\D", "", str(cid or ""))
    return f"{d[:3]}-{d[3:6]}-{d[6:]}" if len(d) == 10 else d


def _resource_id(name) -> str:
    return str(name or "").rsplit("/", 1)[-1]


SENT_NONE = ("Not sent to Google Ads yet. When it is, the account and campaign are recorded here, so the forecast can "
             "be compared with real clicks, cost per click and spend after 30 days.")
SENT_UNREAD = "The sent records could not be read. Try again."


def record_form(customer_id, rec, csrf, ak) -> str:
    """Round 617: record a done send on the estimate from the send log. It never sends."""
    return (f"<form method='post' action='{esc(PATH + '/push/record' + _q(ak))}' data-turbo='false' class='le-pushform'>"
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
            f"<input type='hidden' name='estimate_id' value='{esc(rec.get('id', ''))}'>"
            f"<input type='hidden' name='version' value='{esc(rec.get('version', ''))}'>"
            f"<input type='hidden' name='push_customer' value='{esc(customer_id)}'>"
            "<button class='btn' type='submit'>Record on the estimate</button>"
            "<p class='le-hint'>Reads this account's send log and records the finished send. Sends nothing.</p></form>")


def compare_form(record, rec, csrf, ak, campaign="") -> str:
    """Round 618: read the campaign's real results and compare them with the
    forecast. A read only search; it never changes the account. Round 640: with
    `campaign`, one campaign of a one campaign per category send."""
    pick = f"<input type='hidden' name='campaign' value='{esc(campaign)}'>" if campaign else ""
    return (f"<form method='post' action='{esc(PATH + '/push/compare' + _q(ak))}' data-turbo='false' class='le-cmpform'>" + pick +
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
            f"<input type='hidden' name='estimate_id' value='{esc(rec.get('id', ''))}'>"
            f"<input type='hidden' name='version' value='{esc(rec.get('version', ''))}'>"
            f"<input type='hidden' name='push_customer' value='{esc(_dashed(record.get('customer_id')))}'>"
            "<button class='btn' type='submit'>Compare with real results</button></form>")


def sent_section(records, rec, error="", csrf="", ak="") -> str:
    """Round 617: which account and campaign this version became, for the 30
    day comparison of the forecast with real results."""
    head = "<section class='card' aria-labelledby='le-sentrec'><h2 id='le-sentrec'>Sent to Google Ads</h2>"
    if error:
        return head + f"<p class='le-err' role='alert'>{esc(error)}</p></section>"
    if not records:
        return head + f"<p class='le-hint'>{esc(SENT_NONE)}</p></section>"
    items = []
    for r in records:
        sent_on = _saved_on(r.get("sent_at"))
        try:   # review N617-1: counted from the same Pacific day the line shows as sent
            due = _estimates.compare_from(r, sent_on)
        except Exception:  # noqa: BLE001 - a record that reads always has its time; never a 500
            due = ""
        tier = r.get("monthly_budget")
        tier_txt = f"${tier:,.0f} a month" if isinstance(tier, (int, float)) and not isinstance(tier, bool) else ""
        groups = len(r.get("ad_groups") or [])
        camps = r.get("campaigns") if isinstance(r.get("campaigns"), list) else None
        if camps:   # round 639 (review R638-3): every campaign, never the first as if it were the whole plan
            facts = [f"{len(camps)} campaigns, one per category"]
            if tier_txt:
                facts.append(esc(tier_txt) + " in all")
            def has_budget(c):
                return isinstance(c.get("monthly_budget"), (int, float)) and not isinstance(c.get("monthly_budget"), bool)
            lines = "".join(
                f"<li>{esc(c.get('campaign_name') or 'without a name')} (id {esc(_resource_id(c.get('campaign')))})"
                + (f", {_money(c['monthly_budget'], 0 if float(c['monthly_budget']).is_integer() else 2)} a month"
                   if has_budget(c) else "")
                # round 640: each campaign against its share of the forecast
                + (compare_form(r, rec, csrf, ak, campaign=str(c.get("campaign") or ""))
                   if csrf and tier_txt and has_budget(c) else "")
                + "</li>" for c in camps if isinstance(c, dict))
            items.append(
                f"<li><b>Account {esc(_dashed(r.get('customer_id')))}</b><span>{'. '.join(facts)}.</span>"
                f"<ul class='le-sentcamps'>{lines}</ul>"
                f"<small>Sent {esc(sent_on)}, recorded by {esc(r.get('recorded_by') or 'a team member')}"
                + (f". Compare each campaign with its share of the forecast from {esc(due)}" if due else "")
                + ".</small></li>")
            continue
        facts = [f"Campaign {esc(r.get('campaign_name') or 'without a name')} (id {esc(_resource_id(r.get('campaign')))})"]
        if tier_txt:
            facts.append(esc(tier_txt))
        if groups:
            facts.append(f"{groups} ad group" + ("" if groups == 1 else "s"))
        items.append(
            f"<li><b>Account {esc(_dashed(r.get('customer_id')))}</b><span>{'. '.join(facts)}.</span>"
            f"<small>Sent {esc(sent_on)}, recorded by {esc(r.get('recorded_by') or 'a team member')}"
            + (f". Compare with real results from {esc(due)}" if due else "") + ".</small>"
            + (compare_form(r, rec, csrf, ak) if csrf and tier_txt else "") + "</li>")
    return (head + f"<p>Version {int(rec['version'])} was sent paused to {len(records)} account"
            f"{'' if len(records) == 1 else 's'}. Ads serve only once a person turns them on in Google Ads.</p>"
            f"<ul class='le-vers le-sentl'>{''.join(items)}</ul></section>")


def _fmt(metric, v) -> str:
    if v is None:
        return "n/a"
    if metric in ("Cost per click",):
        return f"${v:,.2f}"
    if metric == "Spend":
        return f"${v:,.0f}"
    return f"{v:,.0f}"


COMPARE_HEAD = ("<section class='card' aria-labelledby='le-cmp' id='le-compare'><h2 id='le-cmp'>Forecast against real "
                "results</h2>")


COMPARE_KEPT = "Kept on the estimate."   # round 829
COMPARE_NOT_KEPT = "This comparison was not kept on the estimate."
# Review note N829-2: a second press the same account day keeps the first one.
COMPARE_KEPT_EARLIER = "A comparison was already kept on the estimate today; this one was not kept again."


def comparison_to_keep(pkg, record, out, compared_on, campaign):
    """Round 829 (circles audit Nov 14, rank 19, slice 1): what the estimate keeps of
    one comparison (estimates.record_comparison checks and bounds it): the account,
    the campaign compared, the account day, the state and window, the tier and the
    campaign's share of the plan, the estimate's category ids and name, forecast and
    actual clicks, cost and conversions, and the table's rows. Our own numbers and
    words only: no Google text, no time zone, nothing about a person. Conversions:
    the forecast is the forecast clicks times the estimate's middle lead rate; the
    actual is not read from Google Ads yet, so it is None."""
    pkg = pkg if isinstance(pkg, dict) else {}
    rows = [r for r in out.get("rows") or [] if isinstance(r, dict)]

    def row(metric):
        return next((r for r in rows if r.get("metric") == metric), {})

    clicks, spend = row("Clicks"), row("Spend")
    cat = pkg.get("category") if isinstance(pkg.get("category"), dict) else {}
    ids = [cat.get("id")] + [g.get("id") for g in cat.get("groups") or [] if isinstance(g, dict)]
    ids = [i for i in ids if (isinstance(i, int) and not isinstance(i, bool) and 0 < i < 10 ** 12)
           or (isinstance(i, str) and re.fullmatch(r"[0-9]{1,12}", i) and int(i) > 0)]
    rates = (pkg.get("lead_rates") if isinstance(pkg.get("lead_rates"), list) and pkg.get("lead_rates")
             else list(_actuals.forecast.DEFAULT_LEAD_RATES))
    rates = sorted(r for r in rates if isinstance(r, (int, float)) and not isinstance(r, bool) and math.isfinite(r) and 0 <= r <= 1)
    fc = clicks.get("forecast")
    conv = (fc * rates[len(rates) // 2] if rates and isinstance(fc, (int, float)) and not isinstance(fc, bool)
            and math.isfinite(fc) else None)
    share = (out.get("campaign") or {}).get("share", 1) if isinstance(out.get("campaign"), dict) else 1
    return {"customer_id": record.get("customer_id"), "campaign": campaign, "compared_on": compared_on,
            "state": out.get("state"), "window": out.get("window"), "tier": out.get("tier"), "share": share,
            "category_ids": ids[:20], "category_name": cat.get("name") or "",
            "clicks": {"forecast": fc, "actual": clicks.get("actual")},
            "cost": {"forecast": spend.get("forecast"), "actual": spend.get("actual")},
            "conversions": {"forecast": conv, "actual": None},
            "rows": [{k: r.get(k) for k in ("metric", "forecast", "low", "high", "actual", "verdict")} for r in rows]}


def compare_section(out=None, record=None, error="", kept="") -> str:
    """Round 618: the forecast for the tier sent against what the campaign did.
    Round 829: `kept` is one plain line saying whether the comparison was kept on the estimate."""
    if error:
        return COMPARE_HEAD + f"<p class='le-err' role='alert'>{esc(error)}</p></section>"
    w = out.get("window") or {}
    who = (f"Account {esc(_dashed(record.get('customer_id')))}, campaign "
           f"{esc(record.get('campaign_name') or _resource_id(record.get('campaign')))}. "
           + (f"${out['tier']:,.0f} a month." if isinstance(out.get("tier"), (int, float)) and out.get("tier") else "")
           ) if record else ""
    html_ = COMPARE_HEAD + f"<p>{who}</p>"
    if out.get("state") == _actuals.NOT_STARTED:
        return html_ + "".join(f"<p class='le-hint'>{esc(n)}</p>" for n in out.get("notes") or []) + "</section>"
    html_ += (f"<p class='le-hint'>{esc(w.get('start', ''))} to {esc(w.get('end', ''))}, {int(w.get('days') or 0)} "
              f"day{'' if w.get('days') == 1 else 's'} from the first day it served.</p>")
    rows = "".join(
        f"<tr><th scope='row'>{esc(r['metric'])}</th><td><b>{esc(_fmt(r['metric'], r.get('actual')))}</b></td>"
        f"<td class='le-v-{esc(r.get('verdict') or 'none')}'>{esc(_actuals.VERDICT_TEXT.get(r.get('verdict'), 'Not judged'))}</td>"
        f"<td>{esc(_fmt(r['metric'], r.get('forecast')))}</td>"
        f"<td>{esc(_fmt(r['metric'], r.get('low')))} to {esc(_fmt(r['metric'], r.get('high')))}</td></tr>"
        for r in out.get("rows") or [])
    html_ += ("<div class='le-scroll' tabindex='0' role='region' aria-label='Real results against the forecast'><table class='le-cmp'><thead><tr><th>What</th><th>Real</th><th>Against the range</th>"
              f"<th>Forecast</th><th>Range</th></tr></thead><tbody>{rows}</tbody></table></div>")
    html_ += "".join(f"<p class='le-hint'>{esc(n)}</p>" for n in out.get("notes") or [])
    if kept:
        html_ += f"<p class='le-hint' role='status'>{esc(kept)}</p>"
    return html_ + "</section>"


# Round 830 (circles audit Nov 14, rank 19, slice 2 of 2: "show the calibration next
# time"): a small read only card on the estimate, "How past estimates in this category
# did", from the comparisons kept on OTHER estimates of the same category (round 829).
# Speed first: the page itself reads nothing for it; the card asks
# GET PATH/calibration once the page is idle (or by its link without script). That
# route reads at most CALIBRATION_SCAN estimates from the store's list and their kept
# comparisons (at most CALIBRATION_READS in all), once per CALIBRATION_TTL seconds for
# every category (one in process cache). A store without `comparisons` (from before
# round 829) or a failed read shows nothing, never an error page. The forecast is
# never changed by it.
CALIBRATION_SCAN = 40          # newest estimates looked at, at most
CALIBRATION_READS = 400        # kept comparisons, at most, after the latest of each campaign is chosen (round 837)
CALIBRATION_TTL = 300.0        # seconds the scan is reused (a few minutes)
# Round 837 (review note R837-1): the documents a scan reads are bounded too. A store
# whose `comparisons` takes `newest` is asked for at most CALIBRATION_PER_ESTIMATE of
# each estimate's latest days, and never more than what is left of CALIBRATION_DOCS;
# the scan stops once CALIBRATION_DOCS comparisons have come back. A store without
# `newest` is read whole (its own ceiling applies) and the scan stops the same way.
CALIBRATION_DOCS = 2000        # comparisons read in one scan, at most (see above)
CALIBRATION_PER_ESTIMATE = 500 # comparisons asked of one estimate, at most
CALIBRATION_UNREAD = "How past estimates did could not be read just now."
CALIBRATION_NONE = "No other estimate in this category has a kept 30 day comparison yet."
CALIBRATION_LINK = "Show how past estimates did"
_CAL_CACHE = {"key": None, "at": 0.0, "rows": None}
_CAL_LOCK = threading.Lock()


def _cal_store_key(store):
    """Which store the cached scan came from (stores are made per request)."""
    col = getattr(store, "col", None)
    return (type(store).__module__, type(store).__qualname__, str(getattr(store, "folder", "") or ""),
            str(getattr(col, "path", "") or getattr(col, "id", "") or ""))


def _takes_newest(fn):
    """Round 837 (R837-1): True when a store's `comparisons` takes `newest`."""
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "newest" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def calibration_rows(store, log=None, now=None):
    """The latest kept comparison of each campaign of the newest estimates (bounded
    after that choice, round 837), cached for
    CALIBRATION_TTL seconds; None when the store has no `comparisons` (before round
    829). Raises when the list cannot be read; an estimate whose comparisons cannot
    be read is skipped (logged by type name only)."""
    if not callable(getattr(store, "comparisons", None)):
        return None
    now = time.monotonic() if now is None else now
    key = _cal_store_key(store)
    with _CAL_LOCK:
        c = _CAL_CACHE
        if c["key"] == key and c["rows"] is not None and 0 <= now - c["at"] < CALIBRATION_TTL:
            return c["rows"]
    # Round 830 note N830-2: the store is read outside the lock, so one slow read
    # never holds up other calibration requests; only the cache swap is locked.
    rows, read = [], 0
    newest_ok = _takes_newest(store.comparisons)
    for r in store.list(limit=CALIBRATION_SCAN)[:CALIBRATION_SCAN]:
        if len(rows) >= CALIBRATION_READS or read >= CALIBRATION_DOCS:
            break
        eid = r.get("id") if isinstance(r, dict) else None
        if not isinstance(eid, str):
            continue
        try:
            if newest_ok:
                got = store.comparisons(eid, newest=min(CALIBRATION_DOCS - read, CALIBRATION_PER_ESTIMATE))
            else:
                got = store.comparisons(eid)
        except Exception as exc:  # noqa: BLE001 - one estimate's comparisons are a convenience
            if log is not None:
                log.warning("lms calibration read failed: %s", type(exc).__name__)
            continue
        # Round 837 (review C830-1): the latest of each campaign is chosen first (the
        # store gives oldest first), and only then is the list cut to what is left
        # of CALIBRATION_READS, so newer results are never dropped for older ones.
        got = got if isinstance(got, list) else list(got or [])
        read += len(got)
        rows.extend(_actuals.latest_comparisons(got)[:CALIBRATION_READS - len(rows)])
    with _CAL_LOCK:
        _CAL_CACHE.update(key=key, at=now, rows=rows)
    return rows


def calibration_json(store, cat, exclude_id="", log=None) -> dict:
    """{"title", "lines", "note"} for the card; lines is empty when there is nothing
    to show (no category, no other estimate with a kept comparison, an old store),
    and {"error": ...} is a quiet line when the read failed."""
    out = {"title": _actuals.CALIBRATION_TITLE, "lines": [], "note": _actuals.CALIBRATION_NOTE}
    if not re.fullmatch(r"[0-9]{1,12}", str(cat or "")):
        return out
    try:
        rows = calibration_rows(store, log)
    except Exception as exc:  # noqa: BLE001 - never an error page
        if log is not None:
            log.warning("lms calibration failed: %s", type(exc).__name__)
        return dict(out, error=CALIBRATION_UNREAD)
    if rows is None:
        return out
    eid = exclude_id if _estimates.ID_RE.fullmatch(str(exclude_id or "")) else None
    out["lines"] = _actuals.calibration_lines(_actuals.calibration(rows, cat, exclude_id=eid))
    return out


def calibration_href(cat, exclude_id="", ak="") -> str:
    q = {"cat": str(cat)}
    if exclude_id:
        q["not"] = str(exclude_id)
    if ak:
        q["k"] = str(ak)
    return PATH + "/calibration?" + urllib.parse.urlencode(q)


def calibration_section(cat, exclude_id="", ak="") -> str:
    """The card's place on the estimate: no read here (speed first). The script asks
    for it once the page is idle and removes the card when there is nothing to show;
    without script, the link opens it."""
    cat = str(cat or "")
    if cat == SAMPLE_ID or not re.fullmatch(r"[0-9]{1,12}", cat):
        return ""
    eid = exclude_id if _estimates.ID_RE.fullmatch(str(exclude_id or "")) else ""
    return ("<section class='card le-cal' aria-labelledby='le-calh' id='le-cal'>"
            f"<h2 id='le-calh'>{esc(_actuals.CALIBRATION_TITLE)}</h2>"
            f"<div id='le-cals' aria-live='polite'><p class='le-hint'><a id='le-calf' href='{esc(calibration_href(cat, eid, ak))}'>"
            f"{esc(CALIBRATION_LINK)}</a></p></div></section>" + CALIBRATION_JS)


CALIBRATION_JS = """<script>(function(){var a=document.getElementById('le-calf'),o=document.getElementById('le-cals'),s=document.getElementById('le-cal');
if(!a||!o||!s||!window.fetch)return;var started=false;function go(){if(started)return;started=true;
fetch(a.href,{credentials:'same-origin',headers:{'Accept':'application/json'}}).then(function(r){if(!r.ok)throw 0;return r.json();})
.then(function(d){o.textContent='';if(d.error){var e=document.createElement('p');e.className='le-hint';e.textContent=d.error;o.appendChild(e);return;}
if(!(d.lines||[]).length){s.remove();return;}d.lines.forEach(function(t,i){var p=document.createElement('p');p.textContent=t;o.appendChild(p);});
var n=document.createElement('p');n.className='le-hint';n.textContent=d.note||'';o.appendChild(n);})
.catch(function(){s.remove();});}
if('requestIdleCallback' in window){requestIdleCallback(go,{timeout:2000});}else{setTimeout(go,400);}})();</script>"""


def _utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def _account_today(tz):
    """Round 619: today's date in the account's own time zone, the zone Google
    Ads reports its days in, so the last day compared has always ended there."""
    return _utc_now().astimezone(tz).date()


def _day_in(iso, tz) -> str:
    """Round 619: a stored UTC time as a date in the account's time zone."""
    try:
        t = datetime.datetime.fromisoformat(str(iso))
        if t.tzinfo is None:
            raise ValueError
        return t.astimezone(tz).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        return ""


def _zone_note(zone) -> str:
    return f"Days are counted in the account's own time zone, {zone}, as Google Ads reports them."


def push_result_section(out, customer_id="", rec=None, csrf="", ak="", unlock=False) -> str:
    """Round 615: what one send or check came to, in plain words."""
    st = out.get("state") if out.get("state") in STATE_TEXT else "blocked"
    title, line = STATE_TEXT[st]
    html_ = SEND_HEAD.format(title=esc(title)) + f"<p role='status'>{esc(line)}</p>"
    blocks = [x for x in out.get("findings") or [] if x.get("level") == "block"]
    if st == "blocked" and blocks:
        html_ += "<ul class='le-checks'>" + "".join(
            f"<li class='blk'><b>Blocking</b> {esc(x.get('message', ''))} <small>{esc(x.get('where', ''))}</small></li>"
            for x in blocks) + "</ul>"
    msgs = [m for m in out.get("messages") or [] if m]
    if msgs:
        html_ += ("<p class='le-hint'>Google Ads said:</p>" if st == "rejected" else "") + "<ul>" + "".join(
            f"<li>{esc(m)}</li>" for m in msgs) + "</ul>"
    if st == "done":
        names = out.get("names") or []
        camp = next((n for n in names if "/campaigns/" in n), "")
        html_ += f"<p class='le-hint'>{len(names):,} items created" + (f"; campaign {esc(camp)}" if camp else "") + ".</p>"
        back = out.get("readback") or []
        if back:
            html_ += ("<p class='le-err' role='alert'>What was read back does not match the estimate in every place. "
                      "Check the account in Google Ads before turning anything on.</p><ul>" + "".join(
                          f"<li>{esc(x.get('message', ''))}</li>" for x in back[:20]) + "</ul>")
        else:
            html_ += "<p class='le-hint'>Read back: everything matches what was sent.</p>"
        got = out.get("recorded")
        if isinstance(got, dict):
            html_ += (f"<p class='le-hint'>Recorded on the estimate: account {esc(_dashed(got.get('customer_id')))}, "
                      f"campaign id {esc(_resource_id(got.get('campaign')))}.</p>")
        elif rec and out.get("row") is not None:
            html_ += record_form(customer_id, rec, csrf, ak)   # review N617-2: only when the log holds the done row
    if (st == "unknown" or any(x.get("code") in LOCK_CODES for x in blocks)) and rec:
        # Review R615-1: the form only once no answer can still come.
        html_ += (resolve_form(customer_id, rec, csrf, ak) if unlock else
                  f"<p class='le-hint'>{esc(RESOLVE_WAIT)}</p>")
    return html_ + "</section>"


ZIP_PENDING_NOTE = ("Google ids pending: these ZIP codes reach a push as Google postal code locations once each has "
                    "its Google location id. An admin adds the missing ids. Until then the push preview lists them "
                    "and the send stays off. No id is guessed.")


def _zipradius_miles(v) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return ""
    return f"{x:.1f}" if math.isfinite(x) else ""


def _ids_line(zr, n) -> str:
    """Round 574: how many ZIPs have their Google location id; the pending note when any lack one."""
    found = len([z for z in (zr.get("google_ids") or {}) if isinstance(z, str)])
    if n and found >= n:
        return f"<p class='le-hint'>All {n:,} ZIP codes have their Google location id.</p>"
    head = f"<p class='le-hint'>{found:,} of {n:,} ZIP codes have their Google location id.</p>" if found else ""
    return head + f"<p class='le-hint'>{esc(ZIP_PENDING_NOTE)}</p>"


def zip_area_section(geo) -> str:
    """Round 571: the ZIP radius area: the matched address (so the rep confirms
    the place), the count and method, the service's notices, and the list."""
    zr = geo["zip_radius"]
    zips = zr.get("zips") or []
    method = dict(ZIP_METHODS).get(zr.get("method") or "", "")
    rows = "".join(f"<tr><td>{esc(z.get('zip'))}</td><td>{_zipradius_miles(z.get('distance_mi'))}</td>"
                   f"<td>{esc(z.get('county') or '')}</td><td>{esc(z.get('state') or '')}</td><td>{esc(z.get('dma') or '')}</td></tr>"
                   for z in zips)
    notices = "".join(f"<li>{esc(n)}</li>" for n in zr.get("notices") or [])
    return ("<section class='card' aria-labelledby='le-area'><h2 id='le-area'>Area</h2>"
            f"<p>{esc(geo.get('label', ''))}: {len(zips):,} ZIP code{'' if len(zips) == 1 else 's'}"
            f"{(' (' + esc(method.lower()) + ')') if method else ''}, nearest first.</p>"
            + (f"<p><b>Matched address:</b> {esc(zr['matched_address'])}</p>" if zr.get("matched_address") else "")
            + (f"<ul class='le-hint'>{notices}</ul>" if notices else "")
            + _ids_line(zr, len(zips))
            + "<details><summary>Show the ZIP codes</summary><div class='le-scroll' tabindex='0' role='region' aria-label='ZIP codes'><table class='le-zips'>"
            "<thead><tr><th>ZIP</th><th>Miles</th><th>County</th><th>State</th><th>DMA</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></div></details></section>")


def pending_section(result) -> str:
    """Round 571: the ZIP codes that are not sent because their Google id is not known yet."""
    pending = result.get("pending_postal_codes") or []
    if not pending:
        return ""
    return ("<h2 style='margin-top:16px'>ZIP codes, Google ids pending</h2>"
            f"<p>{len(pending):,} ZIP code{'' if len(pending) == 1 else 's'} in this area {'is' if len(pending) == 1 else 'are'} "
            "not sent: each needs its Google location id first. The send stays off until then.</p>"
            f"<details><summary>Show the pending ZIP codes</summary><p class='le-zipline'>{esc(' '.join(pending))}</p></details>")


AREA_PENDING_NOTE = ("These ZIP codes are not in Google's geo targets list yet, so they are not in the keyword "
                     "volumes or the forecast, and the send stays off until each has its Google id. No id is guessed.")


def _listed(v) -> list:
    """Review R644-N5: a saved list field, or [] when it is anything else."""
    return v if isinstance(v, list) else []


def lines_area_section(geo) -> str:
    """Round 644: an area built from places and ZIP lists: each line with what it
    is, how many locations it gives, and any ZIP codes still waiting for an id."""
    a = geo["area"]
    rows = []
    for x in _listed(a.get("lines")):
        if not isinstance(x, dict):
            continue
        kind = ((x.get("type") or "Place") if x.get("kind") == "place" else
                "Radius, as ZIP codes" if x.get("kind") == "radius" else "ZIP codes")
        n = x.get("count") if isinstance(x.get("count"), int) and not isinstance(x.get("count"), bool) else 0
        ids = len(_listed(x.get("ids")))
        pend = len(_listed(x.get("pending")))
        rows.append(f"<tr><td>{esc(x.get('label', ''))}</td><td>{esc(kind)}</td><td class='num'>{n:,}</td>"
                    f"<td class='num'>{ids:,}</td><td class='num'>{pend:,}</td></tr>")
    n_ids = len(area_geo_ids(geo))
    pending = [z for z in _listed(a.get("pending_postal_codes")) if isinstance(z, str)]
    notices = "".join(f"<li>{esc(n)}</li>" for n in _listed(a.get("notices")))
    # Review R644-B2: past VOLUME_MAX_IDS the volumes and the forecast fall back, so only the send uses them.
    uses = ("Keyword volumes, the forecast and the send use these locations." if 0 < n_ids <= VOLUME_MAX_IDS else
            "The send uses these locations; there are too many for keyword volumes and the forecast." if n_ids else
            "No location has its Google id yet, so there are no keyword volumes or forecast for this area.")
    return ("<section class='card' aria-labelledby='le-area'><h2 id='le-area'>Area</h2>"
            f"<p>{len(rows):,} line{'' if len(rows) == 1 else 's'}, {n_ids:,} Google location{'' if n_ids == 1 else 's'}. "
            f"{uses}</p>"
            + (f"<ul class='le-hint'>{notices}</ul>" if notices else "")
            + "<div class='le-scroll' tabindex='0' role='region' aria-label='Area lines'><table class='le-zips le-lines'><thead><tr><th>Line</th><th>Kind</th>"
            "<th class='num'>Count</th><th class='num'>Google ids</th><th class='num'>Pending</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>"
            + (f"<p class='le-hint'>{len(pending):,} ZIP code{'' if len(pending) == 1 else 's'} pending. {esc(AREA_PENDING_NOTE)}</p>"
               f"<details><summary>Show the pending ZIP codes</summary><p class='le-zipline'>{esc(' '.join(pending))}</p></details>"
               if pending else "")
            + "</section>")


FIGURES_JS = """<script>(function(){var f=document.getElementById('le-figf'),o=document.getElementById('le-figs');
if(!f||!o||!window.fetch||!window.FormData)return;function show(d){o.textContent='';if(d.error){var p=document.createElement('p');
p.className='le-hint';p.textContent=d.error;o.appendChild(p);f.hidden=false;started=false;return;}var l=document.createElement('dl');l.className='le-figl';
(d.items||[]).forEach(function(x){var g=document.createElement('div'),t=document.createElement('dt'),v=document.createElement('dd');
t.textContent=x[0];v.textContent=x[1];g.appendChild(t);g.appendChild(v);l.appendChild(g);});if((d.items||[]).length){if(d.places&&d.places.length){var c=document.createElement('p');c.className='le-figt';c.textContent=d.total_label||'ZIP codes, combined';o.appendChild(c);}o.appendChild(l);}
if(d.places&&d.places.length){var w=document.createElement('div'),tb=document.createElement('table'),th=document.createElement('thead'),hr=document.createElement('tr'),bd=document.createElement('tbody');
w.className='le-scroll';w.tabIndex=0;w.setAttribute('role','region');w.setAttribute('aria-label','Figures by place');tb.className='le-zips le-figp';['Place line','Population','Households','Median household income'].forEach(function(h,i){var e=document.createElement('th');e.textContent=h;if(i)e.className='num';hr.appendChild(e);});th.appendChild(hr);tb.appendChild(th);
d.places.forEach(function(x){var r=document.createElement('tr'),a=document.createElement('td');a.textContent=x.label;r.appendChild(a);var m={};(x.items||[]).forEach(function(i){m[i[0]]=i[1];});
if(!(x.items||[]).length){var n=document.createElement('td');n.colSpan=3;n.className='le-hint';n.textContent=x.note||'No figures.';r.appendChild(n);}else{['Population','Households','Median household income'].forEach(function(k){var e=document.createElement('td');e.className='num';e.setAttribute('data-k',k);e.textContent=m[k]||'';r.appendChild(e);});}bd.appendChild(r);});
tb.appendChild(bd);w.appendChild(tb);o.appendChild(w);}
(d.notices||[]).forEach(function(n){var p=document.createElement('p');p.className='le-hint';
p.textContent=n;o.appendChild(p);});if(d.source){var s=document.createElement('p');s.className='le-hint';s.textContent=d.source;o.appendChild(s);}}
var started=false;function go(){if(started)return;started=true;f.hidden=true;o.textContent='Reading the Census figures\u2026';fetch(f.action,{method:'POST',body:new FormData(f),
credentials:'same-origin',headers:{'Accept':'application/json'}}).then(function(r){return r.ok?r.json():{error:'The Census figures could not be read.'};})
.then(show).catch(function(){show({error:'The Census figures could not be read.'});});}
f.addEventListener('submit',function(e){e.preventDefault();go();});
if('requestIdleCallback' in window){requestIdleCallback(go,{timeout:1500});}else{setTimeout(go,300);}})();</script>"""


def figures_section(pkg, csrf, ak="") -> str:
    """Round 649 (the owner's decision Oct 29 item 11, "Census ACS figures for it
    (population, households, median income) ... speed first"): the area's Census
    figures, read after the result is on screen (the page asks once it is idle,
    never before), or with the button when there is no script. Only for areas
    with ZIP codes; place lines are named as not summed yet."""
    geo = (pkg or {}).get("geo")
    zips, places, unsaved = _demo.area_zips(geo)
    pids = area_place_ids(geo)[:_demo.MAX_PLACE_LINES + 1]   # round 701: each place line gets its own row
    if not zips and not places and not unsaved:
        return ""
    if not zips and not pids:
        why = FIGURES_OLD if unsaved else "Census figures come from ZIP codes, and this area has none."   # review R649-2
        return ("<section class='card' aria-labelledby='le-fig'><h2 id='le-fig'>Area figures</h2>"
                f"<p class='le-hint'>{esc(why)}</p></section>")
    zpart = f"the area's {len(zips):,} ZIP code{'' if len(zips) == 1 else 's'}" if zips else ""
    ppart = ("its place line, on its own row" if len(pids) == 1 else
             f"each of its {len(pids):,} place lines, on its own row") if pids else ""
    what = f"{zpart} combined, and for {ppart}" if zpart and ppart else zpart or ppart
    note = "Place rows are never added to the ZIP total, so nobody is counted twice." if zips and pids else ""
    return ("<section class='card' aria-labelledby='le-fig'><h2 id='le-fig'>Area figures</h2>"
            f"<p class='le-hint'>Population, households and median household income from the Census for {what}."   # fixed words and numbers only
            + (f" {esc(note)}" if note else "") + "</p>"
            f"<form method='post' action='{esc(PATH + '/figures' + _q(ak))}' id='le-figf'>"
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'><input type='hidden' name='zips' value='{esc(' '.join(zips))}'>"   # review R652-1
            f"<input type='hidden' name='places' value='{esc(' '.join(pids))}'>"
            "<button class='btn' type='submit'>Show Census figures</button></form>"
            "<div id='le-figs' aria-live='polite'></div></section>" + FIGURES_JS)


def _figure_place_rows(places_text):
    """Round 701: the places file rows for the form's place ids (digits only, at most
    one more than the limit, so a longer list is refused by the package)."""
    ids = [i for i in str(places_text or "")[:13 * (_demo.MAX_PLACE_LINES + 1)].split()
           if i.isdigit() and i.isascii() and len(i) <= 12][:_demo.MAX_PLACE_LINES + 1]
    if not ids:
        return []
    rows, _why = load_places(_LOG)
    found, _missing = _places.by_ids(rows or [], ids)
    return list(found.values())


# Review B701-1: a place read that failed is remembered for a short while, so
# prints in a row neither start another background read each nor hide the ZIP total.
_PLACE_FAILED: dict = {}
PLACE_FAIL_HOLD_S = 300
PLACE_ROWS_NOT_READY = "The place rows were not ready; print again in a moment."
# Round 704 (Codex C701-1): place rows printed from the cache while the ZIP total is still being read.
ZIP_TOTAL_NOT_READY = "The ZIP total was not ready, so only the place rows are shown; print again in a moment."


def _place_key(rows) -> str:
    return json.dumps(rows or [], sort_keys=True, default=str)


def _place_failed_recently(rows) -> bool:
    at = _PLACE_FAILED.get(_place_key(rows))
    return bool(at is not None and time.monotonic() - at < PLACE_FAIL_HOLD_S)


def _read_places(read, rows):
    """Round 701: (answer or None, error text) for the place lines."""
    if not rows:
        return None, ""
    try:
        got = read(rows)
        if got is not None:
            _PLACE_FAILED.pop(_place_key(rows), None)
        return got, ""
    except _demo.CensusError as exc:
        if exc.code == "invalid_input":
            return None, str(exc)
        _LOG.warning("lms census place figures: %s", exc.code)
    except Exception as exc:  # noqa: BLE001 - never a traceback on the page
        _LOG.warning("lms census place figures failed: %s", type(exc).__name__)
    if len(_PLACE_FAILED) > 256:
        _PLACE_FAILED.clear()
    _PLACE_FAILED[_place_key(rows)] = time.monotonic()
    return None, PLACE_FIGURES_DOWN


def figures_json(zips_text, places_text="") -> dict:
    """Round 649: the figures for a ZIP list, as {items, notices, source} or {error}.
    Round 701: and each place line's own figures (places_text, Google location ids)
    as `places`, one row each, never added to the ZIP total."""
    zips = str(zips_text or "")[:6 * (_demo.MAX_ZIPS + 1)].split()[:_demo.MAX_ZIPS + 1]   # review R649-3
    prows = _figure_place_rows(places_text)
    fetch = FIGURES_FETCH or _demo.summarize
    if not zips and not prows:
        return {"error": "There are no ZIP codes or places to read figures for."}
    if not _FIG_SLOTS.acquire(blocking=False):
        return {"error": FIGURES_BUSY}
    summary, err = None, ""
    try:
        if zips:
            try:
                summary = fetch(zips)
            except _demo.CensusError as exc:
                if exc.code == "invalid_input":
                    return {"error": str(exc)}
                _LOG.warning("lms census figures: %s", exc.code)
                err = FIGURES_DOWN
            except Exception as exc:  # noqa: BLE001 - never a traceback on the page
                _LOG.warning("lms census figures failed: %s", type(exc).__name__)
                err = FIGURES_DOWN
        if err and not prows:
            return {"error": err}
        placed, perr = _read_places(PLACE_FIGURES_FETCH or _demo.place_figures, prows)
    finally:
        _FIG_SLOTS.release()
    return _figures_answer(summary, placed, perr or err, bool(zips))


def _figures_answer(summary, placed=None, perr="", had_zips=True) -> dict:
    """The figures_json reply for a summary, and round 701's place rows."""
    places = [p for p in (placed or {}).get("lines") or [] if isinstance(p, dict)]
    pnotes = list((placed or {}).get("notices") or []) + ([perr] if perr else [])
    items = _demo.figures(summary) if summary else []
    if not items and not places:
        if summary is None:
            return {"error": perr or FIGURES_DOWN}
        return {"error": "The Census has no figures for these ZIP codes.", "notices": list(summary.get("notices") or [])}
    src = [f"Source: {summary.get('source', '')}. Median income {summary.get('median_method', '')}."] if items else []
    if places:
        src.append(f"Place lines: {(placed or {}).get('source', '')}, each place's published median.")
    out = {"items": [list(x) for x in items], "notices": list((summary or {}).get("notices") or []) + pnotes,
           "missing": len((summary or {}).get("zips_missing") or []), "source": " ".join(src)}
    if places:
        out["places"] = [{"label": str(p.get("label") or ""), "items": [list(x) for x in p.get("items") or []],
                          "note": str(p.get("note") or "")} for p in places]
        out["total_label"] = "ZIP codes, combined (place lines are not added)"
        if had_zips and not items:
            out["notices"].insert(0, "There is no ZIP total right now.")
    return out


MAP_JS = """<script>(function(){var f=document.getElementById('le-mapf'),o=document.getElementById('le-maps');
if(!f||!o||!window.fetch||!window.FormData)return;var NS='http://www.w3.org/2000/svg';
function el(n,a){var e=document.createElementNS(NS,n);for(var k in a){e.setAttribute(k,a[k]);}return e;}
function hint(t){var p=document.createElement('p');p.className='le-hint';p.textContent=t;o.appendChild(p);}
function show(d){o.textContent='';if(d.error){hint(d.error);(d.notices||[]).forEach(hint);f.hidden=!!d.final;started=!!d.final;return;}var m=d.drawing||{},s=el('svg',{viewBox:'0 0 '+(+m.width||0)+' '+(+m.height||0),
role:'img','class':'lms-map'});s.setAttribute('aria-label',d.label||'Map of the area');var g=el('g',{});
(m.places||[]).forEach(function(x){var p=el('path',{'class':'p',d:String(x.d)}),t=el('title',{});t.textContent=String(x.name||'');p.appendChild(t);g.appendChild(p);});
(m.paths||[]).forEach(function(x){var p=el('path',{'class':'z',d:String(x.d)}),t=el('title',{});t.textContent='ZIP '+x.zip;p.appendChild(t);g.appendChild(p);});
s.appendChild(g);if(m.ring){s.appendChild(el('path',{'class':'r',d:String(m.ring)}));}
if(m.center){s.appendChild(el('circle',{'class':'c',cx:+m.center[0],cy:+m.center[1],r:3}));}
(m.labels||[]).forEach(function(x){var t=el('text',{x:+x.x,y:+x.y});t.textContent=x.zip;s.appendChild(t);});
o.appendChild(s);(d.notices||[]).forEach(hint);if(d.source){hint(d.source);}}
var started=false;function go(){if(started)return;started=true;var b=new FormData(f);b.set('width',Math.round(o.clientWidth||640));f.hidden=true;o.textContent='Drawing the map\\u2026';fetch(f.action,{method:'POST',body:b,
credentials:'same-origin',headers:{'Accept':'application/json'}}).then(function(r){return r.ok?r.json():{error:'The map could not be drawn.'};})
.then(show).catch(function(){show({error:'The map could not be drawn.'});});}
f.addEventListener('submit',function(e){e.preventDefault();go();});
if('requestIdleCallback' in window){requestIdleCallback(go,{timeout:2000});}else{setTimeout(go,400);}})();</script>"""


def area_place_ids(geo):
    """Round 656: the Google location ids of an area's place lines (a state, county
    or city), in the area's order, each once; [] for any other area."""
    g = geo if isinstance(geo, dict) else {}
    a = g.get("area")
    lines = a.get("lines") if isinstance(a, dict) else None
    out = []
    for x in lines if isinstance(lines, list) else []:
        if isinstance(x, dict) and x.get("kind") == "place" and isinstance(x.get("ids"), list):
            out.extend(i for i in x["ids"] if isinstance(i, str) and i.isdigit() and i.isascii() and len(i) <= 12)
    return list(dict.fromkeys(out))


def map_section(pkg, csrf, ak="") -> str:
    """Round 652 (the owner's decision Oct 29 item 11, "a ZIP boundary map of the
    area ... speed first (the map loads after the result, never blocks it)"): the
    area's ZIP outlines, drawn once the page is idle (never before the result),
    or with the button when there is no script. A ZIP radius area also draws its
    circle. Round 656: an area's place lines (a state, county or city) are drawn
    too, as outlines under the ZIP codes, so an area of places alone has a map."""
    geo = (pkg or {}).get("geo")
    zips, places, unsaved = _demo.area_zips(geo)
    pids = area_place_ids(geo)
    if not zips and not places and not unsaved:
        return ""
    head = "<section class='card le-map' aria-labelledby='le-map'><h2 id='le-map'>Area map</h2>"
    if not zips and not pids:
        why = MAP_OLD if unsaved else "The map draws ZIP codes and places, and this area has neither."
        return head + f"<p class='le-hint'>{esc(why)}</p></section>"
    if len(zips) > _zipmap.MAX_ZIPS:
        return head + (f"<p class='le-hint'>The map draws up to {_zipmap.MAX_ZIPS:,} ZIP codes; this area has {len(zips):,}. "
                       f"The full list is on the Area card.</p></section>")
    if len(pids) > _placemap.MAX_PLACES:
        return head + (f"<p class='le-hint'>The map draws up to {_placemap.MAX_PLACES} place lines; this area has {len(pids)}. "
                       f"The lines are on the Area card.</p></section>")
    c = _zipmap.area_circle(geo)
    circle = f"<input type='hidden' name='circle' value='{c[0]:.6f} {c[1]:.6f} {c[2]:g}'>" if c else ""
    parts = []
    if zips:
        parts.append(f"{len(zips):,} ZIP code{'' if len(zips) == 1 else 's'}")
    if pids:
        parts.append(f"{len(pids):,} place{'' if len(pids) == 1 else 's'}")
    return (head + f"<p class='le-hint'>The outlines of the area's {' and '.join(parts)} from the Census.</p>"
            f"<form method='post' action='{esc(PATH + '/map' + _q(ak))}' id='le-mapf'>"
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'><input type='hidden' name='zips' value='{esc(' '.join(zips))}'>"   # review R652-1
            f"<input type='hidden' name='places' value='{esc(' '.join(pids))}'>"
            f"{circle}<button class='btn' type='submit'>Show the map</button></form>"
            "<div id='le-maps' aria-live='polite'></div></section>" + MAP_JS)


def _map_circle(text):
    """(lat, lng, miles) from the form's circle field, or None; anything odd is None."""
    parts = str(text or "")[:80].split()
    if len(parts) != 3:
        return None
    try:
        lat, lng, mi = (float(x) for x in parts)
    except ValueError:
        return None
    ok = all(math.isfinite(v) for v in (lat, lng, mi)) and -90 <= lat <= 90 and -180 <= lng <= 180 and 0.1 <= mi <= 500
    return (lat, lng, mi) if ok else None


def _map_width(text):
    """The width the page's script asks for (the card's width, so labels keep their
    size on a phone), 240 to 1200 pixels; MAP_WIDTH when missing or odd."""
    t = str(text or "")[:5]
    return min(1200, max(240, int(t))) if t.isdigit() and t.isascii() else MAP_WIDTH


def _map_place_rows(places_text):
    """Round 656: the places file rows for the form's place ids (digits only, at most
    one more than the map's limit, so a longer list is refused by placemap), and
    how many ids the file does not list."""
    ids = [i for i in str(places_text or "")[:13 * (_placemap.MAX_PLACES + 1)].split()
           if i.isdigit() and i.isascii() and len(i) <= 12][:_placemap.MAX_PLACES + 1]
    if not ids:
        return [], 0
    rows, _why = load_places(_LOG)
    found, missing = _places.by_ids(rows or [], ids)
    return list(found.values()), len(missing)


class _NotCached(Exception):
    """Round 684: a cache only map read found a part not cached yet."""


def map_json(zips_text, circle_text="", width=MAP_WIDTH, max_height=None, places_text="", cached_only=False) -> dict:
    """Round 652: the map for a ZIP list, as {drawing, label, notices, source} or {error}.
    Round 656: and the area's place lines (places_text, Google location ids): their
    outlines are drawn under the ZIP codes. When the ZIP codes draw but the place
    outlines cannot be read, the ZIP map still shows, with one plain line.
    Round 684: cached_only reads through the cache only reads (no request, so no
    slot), and answers {error: MAP_NOT_READY, pending: True} when a part is not cached."""
    zips = str(zips_text or "")[:6 * (_zipmap.MAX_ZIPS + 1)].split()[:_zipmap.MAX_ZIPS + 1]   # as R649-3
    place_rows, unlisted = _map_place_rows(places_text)
    if not zips and not place_rows:
        if unlisted:
            return {"error": "The places file no longer lists this area's places, so there is no map."}
        return {"error": "There are no ZIP codes or places to draw."}
    if cached_only:
        fetch, pfetch = MAP_PEEK or _zipmap.peek, PLACE_MAP_PEEK or _placemap.peek
    else:
        fetch, pfetch = MAP_FETCH or _zipmap.shapes, PLACE_MAP_FETCH or _placemap.shapes
        if not _MAP_SLOTS.acquire(blocking=False):
            return {"error": MAP_BUSY}
    notices, sources = [], []
    started = time.monotonic()
    try:
        got = {"shapes": {}}
        if zips:
            got = fetch(zips)
            if got is None:
                raise _NotCached()
            notices.extend(got.get("notices") or [])
            sources.append(got.get("source") or _zipmap.SOURCE)
        pgot = {"shapes": {}, "names": {}}
        # Review R656-1: one time budget for the whole map; the places get what the ZIP read left.
        left = _placemap.BUDGET - (time.monotonic() - started)
        if place_rows:
            try:
                if left < 1:
                    raise _zipmap.MapError("unavailable", "no time left for the place outlines")
                pgot = pfetch(place_rows, budget=left)
                if pgot is None:   # review R684-1: a cache only read that found nothing is "not ready", never "down"
                    raise _NotCached()
                notices.extend(pgot.get("notices") or [])
                sources.append(pgot.get("source") or _placemap.SOURCE)
            except _NotCached:
                raise
            except Exception as exc:  # noqa: BLE001 - review R656-7: the ZIP map still shows
                if not got.get("shapes") or (isinstance(exc, _zipmap.MapError) and exc.code == "invalid_input"):
                    raise
                _LOG.warning("lms place map: %s", getattr(exc, "code", type(exc).__name__))
                notices.append(PLACE_MAP_DOWN)
        if pgot is None:
            raise _NotCached()
        if unlisted:
            notices.append(f"{unlisted} place line{'' if unlisted == 1 else 's'} {'is' if unlisted == 1 else 'are'} "
                           "no longer in the places file, so not on the map.")
        if not got.get("shapes") and not pgot.get("shapes"):
            what = "these ZIP codes" if not place_rows else ("these places" if not zips else "this area")
            return {"error": f"The Census has no outlines for {what}.", "notices": notices}
        drawing = _zipmap.draw(got.get("shapes") or {}, circle=_map_circle(circle_text), width=width, max_height=max_height,
                               places=pgot.get("shapes") or {}, names=pgot.get("names") or {})
    except _NotCached:
        return {"error": MAP_NOT_READY, "pending": True}
    except _zipmap.MapError as exc:
        if exc.code == "invalid_input":
            return {"error": str(exc)}
        _LOG.warning("lms zip map: %s", exc.code)
        if exc.code == "too_detailed":   # review R652-4: final; pressing again would only repeat it
            return {"error": MAP_DETAILED, "final": True}
        return {"error": MAP_DOWN}
    except Exception as exc:  # noqa: BLE001 - never a traceback on the page
        _LOG.warning("lms zip map failed: %s", type(exc).__name__)
        return {"error": MAP_DOWN}
    finally:
        if not cached_only:
            _MAP_SLOTS.release()
    n, k = len(drawing["paths"]), len(drawing.get("places") or [])
    bits = ([f"{n:,} ZIP code{'' if n == 1 else 's'}"] if n else []) + ([f"{k:,} place{'' if k == 1 else 's'}"] if k else [])
    return {"drawing": drawing, "label": f"Map of the area's {' and '.join(bits)}",
            "notices": notices, "source": f"Source: {'; '.join(sources)}."}


FIGURES_PRINT_DOWN = "The Census figures could not be read when this was printed."
MAP_PRINT_DOWN = "The ZIP map could not be read when this was printed."


def _start_fill(key, read, *args):
    """Round 684: read one area's figures or map in a background daemon thread, so
    the next print has them; one thread per key at a time (a print while it runs
    starts none). Returns the started thread, or None."""
    with _PRINT_FILLS_LOCK:
        t = _PRINT_FILLS.get(key)
        if t is not None and t.is_alive():
            return None
        t = threading.Thread(target=_print_fill, args=(key, read, args), name="lms-print-fill", daemon=True)
        _PRINT_FILLS[key] = t
        t.start()
    return t


def _print_fill(key, read, args):
    """Round 684: the background read; it fills the caches through the screen's own
    readers (with their slots and logging). Nobody waits on it, so every error is
    logged and swallowed."""
    try:
        read(*args)
    except Exception as exc:  # noqa: BLE001 - a background read never raises
        _LOG.warning("lms print fill failed: %s", type(exc).__name__)
    finally:
        with _PRINT_FILLS_LOCK:
            if _PRINT_FILLS.get(key) is threading.current_thread():
                del _PRINT_FILLS[key]


def print_map(pkg):
    """Round 654: the area's ZIP boundary map for the printable estimate, drawn once
    at print time into page 1's drawing slot. Nothing for an area with no ZIP codes
    or over the map's limit (page 1 keeps its schematic drawing); one plain line
    when it cannot be drawn. Round 684: from the caches only, never waited on; when
    a part is not cached, one line, and a background read fills it for the next print."""
    geo = (pkg or {}).get("geo")
    zips, places, _unsaved = _demo.area_zips(geo)
    pids = area_place_ids(geo)   # round 656: place lines are drawn too
    if (not zips and not pids) or len(zips) > _zipmap.MAX_ZIPS or len(pids) > _placemap.MAX_PLACES:
        return
    c = _zipmap.area_circle(geo)
    args = (" ".join(zips), f"{c[0]} {c[1]} {c[2]}" if c else "", _render.MAP_W, _render.MAP_H, " ".join(pids))
    d = map_json(*args, cached_only=True)
    if d.get("pending"):
        pkg["area_map"] = {"error": MAP_NOT_READY}
        _start_fill(("map",) + args, map_json, *args)
        return
    if d.get("drawing"):
        drawn = len(d["drawing"].get("places") or [])
        pkg["area_map"] = {"drawing": d["drawing"], "label": d["label"],
                           # review R654-2: a mixed area says what the map leaves out
                           "note": "Some place lines are not drawn (see the area list)." if drawn < len(pids) else ""}
    else:
        err = str(d.get("error") or "")
        pkg["area_map"] = {"error": MAP_PRINT_DOWN if err in (MAP_DOWN, MAP_BUSY, MAP_DETAILED, "") else err}


def print_figures(pkg):
    """Round 650: the area's Census figures for the printable estimate. Nothing for
    an area with no ZIP codes; a short plain line when they cannot be read. Round
    684: from the cache only, never waited on; when not cached, one line, and a
    background read fills the cache for the next print."""
    geo = (pkg or {}).get("geo")
    zips, places_n, _unsaved = _demo.area_zips(geo)
    pids = area_place_ids(geo)[:_demo.MAX_PLACE_LINES + 1]   # round 701: each place line gets its own row
    if not zips and not pids:
        return
    ptext = " ".join(pids)
    prows = _figure_place_rows(ptext)
    summary, zerr = None, None
    try:
        summary = (FIGURES_PEEK or _demo.peek)(zips) if zips else None
    except _demo.CensusError as exc:
        zerr = str(exc) if exc.code == "invalid_input" else FIGURES_DOWN
    except Exception as exc:  # noqa: BLE001 - never a traceback on the page
        _LOG.warning("lms census figures peek failed: %s", type(exc).__name__)
        zerr = FIGURES_DOWN
    # Round 701: the place rows are read apart, so a place read that fails never hides the ZIP total.
    placed, perr = _read_places(PLACE_FIGURES_PEEK or _demo.place_peek, prows)
    zip_waiting = bool(zips and zerr is None and summary is None)
    zip_note = ""
    place_waiting = bool(prows and placed is None and not perr)
    if zip_waiting or place_waiting:
        text = " ".join(zips)
        if not (place_waiting and not zip_waiting and _place_failed_recently(prows)):
            _start_fill(("figures", text, ptext), figures_json, text, ptext)
        if zip_waiting and (placed or {}).get("lines"):
            # Round 704 (Codex C701-1): the place rows are cached, the ZIP total is not.
            # Print the place rows and say the ZIP total is missing; the fill keeps going.
            zip_note = ZIP_TOTAL_NOT_READY
        elif zip_waiting or not (summary or zerr):
            pkg["area_figures"] = {"error": FIGURES_NOT_READY}
            return
        else:
            # Review B701-1: the ZIP total is cached; print it and say the place rows are not ready.
            perr = PLACE_ROWS_NOT_READY
    if zerr and not placed:
        d = {"error": zerr}
    else:
        d = _figures_answer(summary, placed, perr, bool(zips))
    if d.get("error") == PLACE_FIGURES_DOWN:
        d = {"error": FIGURES_DOWN}
    if d.get("items") or d.get("places"):
        # Page 1's side column is narrow: one short line for what is not counted, and a short source.
        unlisted = max(0, places_n - len(d.get("places") or []))
        left = [f"{n:,} {what}{'' if n == 1 else 's'}" for n, what in
                ((d.get("missing") or 0, "ZIP code without Census figures"), (unlisted, "place line")) if n]
        pkg["area_figures"] = {"items": d.get("items") or [],
                               "notices": ([zip_note] if zip_note else [])
                               + (["Not counted: " + " and ".join(left) + "."] if left else []),
                               "source": "Census ACS 5-year estimates " + str(d.get("source") or "").split("estimates ", 1)[-1]
                               .split(",", 1)[0]}
        if d.get("places"):
            pkg["area_figures"]["places"] = d["places"]
    else:
        err = str(d.get("error") or "")
        pkg["area_figures"] = {"error": FIGURES_PRINT_DOWN if err in (FIGURES_DOWN, FIGURES_BUSY, "") else err}


def area_section(pkg) -> str:
    """Round 322: the city list the estimate's area covers. Round 571: or its ZIP codes.
    Round 644: or its lines."""
    geo = pkg.get("geo") or {}
    if isinstance(geo.get("zip_radius"), dict):
        return zip_area_section(geo)
    if isinstance(geo.get("area"), dict) and isinstance(geo["area"].get("lines"), list):
        return lines_area_section(geo)
    cities = (pkg.get("geo") or {}).get("cities")
    if not cities:
        return ""
    items = "".join(f"<li>{esc(c['name'])} <small>{c['miles']:.1f} mi</small></li>" for c in cities)
    return ("<section class='card' aria-labelledby='le-area'><h2 id='le-area'>Area</h2>"
            f"<p>{esc(pkg['geo'].get('label', ''))}: {len(cities):,} Google city location{'' if len(cities) == 1 else 's'}, nearest first.</p>"
            f"<details><summary>Show the cities</summary><ul class='le-cities'>{items}</ul></details></section>")


JUMP_JS = ("<script>(function(){if(location.hash)return;var e=document.getElementById('le-s3'),y=-1;"
           "if(!e||!e.scrollIntoView)return;function go(){if(y>=0&&window.scrollY!==y)return;"
           "e.scrollIntoView({block:'start',behavior:'instant'});y=window.scrollY;}go();"
           "window.addEventListener('load',go);})();</script>")   # round 629: a result opens at step 3
UI_JS = ("<script>(function(){var r=document.querySelector('.le');if(!r||r.dataset.ui)return;r.dataset.ui='1';"
         "function btns(f){var a=[].slice.call(f.querySelectorAll('button[type=submit]'));"
         "if(f.id)a=a.concat([].slice.call(document.querySelectorAll(\"button[form='\"+f.id+\"']\")));return a;}"
         "function free(){[].forEach.call(document.querySelectorAll('form[data-once]'),function(f){delete f.dataset.sent;"
         "btns(f).forEach(function(b){b.removeAttribute('aria-busy');b.classList.remove('le-busy');"
         "if(b.dataset.t)b.textContent=b.dataset.t;});});}"
         "document.addEventListener('submit',function(e){var f=e.target;if(!f||!f.hasAttribute||!f.hasAttribute('data-once'))return;"
         "if(f.dataset.sent){e.preventDefault();return;}f.dataset.sent='1';"
         "btns(f).forEach(function(b){b.dataset.t=b.textContent;b.setAttribute('aria-busy','true');b.classList.add('le-busy');});setTimeout(free,20000);});"
         "window.addEventListener('pageshow',function(e){if(e.persisted)free();});"
         "})();</script>")   # UI round 1: one press for a form marked data-once (Save); the back button frees it
THEMES = ("september", "entravision")
THEME = "september"   # round 629 (decisions Oct 29 item 6): the host picks the token set; the Entravision copy sets "entravision"


def theme() -> str:
    return THEME if THEME in THEMES else "september"


def _bar_area(inputs, cities, area) -> str:
    if inputs.get("area_kind") == "places":   # round 644
        lines = [x.strip() for x in str(inputs.get("area_lines") or "").split("\n") if x.strip()]
        return (lines[0][:60] + (f" + {len(lines) - 1} more" if len(lines) > 1 else "")) if lines else "Not set"
    if cities is None and inputs.get("area_kind") != "zip":
        # Round 789 (decisions Nov 14 item 2): without a city file the city option is the sample's
        # own area, which the radius box does not change, so the line never shows the typed radius.
        return _short_area(area) or "The sample's area"
    c, r = inputs.get("center", "").strip(), inputs.get("radius", "").strip()
    return f"{c}, {r} mi" if c and _radius_text_ok(r) else (c or "Not set")


_AROUND = re.compile(r"([0-9]{1,3}(?:\.[0-9]{1,2})?) miles? around (.+)")


def _short_area(label) -> str:
    """Round 868: the folded line and the bar give a radius area one way, "center, N mi", the form
    every typed radius takes, so the sample's "20 miles around 90012 (Downtown Los Angeles)" reads
    "90012 (Downtown Los Angeles), 20 mi" and fits one line on a phone. Any other label is kept."""
    text = str(label or "")
    m = _AROUND.fullmatch(text)
    return f"{m.group(2)}, {m.group(1)} mi" if m else text


def _radius_text_ok(r) -> bool:
    """Round 789: a radius the line may show, a plain number of miles (never "abc mi")."""
    text = str(r)
    return bool(re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", text)) and float(text) > 0   # review R788-6: ASCII only


def _bar_budget(inputs) -> str:
    vals = []
    for t in inputs.get("tiers") or []:
        try:
            v = float(str(t).replace(",", "").replace("$", ""))
        except ValueError:
            continue
        if math.isfinite(v) and TIER_MIN <= v <= TIER_MAX:   # review R629-4: only budgets the estimate accepts
            vals.append(_money(v))
    return " / ".join(vals) + " a month" if vals else "Not set"


CURRENT = " aria-current='step'"
DONE_SR = "<span class='sr-only le-sr'> (done)</span>"


def steps_nav(chosen, inputs, has_result) -> str:
    """Round 629: the three steps at the top, plain links to each card (no script)."""
    picked = inputs.get("cat") != SAMPLE_ID
    marks = (("le-s1", "Category", "done" if picked else ("" if has_result else "on")),
             ("le-s2", "Area <span class='le-xs'>and budget</span>", "done" if has_result else ("on" if picked else "")),
             ("le-s3", "Estimate", "on" if has_result else ""))
    return ("<nav aria-label='Steps'><ol class='le-steps'>"
            + "".join(f"<li class='{m}'><a href='#{i}'{HERE}{CURRENT if m == 'on' else ''}>"
                      f"<span class='n' aria-hidden='true'>{n}</span><span>{t}</span>{DONE_SR if m == 'done' else ''}</a></li>"
                      for n, (i, t, m) in enumerate(marks, 1))
            + "</ol></nav>")


def _bar_name(chosen, inputs) -> tuple:
    """The chosen category as the bar and the fold write it, and how many more are chosen."""
    name = chosen.get("name", "") + (" (sample)" if inputs.get("cat") == SAMPLE_ID else "")
    more = len(chosen_ids(inputs)) - 1
    if more > 0:
        name += f" + {more} more"
    return name, more


PLANS_MARK = "<div class='le-plans'>"   # a result with plans; the no plans card has none


def fold_open(result_html, inside) -> bool:
    """UI round 2 (the UI plan, round 758): steps 1 and 2 are open on a fresh page, after a
    pick and with no plans yet; they fold once there are plans. Round 765: over plans they open
    only for `inside`, a message about something in steps 1 or 2 (a refused field, a category
    left out). A push note or any other message about the result leaves them folded."""
    return bool(inside) or PLANS_MARK not in (result_html or "")


def fold_summary(chosen, inputs, cities, area) -> str:
    """The folded steps as one line: the category, the area and the budgets, each under its
    label, with an Edit button (round 765). The line itself opens the steps with no script, so
    the button stays out of the Tab order until FORM_JS hands it the keyboard."""
    name, more = _bar_name(chosen, inputs)
    return (f"<summary><span class='le-fp'><small>{'Categories' if more > 0 else 'Category'}</small><b>" + esc(name) + "</b></span>"
            f"<span class='le-fp'><small>Area</small>{esc(_bar_area(inputs, cities, area))}</span>"
            f"<span class='le-fp'><small>Budgets</small>{esc(_bar_budget(inputs))}</span>"
            "<button type='button' class='btn ghost le-fedit' tabindex='-1'><span class='le-fe1'>Edit</span>"
            "<span class='le-fe2'>Hide</span></button></summary>")


def bar_next(result_html) -> str:
    """Round 780: the sticky bar repeats the version header's next step. Approve is a
    button with form='le-apf' (it submits the header's one form, so the page never has
    a second); Send to Google Ads or See push preview is the same jump link. Nothing
    when the header draws no step (sign in note, a send already answered)."""
    i = result_html.find("<section class='card le-vhead'")
    if i < 0:
        return ""
    h = result_html[i:result_html.find("</section>", i)]
    m = re.search(r"id='le-apf'>.*?<button class='btn' type='submit'>(Approve version \d+)</button>", h)
    if m:
        return f"<button class='btn le-next' type='submit' form='le-apf'>{m.group(1)}</button>"
    m = re.search(r"<a class='btn' href='#le-push'>([^<]+)</a>", h)
    return f"<a class='btn le-next' href='#le-push'>{m.group(1)}</a>" if m else ""


def summary_bar(chosen, inputs, cities, area, saveable=False, nxt="") -> str:
    """Round 629: the summary bar with Get estimate always in reach (the category
    Search button hides as soon as the live search can run; Enter still searches). The button
    submits the step 2 form through the form attribute, so it works with no script."""
    name, more = _bar_name(chosen, inputs)
    # UI round 1: with a result that can be saved the bar carries Save estimate too; it submits the
    # card's Save form through the form attribute, so it needs no script.
    save = "<button class='btn le-bar-save' type='submit' form='le-savef'>Save estimate</button>" if saveable else ""
    # Round 780: on an opened version the bar ends with the header's next step, the one filled
    # button (every earlier one is drawn secondary); on a phone Get estimate gives it room.
    return (f"<div class='le-bar'{' data-res' if saveable else ''} role='region' aria-label='Estimate summary'><div class='in'><dl>"
            f"<div><dt>{'Categories' if more > 0 else 'Category'}</dt><dd>{esc(name)}</dd></div>"
            f"<div class='hide-sm'><dt>Area</dt><dd>{esc(_bar_area(inputs, cities, area))}</dd></div>"
            f"<div class='hide-sm'><dt>Budgets</dt><dd>{esc(_bar_budget(inputs))}</dd></div></dl>"
            "<button class='btn' type='submit' form='le-inform'>Get estimate</button>" + save + nxt + "</div></div>")


def page_body(*, lib, lib_msg, q, hits, chosen, inputs, csrf, error="", result_html="", ak="", sugs=None,
              cities=None, geo_msg="", opened="", g="", errors=None, inside="") -> str:
    """Round 629: one column, three steps (Category, Area and budget, Estimate),
    the steps at the top and the summary bar at the bottom. `inside` is the part of
    `error` that is about steps 1 and 2 (round 765): it opens the folded steps."""
    area = sample()["geo"].get("label", "")
    return (f"<div class='le' data-theme='{theme()}'><div class='le-head'><h1>Search estimate</h1>"
            f"<a class='btn' href='{esc(PATH + '/saved' + _q(ak))}'>Saved estimates</a></div>"
            "<p class='le-lede'>Google search estimates from the category library and Keyword Planner. Staff only.</p>"
            + steps_nav(chosen, inputs, bool(result_html))
            + (f"<p class='le-note' role='status'>{esc(opened)}</p>" if opened else "")
            + error_line(error, errors)
            # UI round 2: steps 1 and 2 sit in one disclosure. It has a summary line only once there
            # is a result, and it is closed only when there are plans and no message about these steps.
            + f"<details class='le-inputs' id='le-fold'{' data-res' if result_html else ''}"
            + (" open>" if fold_open(result_html, inside or any(k in ERR_FIELD_ID for k in errors or ())) else ">")
            + (fold_summary(chosen, inputs, cities, area) if result_html else "<summary>Category, area and budget</summary>")
            + "<div class='le-grid'>"
            + "<div class='le-step' id='le-s1'>" + category_section(lib, lib_msg, q, chosen, inputs, hits, ak, csrf, sugs, g) + "</div>"
            + "<div class='le-step' id='le-s2'>" + inputs_section(inputs, csrf, area, ak, cities, geo_msg, error, errors) + "</div>"
            + "</div></details>"
            + "<div class='le-step' id='le-s3'>"
            + (result_html or "<section class='card' aria-labelledby='le-s3h'><h2 id='le-s3h'>3. Estimate</h2>"
               "<p class='le-hint'>Pick a category, set the area and budget, then Get estimate.</p></section>")
            + "</div>"
            + (JUMP_JS if result_html and not error else "")   # review R629-2: never scroll past an error
            + summary_bar(chosen, inputs, cities, area, saveable="id='le-savef'" in result_html, nxt=bar_next(result_html))
            + UI_JS
            + "</div>")


# ------------------------------------------------------------------ saved estimates (round 328)

def estimate_store(host):
    if STORE_FACTORY is not None:
        return STORE_FACTORY()
    return _estimates.DocumentStore(host._db().collection(COLLECTION))  # noqa: SLF001


STATUS_LABEL = {"valid": "Valid", "expired": "Expired", "undated": "No date"}


def _tiers_text(tiers) -> str:
    return ", ".join(_money(t) for t in tiers) if tiers else ""


def _saved_on(iso) -> str:
    """The saved time (stored in UTC) as a Pacific date, where the owner works."""
    try:
        t = datetime.datetime.fromisoformat(str(iso))
        if t.tzinfo is None:
            raise ValueError
        try:
            from zoneinfo import ZoneInfo
            t = t.astimezone(ZoneInfo("America/Los_Angeles"))
        except Exception:  # noqa: BLE001 - no tz database: the UTC date
            pass
        return t.date().isoformat()
    except (TypeError, ValueError):
        return ""


def saved_count_text(n) -> str:
    """Round 723 (decisions Nov 8 item 2.5): a count that matches the rows shown."""
    text = "1 estimate." if n == 1 else f"{int(n)} estimates."
    if n == LIST_LIMIT:
        text += f" Showing the newest {LIST_LIMIT}."
    return text


def delete_form(row, csrf, ak="", q="", f="all") -> str:
    """Round 723: the Delete version N button of a pending, never sent newest version.
    It asks first: this post carries no confirm, so the list comes back with a
    confirmation card. No button without a csrf value."""
    if not csrf or _estimates.approval_state(row) == _estimates.APPROVED or row.get("sent"):
        return ""
    if int(row.get("version") or 0) != 1:   # the newest goes only when it is the only version (NEWEST_NO_DELETE)
        return ""
    v = int(row["version"])
    return (f"<form method='post' action='{esc(PATH + '/delete' + _q(ak))}' data-turbo='false' class='le-del'>"
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
            f"<input type='hidden' name='id' value='{esc(row['id'])}'>"
            f"<input type='hidden' name='v' value='{v}'>" + view_fields(q, f)
            + f"<button class='btn ghost' type='submit'>Delete version {v}</button></form>")


def view_fields(q="", f="all") -> str:
    """Round 776 (review R776-2): the search words and the pill ride on the delete posts,
    so the list comes back the way it was narrowed."""
    q, f = saved_query(q), saved_filter(f)
    return ((f"<input type='hidden' name='q' value='{esc(q)}'>" if q else "")
            + (f"<input type='hidden' name='f' value='{esc(f)}'>" if f != "all" else ""))


def delete_confirm_card(confirm, csrf, ak="", q="", f="all") -> str:
    """Round 723: the confirmation step, without a script dialog. Only Delete posts confirm=1."""
    v = int(confirm["version"])
    # Review R776-1: the question can open far down a long list (in its row), so the card takes
    # the focus and the browser scrolls it into view; never the Delete button.
    return ("<section class='card le-confirm' aria-labelledby='le-del-q' tabindex='-1' autofocus>"
            f"<p id='le-del-q'><b>Delete version {v} of {esc(confirm['name'])}? This cannot be undone.</b>"
            + (" It is the only version, so the estimate leaves the list." if confirm.get("only") else "") + "</p>"
            f"<form method='post' action='{esc(PATH + '/delete' + _q(ak))}' data-turbo='false' class='le-row'>"
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
            f"<input type='hidden' name='id' value='{esc(confirm['id'])}'>"
            f"<input type='hidden' name='v' value='{v}'>"
            "<input type='hidden' name='confirm' value='1'>" + view_fields(q, f)
            + "<button class='btn' type='submit'>Delete</button>"
            f"<a href='{esc(_saved_href(ak, saved_query(q), saved_filter(f)))}'>Keep it</a></form></section>")


# Round 776 (Jefe, Nov 11: "improve the ui dramatically for the search estimator"): the saved
# list gets a search box, All, Pending and Approved pills, dates as "Nov 14, 2026", Delete at
# the row end and the delete question in that row's place. All on the server: no script, no
# new request. Search and pills only narrow the rows already read (the newest LIST_LIMIT).
SAVED_FILTERS = (("all", "All"), ("pending", "Pending"), ("approved", "Approved"))
MAX_SAVED_QUERY = 80
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def nice_date(iso) -> str:
    """Round 776: "2026-11-14" as "Nov 14, 2026". Anything that is not a date comes back as text."""
    text = str(iso or "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    try:
        d = datetime.date.fromisoformat(text)
    except ValueError:
        return text
    return f"{_MONTHS[d.month - 1]} {d.day}, {d.year}"


def saved_query(v) -> str:
    """Round 776: the search words, spaces folded, at most MAX_SAVED_QUERY characters."""
    return " ".join(str(v or "").split())[:MAX_SAVED_QUERY].strip()


def saved_filter(v) -> str:
    """Round 776: one of all, pending or approved (anything else is all)."""
    v = str(v or "")
    return v if v in ("pending", "approved") else "all"


def saved_matches(r, q) -> bool:
    """Round 776: every word of the search is in the name, category, prepared for or website."""
    if not q:
        return True
    hay = " ".join(str(r.get(k) or "") for k in ("name", "category", "prepared_for", "url")).casefold()
    return all(w in hay for w in q.casefold().split())


def _saved_href(ak="", q="", f="all") -> str:
    parts = ([f"q={_url(q)}"] if q else []) + ([f"f={f}"] if f != "all" else []) + ([f"k={_url(ak)}"] if ak else [])
    return PATH + "/saved" + ("?" + "&".join(parts) if parts else "")


def saved_find(rows, ak="", q="", f="all") -> str:
    """Round 776: the search box (a plain GET form) and the status pills with their counts.
    The counts are for the rows the search matches, so a pill says what pressing it shows."""
    hits = [r for r in rows if saved_matches(r, q)]
    n = {"all": len(hits), "approved": sum(_estimates.approval_state(r) == _estimates.APPROVED for r in hits)}
    n["pending"] = n["all"] - n["approved"]
    pills = "".join(
        f"<a href='{esc(_saved_href(ak, q, key))}'" + (" aria-current='page'" if key == f else "")
        + f">{label} <span>{n[key]}</span></a>" for key, label in SAVED_FILTERS)
    return (f"<form method='get' action='{esc(PATH + '/saved')}' class='le-find' role='search' data-turbo='false'>"
            + _key_field(ak) + (f"<input type='hidden' name='f' value='{esc(f)}'>" if f != "all" else "")
            + "<label for='le-sq'>Search saved estimates</label><div class='le-row'>"
            f"<input id='le-sq' type='search' name='q' value='{esc(q)}' maxlength='{MAX_SAVED_QUERY}' "
            "placeholder='Name, client or website' autocomplete='off'>"
            "<button class='btn ghost' type='submit'>Search</button></div></form>"
            f"<nav class='le-pills' aria-label='Show by status'>{pills}</nav>")


def saved_list_body(rows, ak="", error="", saved=None, today=None, *, csrf="", deleted=None, confirm=None,
                    q="", f="all", client_names=None) -> str:
    today = today or today_pacific()
    q, f = saved_query(q), saved_filter(f)
    head = ("<div class='le'><div class='le-head'><h1>Saved estimates</h1>"
            f"<a class='btn' href='{esc(PATH + _q(ak))}'>New estimate</a></div>"
            "<p class='le-lede'>Every saved estimate, newest first. Saving again adds a version; "
            "nothing is overwritten. Status is the newest version's: pending until a team member approves it. "
            "Staff only.</p>")
    if saved:
        head += (f"<p class='le-note' role='status'>Saved {esc(saved['name'])}, version {int(saved['version'])}. "
                 "It is pending until a team member approves it.</p>")
    if deleted:
        head += ("<p class='le-note' role='status'>"
                 + (f"Deleted version {int(deleted['version'])} of {esc(deleted['name'])}." if deleted.get("name")
                    else f"Deleted version {int(deleted['version'])}. That estimate had no other version, "
                         "so it is no longer listed.")
                 + "</p>")
    if error:
        head += f"<p class='le-err' role='alert'>{esc(error)}</p>"
        if not rows:
            return head + "</div>"
    if not rows:
        if confirm and csrf:
            head += delete_confirm_card(confirm, csrf, ak, q, f)
        return head + ("<section class='card'><p>No saved estimates yet. Make an estimate and choose "
                       "Save estimate under the plans.</p></section></div>")
    shown = [r for r in rows if saved_matches(r, q) and (f == "all" or _estimates.approval_state(r) == f)]
    # The delete question takes its row's place; a row that is not shown keeps the card at the top.
    ask_in_row = bool(confirm and csrf and any(r["id"] == confirm["id"] for r in shown))
    if confirm and csrf and not ask_in_row:
        head += delete_confirm_card(confirm, csrf, ak, q, f)
    trs = []
    for r in shown:
        if ask_in_row and r["id"] == confirm["id"]:
            trs.append(f"<tr class='le-crow'><td colspan='7'>{delete_confirm_card(confirm, csrf, ak, q, f)}</td></tr>")
            continue
        st = _estimates.status(r, today)
        href = f"{PATH}?open={_url(r['id'])}{_q(ak, '&')}"
        until = r.get("valid_until") or ""
        cat = r.get("category") or ""
        trs.append(
            "<tr>"
            f"<td data-l='Estimate'><a href='{esc(href)}'>{esc(r['name'])}</a>"
            # round 723: a blank name was filled with the category, so it is not printed twice
            + (f"<small>{esc(cat)}</small>" if cat and cat != r.get("name") else "") + "</td>"
            f"<td data-l='Prepared for'>{esc(r.get('prepared_for') or '')}"
            + (f"<small>{esc(r['url'])}</small>" if r.get("url") else "")
            + (f"<small class='le-cl'>Client: {esc((client_names or {}).get(r['client'], r['client']))}</small>"
               if r.get("client") else "") + "</td>"
            f"<td data-l='Tiers'>{esc(_tiers_text(r.get('tiers')))}</td>"
            f"<td data-l='Status' class='le-st'>{approval_badge(r)}"
            + (f"<small>by {esc(r['approved_by'])}</small>" if r.get("approved_by") else "") + "</td>"
            f"<td data-l='Valid until'><b class='st-{esc(st)}'>{esc(STATUS_LABEL.get(st, st))}</b>"
            + (f"<small>{esc(nice_date(until))}</small>" if until else "") + "</td>"
            f"<td data-l='Saved'>{esc(nice_date(_saved_on(r.get('saved_at'))))}<small>version {int(r['version'])}"
            + (f", {esc(r['saved_by'])}" if r.get("saved_by") else "") + "</small></td>"
            f"<td class='le-act'>{delete_form(r, csrf, ak, q, f)}</td>"
            "</tr>")
    narrowed = bool(q) or f != "all"
    if narrowed:
        count = (f"{len(shown)} of {len(rows)} estimates match." if len(rows) != 1 else f"{len(shown)} of 1 estimate matches.")
        if len(rows) == LIST_LIMIT:
            count += f" Searching the newest {LIST_LIMIT}."
    else:
        count = saved_count_text(len(rows))
    if not shown:
        return (head + "<section class='card'>" + saved_find(rows, ak, q, f)
                + "<p role='status'>No saved estimate matches. "
                f"<a href='{esc(_saved_href(ak))}'>Show every estimate</a></p></section></div>")
    return (head + "<section class='card'>" + saved_find(rows, ak, q, f)
            + "<table class='le-saved'><thead><tr><th>Estimate</th><th>Prepared for</th>"
            "<th>Tiers</th><th>Status</th><th>Valid until</th><th>Saved</th><th><span class='le-sr'>Delete</span></th>"
            "</tr></thead><tbody>" + "".join(trs)
            + f"</tbody></table><p class='le-hint'>{esc(count)}</p></section></div>")


def version_label(rec) -> str:
    st = _estimates.approval_state(rec)
    return f"version {int(rec['version'])}, {_estimates.APPROVAL_LABEL[st].lower()}"


def approval_badge(row) -> str:
    st = _estimates.approval_state(row)
    return f"<b class='le-appr ap-{st}'>{esc(_estimates.APPROVAL_LABEL[st])}</b>"


APPROVE_NEEDS_SIGN_IN = "Sign in with your team account to approve an estimate."
DELETE_NEEDS_SIGN_IN = "Sign in with your team account to delete a version."   # round 723
# Round 719 (decisions Nov 8 item 2.3): the note links to the host's sign in page and
# comes back to the same saved version. A host with another sign in path sets its own.
SIGN_IN_PATH = "/signin"


def sign_in_link(rec=None) -> str:
    """Round 719: "Sign in" linking to SIGN_IN_PATH with next= the saved version (or
    the estimate screen), never the admin key."""
    import urllib.parse
    nxt = PATH
    if isinstance(rec, dict) and rec.get("id"):
        nxt = f"{PATH}?open={urllib.parse.quote(str(rec['id']), safe='')}"
        if type(rec.get("version")) is int:   # review R719: never a bool
            nxt += f"&v={int(rec['version'])}"
    href = f"{SIGN_IN_PATH}?next={urllib.parse.quote(nxt, safe='')}"
    return f" <a class='le-signin' href='{esc(href)}' data-turbo='false'>Sign in</a>"


def approve_form(rec, csrf, ak="", can_approve=True, fid="") -> str:
    """Round 389: approve exactly this version (its id and number ride on the form).
    Round 411 (decisions Oct 18 2026): only a signed in team member with an email
    on the session may approve; the admin key alone sees a short note instead."""
    if not can_approve:
        return f"<p class='le-hint le-approve-signin'>{esc(APPROVE_NEEDS_SIGN_IN)}{sign_in_link(rec)}</p>"
    fid = f" id='{esc(fid)}'" if fid else ""   # round 780: the sticky bar's Approve submits this form
    return (f"<form method='post' action='{esc(PATH + '/approve' + _q(ak))}' data-turbo='false' class='le-approve'{fid}>"
            f"<input type='hidden' name='csrf' value='{esc(csrf)}'>"
            f"<input type='hidden' name='estimate_id' value='{esc(rec['id'])}'>"
            f"<input type='hidden' name='version' value='{int(rec['version'])}'>"
            f"<button class='btn' type='submit'>Approve version {int(rec['version'])}</button></form>")


def approval_section(rec, versions, csrf="", ak="", can_approve=True) -> str:
    """Round 389: this version's status and every version with its own status.
    Round 780: the one Approve form (or the sign in note) moved to the version
    header (`version_head`); this card is the record and draws no form."""
    st = _estimates.approval_state(rec)
    if st == _estimates.APPROVED:
        who = rec.get("approved_by") or "a team member"
        line = (f"Version {int(rec['version'])} was approved by {esc(who)} on {esc(nice_date(_saved_on(rec.get('approved_at'))))}. "
                "Changing it saves a new version, which starts pending; this one stays approved.")
        action = ""
    else:
        line = (f"Version {int(rec['version'])} is pending. A team member must approve it before it can be sent "
                "to an ad account. Anyone on the team may approve it, including the person who saved it.")
        action = ""
    items = []
    for v in versions or []:
        href = f"{PATH}?open={_url(v['id'])}&v={int(v['version'])}{_q(ak, '&')}"
        by = f", approved by {esc(v['approved_by'])}" if v.get("approved_by") else ""
        on = " class='on'" if v["version"] == rec["version"] else ""
        items.append(f"<li{on}><a href='{esc(href)}'>Version {int(v['version'])}</a> {approval_badge(v)}"
                     f"<small>saved {esc(nice_date(_saved_on(v.get('saved_at'))))}{by}</small></li>")
    vers = (f"<details{' open' if len(items) > 1 else ''}><summary>Versions ({len(items)})</summary>"
            f"<ul class='le-vers'>{''.join(items)}</ul></details>") if items else ""
    return ("<section class='card' aria-labelledby='le-appr'><h2 id='le-appr'>Approval "
            f"{approval_badge(rec)}</h2><p>{line}</p>{action}{vers}</section>")


def version_bar(rec, versions, ak="") -> str:
    """Round 624: a version picker at the top of an opened estimate, so a rep
    moves between versions without scrolling to the Approval card. Plain links
    (no script), the open version marked current; drawn only with two or more
    versions. The same ?open=<id>&v=<n> links the Approval card lists."""
    rows = [v for v in versions or [] if isinstance(v, dict) and v.get("version")]
    if len(rows) < 2:
        return ""
    links = []
    for v in rows:
        n = int(v["version"])
        st = _estimates.approval_state(v)
        lab = _estimates.APPROVAL_LABEL[st]
        if n == int(rec["version"]):
            links.append(f"<li><span class='on ap-{st}' aria-current='page'>Version {n}"
                         f"<small> {esc(lab.lower())}</small></span></li>")
        else:
            href = f"{PATH}?open={_url(rec['id'])}&v={n}{_q(ak, '&')}"   # review N624-2: always this estimate
            links.append(f"<li><a class='ap-{st}' href='{esc(href)}'>Version {n}"
                         f"<small> {esc(lab.lower())}</small></a></li>")
    return ("<nav class='le-vbar' aria-label='Versions of this estimate'>"
            f"<span class='le-vbar-h'>{len(rows)} versions</span><ul>{''.join(links)}</ul></nav>")


def version_head(rec, versions, ak="", send_ready=False, sent_above=False, csrf="", can_approve=False,
                 rerun="") -> str:
    """Round 775 (UI plan, the opened estimate): an opened version starts with
    its name, "Version n of m", its approval badge, who saved it and when, the
    version links, and its next step as the one filled button: a pending
    version jumps to its Approval card, an approved one to the send card. The
    Approval card stays the record and keeps the one Approve form.
    Review R775: "Send to Google Ads" only once the server's own approval
    check passed and this person may send (`send_ready`); otherwise the
    approved version's button reads "See push preview", and none is drawn
    when a send's answer is already shown above. "n of m" counts the
    versions there are (a deleted or unreadable one is not counted).
    Round 780: a pending version's next step is the page's one Approve form
    (id le-apf, which the sticky bar's button submits), or the sign in note
    without a signed in team member (`can_approve`, round 411). `rerun` is the
    Rerun for today line drawn under the version links."""
    rows = [v for v in versions or [] if isinstance(v, dict) and v.get("version")]
    n = int(rec["version"])
    nums = sorted({int(v["version"]) for v in rows} | {n})
    pos, total = nums.index(n) + 1, len(nums)
    name = (rec.get("summary") or {}).get("name") or "Saved estimate"
    by = f" by {esc(rec['saved_by'])}" if rec.get("saved_by") else ""
    if sent_above:
        act = ""
    elif _estimates.approval_state(rec) == _estimates.APPROVED:
        label = ("Draft a build for review" if builds_on_for(rec) else "Send to Google Ads") if send_ready \
            else "See push preview"   # round 849: the jump names what the send card will do
        act = "<a class='btn' href='#le-push'>" + label + "</a>"
    else:
        act = approve_form(rec, csrf, ak, can_approve, fid="le-apf")
    return ("<section class='card le-vhead' aria-labelledby='le-vh'><div class='le-actions'><div class='le-vh-t'>"
            f"<h2 id='le-vh'>{esc(name)}</h2><p class='le-hint'>Version {pos} of {total} {approval_badge(rec)} "
            f"saved {esc(nice_date(_saved_on(rec.get('saved_at'))))}{by}</p></div>{act}</div>{version_bar(rec, rows, ak)}{rerun}</section>")


class _ShowSaved(Exception):
    """Round 720: the opened version's own figures are shown; nothing is worked out again."""


def rerun_form(inputs, csrf, ak="", cls="btn") -> str:
    """Round 720 (decisions Nov 8 item 2.4): one button works the plans out again for
    today (the Get estimate route, with Keyword Planner's fresh read)."""
    return (f"<form method='post' action='{esc(PATH + _q(ak))}' data-turbo='false'>{_hidden(inputs, csrf)}"
            "<input type='hidden' name='retry' value='1'>"   # review R720: a fresh read, past a remembered failure
            f"<button class='{cls}' type='submit'>Rerun for today</button></form>")


def rerun_line(inputs, csrf, ak="") -> str:
    """Round 780: the Rerun card became one line of the version header, a secondary button."""
    return ("<div class='le-actions le-vhr'><p class='le-hint'>These are the figures saved with this version.</p>"
            + rerun_form(inputs, csrf, ak, "btn ghost") + "</div>")


def rerun_bar(inputs, csrf, ak="") -> str:
    """Round 720: the saved figures lead, with Rerun for today in its own card. Round 780:
    only where there is no version header to carry `rerun_line`."""
    return ("<section class='card le-rerun' aria-label='Saved figures'><div class='le-actions'>"
            "<p class='le-hint' style='margin:0'>These are the figures saved with this version.</p>"
            + rerun_form(inputs, csrf, ak) + "</div></section>")


def saved_package_view(rec):
    """Round 720: a copy of the version's saved package, or None when it has none
    or its forecast cannot be worked out (then the old path rebuilds it)."""
    pkg = rec.get("package") if isinstance(rec, dict) else None
    if not isinstance(pkg, dict) or not pkg.get("forecast_points") or not pkg.get("tiers"):
        return None
    # Review R720-1: a package saved before round 626 does not say where its points came
    # from, so it could show the sample's runs as its own; such a version is rebuilt.
    if "library_category" not in pkg or not (pkg.get("forecast_points_kind") or not pkg.get("library_category")
                                             or str(pkg.get("forecast_points_source") or "").startswith("Google")):
        return None
    return json.loads(json.dumps(pkg))


def print_ids(inputs, category) -> dict:
    """Round 863 (Codex C862-1): the category id and group ids build_package would give this
    form (the first chosen category, and every chosen one as an ad group when there are
    several, as push.merge_groups keeps them), without building it, so an unchanged opened
    version can be picked for print before any area or Google lookup."""
    cat = category if category is not None else sample()["category"]
    extras = [x for _i, x in (inputs.get("_extras") or [])] if category is not None else []
    out = {"id": cat.get("id")}
    if extras:
        out["groups"] = [{"id": c.get("id")} for c in [category] + extras]
    return {"category": out}


def saved_for_print(inputs, saved, pkg):
    """Round 862 (HANDOFF question 26 part 2, the owner's decision Nov 10 "build both"): the
    printable estimate of an opened version whose form nothing changed is that version's own
    saved package (its date, estimate number, area, points, volumes, keywords and ad copy), so the
    PDF is the approved version, never a rebuild with today's date and lookups. A copy, or None
    when the form changed (an unsaved ad group change included), the forecast source differs,
    the package cannot be shown (saved_package_view), or it is another category or grouping;
    then the print is rebuilt from the form as before."""
    if not isinstance(saved, dict) or not isinstance(pkg, dict) or inputs.get("ad_groups"):
        return None
    if not (same_form(inputs, saved) and same_source(inputs, saved)):
        return None
    view = saved_package_view({"package": saved})
    if view is None or not isinstance(view.get("estimate"), dict) or not isinstance(view.get("category"), dict):
        return None
    if str(view["category"].get("id")) != str((pkg.get("category") or {}).get("id")) or group_ids(view) != group_ids(pkg):
        return None
    for k in (ADGROUPS_EDITED_KEY, ADGROUPS_PROBLEMS_KEY):   # host only keys never print from a store
        view.pop(k, None)
    return view


def saved_results(rec, inputs, csrf, ak="", rerun_out=None):
    """Round 720 (decisions Nov 8 item 2.4): an opened version shows the figures saved
    with it (its own package: points, volumes, area, keywords), with Rerun for today
    above them. None when the package cannot be shown; the caller then rebuilds it.
    Round 780: given a list `rerun_out`, the Rerun line goes into it (for the version
    header) instead of its own card."""
    pkg = saved_package_view(rec)
    if pkg is None:
        return None
    try:
        if no_own_forecast(pkg):   # round 716: never plans from another category's runs
            head = no_plans_section(pkg, inputs, csrf, ak, reason=NO_PLANS_SAVED.format(
                sample=pkg.get("forecast_points_sample") or "the sample category"))
        else:
            plans = results_section(pkg, _forecast.plan(pkg), inputs, csrf, ak)
            if rerun_out is None:
                head = rerun_bar(inputs, csrf, ak) + plans
            else:
                head = plans
                rerun_out.append(rerun_line(inputs, csrf, ak))
        return (head + groups_section(pkg) + copy_section(pkg) + adgroups_section(pkg) + area_section(pkg)
                + figures_section(pkg, csrf, ak) + map_section(pkg, csrf, ak))
    except Exception:  # noqa: BLE001 - an old package that cannot be shown is rebuilt as before
        return None


OPENED_PLANS = ("The plans below are the figures saved with this version; Rerun for today works them "
                "out again with today's Google data. Save adds a new version.")


def opened_note(rec, result_html="") -> str:
    """The opened version's top note. Round 789 (decisions Nov 14 item 2): the sentence about
    the plans, Rerun for today and Save only when the result shows plans (PLANS_MARK); the
    saved date in the list's form ("Nov 8, 2026")."""
    day = nice_date(_saved_on(rec.get("saved_at")))   # review R788-2: no date, no "saved ."
    head = (f"Opened {(rec.get('summary') or {}).get('name') or 'the estimate'}, version {rec['version']}"
            + (f", saved {day}" if day else "") + (f" by {rec['saved_by']}" if rec.get("saved_by") else "") + ".")
    return head + (" " + OPENED_PLANS if PLANS_MARK in (result_html or "") else "")


# ------------------------------------------------------------------ routes

# Round 838 (decision Nov 15 D1, item 11 Round A part 1): a saved estimate belongs to a client of
# the signed in staff member's workspace. The client list is the host's, never the package's:
# `host._lms_clients(email)` when the host brings one (a list of {id, name, active}), else the
# app's own `_org_for_email` and `_org_clients`. Read only on demand (the clients route, a Save
# that names a client, a saved list row that has one), never on first paint.
CLIENTS_MAX = 20
CLIENT_NOT_YOURS = "That client is not one of your workspace's active clients, so the estimate was not saved."


def org_clients(host, email, active_only=True) -> list:
    """[{id, name}] of the staff member's workspace clients (active only by default), or []."""
    email = str(email or "").strip().lower()
    if not email:
        return []
    try:
        hook = getattr(host, "_lms_clients", None)
        if callable(hook):
            raw = [{"id": c.get("id"), "name": c.get("name"), "active": c.get("active")} for c in (hook(email) or [])
                   if isinstance(c, dict)]
        else:
            org = host._org_for_email(email)  # noqa: SLF001
            oid = str((org or {}).get("id") or "")
            raw = [{"id": c.get("client_slug"), "name": c.get("client_name"), "active": c.get("active")}
                   for c in (host._org_clients(oid) if oid else [])]  # noqa: SLF001
    except Exception:  # noqa: BLE001 - no list is never another workspace's list
        return []
    out = []
    for c in raw:
        cid = _estimates.client_id({"id": c.get("id")})
        if cid and (c.get("active") or not active_only):
            out.append({"id": cid, "name": " ".join(str(c.get("name") or cid).split())[:120]})
    return sorted(out, key=lambda c: (c["name"].lower(), c["id"]))


def client_gads(host, email, cid) -> dict:
    """Round 839: the estimate's client for the push: {"id", "name", "found", "ids"}. `found` is
    False (and ids empty) when the client is not in the signed in staff member's workspace, or the
    clients cannot be read; ids are the 10 digit Google Ads ids on its record (gads_customer_id,
    gads.customer_id). Inactive clients count: the estimate was saved while it was active.
    `host._lms_clients(email)` rows may carry gads_customer_id the same way."""
    email = str(email or "").strip().lower()
    out = {"id": cid, "name": cid or "an unknown client", "found": False, "ids": frozenset(),
           "signed_in": bool(email)}   # review R839-T3: the admin key alone names the real cause
    if not cid or not email:
        return out
    try:
        hook = getattr(host, "_lms_clients", None)
        if callable(hook):
            raw = [dict(c, client_slug=c.get("id"), client_name=c.get("name")) for c in (hook(email) or [])
                   if isinstance(c, dict)]
        else:
            org = host._org_for_email(email)  # noqa: SLF001
            oid = str((org or {}).get("id") or "")
            raw = [c for c in (host._org_clients(oid) if oid else []) if isinstance(c, dict)]  # noqa: SLF001
    except Exception:  # noqa: BLE001 - an unread list is never another workspace's account
        return out
    for c in raw:
        if _estimates.client_id({"id": c.get("client_slug")}) != cid:
            continue
        gads = c.get("gads") if isinstance(c.get("gads"), dict) else {}
        ids = {d for d in (_acct_digits(c.get("gads_customer_id")), _acct_digits(gads.get("customer_id"))) if d}
        name = " ".join(str(c.get("client_name") or cid).split())[:120] or cid
        return {"id": cid, "name": name, "found": True, "ids": frozenset(ids), "signed_in": True}
    return out


def estimate_client(rec):
    """Round 839: the client id on a saved version's package; "?" when a client is there but is
    not a client id (fail closed: no account matches), "" when the estimate has no client."""
    pkg = rec.get("package") if isinstance(rec, dict) else None
    est = pkg.get("estimate") if isinstance(pkg, dict) else None
    v = est.get("client") if isinstance(est, dict) else None
    if v in (None, "", {}):
        return ""
    return _estimates.client_id(v) or "?"


def clients_matching(clients, q) -> list:
    q = " ".join(str(q or "").lower().split())[:80]
    return [c for c in clients if not q or q in c["name"].lower() or q in c["id"]][:CLIENTS_MAX]


# Round 838: the Save form's client field. Without script a plain client id; with it, the
# datalist fills from the clients route on focus (one read, on demand).
CLIENT_JS = ("<script>(function(){var i=document.getElementById('le-cli'),d=document.getElementById('le-cll');"
             "if(!i||!d||!window.fetch)return;var last=null,n=0,t=0;"
             "function load(){var q=i.value.trim().slice(0,80);if(q===last)return;last=q;var my=++n;"
             "fetch(i.dataset.u+(i.dataset.u.indexOf('?')<0?'?':'&')+'q='+encodeURIComponent(q),{credentials:'same-origin'})"
             ".then(function(r){return r.json()}).then(function(j){if(my!==n)return;d.textContent='';"
             "(j.clients||[]).forEach(function(c){var o=document.createElement('option');o.value=c.id;o.label=c.name;"
             "o.textContent=c.name;d.appendChild(o)})}).catch(function(){})}"
             "i.addEventListener('focus',load);i.addEventListener('input',function(){clearTimeout(t);t=setTimeout(load,200)})})();</script>")


def client_field(inputs, ak="") -> str:
    v = _estimates.client_id({"id": inputs.get("_client")}) if isinstance(inputs, dict) else ""
    # Round 868: a text box drawn like the screen's other boxes (it had no type, so no style), with
    # its label beside it; the sheet lays out the row (see UI_CSS, .le-cli).
    return ("<label class='le-cli'>Client"
            f"<input type='text' id='le-cli' name='client' list='le-cll' value='{esc(v)}' maxlength='64' autocomplete='off' "
            f"data-u='{esc(PATH + '/clients' + _q(ak))}'></label><datalist id='le-cll'></datalist>"
            + CLIENT_JS)


def register(host):
    app = host.app
    global VOLUME_FETCH
    if VOLUME_FETCH is None and all(hasattr(host, n) for n in ("_agency_gads_doc", "_google_access", "_get_secret")):
        try:
            import lms_google as _lms_google
        except ImportError:
            from portal import lms_google as _lms_google
        VOLUME_FETCH = _lms_google.volume_fetch(host, timeout=VOLUME_TIMEOUT)   # round 608: read only
    global FORECAST_FETCH
    if FORECAST_FETCH is None and all(hasattr(host, n) for n in ("_agency_gads_doc", "_google_access", "_get_secret")):
        try:
            import lms_google as _lms_google
        except ImportError:
            from portal import lms_google as _lms_google
        FORECAST_FETCH = _lms_google.forecast_fetch(host, timeout=VOLUME_TIMEOUT)   # round 609: read only
    global SEND_READS
    if SEND_READS is None and all(hasattr(host, n) for n in ("_agency_gads_doc", "_google_access", "_get_secret")):
        try:
            import lms_google as _lms_google
        except ImportError:
            from portal import lms_google as _lms_google
        SEND_READS = _lms_google.account_reads(host)   # round 612: read only
    global SEND_WRITE, SEND_READBACK
    if SEND_WRITE is None and all(hasattr(host, n) for n in ("_agency_gads_doc", "_google_access", "_get_secret")):
        try:
            import lms_google_send as _lms_write
        except ImportError:
            from portal import lms_google_send as _lms_write
        SEND_WRITE = _lms_write.writer(host)               # round 615: the one write, behind the popup
        SEND_READBACK = _lms_write.readback_reader(host)   # round 615: read only
    global WRITE_SWITCH, WRITE_SWITCH_NAME, WRITE_LOG
    # Round 701 (decisions Nov 6 item 4): the host's master switch and write log, when it has them.
    if WRITE_SWITCH is None and callable(getattr(host, "_lms_write_switch", None)):
        WRITE_SWITCH = host._lms_write_switch   # noqa: SLF001
        WRITE_SWITCH_NAME = str(getattr(host, "LMS_WRITE_SWITCH_NAME", "") or WRITE_SWITCH_NAME)
    if WRITE_LOG is None and callable(getattr(host, "_lms_write_log", None)):
        WRITE_LOG = host._lms_write_log   # noqa: SLF001
    global RESULTS_READ
    if RESULTS_READ is None and all(hasattr(host, n) for n in ("_agency_gads_doc", "_google_access", "_get_secret")):
        try:
            import lms_google as _lms_google
        except ImportError:
            from portal import lms_google as _lms_google
        RESULTS_READ = _lms_google.results_read(host)   # round 618: read only
    global TIME_ZONE_READ
    if TIME_ZONE_READ is None and all(hasattr(host, n) for n in ("_agency_gads_doc", "_google_access", "_get_secret")):
        try:
            import lms_google as _lms_google
        except ImportError:
            from portal import lms_google as _lms_google
        TIME_ZONE_READ = _lms_google.time_zone_read(host)   # round 619: read only
    global KEPT_HOST
    KEPT_HOST = host   # round 895: its _lms_kept_read and _lms_kept_write, asked per call (optional)
    global URL_FETCH
    if URL_FETCH is None:
        URL_FETCH = lambda url: fetch_page(url)   # noqa: E731 - round 616; a lookup, so a test patch of fetch_page reaches it
    try:
        import lms_send as _lms_send
    except ImportError:
        from portal import lms_send as _lms_send
    from flask import request, abort, make_response, redirect

    def gate():
        host.require_admin()
        if not enabled():
            abort(404)

    global BUILD_SWITCH, BUILD_SWITCH_WHO
    BUILD_SWITCH = lambda: build_route_strict(host, team_email())   # noqa: E731 - round 849; 985: strict
    # Round 985: the display cache's key, the email and the host's switch reader itself, so a reader that
    # changes (a new app, a patched hook) never shares a kept answer with the old one.
    BUILD_SWITCH_WHO = lambda: (team_email(), getattr(host, "_lms_build_route_on", None))   # noqa: E731

    def team_email():
        """Round 411 (decisions Oct 18 2026): the signed in agency team member's
        email (the same SEPT_ADMIN_EMAILS list require_admin reads), or "" when
        the page was opened with the admin key alone or by any other sign in."""
        who = str(host._sess_email() or "").strip().lower()  # noqa: SLF001
        return who if who and who in (getattr(host, "ADMIN_EMAILS", None) or ()) else ""

    def context(inputs, q="", g=""):
        lib, lib_msg = load_library(app.logger)
        hits = {}
        if lib is not None and (q or g):
            total, items = lib.find(q[:MAX_QUERY], g, limit=PICK_LIMIT)
            hits = {"total": total, "items": items}
        note = ""
        chosen_lib = None
        try:
            chosen_lib = find_category(lib, inputs["cat"])
        except KeyError:
            # Review R631-2: when the first pick has left the library, the next one
            # still in it leads, and the rest stay chosen.
            rest = chosen_ids(inputs)[1:]
            inputs["cat"], inputs["more"] = SAMPLE_ID, ""
            for k, i in enumerate(rest):
                try:
                    chosen_lib = find_category(lib, i)
                except KeyError:
                    continue
                if chosen_lib is not None:
                    inputs["cat"], inputs["more"] = i, ",".join(rest[k + 1:])
                    break
            note = ("The first chosen category is no longer in the library and was left out." if chosen_lib is not None
                    else "That category is not in the library. The sample category is used instead.")
        chosen = chosen_lib or sample()["category"]
        extras, gone = [], 0
        for i in chosen_ids(inputs)[1:]:
            try:
                x = find_category(lib, i)
            except KeyError:
                x = None
            if x is None:
                gone += 1
            else:
                extras.append((i, x))
        inputs["more"] = ",".join(i for i, _x in extras)
        inputs["_extras"] = extras   # round 631: never saved or posted (not a form key)
        if gone:
            note = " ".join(x for x in (note, f"{gone} chosen {'category is' if gone == 1 else 'categories are'} "
                                        "no longer in the library and left out.") if x)
        return lib, lib_msg, hits, chosen, chosen_lib, note

    def accounts_now():
        """Round 374: the stored account list, read per request from the host's
        stored document (host._agency_gads_doc when the host has it). Never a
        Google call: the list is refreshed only on the Google Ads accounts page."""
        return stored_accounts(getattr(host, "_agency_gads_doc", None), app.logger)

    def accounts_for(rec):
        """Round 839: the stored list for an approved version's push, narrowed to the
        version's client when it has one (one client read, only then)."""
        accts = accounts_now()
        cid = estimate_client(rec)
        if not cid or accts is None:
            return accts
        c = client_gads(host, team_email(), "" if cid == "?" else cid)
        if cid == "?":
            c = dict(c, name="an unknown client")
        return with_client(accts, c)

    def opened_results(rec, store, inputs, chosen_lib, cities, csrf, ak, hide_send=False):
        """The version's saved figures (round 720; rebuilt from its inputs only when the
        package cannot be shown), its approval, and the push panel: the preview only for
        an approved version, read fresh from the store."""
        note = ""
        rerun_out = []   # round 780: Rerun for today rides in the version header
        saved_html = saved_results(rec, inputs, csrf, ak, rerun_out)   # round 720: the figures as saved
        rerun = "".join(rerun_out) if saved_html is not None else ""
        try:
            if saved_html is not None:
                raise _ShowSaved
            saved_geo = (rec.get("package") or {}).get("geo") if isinstance(rec.get("package"), dict) else None
            pkg = build_package(inputs, chosen_lib, cities, saved_geo=saved_geo)
            saved_vols = (rec.get("package") or {}).get("keyword_volumes") if isinstance(rec.get("package"), dict) else None
            if isinstance(saved_vols, dict) and saved_vols and not pkg.get("keyword_volumes") \
                    and group_ids(rec.get("package")) == group_ids(pkg):   # review R632-2
                pkg["keyword_volumes"] = saved_vols   # round 608: opening never calls Google
                if isinstance(rec["package"].get("keyword_volumes_area"), str):   # review B992-2: the county stays named
                    pkg["keyword_volumes_area"] = rec["package"]["keyword_volumes_area"][:200]
            elif saved_vols == {} and (rec.get("package") or {}).get("keyword_volumes_empty") is True \
                    and not pkg.get("keyword_volumes") and group_ids(rec.get("package")) == group_ids(pkg):
                pkg["keyword_volumes_empty"] = True   # round 992: read, with nothing in it
            reuse_saved_forecast(pkg, rec.get("package"))   # round 609: nor for the forecast
            carry_saved_adgroups(pkg, rec.get("package"))   # round 836 (Codex C824-1): nor the saved ad groups
            if no_own_forecast(pkg):   # round 716: a version saved on the sample's runs shows no plans
                plans = no_plans_section(pkg, inputs, csrf, ak, reason=NO_PLANS_SAVED.format(
                    sample=pkg.get("forecast_points_sample") or "the sample category"))
            else:
                plans = results_section(pkg, _forecast.plan(pkg), inputs, csrf, ak)
            html_ = (plans + groups_section(pkg) + copy_section(pkg) + adgroups_section(pkg) + area_section(pkg)
                     + figures_section(pkg, csrf, ak) + map_section(pkg, csrf, ak))   # rounds 649, 652
        except _ShowSaved:
            html_ = saved_html
        except (ValueError, ArithmeticError) as exc:
            html_, note = "", "The estimate could not be made: " + problem(exc)
        if html_:
            html_ += calibration_section(inputs.get("cat"), rec.get("id") or "", ak)   # round 830: loaded once idle
        try:
            versions = store.versions(rec["id"])
        except Exception as exc:  # noqa: BLE001 - the list of versions is a convenience
            app.logger.warning("lms versions failed: %s", type(exc).__name__)
            versions = []
        can_approve = bool(team_email())   # round 411: the admin key alone cannot approve
        html_ += approval_section(rec, versions)   # round 780: the record; the form is in the header
        head = dict(csrf=csrf, can_approve=can_approve, rerun=rerun)
        try:
            approved = _push.approved_record(store, rec["id"], rec["version"])
        except _push.NotApproved as exc:
            return (version_head(rec, versions, ak, **head) + html_
                    + push_locked(str(exc))), note, False
        except Exception as exc:  # noqa: BLE001 - a failed read is never treated as approved
            app.logger.warning("lms approval read failed: %s", type(exc).__name__)
            return (version_head(rec, versions, ak, **head) + html_
                    + push_locked("The approval could not be read, so the push preview stays closed. Try again.")), note, False
        # Rounds 624, 775: the version and its next step lead, settled after the approval check.
        html_ = version_head(rec, versions, ak, send_ready=can_approve, sent_above=hide_send, **head) + html_
        try:
            html_ += sent_section(store.sent_records(rec["id"], rec["version"]), rec, csrf=csrf, ak=ak)
        except Exception as exc:  # noqa: BLE001 - round 617: a store without sent records, or a failed read
            app.logger.warning("lms sent records failed: %s", type(exc).__name__)
            html_ += sent_section([], rec, SENT_UNREAD if hasattr(store, "sent_records") else "")
        newer = [v for v in versions if v["version"] > rec["version"]]
        if newer:
            note = " ".join(x for x in (note, f"A newer version ({int(newer[-1]['version'])}) exists and is "
                                        f"{_estimates.APPROVAL_LABEL[_estimates.approval_state(newer[-1])].lower()}; "
                                        f"this preview is for version {int(rec['version'])}.") if x)
        return html_ + push_section(approved, inputs, csrf, ak, accounts_for(approved), can_send=can_approve,
                                    hide_send=hide_send), note, True

    def saved_geo_of(inputs):
        """Round 866: a function giving the posted opened version's saved area (None when
        there is none), so build_package reads the store only when question 24's check needs it.
        Review note: only a library category version counts, so the id of a sample estimate
        (which always holds the sample's area) posted with a library category unlocks nothing."""
        def held():
            pkg = saved_package(inputs) or {}
            geo = pkg.get("geo") if pkg.get("library_category") is True else None
            inputs["_holds_sample"] = holds_sample_area(geo)   # round 867: the page offers the area back
            return geo
        return held

    def saved_package(inputs):
        """Review R609-4: the saved version's package for a posted estimate id, or
        None; a failed read only means today's forecast. Round 724 (review R720-3):
        the version the opened page came from when the form names it, else the newest."""
        if not inputs.get("estimate_id"):
            return None
        v = int(inputs["estimate_v"]) if re.fullmatch(r"[1-9][0-9]{0,5}", str(inputs.get("estimate_v") or "")) else None
        # Round 869 (round 866's review note): one store read a request. Get estimate, Save and
        # Print each asked for the posted version twice (question 24's check, then the ad groups,
        # the saved forecast or the print); the answer, a failed read included, is kept on this
        # request's inputs under the id and version it was read for. Callers only read it.
        key = (str(inputs["estimate_id"]), v)
        memo = inputs.get("_saved_read")
        if isinstance(memo, tuple) and len(memo) == 2 and memo[0] == key:
            return memo[1]
        try:
            rec = estimate_store(host).get(inputs["estimate_id"], v)
        except Exception:  # noqa: BLE001 - a convenience, never an error
            rec = None
        out = rec.get("package") if isinstance(rec, dict) and isinstance(rec.get("package"), dict) else None
        inputs["_saved_read"] = (key, out)
        return out

    def sheet():
        """Round 809: nothing when the host's page assets link the static sheet in the head
        (the portal's _page_assets, with ?v=ASSET_VERSION), the inline sheet otherwise."""
        assets = getattr(host, "_page_assets", None)
        try:
            linked = callable(assets) and SHEET_FILE in assets(request.path, "")[0]
        except Exception:  # noqa: BLE001 - a host without the hook still gets a styled page
            linked = False
        return "" if linked else CSS

    def respond(body, csrf, status=200):
        resp = make_response(host._page("Search estimate", sheet() + body, title="Search estimate"), status)  # noqa: SLF001
        return host._with_csrf(resp, csrf)  # noqa: SLF001

    def printed(pkg):
        """Round 862: a saved package's printable page, or an exception (then the print is rebuilt).
        A package the print refuses is rebuilt too, so its plain reason comes from today's form."""
        if print_blocked(pkg):
            raise ValueError("refused")
        pkg, _es_note = spanish_build(pkg, app.logger)   # round 792: the Spanish set it was saved with
        print_figures(pkg)   # cached only (round 684)
        print_map(pkg)
        text, _f = _render.build(pkg)
        resp = make_response(text, 200)
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get(PATH)
    def lms_estimate_page():
        gate()
        # Round 987: no Spanish parse here any more; the page asks SPANISH_WARM_PATH once idle.
        csrf = host._csrf_value()  # noqa: SLF001
        q = str(request.args.get("q") or "").strip()[:MAX_QUERY]
        g = str(request.args.get("g") or "").strip()[:MAX_GROUP]
        inputs = default_inputs()
        cat = str(request.args.get("cat") or "").strip()[:80]
        pick_note = ""
        have = parse_ids(request.args.get("have"))
        if cat and have and cat != SAMPLE_ID:
            # Round 631: a pick with categories already chosen adds to them (first one stays first).
            ids = have[:MAX_CATS]
            if cat not in ids:
                if len(ids) >= MAX_CATS:   # review R631-7: only a new pick past the cap gets the note
                    pick_note = f"At most {MAX_CATS} categories in one estimate. Remove one to add another."
                else:
                    ids.append(cat)
            inputs["cat"], inputs["more"] = ids[0], ",".join(ids[1:])
        elif cat:
            inputs["cat"] = cat
        url = str(request.args.get("url") or "").strip()
        if url and len(url) <= MAX_URL:
            inputs["url"] = url   # round 321: a suggestion link keeps the website it came from
        elif cat and cat != SAMPLE_ID:
            inputs["url"] = ""    # round 606: a picked category needs no website; never the sample's
        ak = host._ak()  # noqa: SLF001
        opened, result_html, open_error, status = "", "", "", 200
        open_id = str(request.args.get("open") or "").strip()[:40]
        rec, store = None, None
        if open_id:
            version = str(request.args.get("v") or "").strip()
            try:
                v = int(version) if re.fullmatch(r"[1-9][0-9]{0,5}", version) else None
                if version and v is None:
                    raise _estimates.EstimateError("that estimate has no such version")
                store = estimate_store(host)
                rec = store.get(open_id, v)
                pkg_saved = rec.get("package") if isinstance(rec.get("package"), dict) else {}
                if not isinstance(pkg_saved.get("host_form"), dict):
                    open_error, status = "The saved estimate could not be opened: it was saved without its form.", 400
                    rec = None
                else:
                    inputs = inputs_from_saved(pkg_saved["host_form"], pkg_saved)
                    inputs["estimate_id"] = rec["id"]
                    inputs["estimate_v"] = str(int(rec["version"]))   # round 724: print and save compare with this version
                    inputs["_client"] = _estimates.client_id((pkg_saved.get("estimate") or {}).get("client"))   # round 838
                    opened = opened_note(rec)   # round 789: worked out again under the result below
            except _estimates.EstimateError as exc:
                rec, open_error, status = None, "The saved estimate could not be opened: " + str(exc) + ".", 404
            except Exception as exc:  # noqa: BLE001 - review R328-S1: logged, never a raw message or a traceback
                app.logger.warning("lms open failed: %s", type(exc).__name__)
                rec, open_error, status = None, "The saved estimate could not be opened.", 400
        again = request.args.get("again") == "1"   # round 1046: sent back here from a GET of a push page
        approved_now = (request.args.get("approved") == "1" and rec is not None
                        and _estimates.approval_state(rec) == _estimates.APPROVED)
        lib, lib_msg, hits, chosen, chosen_lib, note = context(inputs, q, g)
        cities, geo_msg = load_cities(app.logger)
        if not opened and rec is None and inputs.get("cat") != SAMPLE_ID:
            fresh_area(inputs, cities)   # round 722: never the sample's Downtown LA
        inside = " ".join(x for x in (note, pick_note) if x)   # round 765: about step 1, so it opens the folded steps
        if opened:
            result_html, note2, _pushed = opened_results(rec, store, inputs, chosen_lib, cities, csrf, ak)
            note = " ".join(x for x in (note, note2) if x)
            opened = opened_note(rec, result_html)   # round 789: the plans sentence only over plans
            if approved_now:
                opened = f"Approved version {int(rec['version'])}. " + opened
            if again:
                ok = _estimates.approval_state(rec) == _estimates.APPROVED
                opened = " ".join(x for x in (PUSH_REOPENED, PUSH_REOPENED_PREVIEW if ok else "", opened) if x)
        elif again and not open_error:
            opened = PUSH_REOPEN
        return respond(page_body(cities=cities, geo_msg=geo_msg, lib=lib, lib_msg=lib_msg, q=q, hits=hits, chosen=chosen, inputs=inputs,
                                 csrf=csrf, error=" ".join(x for x in (open_error, note, pick_note) if x), ak=ak,
                                 result_html=result_html, opened=opened, g=g, inside=inside)
                       + spanish_warm_tag(ak), csrf, status)   # round 987: the Spanish parse once idle

    @app.get(SPANISH_WARM_PATH)
    def lms_estimate_warm_spanish():
        """Round 987: parse the Spanish files on this worker, inside this request, for the
        screen's idle script. 204, no body, never cached. Same gate as the screen."""
        gate()
        warm_spanish_now(app.logger)
        resp = make_response("", 204)
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.get(PATH + "/clients")
    def lms_estimate_clients():
        """Round 838: the signed in staff member's active workspace clients matching ?q=, at most
        CLIENTS_MAX, as {"clients": [{id, name}]}. Read only when the Save form's field asks."""
        gate()
        rows = clients_matching(org_clients(host, team_email()), request.args.get("q"))
        resp = make_response(json.dumps({"clients": rows}), 200)
        resp.headers["Content-Type"] = "application/json"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get(PATH + "/categories")
    def lms_estimate_categories():
        """Round 606: the picker's search as JSON (at most PICK_LIMIT small rows:
        id, name, path, group, counts, ready). Same gate as the screen; a GET
        that reads only the library, never a fetch or a write."""
        gate()
        q = str(request.args.get("q") or "").strip()[:MAX_QUERY]
        g = str(request.args.get("g") or "").strip()[:MAX_GROUP]
        lib, _msg = load_library(app.logger)
        resp = make_response(json.dumps(search_json(lib, q, g), separators=(",", ":")))
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        resp.headers["Cache-Control"] = "private, no-cache"   # review R606-3: a new export shows at once
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.get(PATH + "/calibration")
    def lms_estimate_calibration():
        """Round 830: how past estimates in a category did, from the comparisons kept on
        other estimates (read only, bounded and cached; see calibration_rows). JSON for
        the card's script, a small page without script. Same gate as the screen; it
        reads the estimate store only, never Google, and never changes a forecast."""
        gate()
        cat = str(request.args.get("cat") or "").strip()[:20]
        eid = str(request.args.get("not") or "").strip()[:40]
        try:
            d = calibration_json(estimate_store(host), cat, eid, app.logger)
        except Exception as exc:  # noqa: BLE001 - review: a store that cannot even be made is a quiet line too
            app.logger.warning("lms calibration failed: %s", type(exc).__name__)
            d = {"title": _actuals.CALIBRATION_TITLE, "lines": [], "note": _actuals.CALIBRATION_NOTE,
                 "error": CALIBRATION_UNREAD}
        if "application/json" in str(request.headers.get("Accept") or ""):
            resp = make_response(json.dumps(d, separators=(",", ":")))
            resp.headers["Content-Type"] = "application/json; charset=utf-8"
        else:
            lines = d.get("lines") or []
            body = ("".join(f"<p>{esc(x)}</p>" for x in lines) + f"<p class='hint'>{esc(d['note'])}</p>" if lines
                    else f"<p>{esc(d.get('error') or CALIBRATION_NONE)}</p>")
            resp = make_response("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                                 "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                                 f"<title>{esc(d['title'])}</title>"
                                 "<style>body{font-family:system-ui,sans-serif;margin:24px;max-width:640px}.hint{color:#555}</style>"
                                 f"</head><body><h1>{esc(d['title'])}</h1>{body}"
                                 f"<p><a href='{esc(PATH + _q(host._ak()))}'>Back to the estimate</a></p></body></html>")  # noqa: SLF001
            resp.headers["Content-Type"] = "text/html; charset=utf-8"
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.get(PATH + "/places")
    def lms_estimate_places():
        """Round 644: the area's place search as JSON (at most PLACES_LIMIT rows:
        id, label, type). Same gate as the screen; a GET that reads only the
        places file, never a fetch or a write."""
        gate()
        q = str(request.args.get("q") or "").strip()[:_places.MAX_QUERY]
        resp = make_response(json.dumps(places_json(q), separators=(",", ":")))
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        resp.headers["Cache-Control"] = "private, no-cache"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.post(PATH + "/figures")
    def lms_estimate_figures():
        """Round 649: the area's Census figures. JSON for the page's script, a small
        page without script. Same gate and form check as the screen; it reads
        the public Census data service only, never Google, a saved estimate or a send."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        d = figures_json(request.form.get("zips"), request.form.get("places"))
        if "application/json" in str(request.headers.get("Accept") or ""):
            resp = make_response(json.dumps(d, separators=(",", ":")))
            resp.headers["Content-Type"] = "application/json; charset=utf-8"
        else:
            body = ("".join(f"<dt>{esc(a)}</dt><dd>{esc(b)}</dd>" for a, b in d.get("items") or [])
                    if d.get("items") or d.get("places") else f"<p>{esc(d.get('error', ''))}</p>")
            # Round 701: each place line on its own row, never added to the ZIP total.
            body += "".join(f"<dt>{esc(p['label'])}</dt><dd>"
                            + (esc(" · ".join(f"{a} {b}" for a, b in p["items"])) if p["items"] else esc(p["note"])) + "</dd>"
                            for p in d.get("places") or [])
            notes = "".join(f"<p class='le-hint'>{esc(n)}</p>" for n in d.get("notices") or [])
            resp = make_response("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                                 "<meta name='viewport' content='width=device-width,initial-scale=1'><title>Area figures</title>"
                                 "<style>body{font-family:system-ui,sans-serif;margin:24px;max-width:640px}dt{color:#555}"
                                 "dd{margin:0 0 10px;font-size:1.25rem;font-weight:600}</style></head><body><h1>Area figures</h1>"
                                 f"<dl>{body}</dl>{notes}<p>{esc(d.get('source', ''))}</p>"
                                 f"<p><a href='{esc(PATH + _q(host._ak()))}'>Back to the estimate</a></p></body></html>")  # noqa: SLF001
            resp.headers["Content-Type"] = "text/html; charset=utf-8"
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.post(PATH + "/map")
    def lms_estimate_map():
        """Round 652: the area's ZIP boundary map. JSON (plain numbers) for the page's
        script, a small page with the SVG without script. Same gate and form check
        as the screen; it reads the public Census boundary service only, never
        Google, a saved estimate or a send."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        d = map_json(request.form.get("zips"), request.form.get("circle"), _map_width(request.form.get("width")),
                     places_text=request.form.get("places"))
        if "application/json" in str(request.headers.get("Accept") or ""):
            resp = make_response(json.dumps(d, separators=(",", ":")))
            resp.headers["Content-Type"] = "application/json; charset=utf-8"
        else:
            try:
                body = _zipmap.svg(d["drawing"], label=d["label"]) if d.get("drawing") else f"<p>{esc(d.get('error', ''))}</p>"
            except _zipmap.MapError:
                body = f"<p>{esc(MAP_DOWN)}</p>"
            notes = "".join(f"<p>{esc(n)}</p>" for n in d.get("notices") or [])
            resp = make_response("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                                 "<meta name='viewport' content='width=device-width,initial-scale=1'><title>Area map</title>"
                                 "<style>body{font-family:system-ui,sans-serif;margin:24px;max-width:760px}"
                                 "svg{display:block;width:100%;height:auto}</style></head><body><h1>Area map</h1>"
                                 f"{body}{notes}" + (f"<p>{esc(d['source'])}</p>" if d.get("source") else "") +   # review R652-8
                                 f"<p><a href='{esc(PATH + _q(host._ak()))}'>Back to the estimate</a></p></body></html>")  # noqa: SLF001
            resp.headers["Content-Type"] = "text/html; charset=utf-8"
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.post(PATH)
    def lms_estimate_run():
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        csrf = host._csrf_value()  # noqa: SLF001
        inputs = read_form(request.form)
        lib, lib_msg, hits, chosen, chosen_lib, note = context(inputs)
        cities, geo_msg = load_cities(app.logger)
        error, result_html, status = note, "", 200
        errors = {}
        ak = host._ak()  # noqa: SLF001
        vol_note = ""
        retry = str(request.form.get("retry") or "") == "1"   # round 716: the retry button asks Google again now
        inputs["_fresh"] = True   # round 721: Print and Save under this result use today's read
        try:
            pkg = build_package(inputs, chosen_lib, cities, held_geo=saved_geo_of(inputs))   # round 866
            if inputs.get("estimate_id"):   # round 836 (Codex C824-1): Rerun for today keeps the saved ad groups
                carry_saved_adgroups(pkg, saved_package(inputs))
            why = []   # round 788: the failed reads' short reasons, for this staff page only
            vol_note = fill_google(pkg, inputs, chosen_lib, log=app.logger, retry=retry, why=why)   # rounds 608, 609: only when the rep asks
            # Round 992 (decisions Nov 29 item 5): the reason shows whenever a read left one (an answer with
            # no searches is not a failure, so before it had no note to sit under), and the even share line.
            said = " ".join(x for x in (staff_reason(why) if (vol_note or why) else "",
                                        STAFF_EVEN if (pkg.get("forecast_split") or {}).get("even") else "") if x)
            if no_own_forecast(pkg):   # round 716: never plans from another category's runs
                plans = no_plans_section(pkg, inputs, csrf, ak, reason=" ".join(x for x in (vol_note, said) if x))
                vol_note = ""
            else:
                plans = results_section(pkg, _forecast.plan(pkg), inputs, csrf, ak)
                vol_note = " ".join(x for x in (forecast_note(vol_note, pkg), said) if x)
            # Round 390: typed inputs are never pushed; only an approved saved version is.
            result_html = (plans + groups_section(pkg) + copy_section(pkg) + adgroups_section(pkg) + area_section(pkg)
                           + figures_section(pkg, csrf, ak)   # round 649
                           + map_section(pkg, csrf, ak)   # round 652
                           + calibration_section(inputs.get("cat"), inputs.get("estimate_id") or "", ak)   # round 830
                           + push_locked(EDITED_PUSH if inputs.get("estimate_id") else UNSAVED_PUSH))
        except (ValueError, ArithmeticError) as exc:   # R319-T1: an overflow is a message too, never a 500
            error, status = "The estimate could not be made: " + problem(exc), 400
            errors = field_errors(exc, inputs)   # UI round 2: the same sentence under its field
        return respond(page_body(cities=cities, geo_msg=geo_msg, lib=lib, lib_msg=lib_msg, q="", hits=hits, chosen=chosen, inputs=inputs,
                                 csrf=csrf, error=error, result_html=result_html, ak=ak, errors=errors, inside=note,
                                 opened=vol_note if result_html else ""), csrf, status)

    @app.post(PATH + "/print")
    def lms_estimate_print():
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        csrf = host._csrf_value()  # noqa: SLF001
        inputs = read_form(request.form)
        lib, lib_msg, hits, chosen, chosen_lib, note = context(inputs)
        cities, geo_msg = load_cities(app.logger)
        try:
            saved = None if request.form.get("fresh") == "1" else saved_package(inputs)   # round 721
            # Round 862: an unchanged opened version prints itself. Round 863 (Codex C862-1): it is
            # picked before the package is rebuilt, so no area lookup (a city since gone from the
            # city file, a ZIP service that is down) can stop the approved version from printing.
            # A posted ad group field is read by build_package first (it may hold no real change),
            # so only then is the saved version picked after the build, as in round 862.
            early = not inputs.get("ad_groups")
            kept = saved_for_print(inputs, saved, print_ids(inputs, chosen_lib)) if early else None
            if kept is not None:
                try:
                    return printed(kept)
                except (ValueError, ArithmeticError, KeyError, TypeError, AttributeError, IndexError) as exc:   # review note: an odd package is rebuilt
                    app.logger.warning("lms print of the saved package failed: %s", type(exc).__name__)
            pkg = build_package(inputs, chosen_lib, cities, held_geo=saved_geo_of(inputs))   # round 866
            kept = saved_for_print(inputs, saved, pkg) if not early else None
            if kept is not None:
                try:
                    return printed(kept)
                except (ValueError, ArithmeticError, KeyError, TypeError, AttributeError, IndexError) as exc:
                    app.logger.warning("lms print of the saved package failed: %s", type(exc).__name__)
            fill_google(pkg, inputs, chosen_lib, log=app.logger, saved=saved)
            blocked = print_blocked(pkg)
            if blocked:   # round 626: refused with its plain reason, never printed on another category's runs
                return respond(page_body(cities=cities, geo_msg=geo_msg, lib=lib, lib_msg=lib_msg, q="", hits=hits, chosen=chosen,
                                         inputs=inputs, csrf=csrf, error=blocked, ak=host._ak()), csrf, 409)  # noqa: SLF001
            pkg, _es_note = spanish_build(pkg, app.logger)   # round 792: print the Spanish set when there is one
            print_figures(pkg)   # round 650: the area's Census figures in print (round 684: cached only)
            print_map(pkg)   # round 654: the area's ZIP map in print (round 684: cached only)
            text, _f = _render.build(pkg)
        except (ValueError, ArithmeticError) as exc:
            return respond(page_body(cities=cities, geo_msg=geo_msg, lib=lib, lib_msg=lib_msg, q="", hits=hits, chosen=chosen, inputs=inputs,
                                     csrf=csrf, error="The print view could not be made: " + problem(exc),
                                     ak=host._ak()), csrf, 400)  # noqa: SLF001
        resp = make_response(text, 200)
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post(PATH + "/suggest")
    def lms_estimate_suggest():
        """Round 321 (mission step 2b): the website suggests library categories."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        csrf = host._csrf_value()  # noqa: SLF001
        ak = host._ak()  # noqa: SLF001
        inputs = default_inputs()
        inputs["url"] = str(request.form.get("url") or "").strip()[:MAX_URL + 1]
        lib, lib_msg, hits, chosen, _c, note = context(inputs)
        cities, geo_msg = load_cities(app.logger)
        error, sugs, status = "", None, 200
        if lib is None:
            error, status = "There is no category library to match against yet.", 400
        else:
            try:
                url = clean_url(inputs["url"])
            except ValueError as exc:
                url, error, status = None, str(exc), 400
            if url is not None:
                try:
                    page = _match.extract(fetch_page(url))
                    sugs = _match.suggest(lib, page, url=url)
                except _match.FetchError as exc:
                    error, status = "The website could not be read: " + str(exc), 400
                except Exception as exc:  # noqa: BLE001 - review R321: logged, never a raw message or a 500
                    app.logger.exception("lms suggest failed: %s", type(exc).__name__)
                    error, status = "The website could not be read.", 400
        return respond(page_body(cities=cities, geo_msg=geo_msg, lib=lib, lib_msg=lib_msg, q="", hits=hits, chosen=chosen, inputs=inputs,
                                 csrf=csrf, error=error, ak=ak, sugs=sugs), csrf, status)

    @app.post(PATH + "/save")
    def lms_estimate_save():
        """Round 328: save the estimate as typed; a new version when it was opened."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        csrf = host._csrf_value()  # noqa: SLF001
        ak = host._ak()  # noqa: SLF001
        inputs = read_form(request.form)
        lib, lib_msg, hits, chosen, chosen_lib, note = context(inputs)
        cities, geo_msg = load_cities(app.logger)
        error, rec = "", None
        try:
            pkg = build_package(inputs, chosen_lib, cities, held_geo=saved_geo_of(inputs))   # round 866
            prev_pkg = saved_package(inputs)   # review N820-6: one read for the forecast and the grouping
            with held_only() as held:   # round 993 (circles audit Nov 28, Ready 10): never a Google read on Save
                fill_google(pkg, inputs, chosen_lib, log=app.logger,
                            saved=None if request.form.get("fresh") == "1" else prev_pkg)   # rounds 608, 609, 721
            if held.missed:
                app.logger.info("lms save refused: answers not held")   # round 993, review N3: how often
                raise ValueError(SAVE_NOT_HELD)
            if no_own_forecast(pkg):   # round 716: never saved on another category's runs
                raise ValueError(NO_PLANS_SAVE)
            _forecast.plan(pkg)   # only an estimate that forecasts is saved
            pkg["host_form"] = form_of(inputs)
            sp = spanish_copy(pkg, app.logger)   # round 792: the Spanish set this version is saved with
            if sp["state"] == "shown" and not pkg.get("estimate_edits"):
                pkg[SPANISH_SEAL_KEY] = spanish_seal(sp.get("groups"))
            groups_kept = adgroups_to_save(pkg, prev_pkg)   # round 820: a grouping a person made is saved too
            pkg.pop(ADGROUPS_EDITED_KEY, None)   # round 824: stored under themes.SAVED_KEY, never twice
            left_out = pkg.pop(ADGROUPS_PROBLEMS_KEY, None)
            if left_out:   # review B824-2: never saved without the change the person made
                raise ValueError("Ad groups: " + str(left_out[0]).rstrip(".") + ". Fix it on the Ad groups card and save again")
            if groups_kept:
                pkg["estimate"][_themes.SAVED_KEY] = groups_kept
            # Round 995 (decisions Nov 30, item 3): themed ad groups are the default, so every
            # new version is saved to send them (push.push_groups). Versions saved before keep
            # one ad group per category: nothing rewrites a stored version.
            pkg["estimate"][_push.STRUCTURE_KEY] = _push.STRUCTURE_THEMED
            posted_client = str(request.form.get("client") or "").strip()[:200]
            inputs["_client"] = posted_client
            if posted_client:   # round 838 (decision Nov 15 D1): only a client of this workspace
                if not any(c["id"] == posted_client for c in org_clients(host, team_email())):
                    raise ValueError(CLIENT_NOT_YOURS)
                pkg["estimate"]["client"] = {"id": posted_client}
        except (ValueError, ArithmeticError) as exc:
            error = (CLIENT_NOT_YOURS if str(exc) == CLIENT_NOT_YOURS
                     else ("The estimate could not be saved: " + problem(exc)).rstrip(".") + ".")
        if not error:
            # Review R328-S1: only the store's own plain sentences reach the page.
            try:
                rec = estimate_store(host).save(pkg, by=host._sess_email() or "staff (admin key)",  # noqa: SLF001
                                                estimate_id=inputs["estimate_id"] or None)
            except _estimates.EstimateError as exc:
                error = "The estimate could not be saved: " + str(exc) + "."
                if getattr(exc, "estimate_id", None):   # review R328-O1: save again under the same id
                    inputs["estimate_id"] = exc.estimate_id
                    error = "The estimate was saved, but the list could not be updated. Save it again to update the list."
            except Exception as exc:  # noqa: BLE001 - logged, never a traceback on the page
                app.logger.warning("lms save failed: %s", type(exc).__name__)
                error = "The estimate could not be saved."
        if error:
            return respond(page_body(cities=cities, geo_msg=geo_msg, lib=lib, lib_msg=lib_msg, q="", hits=hits, chosen=chosen,
                                     inputs=inputs, csrf=csrf, error=error, ak=ak), csrf, 400)
        target = f"{PATH}/saved?saved={_url(rec['id'])}&v={int(rec['version'])}{_q(ak, '&')}"
        return redirect(target, code=303)

    def posted_version():
        eid = _estimate_id(request.form.get("estimate_id"))
        v = str(request.form.get("version") or "").strip()
        if not eid or not re.fullmatch(r"[1-9][0-9]{0,5}", v):
            return None, None
        return eid, int(v)

    def saved_error(message, status):
        csrf = host._csrf_value()  # noqa: SLF001
        resp = make_response(host._page("Saved estimates", sheet() + saved_list_body([], host._ak(), message),  # noqa: SLF001
                                        title="Saved estimates"), status)
        return host._with_csrf(resp, csrf)  # noqa: SLF001

    @app.post(PATH + "/approve")
    def lms_estimate_approve():
        """Round 389: a team member approves one saved version. require_admin() in
        gate() means a signed in team member; a client link or client sign in gets
        a 404. The maker of the version may approve it too (owner's decision).
        Round 411 (decisions Oct 18 2026): the approver must be a signed in team
        member with an email on the session; the admin key alone is refused and
        nothing is stored, so "staff (admin key)" is never an approver."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        ak = host._ak()  # noqa: SLF001
        who = team_email()
        if not who:
            return saved_error(APPROVE_NEEDS_SIGN_IN, 400)
        eid, v = posted_version()
        if eid is None:
            return saved_error("That is not a saved estimate version.", 400)
        try:
            estimate_store(host).approve(eid, v, by=who)
        except _estimates.EstimateError as exc:
            return saved_error("The estimate could not be approved: " + str(exc) + ".", 400)
        except Exception as exc:  # noqa: BLE001 - logged, never a traceback on the page
            app.logger.warning("lms approve failed: %s", type(exc).__name__)
            return saved_error("The estimate could not be approved.", 503)
        return redirect(f"{PATH}?open={_url(eid)}&v={v}&approved=1{_q(ak, '&')}", code=303)

    def lms_estimate_push_get():
        """Round 1046 (live test Dec 8 2026): the push pages are POST only, so a reload, Back or a restored
        tab answered 405 Method Not Allowed on a bare page. A GET of any of them now goes back to the
        estimate screen: to the saved version its address names (round 1046 puts it there), else to the
        screen with a note to open the approved version again. It only redirects: it reads nothing,
        checks nothing with Google and sends nothing."""
        gate()
        ak = host._ak()  # noqa: SLF001
        eid = _estimate_id(request.args.get("open"))
        v = str(request.args.get("v") or "").strip()
        if eid and re.fullmatch(r"[1-9][0-9]{0,5}", v):
            return redirect(f"{PATH}?open={_url(eid)}&v={v}&again=1{_q(ak, '&')}", code=303)
        return redirect(f"{PATH}?again=1{_q(ak, '&')}", code=303)

    for i, sub in enumerate(PUSH_GET_PATHS):
        app.add_url_rule(PATH + sub, endpoint=f"lms_estimate_push_get_{i}", view_func=lms_estimate_push_get,
                         methods=["GET"])

    @app.post(PATH + "/push")
    def lms_estimate_push():
        """Round 390: the push preview for one saved version. The version and its
        approval are read from the store here (push.approved_record); only the plan,
        account and bidding choices come from the form. Pending is refused (403)."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        csrf = host._csrf_value()  # noqa: SLF001
        ak = host._ak()  # noqa: SLF001
        eid, v = posted_version()
        if eid is None:
            return saved_error("That is not a saved estimate version.", 400)
        try:
            store = estimate_store(host)
            rec = store.get(eid, v)
            inputs = inputs_from_saved((rec.get("package") or {}).get("host_form"), rec.get("package"))
        except _estimates.EstimateError as exc:
            return saved_error("The saved estimate could not be opened: " + str(exc) + ".", 404)
        except ValueError:   # review R389-F5: the same words and status as opening it
            return saved_error("The saved estimate could not be opened: it was saved without its form.", 400)
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms push open failed: %s", type(exc).__name__)
            return saved_error("The saved estimate could not be opened.", 400)
        posted = read_form(request.form)
        for k in PUSH_KEYS:
            inputs[k] = posted[k]
        inputs["estimate_id"] = rec["id"]
        inputs["estimate_v"] = str(int(rec["version"]))   # round 724: print and save compare with this version
        lib, lib_msg, hits, chosen, chosen_lib, note = context(inputs)
        cities, geo_msg = load_cities(app.logger)
        result_html, note2, pushed = opened_results(rec, store, inputs, chosen_lib, cities, csrf, ak)
        status = 200 if pushed else 403
        return respond(page_body(cities=cities, geo_msg=geo_msg, lib=lib, lib_msg=lib_msg, q="", hits=hits, chosen=chosen,
                                 inputs=inputs, csrf=csrf, error=" ".join(x for x in (note, note2) if x), ak=ak,
                                 result_html=result_html, opened=opened_note(rec, result_html), inside=note), csrf, status)

    def push_log():
        if SEND_LOG_FACTORY is not None:
            return SEND_LOG_FACTORY()
        return _lms_send.SendLog(host._db().collection(_lms_send.COLLECTION))  # noqa: SLF001

    def opened_page(rec, store, inputs, extra_html, status, hide_send=False):
        csrf = host._csrf_value()  # noqa: SLF001
        ak = host._ak()  # noqa: SLF001
        try:
            lib, lib_msg, hits, chosen, chosen_lib, note = context(inputs)
            cities, geo_msg = load_cities(app.logger)
            result_html, note2, _pushed = opened_results(rec, store, inputs, chosen_lib, cities, csrf, ak, hide_send)
            body = page_body(cities=cities, geo_msg=geo_msg, lib=lib, lib_msg=lib_msg, q="", hits=hits, chosen=chosen,
                             inputs=inputs, csrf=csrf, error=" ".join(x for x in (note, note2) if x), ak=ak,
                             result_html=extra_html + result_html, opened=opened_note(rec, result_html), inside=note)
        except Exception as exc:  # noqa: BLE001 - review R615-2: the send's answer always reaches the page
            app.logger.warning("lms page after send failed: %s", type(exc).__name__)
            body = extra_html
        return respond(body, csrf, status)

    def posted_saved():
        """The saved version named by the form and its inputs with the rep's
        push choices; (None, None, None, error response) when it cannot be read."""
        eid, v = posted_version()
        if eid is None:
            return None, None, None, saved_error("That is not a saved estimate version.", 400)
        try:
            store = estimate_store(host)
            rec = store.get(eid, v)
            inputs = inputs_from_saved((rec.get("package") or {}).get("host_form"), rec.get("package"))
        except _estimates.EstimateError as exc:
            return None, None, None, saved_error("The saved estimate could not be opened: " + str(exc) + ".", 404)
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms send open failed: %s", type(exc).__name__)
            return None, None, None, saved_error("The saved estimate could not be opened.", 400)
        posted = read_form(request.form)
        for k in PUSH_KEYS:
            inputs[k] = posted[k]
        inputs["estimate_id"] = rec["id"]
        inputs["estimate_v"] = str(int(rec["version"]))   # round 724: print and save compare with this version
        return rec, store, inputs, None

    def draft_build(rec, store, inputs, who, mode, cid, slug, plan):
        """Round 849 (survey round 12, D5): Check with Google and Send now with the agency's switch
        on, for an estimate that belongs to a client. The same approval and plan as the old path,
        read fresh; then the send log check (5.3 step 6); then campaign management's entry, which
        checks the client again, asks Google to validate only and keeps the build. Never calls
        SEND_WRITE and writes no send log row; the build set is the record."""
        csrf, ak = host._csrf_value(), host._ak()  # noqa: SLF001
        if mode == "send" and request.form.get("confirm") != "yes":
            mode = "confirm"
        try:
            approved = _push.approved_record(store, rec["id"], rec["version"])
            p = plan(approved)
        except _push.NotApproved as exc:
            return opened_page(rec, store, inputs, build_block_section("not_approved", str(exc), "approval"), 403)
        except (ValueError, ArithmeticError) as exc:
            return opened_page(rec, store, inputs, build_block_section("build_failed", problem(exc), "send"), 400)
        except Exception as exc:  # noqa: BLE001 - never a traceback on the page
            app.logger.warning("lms build plan failed: %s", type(exc).__name__)
            return opened_page(rec, store, inputs, build_block_section("build_failed", BUILD_FAILED), 409)
        if any(x.get("level") == "block" for x in p["findings"]):
            return opened_page(rec, store, inputs, push_result_section({"state": "blocked", "findings": p["findings"]}), 400)
        if mode == "confirm":
            carry = dict(inputs, push_url="") if str((rec.get("package") or {}).get("estimate", {}).get("url") or "") else inputs
            return opened_page(rec, store, inputs, confirm_card(p["result"], carry, approved, csrf, ak, builds=True), 200)
        try:
            rows = push_log().read(cid)
        except Exception as exc:  # noqa: BLE001 - unread is never "no open send"
            app.logger.warning("lms build log read failed: %s", type(exc).__name__)
            return opened_page(rec, store, inputs, build_block_section("send_log_unread", BUILD_LOG_UNREAD), 409)
        if _lms_send.SendLog._open_send(rows) is not None:  # noqa: SLF001
            return opened_page(rec, store, inputs, build_block_section("send_open", BUILD_SEND_OPEN), 409)
        entry = getattr(host, "_lms_build_entry", None)
        if not callable(entry):
            return opened_page(rec, store, inputs, build_block_section("build_off", BUILD_FAILED), 409)
        try:
            doc = _push.build_document(p["result"], p["package"], build_source(approved))
            doc["account"]["client_slug"] = slug
        except ValueError as exc:
            return opened_page(rec, store, inputs, build_block_section("build_failed", problem(exc), "send"), 400)
        except Exception as exc:  # noqa: BLE001 - review R849-S2: never Python's own words on the page
            app.logger.warning("lms build document failed: %s", type(exc).__name__)
            return opened_page(rec, store, inputs, build_block_section("build_failed", BUILD_FAILED), 409)
        try:
            res, code, words = entry(doc, actor=who, key=build_key(rec["id"], rec["version"], cid))
        except Exception as exc:  # noqa: BLE001 - the host's door answers; this is a broken door
            app.logger.warning("lms build entry failed: %s", type(exc).__name__)
            res, code, words = None, "build_failed", BUILD_FAILED
        app.logger.info("lms build %s: %s", mode, (res or {}).get("state") if isinstance(res, dict) else code)
        if not isinstance(res, dict):
            words = BUILD_KEY_REUSED if code == "idempotency_key_reused" else (str(words or "") or BUILD_FAILED)
            return opened_page(rec, store, inputs, build_block_section(str(code or "build_failed"), words), 409)
        status = 200 if res.get("state") == "drafted" else 422
        return opened_page(rec, store, inputs, build_result_section(res, csrf, ak), status, hide_send=status == 200)

    @app.post(PATH + "/push/send")
    def lms_estimate_push_send():
        """Round 615: Check with Google (mode=check, validate only, creates
        nothing), the approval card (mode=confirm) and the one write
        (mode=send with confirm=yes, only while push_live_on()). A signed in team
        member only; the version and its approval are read from the store again
        inside lms_send.send_version, and every check runs again."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        who = team_email()
        if not who:
            return saved_error(SEND_NEEDS_SIGN_IN, 400)
        mode = str(request.form.get("mode") or "")
        if mode not in ("check", "confirm", "send"):
            return saved_error("That is not a send step.", 400)
        rec, store, inputs, err = posted_saved()
        if err is not None:
            return err
        csrf, ak = host._csrf_value(), host._ak()  # noqa: SLF001
        # Round 701 (decisions Nov 6 item 4): one run id and one write log row per
        # attempt (Check with Google, or Send now from the card).
        run_id = "lms_" + uuid.uuid4().hex[:20]
        cid = re.sub(r"\D", "", inputs.get("push_customer") or "")
        # Round 849 (survey round 12, D5): the estimate's client and the agency's switch. An estimate
        # with no client (or one that is not a client id) keeps today's path; the switch is read only
        # when there is a client.
        slug = estimate_client(rec)
        slug = "" if slug == "?" else slug
        via_builds = bool(slug) and build_route_on(host, who)
        route = ACTION_DRAFT if via_builds else ACTION_SEND
        if mode == "send" and request.form.get("confirm") == "yes" and "action" in request.form \
                and str(request.form.get("action") or "") != route:
            # Round 852 (Codex C849-1): the card approved another action than the route now takes
            # (the switch changed, or its read failed). Refused before any store, log or Google read
            # or write; a fresh confirmation names the new action. The plan digest binds the action too (plan
            # below), so a card without this field is held the same way.
            changed = {"state": "blocked", "findings": [{"level": "block", "code": "action_changed",
                                                         "message": ACTION_CHANGED, "where": "send"}]}
            log_attempt(lambda: write_log_row(run_id=run_id, mode="send", by=who, customer_id=cid, rec=rec,
                                              out=changed), app.logger)
            return opened_page(rec, store, inputs, push_result_section(changed), 409)
        off = push_off_reason() if mode in ("confirm", "send") and not via_builds else ""
        if off:
            # Round 701: either switch off refuses before any read or write, in words naming
            # the switch; a confirmed send leaves a REFUSED row, as the portal's other sends do.
            refused = {"state": "blocked", "findings": [{"level": "block", "code": "send_off", "message": off,
                                                         "where": "send"}]}
            if mode == "send" and request.form.get("confirm") == "yes":
                log_attempt(lambda: write_log_row(run_id=run_id, mode="send", by=who, customer_id=cid, rec=rec,
                                                  out=refused), app.logger)
            return opened_page(rec, store, inputs, push_result_section(refused), 403)
        if mode == "send" and request.form.get("confirm") != "yes":
            mode = "confirm"
        posted_digest = str(request.form.get("plan") or "")
        seen = {}   # round 639: the shared lists the live checks read, for the several campaign recheck

        def plan(approved):
            pkg = approved["package"]
            f = _forecast.plan(pkg)
            accts = accounts_for(approved)   # round 839: the version's client, read once per plan
            pp = push_plan(pkg, f, dict(inputs), accts, approved)
            if pp["error"]:
                raise ValueError(pp["error"])
            date = str((pp["pkg"].get("estimate") or {}).get("date") or "")
            out = {"result": pp["result"], "findings": list(pp["findings"]), "package": pp["pkg"], "estimate_date": date}
            if inputs.get("push_split") == "each" and _groups_or_none(pp["pkg"]):
                # Round 639: one campaign per category, all campaigns in one request (push.merge_campaigns).
                sp = split_plan(pp, f, dict(inputs), accts, approved)
                if sp["error"]:
                    raise ValueError(sp["error"])
                built = sp["built"]
                out.update(result=sp["result"], findings=list(sp["findings"]),
                           recheck=lambda r: (_push.merged_findings(built, r, shared_lists=seen["lists"], estimate_date=date)
                                              if "lists" in seen else [LISTS_UNREAD_BLOCK]),   # review R639-1
                           parts=_push.sent_parts)
            if mode == "send" and posted_digest != plan_digest(out["result"], approved, route):   # round 852
                # Review R615-S3: the send is the build the person confirmed, or nothing.
                out["findings"].append({"level": "block", "code": "plan_changed", "where": "send", "message": PLAN_CHANGED})
            return out

        if via_builds:
            return draft_build(rec, store, inputs, who, mode, cid, slug, plan)

        def build_held_refusal(log_send=False):
            """Round 849 (survey 5.3 step 6): the old path refuses while a drafted build holds this
            estimate version and account. No client, or a host without the read, is today's path."""
            held = getattr(host, "_lms_build_held", None)
            if not slug or not callable(held):
                return None
            try:
                there = held(slug, build_key(rec["id"], rec["version"], cid))
            except Exception as exc:  # noqa: BLE001 - unread is never "no build"
                app.logger.warning("lms build held read failed: %s", type(exc).__name__)
                code, words = "build_unread", BUILD_HELD_UNREAD
            else:
                if there is None:
                    return None
                code, words = "build_drafted", BUILD_HELD
            if log_send:   # review R849-T3: a confirmed send that is refused leaves a REFUSED row (round 701)
                refused = {"state": "blocked", "findings": [{"level": "block", "code": code, "message": words,
                                                             "where": "build"}]}
                log_attempt(lambda: write_log_row(run_id=run_id, mode="send", by=who, customer_id=cid, rec=rec,
                                                  out=refused), app.logger)
            return opened_page(rec, store, inputs, build_block_section(code, words), 409)
        def client_refusal(log_send=False):
            """Round 894 (circles audit Nov 21, rank 12; S1a): an estimate with a client is sent only while that
            client takes changes, owns this account and passes the whole account fence. Confirm asks it after the
            plan's own checks, before the card; a confirmed send asks it before send_version (so before the
            approval and plan digest are read again), and the writer asks it once more right before the one
            write. A confirmed send that is refused here leaves one REFUSED row (round 701). An estimate with no
            client keeps today's path."""
            if not slug:
                return None
            said = client_send_findings(host, slug, cid, app.logger)
            if not said:
                return None
            refused = {"state": "blocked", "findings": said}
            if log_send:
                log_attempt(lambda: write_log_row(run_id=run_id, mode="send", by=who, customer_id=cid, rec=rec,
                                                  out=refused), app.logger)
            return opened_page(rec, store, inputs, push_result_section(refused),
                               409 if said[0]["code"] == "client_unread" else 403)   # review R894-4
        if mode == "confirm":
            try:
                approved = _push.approved_record(store, rec["id"], rec["version"])
                p = plan(approved)
            except _push.NotApproved as exc:
                return opened_page(rec, store, inputs, push_result_section(
                    {"state": "blocked", "findings": [{"level": "block", "code": "not_approved", "message": str(exc),
                                                       "where": "approval"}]}), 403)
            except (ValueError, ArithmeticError) as exc:
                return opened_page(rec, store, inputs, push_result_section(
                    {"state": "blocked", "findings": [{"level": "block", "code": "build_failed",
                                                       "message": problem(exc), "where": "send"}]}), 400)
            if any(x["level"] == "block" for x in p["findings"]):
                return opened_page(rec, store, inputs, push_result_section(
                    {"state": "blocked", "findings": p["findings"]}), 400)
            refused = build_held_refusal()
            if refused is None:
                refused = client_refusal()
            if refused is not None:
                return refused
            carry = dict(inputs, push_url="") if str((rec.get("package") or {}).get("estimate", {}).get("url") or "") else inputs
            return opened_page(rec, store, inputs, confirm_card(p["result"], carry, approved, csrf, ak), 200)
        if mode == "send" and SEND_WRITE is not None:
            refused = build_held_refusal(log_send=True)
            if refused is None:
                refused = client_refusal(log_send=True)
            if refused is not None:
                return refused
        if SEND_WRITE is None:
            out = {"state": "blocked", "findings": [{"level": "block", "code": "send_off", "where": "send",
                                                     "message": "sending is not connected here, so nothing was sent"}]}
        else:
            write = SEND_WRITE

            def guarded(cid, ops, validate_only=False):
                # Review R615-S5: only a confirmed send with the switch on may write.
                if not validate_only and not (mode == "send" and push_live_on() and master_on()):   # round 701
                    raise RuntimeError("write refused")
                if not validate_only and slug:
                    # Round 894 review R894-3: the client is asked again right before the one write. A refusal
                    # here sends nothing and says so plainly (rejected, nothing created), never unknown.
                    said = client_send_findings(host, slug, cid, app.logger)
                    if said:
                        return {"state": "rejected", "names": [], "messages": [said[0]["message"]]}
                return write(cid, ops, validate_only=validate_only)
            out = _lms_send.send_version(
                store=store, log=push_log(), estimate_id=rec["id"], version=rec["version"], plan=plan,
                checks=lambda r, c, k, a, d: live_send_checks(r, c, k, a, d, log=app.logger, seen=seen),
                writer=guarded, reader=SEND_READBACK, by=who, validate_only=(mode == "check"), logger=app.logger,
                run_id=run_id)   # round 727: kept on the sending row so a resolve settles this run
            app.logger.info("lms send %s: %s", mode, out.get("state"))
        # Round 701 (decisions Nov 6 item 4): every check and send that got this far, whatever
        # its answer, leaves exactly one write log row under this run id.
        log_attempt(lambda: write_log_row(run_id=run_id, mode=mode, by=who, customer_id=cid, rec=rec, out=out),
                    app.logger)
        unlock = False
        if out.get("state") == "unknown" or any(x.get("code") in LOCK_CODES for x in out.get("findings") or []):
            try:
                unlock = _lms_send.SendLog.resolvable(push_log().read(cid))
            except Exception:  # noqa: BLE001 - no form when the log cannot be read
                unlock = False
        # Review R615-3: an unclear answer is 409, never a 5xx a proxy could replace.
        status = {"blocked": 409, "rejected": 422, "unknown": 409}.get(out.get("state"), 200)
        return opened_page(rec, store, inputs, push_result_section(out, cid, rec, csrf, ak, unlock=unlock), status,
                           hide_send=out.get("state") in ("done", "unknown"))

    def _cm_build_mods():
        try:
            from campaign_management.build import (accept as a_, build_sends as s_, build_sets as b_,
                                                   compile as c_, readback as r_)
        except ImportError:
            from portal.campaign_management.build import (accept as a_, build_sends as s_, build_sets as b_,
                                                          compile as c_, readback as r_)
        return a_, s_, b_, c_, r_

    def build_page(section, status):
        # Round 991 (round 986's follow up): the build send pages sit in the estimator's own scope,
        # so their labels, fields and checks take the sheet's form styles (they drew unstyled).
        return respond(f"<div class='le' data-theme='{theme()}'>{section}</div>", host._csrf_value(), status)  # noqa: SLF001

    def build_refused(code, status, extra="", where="send"):
        """Round 856: a refusal in steps 1 to 8: nothing written, no writer called."""
        f = [{"level": "block", "code": code, "message": BUILD_SEND_WORDS[code], "where": where}]
        return build_page(build_send_section("blocked", f, resolve_html=extra), status)

    def build_wl_resolve_html(cm, sends_m, sets_m, slug, cid, build_rows, csrf, ak):
        """Round 864 (Codex C856-1): when the write log is open only because of an unclear build send, the
        refusal still offers that send's resolve form (or the wait words), so staff can settle it. It reads
        the account's open build sends; it never lets a send through. Anything odd or unread offers nothing."""
        runs = write_log_open_runs(build_rows)
        if not runs:
            return ""
        try:
            held = sends_m.open_on_account(cm.db(), slug, cid)
        except Exception as exc:  # noqa: BLE001 - unread offers no form; the refusal stands
            app.logger.warning("lms build send state read failed: %s", type(exc).__name__)
            return ""
        for rec in held:
            bid = str((rec or {}).get("build_id") or "")
            if str((rec or {}).get("run_id") or "") not in runs or not sets_m.BUILD_ID_RE.fullmatch(bid):
                continue
            if sends_m.resolvable(rec):
                return build_resolve_form(slug, bid, csrf, ak)
            return f"<p class='le-hint'>{esc(RESOLVE_WAIT)}</p>"
        return ""

    @app.post(PATH + SEND_BUILD_PATH)
    def lms_estimate_push_send_build():
        """Round 856 (contract review/round853/PART2B-CONTRACT.md, risk R3): send a drafted build. The
        eleven steps run in the contract's order and each refuses before the next runs. Without
        confirm=yes it runs the reads of steps 1 to 7 and shows the build's own card; nothing is sent."""
        # 1. CSRF and a signed in staff member; the admin key alone is refused.
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        who = team_email()
        if not who:
            return build_refused("sign_in", 400)
        # 2. The agency's build switch, read strictly for this staff member (never September's fallback).
        if build_route_on(host, who) is not True:
            return build_refused("switch_off", 403)
        # 3. LMS_PUSH_LIVE and the master switch, both named.
        off = build_send_off_reason()
        if off:
            f = [{"level": "block", "code": "send_off", "message": off, "where": "send"}]
            return build_page(build_send_section("blocked", f), 403)
        accept_m, sends_m, sets_m, compile_m, readback_m = _cm_build_mods()
        slug, bid = str(request.form.get("slug") or ""), str(request.form.get("build_id") or "")
        try:
            sets_m.checked_slug(slug)
            sets_m.checked_build_id(bid)
        except sets_m.BuildSetError:
            return build_refused("bad_build", 400)
        door = getattr(host, "_lms_build_cm", None)
        cm = door() if callable(door) else None
        if cm is None:
            return build_refused("cm_off", 409)
        confirming = request.form.get("confirm") == "yes"
        # 4. The build, read fresh from the store under the client's own path, drafted, its digest the card's.
        try:
            rec = sets_m.get(cm.db(), slug, bid)
        except Exception as exc:  # noqa: BLE001 - unread is never a build to send
            app.logger.warning("lms build send read failed: %s", type(exc).__name__)
            return build_refused("build_unread", 409, where="build")
        if not isinstance(rec, dict) or rec.get("state") != "drafted":
            return build_refused("build_missing", 404, where="build")
        cid = str(rec.get("customer_id") or "")
        if confirming and str(request.form.get("doc") or "") != rec["document_digest"]:
            return build_refused("plan_changed", 409)
        try:
            doc = sets_m.document_of(rec)
            compiled = compile_m.compile_document(doc)
            ops = list(compiled["operations"])
            if compiled["customer_id"] != cid or not ops:
                raise ValueError("the build's account differs from its document")
        except Exception as exc:  # noqa: BLE001 - nothing is sent from a build that does not compile
            app.logger.warning("lms build send compile failed: %s", type(exc).__name__)
            return build_refused("compile_failed", 409, where="build")
        # 5. The card's digest equals the digest worked out now, and its action is send_build.
        if confirming:
            if str(request.form.get("action") or "") != ACTION_SEND_BUILD:
                return build_refused("action_changed", 409)
            if str(request.form.get("plan") or "") != build_send_digest(bid, rec["document_digest"], cid):
                return build_refused("plan_changed", 409)
        # 6. Guard 1 (round 839), D1 and the write fence, read again now.
        src = rec.get("source") if isinstance(rec.get("source"), dict) else {}
        try:
            approved = _push.approved_record(estimate_store(host), src.get("estimate_id"), src.get("version"))
        except _push.NotApproved:
            return build_refused("not_approved", 403, where="approval")
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms build send estimate read failed: %s", type(exc).__name__)
            return build_refused("estimate_unread", 409, where="approval")
        if estimate_client(approved) != slug:
            return build_refused("estimate_other_client", 409, where="account")
        mine = client_gads(host, who, slug)
        if not mine.get("found") or cid not in mine.get("ids", ()):
            return build_refused("client_not_yours", 403, where="account")
        strict = getattr(host, "_lms_build_send_client", None)
        try:
            client = strict(slug) if callable(strict) else None
        except Exception as exc:  # noqa: BLE001 - review R845: never the sheet, never a guess
            app.logger.warning("lms build send client read failed: %s", type(exc).__name__)
            client = None
        if not isinstance(client, dict):
            return build_refused("client_unread", 409, where="account")
        try:
            said = accept_m.client_checks(client, slug, cid, cm)
            if not said and re.sub(r"\D", "", str(cm.account_id(client) or "")) != cid:
                said = [accept_m.finding("account_not_client", "This account is not the client's Google Ads account.")]
        except Exception as exc:  # noqa: BLE001 - an unread fence is closed
            app.logger.warning("lms build send fence failed: %s", type(exc).__name__)
            said = [accept_m.finding("write_refused", BUILD_SEND_WORDS["client_unread"])]
        if said:
            return build_page(build_send_section("blocked", said), 403)
        # 6b. Round 894 (circles audit Nov 21, rank 11): guards 2 to 4 of src/write on the operations sent.
        said = build_guard_findings(host, client, slug, cid, ops, app.logger)
        if said:   # review R894-4: a guard that could not judge is 409, as an unread record is
            return build_page(build_send_section("blocked", said), 409 if said[0]["code"] == "guard_unread" else 403)
        # 7. The estimator's send log and write log, and the build sends, read again for this account.
        try:
            rows = push_log().read(cid)
        except Exception as exc:  # noqa: BLE001 - unread is never "no open send"
            app.logger.warning("lms build send log read failed: %s", type(exc).__name__)
            return build_refused("send_log_unread", 409)
        if _lms_send.SendLog._open_send(rows) is not None:  # noqa: SLF001
            return build_refused("send_open", 409)
        wl_read = getattr(host, "_lms_write_log_read", None)
        try:
            if not callable(wl_read):
                raise RuntimeError("no write log reader")
            est_open = write_log_open(wl_read("_lms:" + ORG, WRITE_LOG_ACTION, cid))
            build_rows = wl_read(slug, BUILD_SEND_LOG_ACTION, cid)
            wl_open = est_open or write_log_open(build_rows)
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms build send write log read failed: %s", type(exc).__name__)
            return build_refused("write_log_unread", 409)
        csrf, ak = host._csrf_value(), host._ak()  # noqa: SLF001
        if wl_open:
            # Round 864 (Codex C856-1): sending stays refused, but an open row that is this account's own
            # unclear build send offers that send's resolve form. An open estimator row offers none here.
            extra = "" if est_open else build_wl_resolve_html(cm, sends_m, sets_m, slug, cid, build_rows, csrf, ak)
            return build_refused("write_log_open", 409, extra)
        try:
            held = sends_m.open_on_account(cm.db(), slug, cid)
            mine_send = sends_m.read(cm.db(), slug, bid)
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms build send state read failed: %s", type(exc).__name__)
            return build_refused("build_send_unread", 409)
        if held:
            first = held[0]
            extra = (build_resolve_form(slug, first.get("build_id"), csrf, ak) if sends_m.resolvable(first)
                     and sets_m.BUILD_ID_RE.fullmatch(str(first.get("build_id") or "")) else
                     f"<p class='le-hint'>{esc(RESOLVE_WAIT)}</p>")
            return build_refused("build_send_open", 409, extra)
        if mine_send is not None:
            return build_refused("already_sent", 409)
        if SEND_WRITE is None:   # review T856-5: no writer connected, so no claim is ever made
            return build_refused("cm_off", 409)
        if not confirming:
            return build_page(build_send_card(rec, len(ops), csrf, ak), 200)
        # 8. The claim: the create that refuses an existing document.
        run_id = "lmsb_" + uuid.uuid4().hex[:20]
        try:
            sends_m.claim(cm.db(), slug, bid, customer_id=cid, run_id=run_id, actor=who,
                          document_digest=rec["document_digest"])
        except sends_m.Taken:
            return build_refused("already_sent", 409)
        except Exception as exc:  # noqa: BLE001 - not claimed: nothing is sent
            app.logger.warning("lms build send claim failed: %s", type(exc).__name__)
            return build_refused("claim_failed", 409)
        # 9. One mutate through the estimator's writer, behind the guard (steps 2 and 3 still hold).
        write = SEND_WRITE
        findings, names, messages = [], [], []

        def still_on():
            return build_route_on(host, who) is True and push_live_on() and master_on()

        def guarded(customer_id, operations):
            if write is None or not still_on():   # review R615-S5, round 856
                raise _GuardRefused()
            return write(customer_id, operations, validate_only=False)
        try:
            ans = guarded(cid, ops)
        except _GuardRefused:
            ans = {"state": "rejected", "names": [], "messages": []}
            findings.append({"level": "block", "code": "switch_changed", "message": BUILD_SEND_WORDS["switch_changed"],
                             "where": "send"})
        except Exception as exc:  # noqa: BLE001 - it may have landed: unknown, never resent
            app.logger.warning("lms build send write failed: %s", type(exc).__name__)
            ans = None
        ans = _lms_send._answer(ans)  # noqa: SLF001 - the estimator's own reading of a writer's answer
        state = ans["state"] if ans["state"] in ("done", "rejected", "unknown") else "unknown"
        messages = list(ans["messages"])
        if state == "done":
            names = list(ans["names"])
            if len(names) != len(ops) or not all(isinstance(x, str) and x for x in names):
                state, names = "unknown", []
        # 10. The read back: a raise passes None to findings, which blocks; any block is unknown.
        if state == "done":
            back = None
            try:
                back = cm.build_readback(client, cm.account_id(client), ops, names)
            except Exception as exc:  # noqa: BLE001 - None blocks in findings
                app.logger.warning("lms build send read back failed: %s", type(exc).__name__)
            try:
                diffs = readback_m.findings(ops, names, back)
            except Exception as exc:  # noqa: BLE001
                app.logger.warning("lms build send compare failed: %s", type(exc).__name__)
                diffs = [{"level": "block", "code": "readback_not_read", "where": "read back",
                          "message": "what was created could not be compared; check the account in Google Ads"}]
            if diffs:
                state = "unknown"
                findings += diffs
        if state == "unknown" and not messages:
            messages = [BUILD_SEND_TEXT["unknown"][1]]
        # 11. Finish the send state and one write log row under the run id.
        codes = [str(x.get("code") or "") for x in findings if isinstance(x, dict)]
        finished = None
        try:
            finished = sends_m.finish(cm.db(), slug, bid, run_id=run_id, state=state, names=names, codes=codes,
                                      messages=messages)
        except Exception as exc:  # noqa: BLE001 - the record stays sending: open, so the account stays locked
            app.logger.warning("lms build send finish failed: %s", type(exc).__name__)
            if state == "done":
                state = "unknown"
                messages = messages + ["The answer could not be recorded, so this send counts as unclear."]
        log_attempt(lambda: build_write_log_row(run_id=run_id, by=who, slug=slug, customer_id=cid, build_id=bid,
                                                state=state, names=names, codes=codes, messages=messages),
                    app.logger)
        try:   # the seam, off; review S856-5: whatever it does never decides the page after a send
            sent_by_build_row(run_id=run_id, slug=slug, customer_id=cid, build_id=bid, state=state)
        except Exception as exc:  # noqa: BLE001 - logged by type only
            app.logger.warning("lms build send sent_by_build row failed: %s", type(exc).__name__)
        if state == "done" and isinstance(finished, dict):
            # Round 890 (circles audit Nov 21, rank 2): every campaign the build created opens its launch
            # follow up through the host (_lms_build_launched), so the send is read back, measured and
            # can become a finding. Best effort: the host's producer backstops a lost hook, and nothing
            # here ever changes the page after a send.
            launched = getattr(host, "_lms_build_launched", None)
            if callable(launched):
                try:
                    launched(slug, who, dict(finished), client)
                except Exception as exc:  # noqa: BLE001 - logged by type only
                    app.logger.warning("lms build send launch follow up failed: %s", type(exc).__name__)
        app.logger.info("lms build send: %s", state)
        extra = f"<p class='le-hint'>{esc(RESOLVE_WAIT)}</p>" if state == "unknown" else ""
        status = {"done": 200, "rejected": 422, "unknown": 409}[state]
        return build_page(build_send_section(state, findings, messages, names if state == "done" else (), extra),
                          status)

    @app.post(PATH + RESOLVE_BUILD_PATH)
    def lms_estimate_push_resolve_build():
        """Round 856: a staff member records what they found in Google Ads after an unclear build send
        (build_sends.resolve), which unlocks the account for build sends, and the lost send's write log
        row is settled under its own run id. It never sends."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        who = team_email()
        if not who:
            return build_refused("sign_in", 400)
        _a, sends_m, sets_m, _c, _r = _cm_build_mods()
        slug, bid = str(request.form.get("slug") or ""), str(request.form.get("build_id") or "")
        try:
            sets_m.checked_slug(slug)
            sets_m.checked_build_id(bid)
        except sets_m.BuildSetError:
            return build_refused("bad_build", 400)
        if not client_gads(host, who, slug).get("found"):
            return build_refused("client_not_yours", 403, where="account")
        note = str(request.form.get("note") or "").strip()[:300]
        found = str(request.form.get("found") or "")
        if request.form.get("confirm") != "yes" or not note or found not in RESOLVE_FOUND_BUILD:
            msg = ("Say what you found in Google Ads, choose whether the campaign is there, and tick that you "
                   "checked the account.")
            return build_page(f"<p class='le-err' role='alert'>{esc(msg)}</p>", 400)
        if found == "created":   # round 984: checked before the store is opened, so nothing is half recorded
            try:
                if len(str(request.form.get("campaigns") or "")) > 1100:
                    raise sends_m.BuildSendError("bad_campaigns", f"Record at most {sends_m.CAMPAIGNS_MAX} campaign ids.")
                if not sends_m.campaign_ids(str(request.form.get("campaigns") or "")):
                    raise sends_m.BuildSendError("no_campaigns", "Add the id of each campaign you see in the "
                                                                 "account, so its launch is followed.")
            except sends_m.BuildSendError as exc:
                return build_page(f"<p class='le-err' role='alert'>{esc(str(exc))}</p>", 400)
        door = getattr(host, "_lms_build_cm", None)
        cm = door() if callable(door) else None
        if cm is None:
            return build_refused("cm_off", 409)
        warn = ""
        campaigns = str(request.form.get("campaigns") or "") if found == "created" else ""   # length checked above
        try:
            done, before = sends_m.resolve(cm.db(), slug, bid, by=who, note=note, found=found, campaigns=campaigns)
            status_word, message = RESOLVE_FOUND_BUILD[found]
            try:
                seen = [str(n) for n in json.loads(done.get("names_json") or "[]")][:20]
            except (ValueError, TypeError):
                seen = []
            logged = log_attempt({"run_id": before["run_id"], "client": slug, "customer_id": before["customer_id"],
                                  "action": BUILD_SEND_LOG_ACTION, "status": status_word, "actor": who[:200],
                                  "resource_names": seen, "message": message,
                                  "payload": {"mode": "resolve", "state": found, "build_id": bid, "items": 0,
                                              "codes": []}}, app.logger)
            msg, status = "Recorded. The account takes a new build send now.", 200
            if found == "created":
                # Round 984 (circles audit Nov 28, Ready 4): the campaigns the person found open their
                # launch follow up, as a done send's do (round 890). Best effort: the producer backstops it
                # from the resolved record, and nothing here changes what was recorded.
                msg = ("Recorded. The account takes a new build send now, and the campaign's launch is "
                       "followed from here.")
                launched = getattr(host, "_lms_build_launched", None)
                if callable(launched):
                    try:
                        strict = getattr(host, "_lms_build_send_client", None)
                        client = strict(slug) if callable(strict) else None
                    except Exception:  # noqa: BLE001 - the follow up only loses the client's time zone
                        client = None
                    try:
                        launched(slug, who, dict(done), client if isinstance(client, dict) else {})
                    except Exception as exc:  # noqa: BLE001 - logged by type only
                        app.logger.warning("lms build resolve launch follow up failed: %s", type(exc).__name__)
            if not logged:
                warn = settle_unlogged_note(before["run_id"])
        except sends_m.BuildSendError as exc:
            msg, status = f"Nothing was recorded: {exc}", 409
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms build resolve failed: %s", type(exc).__name__)
            msg, status = "Nothing was recorded: the build send could not be written.", 503
        return build_page(f"<p class='le-note' role='status'>{esc(msg)}</p>" + warn, status)

    @app.post(PATH + "/push/resolve")
    def lms_estimate_push_resolve():
        """Round 615: a team member records that they checked the account in
        Google Ads after an unclear send (lms_send.SendLog.resolve). It never
        sends; it only lets the next send through."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        who = team_email()
        if not who:
            return saved_error(SEND_NEEDS_SIGN_IN, 400)
        rec, store, inputs, err = posted_saved()
        if err is not None:
            return err
        note = str(request.form.get("note") or "").strip()[:300]
        found = str(request.form.get("found") or "")
        if request.form.get("confirm") != "yes" or not note or found not in RESOLVE_FOUND:
            msg = ("Say what you found in Google Ads, choose whether the campaign is there, and tick that you "
                   "checked the account.")
            return opened_page(rec, store, inputs, f"<p class='le-err' role='alert'>{esc(msg)}</p>", 400)
        cid = re.sub(r"\D", "", inputs.get("push_customer") or "")
        warn = ""
        try:
            # Round 729 (review C727-1): the lost send's run id comes from the same read
            # the resolve made, so a failed earlier read can never settle under a new run.
            _done, start = push_log().resolve(inputs.get("push_customer"), by=who, note=note,
                                              estimate=_lms_send.send_key(rec["id"], rec["version"]),
                                              with_start=True)
            start = start if isinstance(start, dict) else {}
            lost_run = str(start.get("run_id") or "")
            # Review R727-1: the lock may be another version's send; the row names the lost send's own.
            lost_rec = {"id": start.get("estimate_id") or rec["id"], "version": start.get("version") or rec["version"]}
            settle_run = lost_run or "lms_" + uuid.uuid4().hex[:20]
            logged = log_attempt(lambda: settle_row(run_id=settle_run, settles=lost_run, by=who, customer_id=cid,
                                                    rec=lost_rec, found=found), app.logger)
            msg, status = "Recorded. The account takes a new send now.", 200
            if not logged:
                # Round 742 (decisions Nov 10 item 4, HANDOFF question 25): the resolve
                # stands, but the write log still shows the lost send as UNKNOWN and the
                # resolve cannot run again, so the person is asked to tell the team.
                warn = settle_unlogged_note(settle_run)
        except _lms_send.SendLogError as exc:
            msg, status = f"Nothing was recorded: {exc}.", 409
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms resolve failed: %s", type(exc).__name__)
            msg, status = "Nothing was recorded: the send log could not be written.", 503
        return opened_page(rec, store, inputs, f"<p class='le-note' role='status'>{esc(msg)}</p>" + warn, status)

    @app.post(PATH + "/push/record")
    def lms_estimate_push_record():
        """Round 617: record a done send on the estimate from the account's send
        log (lms_send.record_from_log), when recording it right after the send
        failed. A signed in team member only. It never sends and never writes
        to the send log."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        who = team_email()
        if not who:
            return saved_error(SEND_NEEDS_SIGN_IN, 400)
        rec, store, inputs, err = posted_saved()
        if err is not None:
            return err
        try:
            got = _lms_send.record_from_log(store, push_log(), rec["id"], rec["version"],
                                            inputs.get("push_customer"), by=who)
            msg, status = (f"Recorded on the estimate: account {_dashed(got.get('customer_id'))}, campaign id "
                           f"{_resource_id(got.get('campaign'))}."), 200
        except ValueError as exc:   # a bad account id, or the store refused the record (EstimateError)
            msg, status = f"Nothing was recorded: {str(exc)[:200]}.", 409
        except _lms_send.SendLogError as exc:
            msg, status = f"Nothing was recorded: {exc}.", 409
        except AttributeError:   # review N617-7: a host store from before round 617
            msg, status = "Nothing was recorded: this estimate store keeps no sent records.", 409
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms record sent failed: %s", type(exc).__name__)
            msg, status = "Nothing was recorded: the estimate could not be written.", 503
        return opened_page(rec, store, inputs, f"<p class='le-note' role='status'>{esc(msg)}</p>", status)

    @app.post(PATH + "/push/compare")
    def lms_estimate_push_compare():
        """Round 618: the forecast for the tier sent against the campaign's real
        results. Reads the sent record and the saved version (as sold) from the
        store and the campaign's days from Google Ads, read only. Never changes
        the account, the send log or the estimate."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        rec, store, inputs, err = posted_saved()
        if err is not None:
            return err
        cid = re.sub(r"\D", "", inputs.get("push_customer") or "")
        try:
            record = next((r for r in store.sent_records(rec["id"], rec["version"]) if r["customer_id"] == cid), None)
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms compare record read failed: %s", type(exc).__name__)
            return opened_page(rec, store, inputs, compare_section(error=SENT_UNREAD), 503)
        if record is None:
            return opened_page(rec, store, inputs, compare_section(
                error="This version has no record of a send to that account, so there is nothing to compare."), 404)
        picked = str(request.form.get("campaign") or "")[:200]
        part = None
        try:   # review N618: a record without its tier is refused before Google is read
            if record.get("campaigns") is not None:
                # Round 640: one campaign of a one campaign per category send, named by the form.
                part, _share = _actuals.campaign_share(record, picked)
            else:
                _actuals._tier(record)  # noqa: SLF001
        except _actuals.ActualsError as exc:
            return opened_page(rec, store, inputs, compare_section(error=f"{exc}."), 409)
        shown = record if part is None else dict(record, campaign=part.get("campaign"),
                                                 campaign_name=part.get("campaign_name") or "")
        if RESULTS_READ is None:
            return opened_page(rec, store, inputs, compare_section(
                error="Reading results from Google Ads is not connected here."), 503)
        if TIME_ZONE_READ is None:
            return opened_page(rec, store, inputs, compare_section(
                error="Reading the account's time zone from Google Ads is not connected here."), 503)
        # Round 619: Google Ads reports days in the account's own time zone, so
        # today, the send day and the last full day are all taken in that zone.
        try:
            from zoneinfo import ZoneInfo
            zone = TIME_ZONE_READ(cid)
            tz = ZoneInfo(zone)
        except Exception as exc:  # noqa: BLE001 - logged by type only
            app.logger.warning("lms compare time zone read failed: %s", type(exc).__name__)
            return opened_page(rec, store, inputs, compare_section(
                error="Google Ads did not say the account's time zone. Nothing changed; try again."), 503)
        today = _account_today(tz)
        sent_on = _day_in(record.get("sent_at"), tz)
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", sent_on or ""):
            return opened_page(rec, store, inputs, compare_section(error="The record does not say when it was sent."), 409)
        last = today - datetime.timedelta(days=1)
        if last.isoformat() < sent_on:
            out = {"state": _actuals.NOT_STARTED, "window": {},
                   "tier": (part or record).get("monthly_budget") or 0, "rows": [],
                   "notes": ["No full day has passed since the send. Results can be read from tomorrow.", _zone_note(zone)]}
            return opened_page(rec, store, inputs, compare_section(out, shown), 200)
        end = min(last, datetime.date.fromisoformat(sent_on) + datetime.timedelta(days=365))
        try:
            rows = RESULTS_READ(cid, shown["campaign"], sent_on, end.isoformat())
        except Exception as exc:  # noqa: BLE001 - logged by type only
            app.logger.warning("lms compare read failed: %s", type(exc).__name__)
            return opened_page(rec, store, inputs, compare_section(
                error="Google Ads did not answer with the campaign's results. Nothing changed; try again."), 503)
        try:
            if part is None:
                out = _actuals.compare(rec["package"], record, rows, today.isoformat(), sent_on=sent_on)
            else:
                out = _actuals.compare_campaign(rec["package"], record, part["campaign"], rows, today.isoformat(),
                                                sent_on=sent_on)
            out["notes"] = list(out.get("notes") or []) + [_zone_note(zone)]
        except _actuals.ActualsError as exc:
            return opened_page(rec, store, inputs, compare_section(error=f"The results could not be compared: {exc}."), 409)
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms compare failed: %s", type(exc).__name__)
            return opened_page(rec, store, inputs, compare_section(error="The results could not be compared."), 409)
        # Round 829 (circles audit Nov 14, rank 19, slice 1): keep the comparison on the estimate,
        # one store write after the Google read. The page answers the same whatever the store says.
        kept = ""
        keep = getattr(store, "record_comparison", None)   # a host store from before round 829 has none: say nothing
        if out.get("state") != _actuals.NOT_STARTED and keep is not None:
            try:
                began = _estimates._now()  # noqa: SLF001 - the stores stamp recorded_at the same way
                got = keep(rec["id"], rec["version"], comparison_to_keep(rec.get("package"), record, out,
                                                                         today.isoformat(), shown["campaign"]),
                           by=team_email())
                earlier = isinstance(got, dict) and str(got.get("recorded_at") or began) < began
                kept = COMPARE_KEPT_EARLIER if earlier else COMPARE_KEPT
            except Exception as exc:  # noqa: BLE001 - logged by type only
                app.logger.warning("lms compare keep failed: %s", type(exc).__name__)
                kept = COMPARE_NOT_KEPT
        return opened_page(rec, store, inputs, compare_section(out, shown, kept=kept), 200)

    def saved_rows():
        """(rows, error, status) for the saved list."""
        try:
            return estimate_store(host).list(limit=LIST_LIMIT), "", 200
        except _estimates.EstimateError as exc:
            return [], "The saved estimates could not be read: " + str(exc) + ".", 503
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms list failed: %s", type(exc).__name__)
            return [], "The saved estimates could not be read.", 503

    def saved_page(status=200, error="", **kw):
        csrf = host._csrf_value()  # noqa: SLF001
        rows, read_error, read_status = saved_rows()
        if read_error:
            error, status = (error + " " if error else "") + read_error, max(status, read_status)
        names = ({c["id"]: c["name"] for c in org_clients(host, team_email(), active_only=False)}
                 if any(r.get("client") for r in rows) else {})   # round 838: read only when a row has a client
        resp = make_response(host._page("Saved estimates",  # noqa: SLF001
                                        sheet() + SAVED_CSS + saved_list_body(rows, host._ak(), error, csrf=csrf, client_names=names,  # noqa: SLF001
                                                              **{k: (v(rows) if callable(v) else v)
                                                                 for k, v in kw.items()}),
                                        title="Saved estimates"), status)
        return host._with_csrf(resp, csrf)  # noqa: SLF001

    saved_list_page = saved_page

    @app.get(PATH + "/saved")
    def lms_estimate_saved():
        """Round 328: the saved estimate list, newest first. Round 723: the count
        matches the rows, and a deleted version's note."""
        gate()
        sv = str(request.args.get("v") or "")
        ok_v = bool(re.fullmatch(r"[1-9][0-9]{0,5}", sv))
        sid, did = _estimate_id(request.args.get("saved")), _estimate_id(request.args.get("deleted"))

        def saved(rows):
            if not (sid and ok_v):
                return None
            return next(({"name": r["name"], "version": int(sv)} for r in rows if r["id"] == sid), None)

        def deleted(rows):
            if not (did and ok_v) or sid:
                return None
            return {"version": int(sv), "name": next((r["name"] for r in rows if r["id"] == did), "")}
        # Round 776: the search words and the status pill, read only here (a GET).
        return saved_page(saved=saved, deleted=deleted, q=saved_query(request.args.get("q")),
                          f=saved_filter(request.args.get("f")))

    @app.post(PATH + "/delete")
    def lms_estimate_delete():
        """Round 723 (decisions Nov 8 item 2.5): delete one pending version that was
        never sent. A signed in team member only (the admin key alone is refused).
        Without confirm=1 the list comes back with a confirmation card and nothing is
        deleted. The log names only the estimate id and version."""
        gate()
        if not host._csrf_ok():  # noqa: SLF001
            abort(400)
        ak = host._ak()  # noqa: SLF001
        # Review R776-2: the list comes back narrowed the way it was (read only through the cleaners).
        vq, vf = saved_query(request.form.get("q")), saved_filter(request.form.get("f"))

        def saved_page(*a, **kw):
            return saved_list_page(*a, q=vq, f=vf, **kw)
        who = team_email()
        if not who:
            return saved_page(400, DELETE_NEEDS_SIGN_IN)
        eid = _estimate_id(request.form.get("id"))
        sv = str(request.form.get("v") or "").strip()
        if not eid or not re.fullmatch(r"[1-9][0-9]{0,5}", sv):
            return saved_page(400, "That is not a saved estimate version.")
        v = int(sv)
        store = estimate_store(host)
        try:
            rec = store.get(eid, v)
        except _estimates.EstimateError as exc:
            return saved_page(404, "The version could not be deleted: " + str(exc) + ".")
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms delete read failed: %s", type(exc).__name__)
            return saved_page(503, "The version could not be deleted.")
        if _estimates.approval_state(rec) == _estimates.APPROVED:
            return saved_page(400, "The version could not be deleted: " + _estimates.APPROVED_NO_DELETE + ".")
        name = str((rec.get("summary") or {}).get("name") or "").strip() or eid
        if str(request.form.get("confirm") or "") != "1":
            try:   # review R723-4: "the only version" only when no other version exists
                only = len(store.versions(eid)) == 1
            except Exception:  # noqa: BLE001
                only = False
            return saved_page(confirm={"id": eid, "version": v, "name": name, "only": only})
        try:
            store.delete_pending(eid, v, by=who)
        except _estimates.EstimateError as exc:
            app.logger.info("lms delete refused: %s v%d", eid, v)
            return saved_page(400, "The version could not be deleted: " + str(exc) + ".")
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("lms delete failed: %s v%d %s", eid, v, type(exc).__name__)
            return saved_page(503, "The version could not be deleted.")
        app.logger.info("lms estimate version deleted: %s v%d", eid, v)
        view = (f"&q={_url(vq)}" if vq else "") + (f"&f={vf}" if vf != "all" else "")
        return redirect(f"{PATH}/saved?deleted={_url(eid)}&v={v}{view}{_q(ak, '&')}", code=303)

    start_warm(app.logger)   # round 680: the first staff visit is warm
    return {"page": lms_estimate_page, "run": lms_estimate_run, "print": lms_estimate_print,
            "suggest": lms_estimate_suggest, "save": lms_estimate_save, "saved": lms_estimate_saved,
            "approve": lms_estimate_approve, "delete": lms_estimate_delete, "push": lms_estimate_push, "push_send": lms_estimate_push_send,
            "push_resolve": lms_estimate_push_resolve, "push_record": lms_estimate_push_record,
            "push_compare": lms_estimate_push_compare}
