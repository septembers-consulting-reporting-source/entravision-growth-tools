"""Round 805 (campaign management survey, round 7 part 2): the version 1 build document, checked by
campaign management itself.

The estimator writes the document (lms_estimate/push.py build_document, round 793) and checks it with
push.document_findings. This module is campaign management's own check of the same schema and limits,
written here so the package lifts out alone: it imports nothing from lms_estimate or the host. Its rules
and finding codes mirror push.document_findings where they apply, so the two checks agree on every
document (tests/test_round805.py holds them to that). Some rules are campaign management's own
(CM_ONLY_CODES): `too_many_operations`, the request size Google takes, which the estimator checks in
preflight instead; `doc_budget_too_high`, a ceiling on the daily budget that keeps every amount well
inside a 64 bit integer; `doc_location_duplicate`, a place listed twice in one campaign; and
`doc_duplicate_list_name`, two shared lists whose names differ only in case. The version must also be
the whole number 1 (the estimator lets True and 1.0 through).

Round 805 corrections: check works on a plain JSON copy of the document (json.loads(json.dumps(doc))),
so a mapping that answers differently on a second read cannot pass the check with one value and reach
the compile with another. A document that does not copy as JSON is one doc_unreadable finding.

    check(doc) -> list of findings, each {"level": "block" or "warn", "code", "message", "where"}

[] means the document is ready to compile. A field the schema does not know is refused. It never
raises: a document it cannot read is one blocking finding. Pure, standard library only.
"""
import json
import re
from decimal import Decimal, InvalidOperation

SCHEMA = "build_document"
VERSION = 1

# Limits, the same numbers as push.py (Google's own, or campaign management's where marked).
CAMPAIGNS_MAX = 10
NAME_MAX = 255             # the estimator's 255 until both move to 128 (survey open question 48)
GROUPS_MAX = 100           # campaign management's limit today
KEYWORDS_MAX = 1000        # campaign management's limit today (a warning)
CAMPAIGN_NEGATIVES_MAX = 500   # campaign management's limit today (a warning)
SHARED_LIST_MAX = 5000
KEYWORD_MAX_CHARS = 80
KEYWORD_MAX_WORDS = 10
HEADLINE_MAX = 30
DESCRIPTION_MAX = 90
PATH_MAX = 15
HEADLINES_MIN, HEADLINES_MAX = 3, 15
ADS_MIN, ADS_MAX = 1, 3       # round 1047: Google serves up to three enabled responsive search ads per ad group
DESCRIPTIONS_MIN, DESCRIPTIONS_MAX = 2, 4
RADIUS_MAX = {"MILES": 500, "KILOMETERS": 800}
CPC_BID_MAX_MICROS = 1000 * 1_000_000
BUDGET_DAILY_MAX_MICROS = 1_000_000_000_000   # campaign management's own: one million a day in the account currency
DAYS_PER_MONTH = Decimal("30.4")
URL_MAX = 2048
OPERATIONS_MAX = 10000
FINDINGS_MAX = 200

LANGUAGE_CODES = ("en", "es")
MATCH_TYPES = ("EXACT", "PHRASE", "BROAD")
BID_STRATEGIES = ("MAXIMIZE_CLICKS", "MANUAL_CPC")
KEYWORD_BAD_CHARS = frozenset('!@%,*()={};~`<>?\\|')
GEO_ID_RE = re.compile(r"[1-9][0-9]{0,11}")
URL_RE = re.compile(r"https?://[^\s/?#]+\.[^\s/?#]+[^\s]*", re.I)
ENGLISH_COPY_CODE = "english_copy_other_target"
CM_ONLY_CODES = frozenset({"too_many_operations", "doc_budget_too_high", "doc_location_duplicate",
                           "doc_duplicate_list_name"})

KEYS = {
    "": {"schema", "version", "source", "account", "language", "campaigns"},
    "source": {"estimate_id", "version", "approved_by", "approved_at"},
    "account": {"platform", "customer_id", "client_slug"},
    "language": {"target", "copy"},
    "campaign": {"name", "status", "budget", "bidding", "networks", "locations", "negatives", "ad_groups"},
    "budget": {"daily_micros", "monthly"},
    "bidding": {"strategy", "cpc_bid_micros"},
    "locations": {"ids", "excluded_ids", "radius", "mode", "pending_postal_codes"},
    "radius": {"latitude_micro", "longitude_micro", "radius", "units"},
    "negatives": {"keywords", "shared_lists"},
    "shared_list": {"name", "keywords"},
    "ad_group": {"name", "cpc_bid_micros", "keywords", "ads"},
    "ad": {"headlines", "descriptions", "path1", "path2", "final_url"},
    "keyword": {"text", "match"},
}


def _whole(v):
    return isinstance(v, int) and not isinstance(v, bool)


class _Check:
    def __init__(self):
        self.out = []

    def add(self, code, message, where="document", level="block"):
        f = {"level": level, "code": code, "message": message, "where": where}
        if len(self.out) < FINDINGS_MAX:
            self.out.append(f)
        elif level == "block" and not any(x["level"] == "block" for x in self.out):
            # Round 817 (Codex C805-1): a full list of warnings must never hide a blocking
            # finding, or compile would send a document the check refuses. The last warning
            # gives way, so the list stays at FINDINGS_MAX and holds at least one block.
            self.out[-1] = f

    def keys(self, obj, kind, where):
        if not isinstance(obj, dict):
            self.add("doc_not_an_object", f"{where} is not a set of named fields", where)
            return False
        extra = sorted((str(k) for k in set(obj) - KEYS[kind]))
        if extra:
            self.add("doc_unknown_field", f"{where} has a field the schema does not know: {', '.join(extra)[:120]}", where)
        return True

    def text(self, v, lo, hi, code, where, what):
        if not isinstance(v, str) or not lo <= len(v.strip()) <= hi or len(v) > hi:
            self.add(code, f"{what} must be text of {lo} to {hi} characters", where)
            return False
        return True

    def keyword(self, k, where, negative=False):
        if not self.keys(k, "keyword", where):
            return
        t = k.get("text")
        if self.text(t, 1, KEYWORD_MAX_CHARS, "doc_keyword_text", where, "a keyword"):
            if len(t.split()) > KEYWORD_MAX_WORDS:
                self.add("doc_keyword_words", f"a keyword has at most {KEYWORD_MAX_WORDS} words", where)
            if not negative and any(ch in KEYWORD_BAD_CHARS for ch in t):
                self.add("doc_keyword_chars", "a keyword has a character Google refuses", where)
        if k.get("match") not in MATCH_TYPES:
            self.add("doc_match_type", "match must be EXACT, PHRASE or BROAD", where)

    def bid(self, v, where):
        if v is not None and (not _whole(v) or not 0 < v <= CPC_BID_MAX_MICROS):
            self.add("doc_cpc_bid", "the bid must be above zero and at most the bid ceiling", where)


def plain_copy(doc):
    """A plain JSON copy of the document (dicts, lists, text, numbers, true, false, null). Raises
    ValueError in plain words when it does not copy (a loop, a value JSON cannot hold, nesting too deep)."""
    try:
        return json.loads(json.dumps(doc))
    except Exception as exc:  # noqa: BLE001 - any failure to copy (review T7: a mapping that raises) is not plain data
        raise ValueError("The build document is not plain data.") from exc


def check(doc):
    """The schema and limit findings for a version 1 build document; [] when it is ready to compile.
    Never raises."""
    ck = _Check()
    try:
        doc = plain_copy(doc)
    except ValueError:
        ck.add("doc_unreadable", "the document is not plain data, so it cannot be used")
        return ck.out
    try:
        _check(doc, ck)
    except Exception:  # noqa: BLE001 - a broken document is a finding, never an exception
        ck.add("doc_unreadable", "the document could not be checked, so it cannot be used")
    return ck.out


def _check(doc, ck):
    if not ck.keys(doc, "", "document"):
        return
    v = doc.get("version")
    if doc.get("schema") != SCHEMA or not _whole(v) or v != VERSION:
        ck.add("doc_schema", f"schema must be {SCHEMA!r} version {VERSION}")
    if ck.keys(doc.get("source"), "source", "source"):
        v = doc["source"].get("version")
        if v is not None and (not _whole(v) or v < 1):
            ck.add("doc_source_version", "source version must be a whole number from 1", "source")
    if ck.keys(doc.get("account"), "account", "account"):
        a = doc["account"]
        if a.get("platform") != "google_ads":
            ck.add("doc_platform", "only google_ads builds are known in version 1", "account")
        cid = a.get("customer_id")
        if not (isinstance(cid, str) and re.fullmatch(r"[0-9]{10}", cid)):
            ck.add("doc_customer_id", "the account must be 10 digits", "account")
    if ck.keys(doc.get("language"), "language", "language"):
        lg = doc["language"]
        if lg.get("target") not in LANGUAGE_CODES or lg.get("copy") not in LANGUAGE_CODES:
            ck.add("doc_language", "language target and copy must each be en or es", "language")
        elif lg["target"] != lg["copy"]:
            ck.add(ENGLISH_COPY_CODE, "the keywords and ads are in a language other than the language target",
                   "language", level="warn")
    camps = doc.get("campaigns")
    if not isinstance(camps, list) or not 1 <= len(camps) <= CAMPAIGNS_MAX:
        ck.add("doc_campaigns", f"a build has 1 to {CAMPAIGNS_MAX} campaigns", "campaigns")
        return
    names, list_names = set(), set()
    for ci, c in enumerate(camps):
        w = f"campaign {ci + 1}"
        try:   # one odd field never hides the checks of the other campaigns
            _campaign(c, w, names, ck, list_names)
        except Exception:  # noqa: BLE001
            ck.add("doc_unreadable", "this campaign could not be checked, so the document cannot be used", w)
    n = _operation_count(camps)
    if n is not None and n > OPERATIONS_MAX:
        ck.add("too_many_operations", f"the build makes {n:,} operations, Google takes {OPERATIONS_MAX:,} in one request",
               "campaigns")


def _operation_count(camps):
    """How many operations the compile would make, counting what can be read (review T1: a missing or
    odd field counts as nothing, so the rule is never skipped), or None when nothing can be counted."""
    def obj(v):
        return v if isinstance(v, dict) else {}

    def seq(v):
        return v if isinstance(v, list) else []
    try:
        n = 0
        for c in seq(camps):
            c = obj(c)
            lo, ng = obj(c.get("locations")), obj(c.get("negatives"))
            n += 3 + len(seq(lo.get("ids"))) + len(seq(lo.get("excluded_ids"))) + (1 if lo.get("radius") is not None else 0)
            n += len(seq(ng.get("keywords")))
            n += sum(2 + len(seq(obj(sl).get("keywords"))) for sl in seq(ng.get("shared_lists")))
            n += sum(1 + len(seq(obj(g).get("keywords"))) + len(seq(obj(g).get("ads"))) for g in seq(c.get("ad_groups")))
        return n
    except Exception:  # noqa: BLE001 - never on plain JSON data; the field checks say what is wrong
        return None


def _campaign(c, w, names, ck, list_names):
    if not ck.keys(c, "campaign", w):
        return
    if ck.text(c.get("name"), 1, NAME_MAX, "doc_name", w, "a campaign name"):
        if c["name"].casefold() in names:
            ck.add("doc_duplicate_name", "two campaigns have the same name", w)
        names.add(c["name"].casefold())
    if c.get("status") != "PAUSED":
        ck.add("doc_not_paused", "a campaign is created paused", w)
    if c.get("networks") != "GOOGLE_SEARCH":
        ck.add("doc_networks", "only Google Search is known in version 1", w)
    _budget(c.get("budget"), w, ck)
    if ck.keys(c.get("bidding"), "bidding", w + " bidding"):
        b = c["bidding"]
        if b.get("strategy") not in BID_STRATEGIES:
            ck.add("doc_bidding", "bidding must be MAXIMIZE_CLICKS or MANUAL_CPC", w)
        if b.get("strategy") == "MANUAL_CPC" and b.get("cpc_bid_micros") is None:
            ck.add("manual_cpc_without_bid", "manual bidding needs a bid", w)
        ck.bid(b.get("cpc_bid_micros"), w)
    _locations(c.get("locations"), w, ck)
    _negatives(c.get("negatives"), w, ck, list_names)
    gs = c.get("ad_groups")
    if not isinstance(gs, list) or not 1 <= len(gs) <= GROUPS_MAX:
        ck.add("doc_ad_groups", f"a campaign has 1 to {GROUPS_MAX} ad groups", w)
        return
    gnames = set()
    for gi, g in enumerate(gs):
        _ad_group(g, f"{w} ad group {gi + 1}", gnames, ck)


def _budget(bu, w, ck):
    if not ck.keys(bu, "budget", w + " budget"):
        return
    d = bu.get("daily_micros")
    if not _whole(d) or d <= 0 or d % 10000:
        ck.add("doc_budget", "the daily budget must be above zero, in whole cents", w)
        return
    if d > BUDGET_DAILY_MAX_MICROS:
        ck.add("doc_budget_too_high", "the daily budget is over one million, the most campaign management takes", w)
    try:
        m = Decimal(str(bu.get("monthly")))
        ok = m.is_finite() and m > 0   # the plan's cap is the estimate's own business
    except (InvalidOperation, ValueError, TypeError):
        ok = False
    if not ok:
        ck.add("doc_budget_monthly", "the monthly budget must be an amount above zero", w)
    elif abs(Decimal(d) / 1_000_000 - m / DAYS_PER_MONTH) > Decimal("0.01"):
        ck.add("budget_mismatch", "the daily budget is not the monthly budget divided by 30.4", w)


def _locations(lo, w, ck):
    if not ck.keys(lo, "locations", w + " locations"):
        return
    ids, ex = lo.get("ids"), lo.get("excluded_ids")
    if not isinstance(ids, list) or not isinstance(ex, list) or not all(
            isinstance(i, str) and GEO_ID_RE.fullmatch(i) for i in ids + ex):
        ck.add("doc_location_ids", "location ids are Google location ids", w)
    else:
        if set(ids) & set(ex):
            ck.add("doc_location_both", "a place is both targeted and excluded", w)
        if len(set(ids)) != len(ids) or len(set(ex)) != len(ex):
            ck.add("doc_location_duplicate", "a place is listed twice in one campaign", w)
    r = lo.get("radius")
    if r is not None and ck.keys(r, "radius", w + " radius"):
        units, rad = r.get("units"), r.get("radius")
        if units not in RADIUS_MAX or isinstance(rad, bool) or not isinstance(rad, (int, float)) \
                or not 0 < rad <= RADIUS_MAX[units]:
            ck.add("radius_out_of_range", "the radius is above zero and at most 500 miles or 800 kilometers", w)
        lat, lon = r.get("latitude_micro"), r.get("longitude_micro")
        if not _whole(lat) or abs(lat) > 90_000_000 or not _whole(lon) or abs(lon) > 180_000_000:
            ck.add("doc_radius_center", "the radius center is not a place on the map", w)
    if not (isinstance(ids, list) and ids) and r is None:
        ck.add("doc_no_location", "a campaign needs a place to show", w)
    if lo.get("mode") != "PRESENCE":
        ck.add("doc_location_mode", "location mode is PRESENCE", w)
    if lo.get("pending_postal_codes"):
        ck.add("postal_ids_pending", "some ZIP codes have no Google location id yet, so the area is not complete", w)


def _negatives(ng, w, ck, list_names):
    if not ck.keys(ng, "negatives", w + " negatives"):
        return
    nk, sls = ng.get("keywords"), ng.get("shared_lists")
    if not isinstance(nk, list):
        ck.add("doc_campaign_negatives", "campaign negatives must be a list", w)
    else:
        if len(nk) > CAMPAIGN_NEGATIVES_MAX:
            ck.add("doc_campaign_negatives", f"more than {CAMPAIGN_NEGATIVES_MAX} campaign negatives, over what "
                   "campaign management takes today", w, level="warn")
        for k in nk:
            ck.keyword(k, w + " negatives", negative=True)
    if not isinstance(sls, list):
        ck.add("doc_shared_lists", "shared lists must be a list", w)
        return
    for sl in sls:
        if ck.keys(sl, "shared_list", w + " shared list"):
            if ck.text(sl.get("name"), 1, NAME_MAX, "doc_list_name", w, "a list name"):
                if sl["name"].casefold() in list_names:
                    ck.add("doc_duplicate_list_name", "two shared lists have the same name (case ignored)", w)
                list_names.add(sl["name"].casefold())
            ks = sl.get("keywords")
            if not isinstance(ks, list) or len(ks) > SHARED_LIST_MAX:
                ck.add("shared_list_too_large", f"a shared list holds at most {SHARED_LIST_MAX} negatives", w)
            else:
                for k in ks:
                    ck.keyword(k, w + " shared list", negative=True)


def _ad_group(g, gw, gnames, ck):
    if not ck.keys(g, "ad_group", gw):
        return
    if ck.text(g.get("name"), 1, NAME_MAX, "doc_name", gw, "an ad group name"):
        if g["name"].casefold() in gnames:
            ck.add("doc_duplicate_name", "two ad groups in one campaign have the same name", gw)
        gnames.add(g["name"].casefold())
    ck.bid(g.get("cpc_bid_micros"), gw)
    ks = g.get("keywords")
    if not isinstance(ks, list) or not ks:
        ck.add("doc_keywords", "an ad group needs at least one keyword", gw)
    else:
        if len(ks) > KEYWORDS_MAX:
            ck.add("doc_keywords", f"more than {KEYWORDS_MAX} keywords in an ad group, over what campaign "
                   "management takes today", gw, level="warn")
        for k in ks:
            ck.keyword(k, gw)
    ads = g.get("ads")
    # Round 1047: up to three responsive search ads per ad group (Google serves at most three enabled).
    if not isinstance(ads, list) or not ADS_MIN <= len(ads) <= ADS_MAX:
        ck.add("doc_ads", f"an ad group has {ADS_MIN} to {ADS_MAX} ads", gw)
        return
    seen = set()
    for i, ad in enumerate(ads, 1):
        # A one ad document keeps the findings it had before round 1047, place included.
        aw = gw if len(ads) == 1 else f"{gw} ad {i}"
        if _ad(ad, aw, ck):
            key = (frozenset(str(h).casefold() for h in ad["headlines"]),
                   frozenset(str(d).casefold() for d in ad["descriptions"]))
            if key in seen:
                ck.add("doc_duplicate_ad", "two ads in one ad group have the same headlines and descriptions", aw)
            seen.add(key)


def _ad(ad, gw, ck):
    """Check one ad; True when its headlines and descriptions are lists, so it can be compared."""
    if not ck.keys(ad, "ad", gw + " ad"):
        return False
    hs, ds = ad.get("headlines"), ad.get("descriptions")
    if not isinstance(hs, list) or not HEADLINES_MIN <= len(hs) <= HEADLINES_MAX:
        ck.add("doc_headlines", f"an ad has {HEADLINES_MIN} to {HEADLINES_MAX} headlines", gw)
    else:
        for h in hs:
            ck.text(h, 1, HEADLINE_MAX, "doc_headline", gw, "a headline")
        if len({str(h).lower() for h in hs}) != len(hs):
            ck.add("doc_duplicate_headline", "an ad repeats a headline", gw)
    if not isinstance(ds, list) or not DESCRIPTIONS_MIN <= len(ds) <= DESCRIPTIONS_MAX:
        ck.add("doc_descriptions", f"an ad has {DESCRIPTIONS_MIN} to {DESCRIPTIONS_MAX} descriptions", gw)
    else:
        for d in ds:
            ck.text(d, 1, DESCRIPTION_MAX, "doc_description", gw, "a description")
    p1, p2 = ad.get("path1"), ad.get("path2")
    if not isinstance(p1, str) or not isinstance(p2, str) or len(p1) > PATH_MAX or len(p2) > PATH_MAX:
        ck.add("path_too_long", f"each display path is text of at most {PATH_MAX} characters", gw)
    elif p2 and not p1:
        ck.add("path2_without_path1", "a second display path needs a first", gw)
    u = ad.get("final_url")
    if not isinstance(u, str) or not URL_RE.fullmatch(u) or len(u) > URL_MAX:
        ck.add("doc_final_url", "the final address must be a full web address", gw)
    elif not u.lower().startswith("https://"):
        ck.add("doc_final_url_http", "the final address is not https", gw, level="warn")
    return isinstance(hs, list) and isinstance(ds, list)
