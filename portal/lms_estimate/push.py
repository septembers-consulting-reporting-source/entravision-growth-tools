"""Push to account: turn an approved estimate into a paused Google Ads search build.

This module only builds and checks. It turns an estimate package (the same JSON
`forecast.py` and `render.py` read) into the exact ordered list of
GoogleAdsService.Mutate operations that would create the campaign, runs
preflight checks over those operations, and prints a dry run listing.

There is deliberately no send function in this module. It never imports the
Google Ads client library, never reads credentials and never opens a network
connection. It never creates a Google Ads account either: a push goes only
into an account that already exists under the connected manager account
(the owner's decision, Oct 16 2026). `account_findings` checks the chosen
account against the host's list of those accounts, and build_operations only
emits the operation kinds in ALLOWED_OPERATIONS. Sending is a separate,
approval gated step that lives in the host (round 614),
run after a human has reviewed the dry run and said yes. That step creates
everything paused, logs every resource name, reads back what landed, and never
retries a write that may have landed.

Target API: Google Ads API v23 or later. Operations are plain dicts keyed the
way JSON and protobuf ParseDict expect them, so the type field on AdGroup and
SharedSet is written `type`. The Python client library's proto plus message
classes name that same field `type_` (because type is a Python builtin), so a
sender that builds messages attribute by attribute must map `type` to `type_`
for AdGroup and SharedSet; one that uses ParseDict or JSON keeps `type`.

Public functions:
    build_operations(pkg, tier_budget, customer_id, *, bid_strategy="MAXIMIZE_CLICKS",
                     categories=None, extra_negatives=(), name=None, cpc_bid=None) -> dict
    preflight(pkg, result) -> list of findings
    language_findings(pkg) -> [] or one warning: English keywords and ads under another language target (round 756;
                              preflight includes it; english_copy_note(pkg) is the sentence for a screen or the print)
    account_findings(customer_id, accounts) -> list of findings (same shape as preflight)
    dry_run_text(result, findings, *, account_checked=False, approval_checked=False) -> str
    approved_record(store, estimate_id, version) -> the saved version, only when it is approved
    approval_findings(record) -> [] for an approved version, else one blocking finding
    on_site(url, site) -> True when the URL is on the site or a subdomain of it (round 581)
    reconcile_shared_lists(result, existing, *, estimate_date) -> (result, findings) (round 582)
    suggested_cpc_bid(pkg) -> Decimal dollars or None (round 583)
    name_clash_findings(result, existing) -> list of findings (round 611, before the send)
    resend_findings(attempts, customer_id, key) -> list of findings (round 611, never repeat a lost create)
    readback_findings(result, returned, readback) -> list of findings (round 611, after the send)
    require_approved(record) -> the record, or raises NotApproved
    zip_targets(geo) -> ([(zip, google id)], [pending zip]) for a ZIP radius area (round 571)
    negative_hits(positives, negs) -> (negative, keyword) pairs a negative would block
    merge_groups(categories) -> several categories as one keyword set (round 632)
    ad_groups(pkg) -> the ad groups an estimate sends, its edits applied (round 634)
    themed_ad_groups(pkg) -> ad_groups with each category split into its themed ad groups (round 994)
    structure_themed(pkg) -> True when the estimate was saved to send its themed ad groups (round 994)
    push_groups(pkg) -> the ad groups the one campaign build sends: themed when saved so (round 995)
    split_budget(pkg, tier_budget, groups, budgets=None) -> one budget per category (round 635)
    build_campaigns(pkg, tier_budget, customer_id, *, bid_strategy="MAXIMIZE_CLICKS", budgets=None,
                    cpc_bid=None) -> one campaign per category (round 635)
    campaigns_findings(built) -> the checks for build_campaigns (round 635)
    merge_campaigns(built) -> build_campaigns' campaigns as one request (round 637)
    campaign_parts(result) -> a merged request back into one list per campaign (round 637)
    merged_findings(built, result, *, shared_lists=_NOT_READ, estimate_date=None) -> the checks on the merged request (round 637)
    sent_parts(result, names) -> what each campaign of a done merged send became (round 637)

Round 390 (the owner's decision, Oct 17 2026): push only from an Approved
saved version. A Pending version is refused with PENDING_MESSAGE at the
preview and again at send: `approved_record` reads the version and its
approval from the store each time it is called (it never trusts a record
handed along), and the sending step in the host calls it
again at the start of the send, before its one write.

Round 581: every ad's final URL must be on the business's own website, the
estimate URL's host (a leading www. ignored) or one of its subdomains. A host
that passes its own `categories` with a per group `final_url` can no longer
send ads to another site; preflight blocks it as `final_url_off_site`.

Round 582 (the owner's decision, Oct 13 2026): a second push of the same
category into one account reuses the existing negative list when its contents
match, else adds the estimate date to the new list's name.
`reconcile_shared_lists` plans that against the lists the sending step reads
from the account; the dry run takes them from `--shared-lists FILE`.

Constant:
    ALLOWED_OPERATIONS: the only operation kinds build_operations emits (it
    raises OperationNotAllowed on any other kind).

CLI (dry run only):
    python3 push.py data/ford_dealers_la.json --tier 5000 --customer 123-456-7890 [--accounts FILE] [--shared-lists FILE] [--json]

Stdlib only. Python 3.10 or newer.
"""
import json
import math
import os
import re
import sys
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

try:
    from . import negatives
except ImportError:
    try:
        import negatives
    except ImportError:  # run as a script under python3 -I, where the script folder is not on sys.path
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import negatives

try:
    from . import variants
except ImportError:
    try:
        import variants
    except ImportError:  # as above
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import variants

ADS_MAX = variants.ADS_MAX   # round 1047: up to three responsive search ads per ad group

DRY_RUN_NOTE = "Dry run: nothing was sent to Google Ads."
PENDING_MESSAGE = "This estimate is pending. A team member must approve it before it can be sent to an ad account."


class NotApproved(ValueError):
    """Round 390: a push from a version that is not approved. The message is PENDING_MESSAGE."""


def approval_findings(record):
    """[] when `record` (a saved version from the estimate store) is approved, else
    one blocking finding in the preflight shape. Anything unclear is pending."""
    ok = (isinstance(record, dict) and record.get("approval") == "approved"
          and isinstance(record.get("approved_by"), str) and record["approved_by"].strip() != ""
          and isinstance(record.get("version"), int) and not isinstance(record.get("version"), bool)
          and isinstance(record.get("package"), dict))
    return [] if ok else [{"level": "block", "code": "estimate_pending", "message": PENDING_MESSAGE, "where": "estimate"}]


def require_approved(record):
    if approval_findings(record):
        raise NotApproved(PENDING_MESSAGE)
    return record


def approved_record(store, estimate_id, version):
    """The saved version to push, read fresh from `store`, and only when its own
    approval record (store.approval) names this version. Raises NotApproved for a
    pending version; a store error (unknown id or version) passes through."""
    if isinstance(version, bool) or not isinstance(version, int):
        raise NotApproved(PENDING_MESSAGE)
    rec = store.get(estimate_id, version)
    appr = store.approval(estimate_id, version)
    if (not isinstance(appr, dict) or appr.get("version") != version or appr.get("id") != estimate_id
            or not isinstance(rec, dict) or rec.get("version") != version):
        raise NotApproved(PENDING_MESSAGE)
    rec = dict(rec, approval="approved", approved_by=appr.get("approved_by"), approved_at=appr.get("approved_at"))
    return require_approved(rec)

# Days per month used to turn a monthly tier into a daily budget. Google bills
# up to 30.4 times the average daily budget in a calendar month, so this is the
# divisor that makes the monthly spend match the tier the client bought.
DAYS_PER_MONTH = Decimal("30.4")

# Preflight keeps its own copy on purpose: it is an independent check of what
# the builder produced, so a change to DAYS_PER_MONTH is caught, not mirrored.
_PREFLIGHT_DAYS_PER_MONTH = Decimal("30.4")

LANGUAGES = {"english": 1000, "en": 1000, "spanish": 1003, "es": 1003}

BID_STRATEGIES = {
    # Maximize clicks is the target_spend field in the Google Ads API.
    "MAXIMIZE_CLICKS": ("target_spend", {}),
    "MANUAL_CPC": ("manual_cpc", {}),
}

# Google Ads limits for responsive search ads and keywords.
HEADLINE_MAX = 30
DESCRIPTION_MAX = 90
PATH_MAX = 15
HEADLINES_MIN, HEADLINES_MAX = 3, 15
DESCRIPTIONS_MIN, DESCRIPTIONS_MAX = 2, 4
KEYWORD_MAX_CHARS = 80
KEYWORD_MAX_WORDS = 10
DOC_FINDINGS_MAX = 200   # document_findings keeps at most this many; a block always survives (round 817, C805-1)

# Monthly tier limits. The upper limit comes from the package (max_budget_cap),
# the same cap forecast.py uses; 55,000 when the package has none.
TIER_MIN = Decimal("500")
TIER_CAP_DEFAULT = 55000

# Proximity radius limits Google accepts.
RADIUS_MAX = {"MILES": 500, "KILOMETERS": 800}

# Google Ads size limits for one build.
SHARED_LIST_MAX = 5000
TIER_BUILD_MAX = Decimal("100000000")   # round 583: a sanity ceiling; preflight's tier_out_of_range holds the cap
CPC_BID_MAX = Decimal("1000")   # round 583: a sanity ceiling for a manual bid, in dollars
CPC_BID_WARN_RATIO = 3          # round 583: warn when a manual bid is over 3x the suggested bid
NAME_MAX = 255   # round 582: campaign, ad group and shared list names
OPERATIONS_MAX = 10000
GROUPS_MAX = 10   # round 634: categories (ad groups) in one estimate, the host's MAX_CATS
THEMED_KEY = "themed_from"   # round 994: on a themed ad group, the category it came from

# Round 374 (owner's decision, Oct 16 2026): a push only sends into an account
# that already exists under the manager account and never creates one. A
# created account cannot be deleted (only cancelled), and making accounts is
# the host's job. These are the only operation kinds a build may hold; none of
# them makes an account or links one to a manager.
ALLOWED_OPERATIONS = frozenset({
    "campaign_budget_operation",
    "campaign_operation",
    "campaign_criterion_operation",
    "ad_group_operation",
    "ad_group_criterion_operation",
    "shared_set_operation",
    "shared_criterion_operation",
    "campaign_shared_set_operation",
    "ad_group_ad_operation",
})


class OperationNotAllowed(RuntimeError):
    """build_operations made an operation kind outside ALLOWED_OPERATIONS (a bug, never input)."""


# Characters Google does not allow in keyword or negative keyword text.
KEYWORD_BAD_CHARS = set('!@%,*()={};~`<>?\\|')
ZERO_WIDTH = {chr(c) for c in range(0x200B, 0x2010)} | {"\u2060", "\ufeff"}


# ---------------------------------------------------------------- helpers

def _customer_digits(customer_id):
    digits = re.sub(r"[\s-]", "", str(customer_id or ""))
    if not re.fullmatch(r"[0-9]{10}", digits):   # review R329-1: ASCII digits only (\d takes other scripts)
        raise ValueError(f"customer id must be 10 digits (dashes allowed), got {customer_id!r}")
    return digits


def _daily_budget(tier, divisor=None):
    """Monthly tier divided by days per month, rounded to whole cents (half up)."""
    d = DAYS_PER_MONTH if divisor is None else divisor
    return (Decimal(str(tier)) / Decimal(str(d))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _money(value):
    v = Decimal(str(value))
    if v == v.to_integral_value():
        return f"${int(v):,}"
    return f"${v:,.2f}"


def parse_keyword(raw):
    """'[x]' exact, '"x"' phrase, bare broad. Returns (text, match_type)."""
    s = str(raw).strip()
    if len(s) >= 2 and s[0] == "[" and s[-1] == "]":
        text, mt = s[1:-1], "EXACT"
    elif len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        text, mt = s[1:-1], "PHRASE"
    else:
        text, mt = s, "BROAD"
    return " ".join(text.split()), mt


# Negatives are exact match (owner's decision, Oct 13 2026): the category
# library stores them as bare phrases, and LMS applies them as exact
# negatives, so a bare negative is sent as EXACT. A negative that arrives
# encoded keeps its encoding: "x" phrase, [x] exact.
NEGATIVE_MATCH_TYPE = "EXACT"


def parse_negative(raw):
    s = str(raw).strip()
    if len(s) >= 2 and ((s[0] == "[" and s[-1] == "]") or (s[0] == '"' and s[-1] == '"')):
        return parse_keyword(s)
    return " ".join(s.split()), NEGATIVE_MATCH_TYPE


def _dedupe_negatives(items):
    """[(text, match_type)], first spelling kept, case ignored per match type."""
    seen, out = set(), []
    for raw in items:
        text, mt = parse_negative(raw)
        key = (text.lower(), mt)
        if key in seen:  # empty text is kept once so preflight can block it
            continue
        seen.add(key)
        out.append((text, mt))
    return out


def _first_rsa(rsa):
    """Accept {headlines, descriptions}, {h, d}, or a list of either. Uses the first ad."""
    if isinstance(rsa, list):
        rsa = rsa[0] if rsa else {}
    rsa = rsa or {}
    heads = rsa.get("headlines", rsa.get("h", [])) or []
    descs = rsa.get("descriptions", rsa.get("d", [])) or []
    return [str(h) for h in heads], [str(d) for d in descs]


def _ad_language(pkg):
    """Round 1047: the language code of the estimate's ad copy ("en", "es"): estimate["copy_language"]
    (with_copy sets it for the Spanish set), English when unset or unknown. The copy language, not the
    language target: an English build aimed at Spanish speakers still has English ads."""
    est = pkg.get("estimate") if isinstance(pkg, dict) else None
    est = est if isinstance(est, dict) else {}
    return _doc_lang_code(est.get(COPY_LANGUAGE_KEY) or "English") or "en"


def group_ads(group, language="en"):
    """Round 1047 (the owner, Dec 9 2026: three RSAs per ad group): the ads one ad group sends, as
    [(headlines, descriptions)], 1 to ADS_MAX: the library ad (_first_rsa, unchanged) first, then the
    variants from variants.rsa_variants with the group's own keywords as stored. The build, its checks
    and the screen all use this, so what is checked is what is sent."""
    heads, descs = _first_rsa(group.get("rsa"))
    kws = [k for k in group.get("positives") or [] if isinstance(k, str)]
    # Round 1052: the category's path and name pick the tone of ads 2 and 3 (benefit lines, or the care
    # lines for law, health, finance, advocacy and funeral categories).
    tone = variants.tone_for(group.get("path"), group.get("name"))
    return [(list(h), list(d)) for h, d in variants.rsa_variants(heads, descs, keywords=kws, language=language,
                                                                 tone=tone)]


def _alnum_words(text):
    # Round 792 (review B3): letters with accents are letters, so a Spanish keyword's path is whole words
    # ("Vehículo" was "VehCulo"); ASCII text gives exactly the words it gave before.
    return re.findall(r"[^\W_]+", text or "")


def _path_from_words(words):
    """Join whole words (first letter capitalized) up to 15 characters. Returns (path, words used)."""
    out, used = "", []
    for w in words:
        w2 = w[:1].upper() + w[1:]
        if len(out) + len(w2) > PATH_MAX:
            break
        out += w2
        used.append(w.lower())
    if not out and words:  # a single word longer than the limit is cut
        out, used = (words[0][:1].upper() + words[0][1:])[:PATH_MAX], [words[0].lower()]
    return out, used


def _paths(category_name, first_keyword):
    """path1 from the category name, path2 from the first keyword's words not already in path1."""
    path1, used = _path_from_words(_alnum_words(category_name))
    path2, _ = _path_from_words([w for w in _alnum_words(first_keyword) if w.lower() not in used])
    if not path1:  # Google does not allow path2 without path1
        path1, path2 = path2, ""
    return path1, path2


def _finite_decimal(value, label):
    """A finite Decimal, or ValueError. Booleans, nan, inf and text that is not a number are refused."""
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number, got {value!r}")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError) as e:
        raise ValueError(f"{label} must be a number, got {value!r}") from e
    if not d.is_finite():
        raise ValueError(f"{label} must be a finite number, got {value!r}")
    return d


def _language_id(language):
    key = str(language or "").strip().lower()
    if key not in LANGUAGES:
        raise ValueError(f"unknown estimate language {language!r}; known: English, Spanish")
    return LANGUAGES[key]


# Round 756 (the owner's decision Nov 10 2026, item 5): the estimate's language
# only sets the campaign's language target. The keywords and ads come from the
# English library until a build fills them in another language and says so in
# estimate["copy_language"]. Until then a target other than English is said
# plainly on the screen, in print and as a warning check here. It never blocks.
LANGUAGE_NAMES = {1000: "English", 1003: "Spanish"}
COPY_LANGUAGE_KEY = "copy_language"
ENGLISH_COPY_CODE = "english_copy_other_target"
ENGLISH_COPY_NOTE = ("The keywords and ads are in English. Only the language target is {language}, so the campaign "
                     "would show English ads to people who use Google in {language}.")
ENGLISH_COPY_SHORT = "{language} is the language target only. The keywords and ads are in English."


def english_copy_target(pkg):
    """The name of the estimate's language ("Spanish") when the campaign would
    target it with English keywords and ads, else "". Never raises: an estimate
    with no language, or one push does not know, gives "" (build_operations
    refuses an unknown language itself)."""
    est = pkg.get("estimate") if isinstance(pkg, dict) else None
    if not isinstance(est, dict):
        return ""
    try:
        target = _language_id(est.get("language"))
    except ValueError:
        return ""
    if target == LANGUAGES["english"]:
        return ""
    try:
        copy_id = _language_id(est.get(COPY_LANGUAGE_KEY) or "English")
    except ValueError:
        copy_id = LANGUAGES["english"]
    # Review R756-3: a language added to LANGUAGES without a name here still warns, under the estimate's own word.
    return "" if copy_id == target else LANGUAGE_NAMES.get(target) or str(est.get("language")).strip().title()


def english_copy_note(pkg, short=False):
    """One plain sentence for the screen, the print and the push check, or ""."""
    name = english_copy_target(pkg)
    return (ENGLISH_COPY_SHORT if short else ENGLISH_COPY_NOTE).format(language=name) if name else ""


def language_findings(pkg):
    """[] or the one warning: an English build aimed at another language. A
    warning, never a block (the owner: say it plainly, do not stop the rep)."""
    note = english_copy_note(pkg)
    return [{"level": "warn", "code": ENGLISH_COPY_CODE, "message": note, "where": "language"}] if note else []


# Round 792 (the owner's decisions of Nov 14 2026, item 3, after round 790's
# screen): the printable estimate and the push read the Spanish set. The host
# hands over one Spanish library category per chosen category, in order;
# with_copy returns a new package whose keywords, negatives and ad are those, and
# whose estimate["copy_language"] names the language, so english_copy_target,
# the print note and the push warning all go by themselves (section 7.20).
# Kept: every category's id, name, path and final address, the keywords staff
# added (they are kept as typed, as on the screen), the forecast points, the
# tiers and the area. The forecast is not run again: Keyword Planner answered for
# the English keywords. Refused (ValueError, the package is never half changed):
# English, an unknown language, a count that does not match the chosen
# categories, a category with no keywords, or no ad where the English one has an
# ad, in the other language, and
# an estimate with keyword or ad edits, which were made on the English set.
def copy_missing(english, other):
    """Round 792 (review correction 2): True when another language's category cannot stand in for an
    English one: not a category, no keywords where the English has keywords, or no full ad (headlines and
    descriptions) where the English has an ad. One rule for the host's screen and for with_copy."""
    if not isinstance(other, dict):
        return True
    pos = [p for p in other.get("positives") or [] if isinstance(p, str) and p.strip()]
    if not pos and (english.get("positives") or not english.get("rsa")):
        return True
    e_heads, e_descs = _first_rsa(english.get("rsa"))
    heads, descs = _first_rsa(other.get("rsa"))
    return bool((e_heads or e_descs) and (not heads or not descs))


COPY_EDITS_REFUSED = ("The keyword and ad edits on this estimate were made on the English set, so it is built "
                      "with the English keywords and ads.")


def with_copy(pkg, groups, language):
    """A new package built from another language's library categories (see above)."""
    import copy as _copy
    if not isinstance(pkg, dict) or not isinstance(pkg.get("category"), dict):
        raise ValueError("The estimate has no category.")
    lang_id = _language_id(language)
    if lang_id == LANGUAGES["english"]:
        raise ValueError("English is the library's own language; there is nothing to swap.")
    name = LANGUAGE_NAMES.get(lang_id) or str(language).strip().title()
    if pkg.get("estimate_edits"):
        raise ValueError(COPY_EDITS_REFUSED)
    cat = pkg["category"]
    stored = cat.get("groups")
    several = isinstance(stored, list) and len(stored) >= 2
    chosen = stored if several else [cat]
    if not all(isinstance(g, dict) for g in chosen):
        raise ValueError("The estimate's categories cannot be read.")
    if not isinstance(groups, (list, tuple)) or len(groups) != len(chosen):
        raise ValueError(f"Each chosen category needs its own {name} set, in order.")
    built = []
    for eng, other in zip(chosen, groups):
        label = str(eng.get("name") or "this category")
        # What the English category has, the other language must have too (copy_missing, the screen's rule);
        # an English category with no ad is not made worse here: preflight blocks it in either language.
        if copy_missing(eng, other):
            raise ValueError(f"{label} has no {name} keywords and ad.")
        pos = [p for p in other.get("positives") or [] if isinstance(p, str) and p.strip()]
        negs = [n for n in other.get("negatives") or [] if isinstance(n, str) and n.strip()]
        one = {k: v for k, v in eng.items() if k != "groups"}
        one.update(positives=pos, negatives=negs, rsa=_copy.deepcopy(other.get("rsa")))
        built.append(one)
    custom = [k for k in pkg.get("custom_keywords") or [] if isinstance(k, str) and k.strip()]
    out = dict(pkg, estimate=dict(pkg.get("estimate") or {}, **{COPY_LANGUAGE_KEY: name}))
    if several:
        merged, dropped = merge_groups(built)
        merged = dict(merged, groups=built)
        out["negatives_dropped"] = dropped
    else:
        merged = dict(built[0])
        if isinstance(stored, list):
            merged["groups"] = [dict(built[0])]
    positives, seen = [], set()
    for p in list(merged.get("positives") or []) + custom:
        text, mt = parse_keyword(p)
        key = (text.lower(), mt)
        if text and key not in seen:
            seen.add(key)
            positives.append(p)
    merged["positives"] = positives
    out["category"] = merged
    return out


# ---------------------------------------------------------------- build

ZIP_CODE_RE = re.compile(r"^\d{5}$")
GEO_ID_RE = re.compile(r"^[1-9][0-9]{0,11}\Z")   # review N571-3: never id 0; R642-3: ASCII digits, no trailing line break


def zip_targets(geo):
    """Round 571: ([(zip, google id)], [pending zip]) for a ZIP radius area
    (`geo["zip_radius"]`, made by zipradius.package_geo), nearest first. Every
    ZIP lands in one list or the other: a ZIP with no Google location id is
    listed as pending, never dropped and never given a guessed id."""
    zr = (geo or {}).get("zip_radius")
    if not isinstance(zr, dict):
        return [], []
    ids = zr.get("google_ids") if isinstance(zr.get("google_ids"), dict) else {}
    found, pending = [], []
    for z in zr.get("zips") or []:
        code = z.get("zip") if isinstance(z, dict) else None
        if not isinstance(code, str) or not ZIP_CODE_RE.match(code):
            continue
        gid = ids.get(code)
        if isinstance(gid, (str, int)) and not isinstance(gid, bool) and GEO_ID_RE.match(str(gid)):
            found.append((code, str(gid)))
        else:
            pending.append(code)
    return found, pending


def build_operations(pkg, tier_budget, customer_id, *, bid_strategy="MAXIMIZE_CLICKS",
                     categories=None, extra_negatives=(), name=None, cpc_bid=None):
    cid = _customer_digits(customer_id)
    if bid_strategy not in BID_STRATEGIES:
        raise ValueError(f"bid strategy must be one of {sorted(BID_STRATEGIES)}, got {bid_strategy!r}")
    tier = _finite_decimal(tier_budget, "tier budget")
    if not tier > 0:
        raise ValueError(f"tier budget must be above zero, got {tier_budget!r}")
    if tier > TIER_BUILD_MAX:   # round 583: a huge tier crashed the rounding; preflight still holds the real cap
        raise ValueError(f"tier budget must be at most {_money(TIER_BUILD_MAX)}, got {tier_budget!r}")
    cpc_bid_micros = None
    if cpc_bid is not None:
        bid = _finite_decimal(cpc_bid, "cpc bid")
        if not bid > 0:
            raise ValueError(f"cpc bid must be above zero, got {cpc_bid!r}")
        if bid > CPC_BID_MAX:   # review B583-2: a huge bid is refused before rounding
            raise ValueError(f"cpc bid must be at most {_money(CPC_BID_MAX)}, got {cpc_bid!r}")
        cents = bid.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if not cents > 0:   # review N583-2: 0.004 would round to a zero bid
            raise ValueError(f"cpc bid must be at least one cent, got {cpc_bid!r}")
        cpc_bid_micros = int(cents * 1_000_000)

    est = pkg.get("estimate", {}) or {}
    geo = pkg.get("geo", {}) or {}
    cats = list(categories) if categories is not None else [pkg["category"]]
    lang_id = _language_id(est.get("language"))
    final_url = str(est.get("url") or "").strip()
    ad_lang = _ad_language(pkg)

    daily = _daily_budget(tier)
    campaign_name = name or f"{est.get('name') or 'Search estimate'}: {_money(tier)} plan"

    ids = iter(range(-1, -10**9, -1))
    def ref(kind):
        return f"customers/{cid}/{kind}/{next(ids)}"

    ops = []
    counts = dict(campaigns=0, campaign_budgets=0, ad_groups=0, keywords=0, shared_sets=0, shared_negatives=0,
                  campaign_shared_sets=0, rsas=0, campaign_negatives=0, location_criteria=0, language_criteria=0)
    statuses = set()

    # a. Budget
    budget_rn = ref("campaignBudgets")
    ops.append({"campaign_budget_operation": {"create": {
        "resource_name": budget_rn,
        "name": f"{campaign_name} budget",
        "amount_micros": int(daily * 1_000_000),
        "delivery_method": "STANDARD",
        "explicitly_shared": False,
    }}})
    counts["campaign_budgets"] += 1

    # b. Campaign
    field, value = BID_STRATEGIES[bid_strategy]
    campaign_rn = ref("campaigns")
    campaign = {
        "resource_name": campaign_rn,
        "name": campaign_name,
        "status": "PAUSED",
        "advertising_channel_type": "SEARCH",
        "campaign_budget": budget_rn,
        "network_settings": {
            "target_google_search": True,
            "target_search_network": False,
            "target_content_network": False,
            "target_partner_search_network": False,
        },
        field: dict(value),
        "geo_target_type_setting": {
            "positive_geo_target_type": "PRESENCE",
            "negative_geo_target_type": "PRESENCE",
        },
        "contains_eu_political_advertising": "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING",
    }
    ops.append({"campaign_operation": {"create": campaign}})
    counts["campaigns"] += 1
    statuses.add(campaign["status"])

    # c. Locations and language
    # Round 571: a ZIP radius area is pushed as postal code locations, one per
    # ZIP with a Google location id, never as a proximity circle. ZIPs without
    # an id are listed in `pending_postal_codes`, and preflight blocks the send.
    zip_area = isinstance(geo.get("zip_radius"), dict)
    zip_found, zip_pending = zip_targets(geo) if zip_area else ([], [])
    if isinstance(geo.get("area"), dict):
        # Round 642: an area built from lines (area.py) is its locations only, and
        # carries the ZIP codes Google lists no id for; they are pending, so
        # preflight blocks the send (review R642-1, R642-2: read before the
        # branches, and never mixed with a radius).
        if geo.get("center") is not None or zip_area:
            raise ValueError("an area built from lines cannot also have a radius or a ZIP radius")
        zip_pending = [z for z in (geo["area"].get("pending_postal_codes") or []) if isinstance(z, str)]
    center = None if zip_area else geo.get("center")
    if geo.get("radius_mi") is not None:
        radius, units = geo.get("radius_mi"), "MILES"
    else:
        radius, units = geo.get("radius_km"), "KILOMETERS"
    if center and radius is not None:
        lat, lng = center
        ops.append({"campaign_criterion_operation": {"create": {
            "campaign": campaign_rn,
            "proximity": {
                "geo_point": {
                    "latitude_in_micro_degrees": int(round(float(lat) * 1_000_000)),
                    "longitude_in_micro_degrees": int(round(float(lng) * 1_000_000)),
                },
                "radius": float(radius),
                "radius_units": units,
            },
        }}})
        counts["location_criteria"] += 1
    elif zip_area:
        for _z, gid in zip_found:
            ops.append({"campaign_criterion_operation": {"create": {
                "campaign": campaign_rn,
                "location": {"geo_target_constant": f"geoTargetConstants/{int(gid)}"},
            }}})
            counts["location_criteria"] += 1
    elif geo.get("location_ids"):
        for lid in geo["location_ids"]:
            if not GEO_ID_RE.match(str(lid)):   # review R642-3: never int() of a loose id
                raise ValueError(f"location id {str(lid)[:20]!r} is not a Google location id")
            ops.append({"campaign_criterion_operation": {"create": {
                "campaign": campaign_rn,
                "location": {"geo_target_constant": f"geoTargetConstants/{int(lid)}"},
            }}})
            counts["location_criteria"] += 1
    ops.append({"campaign_criterion_operation": {"create": {
        "campaign": campaign_rn,
        "language": {"language_constant": f"languageConstants/{lang_id}"},
    }}})
    counts["language_criteria"] += 1

    # d. One ad group, keyword set, shared negative list and RSA per category
    for cat in cats:
        cat_name = str(cat.get("name") or "Category")
        ag_rn = ref("adGroups")
        ag = {"resource_name": ag_rn, "name": cat_name, "status": "PAUSED", "type": "SEARCH_STANDARD",
              "campaign": campaign_rn}
        if cpc_bid_micros is not None:
            ag["cpc_bid_micros"] = cpc_bid_micros
        ops.append({"ad_group_operation": {"create": ag}})
        counts["ad_groups"] += 1
        statuses.add(ag["status"])

        positives = list(cat.get("positives", []) or [])
        for raw in positives:
            text, mt = parse_keyword(raw)
            ops.append({"ad_group_criterion_operation": {"create": {
                "ad_group": ag_rn,
                "status": "ENABLED",
                "keyword": {"text": text, "match_type": mt},
            }}})
            counts["keywords"] += 1

        # Round 326: a category with no negatives at all gets no shared list;
        # an empty list in the account helps nobody.
        # Round 994: a themed ad group (themed_ad_groups) names its list and its
        # paths after the category it came from, so the category keeps one list
        # called "<category> negatives", as it has since round 326.
        list_name = (_themed_category(cat) if categories is not None else "") or cat_name   # review B994-2
        cat_negs = _dedupe_negatives(cat.get("negatives", []) or [])
        if cat_negs:
            ss_rn = ref("sharedSets")
            ops.append({"shared_set_operation": {"create": {
                "resource_name": ss_rn, "name": f"{list_name} negatives", "type": "NEGATIVE_KEYWORDS",
            }}})
            counts["shared_sets"] += 1
            for text, nmt in cat_negs:
                ops.append({"shared_criterion_operation": {"create": {
                    "shared_set": ss_rn, "keyword": {"text": text, "match_type": nmt},
                }}})
                counts["shared_negatives"] += 1
            ops.append({"campaign_shared_set_operation": {"create": {"campaign": campaign_rn, "shared_set": ss_rn}}})
            counts["campaign_shared_sets"] += 1

        first_kw = parse_keyword(positives[0])[0] if positives else ""
        path1, path2 = _paths(list_name, first_kw)
        group_url = str(cat.get("final_url") or "").strip() or final_url   # round 326: per group page
        # Round 1047: three responsive search ads per ad group (ad 1 the library ad, ads 2 and 3 its
        # variants), one after another, sharing the final URL, the paths and the paused status.
        for heads, descs in group_ads(cat, ad_lang):
            ad = {"ad_group": ag_rn, "status": "PAUSED", "ad": {
                "final_urls": [group_url],
                "responsive_search_ad": {
                    "headlines": [{"text": h} for h in heads],
                    "descriptions": [{"text": d} for d in descs],
                    "path1": path1,
                    "path2": path2,
                },
            }}
            ops.append({"ad_group_ad_operation": {"create": ad}})
            counts["rsas"] += 1
            statuses.add(ad["status"])

    # e. Estimate level negatives, on the campaign itself
    for text, nmt in _dedupe_negatives(extra_negatives or ()):
        ops.append({"campaign_criterion_operation": {"create": {
            "campaign": campaign_rn, "negative": True, "keyword": {"text": text, "match_type": nmt},
        }}})
        counts["campaign_negatives"] += 1

    # Round 374: refuse to hand back anything outside the allowed kinds.
    for op in ops:
        for kind in op:
            if kind not in ALLOWED_OPERATIONS:
                raise OperationNotAllowed(f"operation kind {kind!r} is not allowed in a push")

    monthly = int(tier) if tier == tier.to_integral_value() else float(tier)
    return {
        "customer_id": cid,
        "operations": ops,
        "pending_postal_codes": list(zip_pending),
        "summary": {
            "counts": counts,
            "daily_budget": float(daily),
            "monthly_budget": monthly,
            "bid_strategy": bid_strategy,
            "statuses": sorted(statuses),
        },
    }


# ---------------------------------------------------------------- preflight

def _kind_and_body(op):
    (kind, body), = op.items()
    return kind.replace("_operation", ""), body.get("create", {})


def _text_problems(text):
    """Reasons a keyword or negative text is not allowed by Google. Empty list when it is fine."""
    out = []
    if not text.strip():
        return ["text is empty"]
    bad = sorted(set(text) & KEYWORD_BAD_CHARS)
    if bad:
        out.append(f"has characters Google does not allow: {' '.join(bad)}")
    hidden = sorted({c for c in text if c in ZERO_WIDTH or unicodedata.category(c) in ("Cc", "Cf")})
    if hidden:
        out.append("has control or zero width characters: " + " ".join(f"U+{ord(c):04X}" for c in hidden))
    if text.lstrip()[:1] in ("+", "-"):
        out.append("starts with + or -")
    if set(text) & set('"[]'):   # round 326 review: match type marks belong only around the text
        out.append('has a " [ or ] inside the text')
    return out


AD_TEXT_BAD_CATEGORIES = ("Cc", "Cf", "Co", "Cs", "So", "Sk")   # control, hidden, private use, symbols, emoji modifiers
AD_TEXT_BAD_CHARS = {chr(c) for c in range(0xFE00, 0xFE10)} | {"\u203c", "\u2049"}   # variation selectors, double ! marks


def _url_clean(url):
    """A final URL without user name or password, whitespace, control or hidden
    characters, with an ASCII host (round 326 review)."""
    u = str(url or "")
    if "\\" in u or any(ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf") for ch in u):
        return False   # a backslash: browsers read it as /, so the host is not what it seems
    netloc = re.split(r"[/?#]", u.split("://", 1)[-1], maxsplit=1)[0]
    host = netloc.split(":", 1)[0]
    return "@" not in netloc and host.isascii() and "." in host and "[" not in netloc


# Public suffixes and shared hosts where one name holds many unrelated
# businesses (round 581, review B581-1). A site is never widened to one of
# these: joes.co.uk allows shop.joes.co.uk, but www.co.uk never becomes co.uk,
# and a site on a shared host (www.wixsite.com/joes) allows only its own
# address and the paths under it. Not the full public suffix list on purpose:
# the package stays standard library only, and a host missing here only
# matters when the estimate URL itself sits on it. Add hosts as they show up.
SHARED_SUFFIXES = frozenset("""
co.uk org.uk me.uk ltd.uk plc.uk ac.uk gov.uk com.au net.au org.au co.nz com.mx com.br com.ar com.co
co.jp co.kr co.in co.za com.cn com.hk com.sg com.tr com.ph
github.io gitlab.io wixsite.com wix.com squarespace.com myshopify.com wordpress.com blogspot.com
weebly.com godaddysites.com business.site netlify.app vercel.app herokuapp.com web.app firebaseapp.com
pages.dev carrd.co webflow.io square.site ueniweb.com yolasite.com jimdosite.com site123.me
appspot.com azurewebsites.net onrender.com fly.dev
""".split())

# Hosts where every business is a page under one host name (review B581-1
# recheck). An estimate URL on one of these, or under it (m.facebook.com),
# gives the exact host and the estimate's path.
PATH_HOSTS = frozenset("""
sites.google.com facebook.com instagram.com linktr.ee s3.amazonaws.com storage.googleapis.com
yelp.com nextdoor.com linkedin.com youtube.com tiktok.com x.com twitter.com business.google.com
""".split())

# Second level labels that registries sell under a two letter country code
# (www.net.nz must not become net.nz even though net.nz is not listed above).
_SECOND_LEVEL = frozenset("ac co com edu gen go gob gov ltd ne net nom or org plc sch".split())


def _shared(host, bare):
    """True when the site would be a public suffix or a shared host."""
    if host in SHARED_SUFFIXES or bare in SHARED_SUFFIXES:
        return True
    if any(host == h or host.endswith("." + h) for h in PATH_HOSTS):
        return True
    labels = bare.split(".")
    return len(labels) == 2 and len(labels[1]) == 2 and labels[0] in _SECOND_LEVEL


def _split_url(url):
    """(host, path) of a URL, the same split `_url_clean` uses. The scheme is
    taken off only when "://" comes before the first / ? or # (review N581-1).
    Host lower case, no port, no trailing dot; "" when it is not plain letters,
    digits, dots and hyphens (percent signs, underscores and the rest are
    refused, since a browser may read them differently)."""
    u = str(url or "").strip()
    m = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", u)
    if m:
        u = u[m.end():]
    parts = re.split(r"([/?#])", u, maxsplit=1)
    netloc = parts[0]
    rest = "".join(parts[1:])
    path = re.split(r"[?#]", rest, maxsplit=1)[0] if rest.startswith("/") else ""
    host = netloc.split(":", 1)[0].lower().rstrip(".")
    if not host or not re.fullmatch(r"[a-z0-9.-]+", host) or ".." in host or host.startswith("."):
        return "", path
    return host, path


def suggested_cpc_bid(pkg):
    """A suggested manual cost per click bid in dollars (round 583): Google's top
    of page bid (high range) weighted by monthly searches over the package's
    `keyword_volumes`, the same market rate the forecast and the printable
    estimate show, rounded half up to cents. None when no keyword has both a
    positive finite bid and positive searches, so a missing rate is never
    replaced by a made up one. A suggestion only: the rep still chooses the bid."""
    vols = pkg.get("keyword_volumes") if isinstance(pkg, dict) else None
    if not isinstance(vols, dict):
        return None
    num = den = Decimal(0)
    for v in vols.values():
        if not isinstance(v, dict):
            continue
        bid, searches = v.get("bid_high"), v.get("monthly_searches")
        if isinstance(bid, bool) or isinstance(searches, bool):
            continue
        try:
            b, n = Decimal(str(bid)), Decimal(str(searches))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if not (b.is_finite() and n.is_finite()) or b <= 0 or n <= 0 or b > CPC_BID_MAX or n > Decimal(10) ** 12:
            continue   # review B583-1: absurd rows are skipped, never allowed to crash the preview
        num += b * n
        den += n
    if not den:
        return None
    try:
        out = (num / den).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ArithmeticError):
        return None
    return out if out > 0 else None


def _url_host(url):
    """The lower case host of a URL, or "" (round 581)."""
    return _split_url(url)[0]


def _site_of(url):
    """The business's site from the estimate URL (round 581), or None.

    A dict {"host", "path", "subdomains"}. Normally the host with one leading
    "www." taken off, subdomains allowed, any path: www.ford.com and ford.com
    are the same site. When that would leave a public suffix or a shared host
    (SHARED_SUFFIXES, review B581-1), the site is the exact host and the
    estimate's path, no subdomains. None when the estimate URL is not a clean
    address with a dotted host name, is an IP address (review N581-2), or is a
    shared host with no path of its own."""
    if not _url_clean(url):
        return None
    host, path = _split_url(url)
    if "." not in host or host.rsplit(".", 1)[-1].isdigit():
        return None
    bare = host[4:] if host.startswith("www.") else host
    if _shared(host, bare):
        segs = [x for x in path.split("/") if x]
        if not segs or any(x in (".", "..") or "%" in x for x in segs):
            return None
        return {"host": host, "path": "/" + "/".join(segs), "subdomains": False}
    if "." not in bare:
        return None
    return {"host": bare, "path": "", "subdomains": True}


def on_site(url, site):
    """True when the URL is on the site (round 581): the same host or, for a
    normal site, one of its subdomains; on a shared host, the estimate's path or
    a path under it. A look alike such as ford.com.example.net or notford.com is
    off site. `site` is what `_site_of` returns, or a plain host name."""
    if isinstance(site, str):
        site = {"host": site.lower(), "path": "", "subdomains": True} if site else None
    if not site:
        return False
    host, path = _split_url(url)
    if not host:
        return False
    if host != site["host"] and not (site["subdomains"] and host.endswith("." + site["host"])):
        return False
    if not site["path"]:
        return True
    segs = [x for x in path.split("/") if x]   # paths are case sensitive, so compared exactly
    if any(x in (".", "..") or "%" in x for x in segs):
        return False   # a browser folds /joes/../other into /other
    want = [x for x in site["path"].split("/") if x]
    return segs[:len(want)] == want


def _ad_text_problem(text):
    """Why an ad text would be refused or would change at serve time, or ""."""
    t = str(text or "")
    if "{" in t or "}" in t:
        return "has { or }, which Google reads as an ad customizer"
    for ch in t:
        if unicodedata.category(ch) in AD_TEXT_BAD_CATEGORIES or ch in AD_TEXT_BAD_CHARS:
            return f"has the character U+{ord(ch):04X} (a control, hidden or symbol character Google refuses)"
    return ""


def _norm(t):
    return " ".join(str(t).lower().split())


def negative_hits(positives, negs):
    """(negative, keyword) pairs where a negative would block one of the keywords, by its match type.

    EXACT blocks the keyword whose text is the same; PHRASE blocks a keyword
    holding its words in a row; BROAD blocks a keyword holding all its words
    in any order. Positives are keyword texts with the encoding stripped.
    """
    hits = []
    pos = [(p, _norm(p), " " + _norm(p) + " ") for p in positives]
    for n, mt in negs:
        nn = _norm(n)
        if not nn:
            continue
        for p, pn, padded in pos:
            if mt == "EXACT" and nn == pn:
                hits.append((n, p))
            elif mt == "PHRASE" and (" " + nn + " ") in padded:
                hits.append((n, p))
    hits += _broad_hits(positives, negs)
    return hits


def merge_groups(categories):
    """Round 632 (several categories in one estimate, slice 2). One estimate's
    chosen categories as one keyword set for the forecast and keyword volumes,
    with the categories kept as the ad groups they will become.

    Returns (merged, dropped):
      merged: a category shaped dict: the first category's id, name, path and
        ad, every category's keywords once (first spelling kept, by text and
        match type), and every category's negatives once, less the dropped ones;
        merged["groups"] is the categories as given, in order.
      dropped: [{"negative", "from", "blocks", "of"}], one row per negative
        left out because it would block another chosen category's keyword
        (its own category's keywords are the existing preflight's business).
    Contract for the send (the next slice): `groups` holds the library
    categories as chosen, before the estimate's own edits; the send must apply
    the estimate's edits (removed keywords, added keywords, ad copy) to each
    group, never send `groups` as stored.
    Standard library only; never raises on a category missing a field.
    Speed (review R632-1): each category's negatives are checked against the
    other categories' keywords in one pass, with the same rules as
    negative_hits (exact equal, phrase words in a row, broad all words)."""
    cats = [c for c in (categories or []) if isinstance(c, dict)]
    if not cats:
        raise ValueError("No category to merge.")
    texts = [[parse_keyword(p)[0] for p in (c.get("positives") or [])] for c in cats]
    positives, seen = [], set()
    for c in cats:
        for p in c.get("positives") or []:
            text, mt = parse_keyword(p)
            key = (text.lower(), mt)
            if key not in seen:
                seen.add(key)
                positives.append(p)
    negatives, dropped, nseen, gone = [], [], set(), set()
    for i, c in enumerate(cats):
        others = [(t, str(cats[j].get("name", ""))) for j, ts in enumerate(texts) if j != i for t in ts]
        hit = _blocker(others)
        for n in c.get("negatives") or []:
            text, mt = parse_negative(n)
            key = (text.lower(), mt)
            found = hit(text, mt) if text else None
            if found:
                if key not in gone:
                    gone.add(key)
                    dropped.append({"negative": str(n), "from": str(c.get("name", "")), "blocks": found[0], "of": found[1]})
                continue
            if key not in nseen:
                nseen.add(key)
                negatives.append(n)
    negatives = [n for n in negatives if (parse_negative(n)[0].lower(), parse_negative(n)[1]) not in gone]
    first = cats[0]
    merged = dict(first, positives=positives, negatives=negatives, groups=[dict(c) for c in cats])
    return merged, dropped


def _group_kw_key(p):
    text, mt = parse_keyword(p)
    return text.lower() + "|" + mt


def _group_neg_key(n):
    text, mt = parse_negative(n)
    return (text.lower(), mt)


def ad_groups(pkg):
    """Round 634 (several categories, slice 3, the send). The categories one
    estimate sends, one ad group each, with the estimate's edits applied by the
    rules the screen and the printable estimate state (round 633):
    * a keyword removed for the estimate leaves every ad group;
    * keywords added for the estimate, and the ad copy edits, belong to the
      first ad group (the merged category carries the first one's edited ad);
    * a keyword in two categories runs once, in the first ad group that has it,
      as merge_groups keeps it once for the forecast;
    * negatives left out of the merge stay out of every group's shared list
      (worked out again with merge_groups, plus any stored negatives_dropped).
    Two categories with the same name get " (2)", " (3)" so the ad group and
    shared list names never clash. Each category's own final_url is kept.
    One category (no groups, or one) gives [pkg["category"]] unchanged, so a
    single category estimate builds exactly as before. Raises ValueError when
    `groups` is not a list of categories or holds more than GROUPS_MAX.
    The printable estimate (render.group_views) and the send both use this, so
    what is printed is what is sent."""
    c = pkg.get("category") if isinstance(pkg, dict) else None
    if not isinstance(c, dict):
        raise ValueError("The estimate has no category.")
    if THEMED_KEY in c:   # review B994-2: the marker is the push's own, never read from stored data
        c = {k: v for k, v in c.items() if k != THEMED_KEY}
    groups = c.get("groups")
    if groups is None:
        return [c]
    if not isinstance(groups, list) or not all(isinstance(g, dict) for g in groups):
        raise ValueError("The estimate's categories cannot be read.")
    if len(groups) > GROUPS_MAX:
        raise ValueError(f"An estimate sends at most {GROUPS_MAX} categories, this one has {len(groups)}.")
    if len(groups) < 2:
        return [c]
    for g in groups:   # review R634-2: a number or a string here is never read letter by letter
        for field in ("positives", "negatives"):
            if g.get(field) is not None and not isinstance(g.get(field), list):
                raise ValueError("The estimate's categories cannot be read.")
    edits = pkg.get("estimate_edits") if isinstance(pkg.get("estimate_edits"), dict) else {}
    removed = {_group_kw_key(k) for k in edits.get("keywords_removed") or [] if isinstance(k, str)}
    # The dropped negatives are worked out again from the groups as chosen (the
    # same merge the forecast used), so a package saved without its list, or
    # with a changed one, still never sends a negative that blocks another
    # chosen category's keyword; the stored list is honoured too.
    stored = pkg.get("negatives_dropped") if isinstance(pkg.get("negatives_dropped"), list) else []
    gone = {_group_neg_key(d.get("negative", "")) for d in stored + merge_groups(groups)[1] if isinstance(d, dict)}
    custom = [k for k in pkg.get("custom_keywords") or [] if isinstance(k, str)]
    out, seen, names = [], set(), set()
    for i, g in enumerate(groups):
        pos = []
        for p in list(g.get("positives") or []) + (custom if i == 0 else []):
            if not isinstance(p, str):
                continue
            key = _group_kw_key(p)
            if key not in removed and key not in seen:
                seen.add(key)
                pos.append(p)
        negs = [n for n in (g.get("negatives") or []) if isinstance(n, str) and _group_neg_key(n) not in gone]
        rsa = c.get("rsa") if i == 0 else g.get("rsa")
        base = " ".join(str(g.get("name") or "Category").split()) or "Category"
        name, k = base, 2
        while _name_key(name) in names:
            name, k = f"{base} ({k})", k + 1
        names.add(_name_key(name))
        out.append({k: v for k, v in dict(g, name=name, positives=pos, negatives=negs,
                                         rsa=rsa if isinstance(rsa, (dict, list)) else {}).items() if k != THEMED_KEY})
    return out




def _themed_category(group):
    """Round 994: the category name a themed ad group came from, or "" for a
    category's own ad group (any other value is ignored)."""
    v = group.get(THEMED_KEY) if isinstance(group, dict) else None
    return " ".join(v.split()) if isinstance(v, str) else ""


def _themes_module():
    try:
        from . import themes as mod
    except ImportError:  # run from this folder
        import themes as mod
    return mod


STRUCTURE_KEY = "ad_group_structure"   # round 994: on pkg["estimate"]; "themed" or absent
STRUCTURE_THEMED = "themed"


def structure_themed(pkg):
    """Round 994: True when the estimate was saved to send its themed ad groups
    (pkg["estimate"][STRUCTURE_KEY] == "themed"). Round 995: the host's Save sets it
    on every new version (decisions Nov 30, item 3). While it is set, preflight passes only the build of
    themed_ad_groups(pkg), exactly. Unset, preflight judges a build as before and
    also checks a build that is the themed one."""
    est = pkg.get("estimate") if isinstance(pkg, dict) else None
    return isinstance(est, dict) and est.get(STRUCTURE_KEY) == STRUCTURE_THEMED


def themed_ad_groups(pkg):
    """Round 994 (the owner's decision of Nov 10 2026, item 7, part 3, first slice:
    "Each ad group gets its own ads and the category's negatives"). The ad groups an
    estimate sends with each category split into its themed ad groups: the grouping
    the version was saved with (themes.stored, brought in line with the keywords the
    category sends now), else the suggestion, exactly as the screen's Ad groups card
    shows it (themes.groupings over ad_groups(pkg)).

    * A category whose grouping has one buildable group, or whose grouping cannot be
      read, or does not hold each of the category's keywords exactly once, stays one
      ad group, unchanged (the dict ad_groups gives). A keyword is never lost or sent
      twice: when in doubt the category is not split.
    * A split category gives one ad group per group with keywords, in the grouping's
      order, named "<category>: <group>" (cut to NAME_MAX, made unique in the build
      as ad_groups does). Each keeps the category's ad and final URL. The first one
      carries the category's negatives, so the build still makes one shared list per
      category, named after the category (build_operations reads THEMED_KEY); the
      list sits on the campaign, so it covers every ad group of the category.
    * Keywords keep the category's own spellings (match type marks kept).
    * The forecast stays at campaign level: nothing here changes a volume, a bid or
      a click.
    Raises ValueError as ad_groups does. Pure: no network, no host."""
    cats = ad_groups(pkg)
    th = _themes_module()
    try:
        got = th.groupings(cats, th.stored(pkg))
    except Exception:  # noqa: BLE001 - a grouping the engine cannot read never splits a category
        got = []
    if len(got) != len(cats):
        got = [(c, None, "") for c in cats]
    out, names = [], set()
    def unique(base):
        base = base[:NAME_MAX]
        name, k = base, 2
        while _name_key(name) in names:
            tail = f" ({k})"
            name, k = base[:NAME_MAX - len(tail)] + tail, k + 1
        names.add(_name_key(name))
        return name
    for c, (_c, grouping, _src) in zip(cats, got):
        raw = c.get("positives")
        kws = [p for p in raw if isinstance(p, str)] if isinstance(raw, list) else []   # review N994-5
        parts = None
        try:
            if grouping is not None and not th.check(grouping, kws):
                spell = {}
                for p in kws:
                    spell.setdefault(_group_kw_key(p), p)
                parts, used = [], set()
                for gname, gkws in th.buildable(grouping):
                    mine = []
                    for k in gkws:
                        key = _group_kw_key(k) if isinstance(k, str) else None
                        if key not in spell or key in used:
                            raise ValueError("grouping and keywords disagree")
                        used.add(key)
                        mine.append(spell[key])
                    parts.append((gname, mine))
                if used != set(spell):
                    parts = None
        except Exception:  # noqa: BLE001 - see the docstring: when in doubt the category is not split
            parts = None
        base = " ".join(str(c.get("name") or "Category").split()) or "Category"
        if not parts or len(parts) < 2:
            if _name_key(base) in names:   # a split category's group took this name first
                out.append(dict(c, name=unique(base)))
            else:
                names.add(_name_key(base))
                out.append(c)
            continue
        for j, (gname, mine) in enumerate(parts):
            label = " ".join(str(gname).split()) or "Ad group"
            head = base[:max(1, NAME_MAX - len(label) - 2)]
            out.append(dict(c, name=unique(f"{head}: {label}"), positives=mine,
                            negatives=(list(c.get("negatives")) if isinstance(c.get("negatives"), list) else [])
                            if j == 0 else [], **{THEMED_KEY: base}))
    return out


def push_groups(pkg):
    """Round 995 (the owner's decisions of Nov 30 2026, items 2 and 3: themed ad groups
    are the default). The ad groups the one campaign build sends: themed_ad_groups(pkg)
    when the version was saved themed (structure_themed), else ad_groups(pkg) exactly
    as before, so a version saved before round 995 keeps one ad group per category.
    The preview, Check with Google, Send and the build document all read this, so what
    is shown is what is sent (the printable estimate follows in the next slice). Named
    push_groups, never send_*: push.py holds no send function (rounds 390, 581).
    Raises ValueError as ad_groups does."""
    return themed_ad_groups(pkg) if structure_themed(pkg) else ad_groups(pkg)


def _cents(value, label):
    """Review R635-1 and R635-2: a positive amount in whole cents, at most
    TIER_BUILD_MAX, as an int of cents. Plain ValueError otherwise."""
    d = _finite_decimal(value, label)
    if not d > 0:
        raise ValueError(f"{label} must be above zero, got {value!r}")
    if d > TIER_BUILD_MAX:
        raise ValueError(f"{label} must be at most {_money(TIER_BUILD_MAX)}, got {value!r}")
    c = d * 100
    if c != c.to_integral_value():
        raise ValueError(f"{label} must be in dollars and cents, got {value!r}")
    return int(c)


BUDGETS_NEEDED = "Type a monthly budget for each campaign. Together they must add up to the plan ({plan})."


def _plain_amount(value):
    """A typed amount as text push can read: "$2,500.50" and " 2500 " are amounts,
    None and "" are empty. Returns None for empty, else the cleaned text."""
    if value is None:
        return None
    t = str(value).strip()
    t = t[1:].strip() if t.startswith("$") else t   # one leading sign; a space or a sign inside is not an amount
    if not t:
        return None
    if re.fullmatch(r"[0-9]{1,3}(,[0-9]{3})+(\.[0-9]{1,2})?", t, re.ASCII):
        return t.replace(",", "")
    # Review R757-F3: only plain ASCII amounts are amounts ("1e3", "1_000", "1 500" and other digits are not)
    return t if re.fullmatch(r"[0-9]+(\.[0-9]+)?", t, re.ASCII) or t.startswith("-") else "not an amount"


def budget_status(tier_budget, count, budgets):
    """Round 757 (the owner, Nov 10 2026: "the AM will do the budget splits",
    "let's make budgets manual"): where a set of typed campaign budgets stands
    against the plan, for a screen to show as the account manager types. Never
    raises on a typed value: an amount that cannot be used is a message for its
    own field. Only a plan or a count that cannot be read raises ValueError.

    `budgets` holds one entry for each campaign in order; None or "" is a
    campaign with no budget yet. A short list is padded, a long one is cut.
    Returns {"plan", "assigned", "left" (negative when over), "cents" (a list:
    whole cents, or None for an empty or unusable field), "missing" (indexes with
    no budget), "errors" ({index: message}), "ready"}; ready means every campaign
    has a budget and together they are exactly the plan."""
    plan = _cents(tier_budget, "tier budget")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError("the number of campaigns must be a whole number, at least 1")
    vals = list(budgets) if isinstance(budgets, (list, tuple)) else []
    vals = (vals + [None] * count)[:count]
    cents, missing, errors = [], [], {}
    for i, v in enumerate(vals):
        t = None if isinstance(v, bool) else _plain_amount(v)
        if t is None:
            cents.append(None)
            (errors.__setitem__(i, "Type an amount in dollars, like 1500 or 1,500.50.") if isinstance(v, bool)
             else missing.append(i))
            continue
        try:
            cents.append(_cents(t, "campaign budget"))
        except ValueError:
            cents.append(None)
            try:
                low = Decimal(t) <= 0
            except InvalidOperation:
                low = False
            errors[i] = ("A campaign budget must be above zero." if low else
                         "Type an amount in dollars, like 1500 or 1,500.50.")
    assigned = sum(c for c in cents if c is not None)
    return {"plan": Decimal(plan) / 100, "assigned": Decimal(assigned) / 100, "left": Decimal(plan - assigned) / 100,
            "cents": cents, "missing": missing, "errors": errors,
            "ready": not missing and not errors and assigned == plan}


def split_budget(pkg, tier_budget, groups, budgets=None):
    """Round 635 (the owner's decision Oct 29 item 11, "one campaign per category"),
    changed in round 757 (the owner, Nov 10 2026): the account manager types every
    campaign's monthly budget. Nothing fills one in: the split by share of searches
    and the even split are gone, and no helper replaces them.

    `budgets` is one monthly amount for each category, in order; they must add up
    to the plan exactly, in whole cents. Without them this raises ValueError with
    BUDGETS_NEEDED. Returns [{"name", "budget", "share", "by"}] with "by" always
    "typed". Raises ValueError in plain words. `pkg` is unused and kept so callers
    need not change."""
    cents = _cents(tier_budget, "tier budget")
    gs = [g for g in (groups or []) if isinstance(g, dict)]
    if len(gs) < 2:
        raise ValueError("A split needs at least two categories.")
    if budgets is None:
        raise ValueError(BUDGETS_NEEDED.format(plan=_money(Decimal(cents) / 100)))
    if not isinstance(budgets, (list, tuple)):
        raise ValueError("Give the campaign budgets as a list, one for each campaign.")
    if len(budgets) != len(gs):
        raise ValueError(f"Give one budget for each campaign: {len(gs)} campaigns, {len(budgets)} budgets.")
    got = [_cents(b, "campaign budget") for b in budgets]
    if sum(got) != cents:
        raise ValueError(f"The campaign budgets add up to {_money(Decimal(sum(got)) / 100)}, "
                         f"the plan is {_money(Decimal(cents) / 100)}.")
    return [{"name": g.get("name"), "budget": Decimal(c) / 100, "share": Decimal(c) / cents, "by": "typed"}
            for g, c in zip(gs, got)]


def build_campaigns(pkg, tier_budget, customer_id, *, bid_strategy="MAXIMIZE_CLICKS", budgets=None, cpc_bid=None):
    """Round 635: the "one campaign per category" option, package side. One
    build_operations result per category: its own paused campaign and the monthly
    budget the account manager typed for it (`budgets`, required since round 757;
    split_budget), named "<category>: <budget> plan", with one ad group holding
    the category's keywords, ad and final URL as push.ad_groups gives them (the
    same edits rule as the one campaign build and the printout), its own shared
    negative list, and the estimate's own negatives on every campaign.

    Negatives: in its own campaign a category keeps every negative of its own,
    including one the one campaign merge leaves out because it would block another
    category's keyword (review R635-7): with separate campaigns that negative
    cannot block the other category, and it keeps this campaign off searches the
    other category's campaign is meant to take.

    Returns {"plan", "split", "campaigns": [{"package", "result"}]}; each
    "package" is the one category view preflight checks that campaign against
    (campaigns_findings). Sent by the host since round 639 as one request
    (merge_campaigns)."""
    groups = ad_groups(pkg)
    if len(groups) < 2:
        raise ValueError("One campaign per category needs at least two categories.")
    split = split_budget(pkg, tier_budget, groups, budgets)   # round 757: typed budgets only, each above zero
    stored = (pkg.get("category") or {}).get("groups") or []
    out = []
    for i, (g, part) in enumerate(zip(groups, split)):
        own = stored[i].get("negatives") if i < len(stored) and isinstance(stored[i], dict) else None
        negs = [n for n in own if isinstance(n, str)] if isinstance(own, list) else list(g.get("negatives") or [])
        view = {k: v for k, v in g.items() if k != "groups"}
        view["negatives"] = negs
        sub = dict(pkg, category=view, tiers=[float(part["budget"])])
        sub.pop("negatives_dropped", None)
        # Round 995 (decisions Nov 30, item 3): a version saved themed sends each
        # category's themed ad groups inside that category's own campaign (the
        # category's own negatives on its first group, so one list per campaign,
        # named after the category). preflight(sub, result) then holds that build
        # to themed_ad_groups(sub) exactly, as campaigns_findings runs it.
        cats = themed_ad_groups(sub) if structure_themed(pkg) else None
        result = build_operations(sub, part["budget"], customer_id, bid_strategy=bid_strategy, cpc_bid=cpc_bid,
                                  categories=cats, extra_negatives=pkg.get("estimate_negatives") or (),
                                  name=f"{g.get('name')}: {_money(part['budget'])} plan")
        out.append({"package": sub, "result": result})
    return {"plan": Decimal(_cents(tier_budget, "tier budget")) / 100, "split": split,
            "campaigns": out, "groups": [g.get("name") for g in groups], "source": pkg}


def campaigns_findings(built):
    """Round 635: the checks for build_campaigns. The full preflight for every
    campaign, each finding's `where` prefixed with its campaign; and for the whole:
    at least two campaigns, one per category of push.ad_groups in order (review
    R635-6), the campaign budgets adding up to the plan, the plan itself between
    $500 and the cap (review R635-3: splitting never gets around the cap), the
    plan one of the estimate's plans (a warning, review R635-4), and no two
    campaigns with the same name."""
    findings = []
    def add(level, code, message, where="campaigns"):
        findings.append({"level": level, "code": code, "message": message, "where": where})
    camps = built.get("campaigns") if isinstance(built, dict) else None
    if not isinstance(camps, list) or len(camps) < 2:
        add("block", "campaigns_missing", "one campaign per category needs a campaign for each of at least two categories")
        return findings
    names, total = [], 0
    for c in camps:
        res = c.get("result") or {}
        camp = next((op["campaign_operation"]["create"].get("name") for op in res.get("operations", [])
                     if "campaign_operation" in op), "")
        names.append(camp)
        try:   # review R635 recheck: a broken amount is a finding, never an exception
            m = Decimal(str(res.get("summary", {}).get("monthly_budget")))
            total = total + int(m * 100) if m.is_finite() and total is not None else None
        except (InvalidOperation, ValueError, TypeError):
            total = None
        try:
            for x in preflight(c.get("package") or {}, res):
                if x.get("code") != ENGLISH_COPY_CODE:   # round 756: said once for the whole build, below
                    findings.append(dict(x, where=f"campaign {camp}: {x['where']}"))
        except (InvalidOperation, ArithmeticError, ValueError, TypeError, KeyError, AttributeError):
            add("block", "checks_failed", "the checks could not be run on this campaign, so it cannot be sent",
                f"campaign {camp}")
    src = built.get("source") if isinstance(built.get("source"), dict) else {}
    findings.extend(language_findings(src))   # round 756: once, not once a campaign
    try:
        want = [g.get("name") for g in ad_groups(src)] if src else None
    except ValueError:
        want = None
    have = [((c.get("package") or {}).get("category") or {}).get("name") for c in camps]
    if want is None or want != have:
        add("block", "groups_not_split", "the campaigns do not match the estimate's categories one for one, in order")
    plan = built.get("plan")
    try:
        plan = Decimal(str(plan))
    except (InvalidOperation, ValueError, TypeError):
        plan = None
    if plan is None or not plan.is_finite():
        add("block", "budget_missing", "the plan's monthly budget is missing from the build")
    else:
        if total is None or total != int(plan * 100):
            add("block", "budget_mismatch", (f"the campaign budgets add up to {_money(Decimal(total) / 100)}, "
                if total is not None else "a campaign budget cannot be read; ") + f"the plan is {_money(plan)}")
        cap = Decimal(str(src.get("max_budget_cap", TIER_CAP_DEFAULT)))
        if not TIER_MIN <= plan <= cap:
            add("block", "tier_out_of_range", f"{_money(plan)} a month is outside {_money(TIER_MIN)} to {_money(cap)}")
        tiers = [Decimal(str(t)) for t in (src.get("tiers") or [])]
        if tiers and plan not in tiers:
            add("warn", "tier_not_in_estimate", f"{_money(plan)} is not one of the estimate's plans")
    keys = [_name_key(n) for n in names]
    for n in sorted({n for n, k in zip(names, keys) if keys.count(k) > 1}, key=str):
        add("block", "duplicate_name", f"two campaigns in this build share the name {n!r} (case and spacing ignored)")
    return findings


# Round 637 (the owner's decision Oct 29 item 11, "one campaign per category", the
# send, package side): the campaigns build_campaigns makes, as ONE request, so the
# host's one send, one send log row pair and one read back cover every campaign.
_TEMP_RN = re.compile(r"customers/([0-9]{10})/([A-Za-z]+)/(-[1-9][0-9]{0,9})")   # fullmatch: a build's temporary name


def _renamed(value, names):
    """A copy of one operation with every temporary resource name swapped through
    `names` (references and resource_name alike). Plain ValueError for a
    temporary name the map does not hold."""
    if isinstance(value, dict):
        return {k: _renamed(v, names) for k, v in value.items()}
    if isinstance(value, list):
        return [_renamed(v, names) for v in value]
    if isinstance(value, str) and _TEMP_RN.fullmatch(value):
        if value not in names:
            raise ValueError("a campaign refers to a temporary resource name it never creates")
        return names[value]
    return value


def _op_counts(ops):
    """The build's counts, recounted from its operations (after the shared list
    plan has taken some out)."""
    counts = dict(campaigns=0, campaign_budgets=0, ad_groups=0, keywords=0, shared_sets=0, shared_negatives=0,
                  campaign_shared_sets=0, rsas=0, campaign_negatives=0, location_criteria=0, language_criteria=0)
    for op in ops:
        kind, b = _kind_and_body(op)
        if kind == "campaign":
            counts["campaigns"] += 1
        elif kind == "campaign_budget":
            counts["campaign_budgets"] += 1
        elif kind == "ad_group":
            counts["ad_groups"] += 1
        elif kind == "ad_group_criterion":
            counts["keywords"] += 1
        elif kind == "shared_set":
            counts["shared_sets"] += 1
        elif kind == "shared_criterion":
            counts["shared_negatives"] += 1
        elif kind == "campaign_shared_set":
            counts["campaign_shared_sets"] += 1
        elif kind == "ad_group_ad":
            counts["rsas"] += 1
        elif kind == "campaign_criterion":
            if b.get("negative"):
                counts["campaign_negatives"] += 1
            elif "language" in b:
                counts["language_criteria"] += 1
            else:
                counts["location_criteria"] += 1
    return counts


# Round 793 (campaign management survey Nov 12 2026, round 7, part 1; decisions Nov 12 item 13): the build
# document, estimator side. build_document turns what this file would send (build_operations' result, or
# merge_campaigns' for one campaign per category) into the version 1 build document of the survey's
# section 4.5, field by field, so campaign management can later compile it with its own writer. It is read
# from the operations themselves, so the document says exactly what the dry run shows and the send sends.
# Pure, standard library, nothing sends, no route. document_findings checks a document against the schema
# and the limits in the estimator's finding shape ({level, code, message, where}); a field the schema does
# not know is refused. Not in this part: campaign management's compile (part 2, with src/write/search.py
# growing a final URL per group, shared lists and several campaigns), assets, tracking, the client (D1).
DOCUMENT_SCHEMA = "build_document"
DOCUMENT_VERSION = 1
DOCUMENT_CAMPAIGNS_MAX = 10
DOCUMENT_NAME_MAX = NAME_MAX   # review R793-B2: the estimator's own 255 until both move to 128 (open question 48)
DOCUMENT_GROUPS_MAX = 100
DOCUMENT_KEYWORDS_MAX = 1000
DOCUMENT_CAMPAIGN_NEGATIVES_MAX = 500
_DOC_LANG = {1000: "en", 1003: "es"}
_DOC_KEYS = {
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


def _doc_lang_code(value):
    try:
        return _DOC_LANG.get(_language_id(value), "")
    except ValueError:
        return ""


def build_document(result, pkg, source=None):
    """The version 1 build document for a build_operations or merge_campaigns result (see above).
    `pkg` is the package the build came from (its estimate["copy_language"] gives the copy language,
    English when unset); `source` is the approved record ({estimate_id, version, approved_by,
    approved_at}) or None. Raises ValueError in plain words when the operations cannot be read, and
    for anything it would otherwise misread (review R793): a negative ad group keyword, an ad group or
    ad that is not paused, a keyword that is not enabled, a shape it does not expect."""
    if not isinstance(result, dict) or not isinstance(result.get("operations"), list):
        raise ValueError("The build has no operations to describe.")
    if not isinstance(pkg, dict):
        raise ValueError("The build document needs the package the build came from.")
    try:
        return _build_document(result, pkg, source)
    except (AttributeError, TypeError, KeyError, IndexError) as exc:
        raise ValueError("The build's operations cannot be read.") from exc


def _build_document(result, pkg, source):
    customer = _customer_digits(result.get("customer_id"))
    pending = [str(z) for z in result.get("pending_postal_codes") or []]
    budgets, camps, groups, lists, target = {}, {}, {}, {}, None
    order = []
    for op in result["operations"]:
        if not isinstance(op, dict) or len(op) != 1:
            raise ValueError("The build's operations cannot be read.")
        (kind, body), = op.items()
        c = (body or {}).get("create") if isinstance(body, dict) else None
        if not isinstance(c, dict):
            raise ValueError("The build's operations cannot be read.")
        if kind == "campaign_budget_operation":
            budgets[c.get("resource_name")] = int(c.get("amount_micros") or 0)
        elif kind == "campaign_operation":
            strategy = "MANUAL_CPC" if "manual_cpc" in c else "MAXIMIZE_CLICKS" if "target_spend" in c else ""
            net = c.get("network_settings") or {}
            camp = {"name": c.get("name"), "status": c.get("status"),
                    "budget": {"daily_micros": budgets.get(c.get("campaign_budget"))},
                    "bidding": {"strategy": strategy},
                    "networks": "GOOGLE_SEARCH" if net.get("target_google_search") and not any(
                        net.get(k) for k in ("target_search_network", "target_content_network",
                                             "target_partner_search_network")) else "OTHER",
                    "locations": {"ids": [], "excluded_ids": [], "radius": None, "pending_postal_codes": list(pending),
                                  "mode": (c.get("geo_target_type_setting") or {}).get("positive_geo_target_type")},
                    "negatives": {"keywords": [], "shared_lists": []}, "ad_groups": []}
            camps[c.get("resource_name")] = camp
            order.append(camp)
        elif kind == "campaign_criterion_operation":
            camp = camps.get(c.get("campaign"))
            if camp is None:
                raise ValueError("A campaign target names no campaign in the build.")
            if "language" in c:
                lang = int(str(c["language"].get("language_constant", "")).rsplit("/", 1)[-1] or 0)
                if target is not None and target != lang:
                    raise ValueError("The campaigns in one build must target one language.")
                target = lang
            elif "proximity" in c:
                pr = c["proximity"]
                gp = pr.get("geo_point") or {}
                camp["locations"]["radius"] = {"latitude_micro": gp.get("latitude_in_micro_degrees"),
                                               "longitude_micro": gp.get("longitude_in_micro_degrees"),
                                               "radius": pr.get("radius"), "units": pr.get("radius_units")}
            elif "location" in c:
                gid = str(c["location"].get("geo_target_constant", "")).rsplit("/", 1)[-1]
                camp["locations"]["excluded_ids" if c.get("negative") else "ids"].append(gid)
            elif "keyword" in c and c.get("negative"):
                camp["negatives"]["keywords"].append({"text": c["keyword"].get("text"),
                                                      "match": c["keyword"].get("match_type")})
            else:
                raise ValueError("A campaign target in the build is of a kind the document does not know.")
        elif kind == "ad_group_operation":
            camp = camps.get(c.get("campaign"))
            if camp is None:
                raise ValueError("An ad group names no campaign in the build.")
            if c.get("status") != "PAUSED":
                raise ValueError("An ad group in the build is not paused.")
            g = {"name": c.get("name"), "keywords": [], "ads": []}
            if c.get("cpc_bid_micros") is not None:
                g["cpc_bid_micros"] = int(c["cpc_bid_micros"])
                camp["bidding"]["cpc_bid_micros"] = int(c["cpc_bid_micros"])
            groups[c.get("resource_name")] = g
            camp["ad_groups"].append(g)
        elif kind == "ad_group_criterion_operation":
            g = groups.get(c.get("ad_group"))
            if g is None or not isinstance(c.get("keyword"), dict):
                raise ValueError("A keyword names no ad group in the build.")
            if c.get("negative") or c.get("status", "ENABLED") != "ENABLED":
                raise ValueError("An ad group keyword in the build is a negative or is not enabled.")
            g["keywords"].append({"text": c["keyword"].get("text"), "match": c["keyword"].get("match_type")})
        elif kind == "shared_set_operation":
            lists[c.get("resource_name")] = {"name": c.get("name"), "keywords": []}
        elif kind == "shared_criterion_operation":
            sl = lists.get(c.get("shared_set"))
            if sl is None or "keyword" not in c:
                raise ValueError("A list negative names no list in the build.")
            sl["keywords"].append({"text": c["keyword"].get("text"), "match": c["keyword"].get("match_type")})
        elif kind == "campaign_shared_set_operation":
            camp, sl = camps.get(c.get("campaign")), lists.get(c.get("shared_set"))
            if camp is None or sl is None:
                raise ValueError("A list is attached to something that is not in the build.")
            camp["negatives"]["shared_lists"].append(sl)
        elif kind == "ad_group_ad_operation":
            g = groups.get(c.get("ad_group"))
            ad = c.get("ad") or {}
            rsa = ad.get("responsive_search_ad") or {}
            if g is None:
                raise ValueError("An ad names no ad group in the build.")
            if c.get("status") != "PAUSED":
                raise ValueError("An ad in the build is not paused.")
            g["ads"].append({"headlines": [h.get("text") for h in rsa.get("headlines") or []],
                             "descriptions": [d.get("text") for d in rsa.get("descriptions") or []],
                             "path1": rsa.get("path1") or "", "path2": rsa.get("path2") or "",
                             "final_url": (ad.get("final_urls") or [""])[0]})
        else:
            raise ValueError(f"The build has an operation of a kind the document does not know ({kind[:40]}).")
    rows = (result.get("summary") or {}).get("campaigns") if isinstance(result.get("summary"), dict) else None
    for i, camp in enumerate(order):
        monthly = None
        if isinstance(rows, list) and i < len(rows) and isinstance(rows[i], dict):
            monthly = rows[i].get("monthly_budget")
        elif len(order) == 1:
            monthly = (result.get("summary") or {}).get("monthly_budget")
        camp["budget"]["monthly"] = str(monthly) if monthly is not None else None
    est = pkg.get("estimate") if isinstance(pkg.get("estimate"), dict) else {}
    copy_code = _doc_lang_code(est.get(COPY_LANGUAGE_KEY) or "English")
    src = source if isinstance(source, dict) else {}
    return {"schema": DOCUMENT_SCHEMA, "version": DOCUMENT_VERSION,
            "source": {k: src.get(k) for k in sorted(_DOC_KEYS["source"])},
            "account": {"platform": "google_ads", "customer_id": customer, "client_slug": None},
            "language": {"target": _DOC_LANG.get(target, ""), "copy": copy_code},
            "campaigns": order}


def document_findings(doc):
    """The schema and limit checks for a build document, as findings ({level, code, message, where});
    [] when it is ready for campaign management's compile. Never raises."""
    out = []

    def add(code, message, where="document", level="block"):
        f = {"level": level, "code": code, "message": message, "where": where}
        if len(out) < DOC_FINDINGS_MAX:
            out.append(f)
        elif level == "block" and not any(x["level"] == "block" for x in out):
            out[-1] = f   # round 817 (Codex C805-1): warnings filling the list never hide a block

    def keys(obj, kind, where):
        if not isinstance(obj, dict):
            add("doc_not_an_object", f"{where} is not a set of named fields", where)
            return False
        extra = sorted(set(obj) - _DOC_KEYS[kind])
        if extra:
            add("doc_unknown_field", f"{where} has a field the schema does not know: {', '.join(map(str, extra))[:120]}", where)
        return True

    def text(v, lo, hi, code, where, what):
        if not isinstance(v, str) or not lo <= len(v.strip()) <= hi or len(v) > hi:
            add(code, f"{what} must be text of {lo} to {hi} characters", where)
            return False
        return True

    def kw(k, where, negative=False):
        if not keys(k, "keyword", where):
            return
        t = k.get("text")
        if text(t, 1, KEYWORD_MAX_CHARS, "doc_keyword_text", where, "a keyword"):
            if len(t.split()) > KEYWORD_MAX_WORDS:
                add("doc_keyword_words", f"a keyword has at most {KEYWORD_MAX_WORDS} words", where)
            if not negative and any(ch in KEYWORD_BAD_CHARS for ch in t):   # review R793: the same set as preflight
                add("doc_keyword_chars", "a keyword has a character Google refuses", where)
        if k.get("match") not in ("EXACT", "PHRASE", "BROAD"):
            add("doc_match_type", "match must be EXACT, PHRASE or BROAD", where)

    try:
        if not keys(doc, "", "document"):
            return out
        if doc.get("schema") != DOCUMENT_SCHEMA or doc.get("version") != DOCUMENT_VERSION:
            add("doc_schema", f"schema must be {DOCUMENT_SCHEMA!r} version {DOCUMENT_VERSION}")
        if keys(doc.get("source"), "source", "source"):
            v = doc["source"].get("version")
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 1):
                add("doc_source_version", "source version must be a whole number from 1", "source")
        if keys(doc.get("account"), "account", "account"):
            a = doc["account"]
            if a.get("platform") != "google_ads":
                add("doc_platform", "only google_ads builds are known in version 1", "account")
            if not (isinstance(a.get("customer_id"), str) and re.fullmatch(r"[0-9]{10}", a["customer_id"])):
                add("doc_customer_id", "the account must be 10 digits", "account")
        if keys(doc.get("language"), "language", "language"):
            lg = doc["language"]
            if lg.get("target") not in ("en", "es") or lg.get("copy") not in ("en", "es"):
                add("doc_language", "language target and copy must each be en or es", "language")
            elif lg["target"] != lg["copy"]:
                add(ENGLISH_COPY_CODE, "the keywords and ads are in a language other than the language target",
                    "language", level="warn")
        camps = doc.get("campaigns")
        if not isinstance(camps, list) or not 1 <= len(camps) <= DOCUMENT_CAMPAIGNS_MAX:
            add("doc_campaigns", f"a build has 1 to {DOCUMENT_CAMPAIGNS_MAX} campaigns", "campaigns")
            return out
        names = set()
        for ci, c in enumerate(camps):
            w = f"campaign {ci + 1}"
            try:   # review R793: one odd field never hides the checks of the other campaigns
                _doc_campaign(c, w, names, add, keys, text, kw)
            except Exception:  # noqa: BLE001 - a finding, never an exception
                add("doc_unreadable", "this campaign could not be checked, so the document cannot be used", w)
    except Exception:  # noqa: BLE001 - a broken document is a finding, never an exception
        add("doc_unreadable", "the document could not be checked, so it cannot be used")
    return out


def _doc_campaign(c, w, names, add, keys, text, kw):
    """One campaign's checks for document_findings (review R793: split out so one campaign's odd field
    never hides the others)."""
    if not keys(c, "campaign", w):
        return
    if text(c.get("name"), 1, DOCUMENT_NAME_MAX, "doc_name", w, "a campaign name"):
        if c["name"].casefold() in names:
            add("doc_duplicate_name", "two campaigns have the same name", w)
        names.add(c["name"].casefold())
    if c.get("status") != "PAUSED":
        add("doc_not_paused", "a campaign is created paused", w)
    if c.get("networks") != "GOOGLE_SEARCH":
        add("doc_networks", "only Google Search is known in version 1", w)
    if keys(c.get("budget"), "budget", w + " budget"):
        d = c["budget"].get("daily_micros")
        if isinstance(d, bool) or not isinstance(d, int) or d <= 0 or d % 10000:
            add("doc_budget", "the daily budget must be above zero, in whole cents", w)
        else:   # review R793: the monthly amount is checked too, against the cap and 30.4 days
            try:
                m = Decimal(str(c["budget"].get("monthly")))
                ok = m.is_finite() and m > 0   # the plan's cap is the estimate's own (preflight's tier_out_of_range)
            except (InvalidOperation, ValueError, TypeError):
                ok = False
            if not ok:
                add("doc_budget_monthly", "the monthly budget must be an amount above zero", w)
            elif abs(Decimal(d) / 1_000_000 - m / _PREFLIGHT_DAYS_PER_MONTH) > Decimal("0.01"):
                add("budget_mismatch", "the daily budget is not the monthly budget divided by 30.4", w)
    if keys(c.get("bidding"), "bidding", w + " bidding"):
        b = c["bidding"]
        if b.get("strategy") not in ("MAXIMIZE_CLICKS", "MANUAL_CPC"):
            add("doc_bidding", "bidding must be MAXIMIZE_CLICKS or MANUAL_CPC", w)
        bid = b.get("cpc_bid_micros")
        if b.get("strategy") == "MANUAL_CPC" and bid is None:
            add("manual_cpc_without_bid", "manual bidding needs a bid", w)
        if bid is not None and (isinstance(bid, bool) or not isinstance(bid, int)
                                or not 0 < bid <= int(CPC_BID_MAX * 1_000_000)):
            add("doc_cpc_bid", "the bid must be above zero and at most the bid ceiling", w)
    if keys(c.get("locations"), "locations", w + " locations"):
        lo = c["locations"]
        ids, ex = lo.get("ids"), lo.get("excluded_ids")
        if not isinstance(ids, list) or not isinstance(ex, list) or not all(
                isinstance(i, str) and GEO_ID_RE.match(i) for i in ids + ex):
            add("doc_location_ids", "location ids are Google location ids", w)
        elif set(ids) & set(ex):
            add("doc_location_both", "a place is both targeted and excluded", w)
        r = lo.get("radius")
        if r is not None and keys(r, "radius", w + " radius"):
            units, rad = r.get("units"), r.get("radius")
            if units not in RADIUS_MAX or isinstance(rad, bool) or not isinstance(rad, (int, float)) \
                    or not 0 < rad <= RADIUS_MAX[units]:
                add("radius_out_of_range", "the radius is above zero and at most 500 miles or 800 kilometers", w)
            lat, lon = r.get("latitude_micro"), r.get("longitude_micro")
            if not isinstance(lat, int) or isinstance(lat, bool) or abs(lat) > 90_000_000 \
                    or not isinstance(lon, int) or isinstance(lon, bool) or abs(lon) > 180_000_000:
                add("doc_radius_center", "the radius center is not a place on the map", w)
        if not (isinstance(ids, list) and ids) and r is None:
            add("doc_no_location", "a campaign needs a place to show", w)
        if lo.get("mode") != "PRESENCE":
            add("doc_location_mode", "location mode is PRESENCE", w)
        if lo.get("pending_postal_codes"):   # review R793-B1: as preflight, a ZIP with no Google id yet
            add("postal_ids_pending", "some ZIP codes have no Google location id yet, so the area is not complete", w)
    if keys(c.get("negatives"), "negatives", w + " negatives"):
        ng = c["negatives"]
        nk, sls = ng.get("keywords"), ng.get("shared_lists")
        if not isinstance(nk, list):
            add("doc_campaign_negatives", "campaign negatives must be a list", w)
        else:
            if len(nk) > DOCUMENT_CAMPAIGN_NEGATIVES_MAX:   # review R793: Studio's limit, not Google's; preflight has none
                add("doc_campaign_negatives", f"more than {DOCUMENT_CAMPAIGN_NEGATIVES_MAX} campaign negatives, over what "
                    "campaign management takes today", w, level="warn")
            for k in nk:
                kw(k, w + " negatives", negative=True)
        if not isinstance(sls, list):
            add("doc_shared_lists", "shared lists must be a list", w)
        else:
            for sl in sls:
                if keys(sl, "shared_list", w + " shared list"):
                    text(sl.get("name"), 1, NAME_MAX, "doc_list_name", w, "a list name")
                    ks = sl.get("keywords")
                    if not isinstance(ks, list) or len(ks) > SHARED_LIST_MAX:
                        add("shared_list_too_large", f"a shared list holds at most {SHARED_LIST_MAX} negatives", w)
                    else:
                        for k in ks:
                            kw(k, w + " shared list", negative=True)
    gs = c.get("ad_groups")
    if not isinstance(gs, list) or not 1 <= len(gs) <= DOCUMENT_GROUPS_MAX:
        add("doc_ad_groups", f"a campaign has 1 to {DOCUMENT_GROUPS_MAX} ad groups", w)
        return
    gnames = set()
    for gi, g in enumerate(gs):
        gw = f"{w} ad group {gi + 1}"
        if not keys(g, "ad_group", gw):
            continue
        if text(g.get("name"), 1, DOCUMENT_NAME_MAX, "doc_name", gw, "an ad group name"):
            if g["name"].casefold() in gnames:
                add("doc_duplicate_name", "two ad groups in one campaign have the same name", gw)
            gnames.add(g["name"].casefold())
        bid = g.get("cpc_bid_micros")
        if bid is not None and (isinstance(bid, bool) or not isinstance(bid, int)
                                or not 0 < bid <= int(CPC_BID_MAX * 1_000_000)):
            add("doc_cpc_bid", "the bid must be above zero and at most the bid ceiling", gw)
        ks = g.get("keywords")
        if not isinstance(ks, list) or not ks:
            add("doc_keywords", "an ad group needs at least one keyword", gw)
        else:
            if len(ks) > DOCUMENT_KEYWORDS_MAX:   # review R793: Studio's limit, not Google's; preflight has none
                add("doc_keywords", f"more than {DOCUMENT_KEYWORDS_MAX} keywords in an ad group, over what campaign "
                    "management takes today", gw, level="warn")
            for k in ks:
                kw(k, gw)
        ads = g.get("ads")
        if not isinstance(ads, list) or not 1 <= len(ads) <= ADS_MAX:
            add("doc_ads", f"an ad group has 1 to {ADS_MAX} ads", gw)
            continue
        # Round 1047: up to three ads per ad group, each checked on its own. A one ad document keeps the
        # place it always had; with two or three ads each finding names its ad ("... ad 2"), exactly as
        # campaign management's check does (they must agree finding for finding, test_round805). Two ads
        # the same is a finding on the later one.
        seen_ads = set()
        for i, ad in enumerate(ads, 1):
            _doc_ad(ad, gw if len(ads) == 1 else f"{gw} ad {i}", seen_ads, add, keys, text)


def _doc_ad(ad, gw, seen_ads, add, keys, text):
    """One ad of a build document's ad group (see _doc_campaign)."""
    if not keys(ad, "ad", gw + " ad"):
        return
    hs, ds = ad.get("headlines"), ad.get("descriptions")
    _doc_ad_fields(ad, hs, ds, gw, add, text)
    if isinstance(hs, list) and isinstance(ds, list):   # after the ad's own findings, as campaign management
        same = (frozenset(str(h).casefold() for h in hs), frozenset(str(d).casefold() for d in ds))
        if same in seen_ads:
            add("doc_duplicate_ad", "two ads in one ad group have the same headlines and descriptions", gw)
        seen_ads.add(same)


def _doc_ad_fields(ad, hs, ds, gw, add, text):
    if not isinstance(hs, list) or not HEADLINES_MIN <= len(hs) <= HEADLINES_MAX:
        add("doc_headlines", f"an ad has {HEADLINES_MIN} to {HEADLINES_MAX} headlines", gw)
    else:
        for h in hs:
            text(h, 1, HEADLINE_MAX, "doc_headline", gw, "a headline")
        if len({str(h).lower() for h in hs}) != len(hs):   # review R793: the same comparison as preflight
            add("doc_duplicate_headline", "an ad repeats a headline", gw)
    if not isinstance(ds, list) or not DESCRIPTIONS_MIN <= len(ds) <= DESCRIPTIONS_MAX:
        add("doc_descriptions", f"an ad has {DESCRIPTIONS_MIN} to {DESCRIPTIONS_MAX} descriptions", gw)
    else:
        for d in ds:
            text(d, 1, DESCRIPTION_MAX, "doc_description", gw, "a description")
    p1, p2 = ad.get("path1"), ad.get("path2")
    if not isinstance(p1, str) or not isinstance(p2, str) or len(p1) > PATH_MAX or len(p2) > PATH_MAX:
        add("path_too_long", f"each display path is text of at most {PATH_MAX} characters", gw)
    elif p2 and not p1:
        add("path2_without_path1", "a second display path needs a first", gw)
    u = ad.get("final_url")
    if not isinstance(u, str) or not re.fullmatch(r"https?://[^\s/?#]+\.[^\s/?#]+[^\s]*", u, re.I) or len(u) > 2048:
        add("doc_final_url", "the final address must be a full web address", gw)
    elif not u.lower().startswith("https://"):   # review R793: preflight takes http; the survey proposes https
        add("doc_final_url_http", "the final address is not https", gw, level="warn")


def merge_campaigns(built):
    """Round 637: build_campaigns' campaigns as one request. The operations of
    each campaign follow each other in campaign order, unchanged except that
    every temporary resource name is numbered again from -1 across the whole
    request, so no two campaigns share one (Google refuses that, and the read
    back maps each temporary name to one real one). The summary keeps the plan
    as monthly_budget, the sum of the daily budgets, and one row per campaign
    ({name, category, monthly_budget, daily_budget, share, by}) in order.
    Every campaign must be for the same account, bid strategy and area.
    Raises ValueError in plain words."""
    camps = built.get("campaigns") if isinstance(built, dict) else None
    if not isinstance(camps, list) or len(camps) < 2:
        raise ValueError("One campaign per category needs a campaign for each of at least two categories.")
    split = built.get("split")
    if not isinstance(split, list) or len(split) != len(camps):
        raise ValueError("The build's split does not match its campaigns.")
    if not all(isinstance(c, dict) for c in camps) or not all(isinstance(p, dict) for p in split):
        raise ValueError("The build's campaigns cannot be read.")
    ids = iter(range(-1, -10**9, -1))
    ops, rows, pending, cid, bid = [], [], None, None, None
    statuses = set()
    for c, part in zip(camps, split):
        res = c.get("result") if isinstance(c, dict) else None
        if not isinstance(res, dict) or not isinstance(res.get("operations"), list) or not all(
                isinstance(op, dict) and len(op) == 1 and isinstance(next(iter(op.values())), dict)
                and isinstance(next(iter(op.values())).get("create"), dict) for op in res["operations"]):
            raise ValueError("A campaign in the build has no readable operations.")
        summ = res.get("summary") if isinstance(res.get("summary"), dict) else {}
        if cid is None:
            cid, bid, pending = res.get("customer_id"), summ.get("bid_strategy"), list(res.get("pending_postal_codes") or [])
        elif res.get("customer_id") != cid:
            raise ValueError("Every campaign must go to the same account.")
        elif summ.get("bid_strategy") != bid:
            raise ValueError("Every campaign must use the same bid strategy.")
        elif list(res.get("pending_postal_codes") or []) != pending:
            raise ValueError("Every campaign must target the same area.")
        names = {}
        for op in res["operations"]:
            rn = _kind_and_body(op)[1].get("resource_name")
            if isinstance(rn, str) and _TEMP_RN.fullmatch(rn):
                if rn in names:
                    raise ValueError("A campaign creates the same temporary resource name twice.")
                m = _TEMP_RN.fullmatch(rn)
                if m.group(1) != cid:
                    raise ValueError("Every campaign must go to the same account.")
                names[rn] = f"customers/{cid}/{m.group(2)}/{next(ids)}"
        camp_ops = [_renamed(op, names) for op in res["operations"]]
        ops += camp_ops
        statuses.update(summ.get("statuses") or [])
        name = next((op["campaign_operation"]["create"].get("name") for op in camp_ops if "campaign_operation" in op), "")
        rows.append({"name": name, "category": part.get("name"), "monthly_budget": summ.get("monthly_budget"),
                     "daily_budget": summ.get("daily_budget"), "share": str(part.get("share")), "by": part.get("by")})
    try:
        plan = Decimal(_cents(built.get("plan"), "plan")) / 100
        dailies = [Decimal(str(r["daily_budget"])) for r in rows]
    except (ValueError, ArithmeticError, TypeError):
        raise ValueError("The plan or a campaign budget in the build cannot be read.") from None
    if not all(d.is_finite() and d > 0 for d in dailies):
        raise ValueError("The plan or a campaign budget in the build cannot be read.")
    daily = sum(dailies, Decimal(0))
    return {
        "customer_id": cid,
        "operations": ops,
        "pending_postal_codes": pending,
        "summary": {
            "counts": _op_counts(ops),
            "daily_budget": float(daily),
            "monthly_budget": int(plan) if plan == plan.to_integral_value() else float(plan),
            "bid_strategy": bid,
            "statuses": sorted(statuses),
            "campaigns": rows,
        },
    }


def campaign_parts(result):
    """Round 637: a merged request's operations back into one list per campaign,
    in campaign order, by what each operation refers to (never by position, so
    the shared list plan taking operations out cannot shift a campaign's border):
    the budget by the campaign that uses it, criteria and ad groups by their
    campaign, keywords and ads by their ad group, a list and its negatives by
    the campaign it is attached to. Returns [{"campaign", "name", "operations"}].
    Raises ValueError when any operation cannot be placed, or a list created in
    the request is attached to two campaigns."""
    ops = result.get("operations") if isinstance(result, dict) else None
    if not isinstance(ops, list):
        raise ValueError("The request has no operations.")
    camps, budget_of, group_of, list_of = [], {}, {}, {}
    for op in ops:
        kind, b = _kind_and_body(op)
        if kind == "campaign":
            if b.get("resource_name") in [c["campaign"] for c in camps]:
                raise ValueError("Two campaigns in the request share a resource name.")
            camps.append({"campaign": b.get("resource_name"), "name": b.get("name"), "operations": []})
            if b.get("campaign_budget") in budget_of:
                raise ValueError("Two campaigns in the request share a budget.")
            budget_of[b.get("campaign_budget")] = b.get("resource_name")
        elif kind == "ad_group":
            group_of[b.get("resource_name")] = b.get("campaign")
        elif kind == "campaign_shared_set":
            if b.get("shared_set") in list_of and list_of[b.get("shared_set")] != b.get("campaign"):
                created = any(_kind_and_body(o)[0] == "shared_set" and _kind_and_body(o)[1].get("resource_name")
                              == b.get("shared_set") for o in ops)
                if created:
                    raise ValueError("A negative list created in the request is attached to two campaigns.")
            list_of.setdefault(b.get("shared_set"), b.get("campaign"))
    index = {c["campaign"]: c for c in camps}
    for i, op in enumerate(ops, 1):
        kind, b = _kind_and_body(op)
        if kind == "campaign":
            owner = b.get("resource_name")
        elif kind == "campaign_budget":
            owner = budget_of.get(b.get("resource_name"))
        elif kind in ("campaign_criterion", "ad_group", "campaign_shared_set"):
            owner = b.get("campaign")
        elif kind in ("ad_group_criterion", "ad_group_ad"):
            owner = group_of.get(b.get("ad_group"))
        elif kind == "shared_set":
            owner = list_of.get(b.get("resource_name"))
        elif kind == "shared_criterion":
            owner = list_of.get(b.get("shared_set"))
        else:
            owner = None
        if owner not in index:
            raise ValueError(f"Operation {i} ({kind}) belongs to no campaign in the request.")
        index[owner]["operations"].append(op)
    return camps


_NOT_READ = object()


def merged_findings(built, result, *, shared_lists=_NOT_READ, estimate_date=None):
    """Round 637: the checks on the merged request as it will be sent.

    Review R637-1 to R637-3: the request must be exactly the one the build gives:
    merge_campaigns(built), and, when the sending step planned the shared lists
    (`shared_lists` given: the account's lists as it read them, with the same
    estimate date), reconcile_shared_lists of that with the same rows. Account,
    operations and pending ZIP codes are compared whole, so nothing can be
    added, dropped, moved, retargeted or sent to another account without a
    block. Then every campaign is checked again on its own part, with the full
    preflight against its own category view and its own build's pending ZIP
    codes, each finding's `where` naming the campaign; and the whole: the
    request within Google's operation limit and the campaign budgets adding up
    to the plan. Never raises; anything unreadable blocks."""
    findings = []
    def add(code, message, where="campaigns"):
        findings.append({"level": "block", "code": code, "message": message, "where": where})
    camps = built.get("campaigns") if isinstance(built, dict) else None
    if not isinstance(camps, list) or len(camps) < 2 or not all(
            isinstance(c, dict) and isinstance(c.get("result"), dict) for c in camps):
        add("campaigns_missing", "one campaign per category needs a campaign for each of at least two categories")
        return findings
    try:
        want = merge_campaigns(built)
        if shared_lists is not _NOT_READ:
            want, planned = reconcile_shared_lists(want, shared_lists, estimate_date=estimate_date)
            if planned:
                return findings + [dict(x, where=f"campaigns: {x['where']}") for x in planned]
    except ValueError as exc:
        add("build_broken", f"the build cannot be made into one request: {str(exc)[:200]}")
        return findings
    except Exception:  # noqa: BLE001 - anything odd in the build blocks, never raises
        add("build_broken", "the build cannot be made into one request")
        return findings
    if not isinstance(result, dict):
        add("request_broken", "the request cannot be read")
        return findings
    for key, what in (("customer_id", "account"), ("pending_postal_codes", "ZIP codes waiting for Google ids"),
                      ("operations", "operations")):
        if json.dumps(result.get(key), sort_keys=True, default=str) != json.dumps(want.get(key), sort_keys=True, default=str):
            add("request_changed", f"the request's {what} are not the ones built", "campaigns")
    if findings:
        return findings
    try:
        parts = campaign_parts(want)
    except ValueError as exc:
        add("request_broken", f"the request cannot be split back into its campaigns: {str(exc)[:200]}")
        return findings
    except Exception:  # noqa: BLE001
        add("request_broken", "the request cannot be split back into its campaigns")
        return findings
    if len(parts) != len(camps):
        add("request_broken", "the request does not hold one campaign per category built")
        return findings
    ops = want.get("operations") or []
    if len(ops) > OPERATIONS_MAX:
        add("too_many_operations", f"{len(ops):,} operations, Google allows {OPERATIONS_MAX:,} in one request", "build")
    total = 0
    for c, p in zip(camps, parts):
        res = c["result"]
        summ = dict(res.get("summary") or {})
        summ["counts"] = _op_counts(p["operations"])
        sub = {"customer_id": res.get("customer_id"), "operations": p["operations"],
               "pending_postal_codes": list(res.get("pending_postal_codes") or []), "summary": summ}
        try:
            for x in preflight(c.get("package") or {}, sub):
                if x.get("level") == "block":
                    findings.append(dict(x, where=f"campaign {p['name']}: {x['where']}"))
        except Exception:  # noqa: BLE001
            add("checks_failed", "the checks could not be run on this campaign, so it cannot be sent", f"campaign {p['name']}")
        try:
            m = Decimal(str(summ.get("monthly_budget")))
            total = total + int(m * 100) if m.is_finite() and total is not None else None
        except (InvalidOperation, ValueError, TypeError):
            total = None
    try:
        plan = Decimal(str(built.get("plan")))
        plan_cents = int(plan * 100) if plan.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        plan_cents = None
    if plan_cents is None or total != plan_cents:
        add("budget_mismatch", "the campaign budgets do not add up to the plan")
    return findings


def sent_parts(result, names):
    """Round 637: what each campaign of a done merged send became, for the sent
    record: [{campaign_name, campaign, budget, ad_groups, monthly_budget,
    daily_budget}] in campaign order, with Google's resource names. `names` is
    Google's answer, one resource name per operation in send order. Raises
    ValueError when the answer does not cover every operation."""
    ops = result.get("operations") if isinstance(result, dict) else None
    if not isinstance(ops, list) or not isinstance(names, (list, tuple)) or len(names) != len(ops) \
            or not all(isinstance(n, str) and n for n in names):
        raise ValueError("Google's answer does not cover every operation.")
    real = {id(op): n for op, n in zip(ops, names)}
    rows = (result.get("summary") or {}).get("campaigns") or []
    out = []
    try:
        parts = campaign_parts(result)
    except ValueError:
        raise
    except Exception:  # noqa: BLE001 - plain words only
        raise ValueError("The request cannot be split back into its campaigns.") from None
    for i, p in enumerate(parts):
        got = {"campaign_name": p["name"], "campaign": "", "budget": "", "ad_groups": [],
               "monthly_budget": None, "daily_budget": None}
        for op in p["operations"]:
            kind = _kind_and_body(op)[0]
            if kind == "campaign":
                got["campaign"] = real[id(op)]
            elif kind == "campaign_budget":
                got["budget"] = real[id(op)]
            elif kind == "ad_group":
                got["ad_groups"].append(real[id(op)])
        row = rows[i] if i < len(rows) and isinstance(rows[i], dict) and rows[i].get("name") == p["name"] else {}
        got["monthly_budget"], got["daily_budget"] = row.get("monthly_budget"), row.get("daily_budget")
        got["ad_groups"] = got["ad_groups"][:100]
        out.append(got)
    return out


def _group_segments(ops):
    """Review R634-1: what each ad group of a build holds, by position (the build
    writes an ad group, then its keywords, its shared list and its ad, before the
    next ad group): keywords {(text lower, match type)}, its list's negatives,
    whether a list is created or an existing one attached, and its ads in order,
    each as (headlines, descriptions, final URLs) (round 1047: "ads", up to three),
    with the set of (path1, path2) they use in "paths"."""
    out, cur = [], None
    for op in ops:
        kind, b = _kind_and_body(op)
        if kind == "ad_group":
            cur = {"keywords": set(), "negatives": set(), "list_built": False, "list_reused": False, "ads": [],
                   "paths": set(),
                   "rn": b.get("resource_name"), "stray": False}
            out.append(cur)
            continue
        if kind in ("ad_group_criterion", "ad_group_ad") and (cur is None or b.get("ad_group") != cur["rn"]):
            # Review N994-1: a keyword or an ad for another ad group than the one it
            # follows (or after the campaign's own negatives) would be sent where this
            # check does not look, so it never matches.
            for seg in out:
                if seg["rn"] == b.get("ad_group"):
                    seg["stray"] = True
            if cur is not None:
                cur["stray"] = True
            continue
        if cur is None:
            continue
        elif kind == "ad_group_criterion" and "keyword" in b:
            cur["keywords"].add((str(b["keyword"].get("text", "")).lower(), b["keyword"].get("match_type")))
        elif kind == "shared_set":
            cur["list_built"] = True
        elif kind == "shared_criterion" and "keyword" in b:
            cur["negatives"].add((str(b["keyword"].get("text", "")).lower(), b["keyword"].get("match_type")))
        elif kind == "campaign_shared_set" and not cur["list_built"]:
            cur["list_reused"] = True
        elif kind == "ad_group_ad":
            ad = b.get("ad") or {}
            rsa = ad.get("responsive_search_ad") or {}
            cur["ads"].append(([h.get("text", "") for h in rsa.get("headlines") or []],
                               [d.get("text", "") for d in rsa.get("descriptions") or []],
                               list(ad.get("final_urls") or [])))
            cur["paths"].add((rsa.get("path1") or "", rsa.get("path2") or ""))
        elif kind == "campaign_criterion":
            cur = None   # the estimate's own negatives follow the last ad group
    return out


def _blocker(keywords):
    """Round 632: fn(text, match_type) -> (keyword, owner) of the first keyword the
    negative would block, or None. `keywords` is [(text, owner)]. Built once per
    category, so a merge of large categories stays fast."""
    norm = [(_norm(t), t, o) for t, o in keywords]
    exact = {}
    for pn, t, o in norm:
        exact.setdefault(pn, (t, o))
    big = "\n" + "\n".join(" " + pn + " " for pn, _t, _o in norm) + "\n"
    by_word = {}
    for pn, t, o in norm:
        ws = frozenset(pn.split())
        for w in ws:
            by_word.setdefault(w, []).append((ws, t, o))

    def hit(text, mt):
        nn = _norm(text)
        if not nn:
            return None
        if mt == "EXACT":
            return exact.get(nn)
        if mt == "PHRASE":
            pad = " " + nn + " "
            if pad not in big:
                return None
            return next(((t, o) for pn, t, o in norm if pad in " " + pn + " "), None)
        if mt == "BROAD":
            words = set(nn.split())
            first = min(words, key=lambda w: len(by_word.get(w, ())))
            return next(((t, o) for ws, t, o in by_word.get(first, ()) if words <= ws), None)
        return None
    return hit


def _broad_hits(positives, negs):
    """Broad negatives block a keyword when every word of the negative is among the keyword's words, any order."""
    hits = []
    pos_words = [(p, set(p.lower().split())) for p in positives]
    for n, mt in negs:
        if mt != "BROAD":
            continue
        words = set(n.lower().split())
        if not words:
            continue
        for p, pw in pos_words:
            if words <= pw:
                hits.append((n, p))
    return hits


def _segment_findings(groups, ops, pkg, add, themed=False):
    """Review R634-1 (round 994: shared with the themed build): each ad group of the
    build holds exactly what `groups` gives it, by position: its keywords, its own
    list's negatives, its ads and final URL. Adds a groups_not_split block per ad
    group that differs. Round 1047: its ads are exactly group_ads (the library ad,
    then its variants, in order), all with the group's final URL and one pair of
    paths; a missing, extra, changed or reordered ad is a difference."""
    url = str((pkg.get("estimate") or {}).get("url") or "").strip()
    lang = _ad_language(pkg)
    segs = _group_segments(ops)
    for g, seg in zip(groups, segs):
        diffs = []
        kws = {(t.lower(), m) for t, m in (parse_keyword(p) for p in g.get("positives") or [])}
        if kws != seg["keywords"] or seg.get("stray"):
            diffs.append("keywords")
        if seg["list_built"] and {(t.lower(), m) for t, m in _dedupe_negatives(g.get("negatives") or [])} != seg["negatives"]:
            diffs.append("negatives")
        if not seg["list_built"] and not seg["list_reused"] and _dedupe_negatives(g.get("negatives") or []):
            diffs.append("negatives")
        if themed and (seg["list_built"] or seg["list_reused"]) and not _dedupe_negatives(g.get("negatives") or []):
            # round 994: only the category's first themed ad group carries its list
            diffs.append("negatives")
        try:   # review B994-1: an ad that cannot be read is a difference, never an exception
            urls = [str(g.get("final_url") or "").strip() or url]
            want_ads = [(list(h), list(d), urls) for h, d in group_ads(g, lang)]
            if seg["ads"] != want_ads or len(seg["paths"]) > 1:
                diffs.append("ads")
        except (AttributeError, TypeError, ValueError):
            diffs.append("ads")
        if diffs:
            add("block", "groups_not_split", f"ad group {g.get('name')!r} does not match the estimate "
                f"({', '.join(diffs)} differ from the printed estimate)", f"ad group {g.get('name')}")
    if themed and len(segs) != len(groups):
        add("block", "groups_not_split", f"the build has {len(segs)} ad groups, the estimate {len(groups)}", "build")


def preflight(pkg, result):
    """Deterministic checks over the operations that would be sent."""
    findings = []
    def add(level, code, message, where):
        findings.append({"level": level, "code": code, "message": message, "where": where})

    ops = result.get("operations", [])
    ag_names, ag_bids = {}, {}
    positives, negs = [], []
    seen_kw = set()
    names = {"campaign": [], "ad_group": [], "shared_set": []}
    shared_counts, shared_names = {}, {}
    group_ad_keys = {}   # round 1047: ad group -> [(headlines, descriptions) case blind] of its ads
    budget_micros = None
    manual_cpc = False
    locations = 0
    site = _site_of((pkg.get("estimate") or {}).get("url"))   # round 581: ads stay on the business's own site
    findings.extend(language_findings(pkg))   # round 756: English keywords and ads under another language target

    # Round 634 (slice 3): several categories send one ad group each. The
    # build must hold exactly the ad groups ad_groups(pkg) gives, in order, so a
    # caller can never send one merged ad group (or the stored groups unedited)
    # for several categories. A package that cannot be read this way never sends.
    cat = pkg.get("category") if isinstance(pkg.get("category"), dict) else {}
    groups = cat.get("groups")
    want = None
    try:
        want = [g.get("name") for g in ad_groups(pkg)] if isinstance(groups, list) and len(groups) > 1 else None
    except ValueError as exc:
        add("block", "groups_unreadable", f"{exc} Open the estimate again and save a new version", "build")
    if want is None and groups is not None and not (isinstance(groups, list) and len(groups) <= 1 and
                                                    all(isinstance(g, dict) for g in groups)):
        if not any(x["code"] == "groups_unreadable" for x in findings):
            add("block", "groups_unreadable", "The estimate's categories cannot be read. Open the estimate again and "
                "save a new version", "build")
    elif want is None and pkg.get("negatives_dropped") is not None:
        add("block", "groups_unreadable", "The estimate is marked as several categories but lists fewer than two. "
            "Open the estimate again and save a new version", "build")
    # Round 994: a build of the themed ad groups (themed_ad_groups) is the other build
    # the estimate allows. It must hold exactly those ad groups, in order, each with
    # exactly its keywords, its ad and final URL, and the category's list on the first
    # group of the category only. A build that is neither this nor the per category
    # build is judged as before.
    built = [_kind_and_body(op)[1].get("name") for op in ops if "ad_group_operation" in op]
    themed = None
    if not any(x["code"] == "groups_unreadable" for x in findings):
        try:
            themed = themed_ad_groups(pkg)
        except Exception:  # noqa: BLE001 - an estimate that cannot be split is judged as before
            themed = None
    themed_match = themed is not None and built == [g.get("name") for g in themed]
    if themed_match and (len(themed) > 1 or structure_themed(pkg)) and built != want:
        _segment_findings(themed, ops, pkg, add, themed=True)
    elif structure_themed(pkg) and not themed_match:
        # Round 994: an estimate saved to send its themed ad groups sends exactly them.
        add("block", "groups_not_split", "this estimate sends its themed ad groups"
            + (f" ({', '.join(map(str, (g.get('name') for g in themed)))})" if themed else "")
            + f"; the build has {len(built)} ad groups that are not those", "build")
    elif want is not None:
        if built != want:
            add("block", "groups_not_split", f"the estimate has {len(want)} categories, so the build needs one ad group "
                f"for each ({', '.join(map(str, want))}); it has {len(built)}", "build")
        else:
            # Review R634-1: each ad group must hold exactly what ad_groups(pkg) gives
            # it (the printed estimate): its keywords, its own list's negatives, its
            # ad and final URL. A list reused from the account after the live check
            # (reconcile_shared_lists) has no creates left in the build; it was
            # matched on these same negatives before it was reused.
            _segment_findings(ad_groups(pkg), ops, pkg, add)

    if len(ops) > OPERATIONS_MAX:
        add("block", "too_many_operations", f"{len(ops):,} operations, Google allows {OPERATIONS_MAX:,} in one request", "build")

    for op in ops:
        kind, b = _kind_and_body(op)
        if kind == "campaign_budget":
            budget_micros = b.get("amount_micros")
        elif kind == "campaign":
            names["campaign"].append(b.get("name"))
            manual_cpc = manual_cpc or "manual_cpc" in b
            if b.get("status") != "PAUSED":
                add("block", "not_paused", f"campaign status is {b.get('status')}, must be PAUSED", f"campaign {b.get('name')}")
        elif kind == "campaign_criterion" and not b.get("negative"):
            if "proximity" in b:
                locations += 1
                p = b["proximity"]
                units = p.get("radius_units")
                radius = p.get("radius")
                limit = RADIUS_MAX.get(units)
                where = f"proximity {radius} {str(units).lower()}"
                if limit is None:
                    add("block", "radius_out_of_range", f"radius units {units!r} must be MILES or KILOMETERS", where)
                elif not isinstance(radius, (int, float)) or not math.isfinite(radius) or not 0 < radius <= limit:
                    add("block", "radius_out_of_range", f"radius must be above 0 and at most {limit} {units.lower()}", where)
                g = p.get("geo_point", {})
                lat, lng = g.get("latitude_in_micro_degrees"), g.get("longitude_in_micro_degrees")
                if not isinstance(lat, int) or not -90_000_000 <= lat <= 90_000_000:
                    add("block", "latitude_out_of_range", f"latitude {lat} micro degrees is outside plus or minus 90 degrees", where)
                if not isinstance(lng, int) or not -180_000_000 <= lng <= 180_000_000:
                    add("block", "longitude_out_of_range", f"longitude {lng} micro degrees is outside plus or minus 180 degrees", where)
            elif "location" in b:
                locations += 1
        elif kind == "campaign_criterion" and b.get("negative") and "keyword" in b:
            kw = b["keyword"]
            negs.append((kw.get("text", ""), kw.get("match_type")))
            for why in _text_problems(kw.get("text", "")):
                add("block", "bad_negative_text", f"campaign negative {why}", f"campaign negative {kw.get('text', '')!r}")
        elif kind == "ad_group":
            ag_names[b.get("resource_name")] = b.get("name")
            ag_bids[b.get("name")] = b.get("cpc_bid_micros")
            names["ad_group"].append(b.get("name"))
            if b.get("status") != "PAUSED":
                add("block", "not_paused", f"ad group status is {b.get('status')}, must be PAUSED", f"ad group {b.get('name')}")
        elif kind == "shared_set":
            names["shared_set"].append(b.get("name"))
            shared_names[b.get("resource_name")] = b.get("name")
        elif kind == "ad_group_criterion" and "keyword" in b:
            kw = b["keyword"]
            text, mt = kw.get("text", ""), kw.get("match_type")
            where = f"ad group {ag_names.get(b.get('ad_group'), b.get('ad_group'))}, keyword {text!r} {mt}"
            positives.append(text)
            for why in _text_problems(text):
                add("block", "bad_keyword_text", f"keyword {why}", where)
            if len(text) > KEYWORD_MAX_CHARS:
                add("block", "keyword_too_long", f"keyword is {len(text)} characters, limit is {KEYWORD_MAX_CHARS}", where)
            if len(text.split()) > KEYWORD_MAX_WORDS:
                add("block", "keyword_too_many_words", f"keyword has {len(text.split())} words, limit is {KEYWORD_MAX_WORDS}", where)
            key = (b.get("ad_group"), text.lower(), mt)
            if key in seen_kw:
                add("warn", "duplicate_keyword", "same keyword text and match type appears twice in this ad group", where)
            seen_kw.add(key)
        elif kind == "shared_criterion" and "keyword" in b:
            kw = b["keyword"]
            negs.append((kw.get("text", ""), kw.get("match_type")))
            ss = b.get("shared_set")
            shared_counts[ss] = shared_counts.get(ss, 0) + 1
            for why in _text_problems(kw.get("text", "")):
                add("block", "bad_negative_text", f"negative {why}",
                    f"shared list {shared_names.get(ss, ss)}, negative {kw.get('text', '')!r}")
        elif kind == "ad_group_ad":
            ag = ag_names.get(b.get("ad_group"), b.get("ad_group"))
            if b.get("status") != "PAUSED":
                add("block", "not_paused", f"ad status is {b.get('status')}, must be PAUSED", f"ad in ad group {ag}")
            ad = b.get("ad", {})
            urls = ad.get("final_urls") or []
            if not urls or not all(re.match(r"^https?://[^\s/]+\.[^\s]+", u or "", re.I) for u in urls):
                add("block", "bad_final_url", f"final URL must be a full http or https address, got {urls!r}", f"ad in ad group {ag}")
            elif not all(_url_clean(u) for u in urls):   # round 326 review: no sign in details, hidden characters or non ASCII host
                add("block", "bad_final_url", f"final URL must not carry a user name, a password, hidden characters or a non ASCII host, got {urls!r}", f"ad in ad group {ag}")
            elif not site:
                add("block", "final_url_off_site", "the estimate has no website address of the business's own to check the final URL "
                    "against (missing, not a plain web address, an IP address, or a shared host with no page of its own); "
                    "add the business's website to the estimate", f"ad in ad group {ag}")
            else:
                label = site["host"] + site["path"]
                scope = "one of its subdomains" if site["subdomains"] else "a page under it"
                for u in urls:
                    if not on_site(u, site):
                        add("block", "final_url_off_site", f"final URL {u!r} is not on the business's website {label} "
                            f"(the estimate's address or {scope})", f"ad in ad group {ag}")
            rsa = ad.get("responsive_search_ad", {})
            heads = [h.get("text", "") for h in rsa.get("headlines", [])]
            descs = [d.get("text", "") for d in rsa.get("descriptions", [])]
            # Round 1047: up to ADS_MAX ads per ad group, never two the same (checked after the loop).
            group_ad_keys.setdefault(b.get("ad_group"), []).append(
                (frozenset(" ".join(str(h).split()).lower() for h in heads),
                 frozenset(" ".join(str(d).split()).lower() for d in descs)))
            if len(heads) < HEADLINES_MIN:
                add("block", "too_few_headlines", f"{len(heads)} headlines, need at least {HEADLINES_MIN}", f"ad in ad group {ag}")
            if len(heads) > HEADLINES_MAX:
                add("block", "too_many_headlines", f"{len(heads)} headlines, limit is {HEADLINES_MAX}", f"ad in ad group {ag}")
            if len(descs) < DESCRIPTIONS_MIN:
                add("block", "too_few_descriptions", f"{len(descs)} descriptions, need at least {DESCRIPTIONS_MIN}", f"ad in ad group {ag}")
            if len(descs) > DESCRIPTIONS_MAX:
                add("block", "too_many_descriptions", f"{len(descs)} descriptions, limit is {DESCRIPTIONS_MAX}", f"ad in ad group {ag}")
            for label, items in (("headline", heads), ("description", descs)):
                seen = set()
                for n, t in enumerate(items, 1):
                    where = f"ad in ad group {ag}, {label} {n} {t!r}"
                    bad = _ad_text_problem(t)
                    if bad:   # round 326 review: feed text must not slip customizer braces or symbols into an ad
                        add("block", "bad_ad_text", f"{label} {bad}", where)
                    key = " ".join(t.split()).lower()
                    if not key:
                        add("block", f"empty_{label}", f"{label} is empty", where)
                    elif key in seen:
                        add("block", f"duplicate_{label}", f"same {label} appears twice (case ignored)", where)
                    seen.add(key)
            for n, h in enumerate(heads, 1):
                where = f"ad in ad group {ag}, headline {n} {h!r}"
                if len(h) > HEADLINE_MAX:
                    add("block", "headline_too_long", f"headline is {len(h)} characters, limit is {HEADLINE_MAX}", where)
                if "!" in h:
                    add("block", "headline_exclamation", "Google does not allow exclamation marks in headlines", where)
                for w in re.findall(r"\b[A-Z]{4,}\b", h):
                    add("warn", "excessive_caps", f"{w!r} is in all caps; Google may flag excessive capitalization", where)
            for n, d in enumerate(descs, 1):
                where = f"ad in ad group {ag}, description {n} {d!r}"
                if len(d) > DESCRIPTION_MAX:
                    add("block", "description_too_long", f"description is {len(d)} characters, limit is {DESCRIPTION_MAX}", where)
                for w in re.findall(r"\b[A-Z]{4,}\b", d):
                    add("warn", "excessive_caps", f"{w!r} is in all caps; Google may flag excessive capitalization", where)
            for p in ("path1", "path2"):
                v = rsa.get(p, "") or ""
                if len(v) > PATH_MAX:
                    add("block", "path_too_long", f"{p} is {len(v)} characters, limit is {PATH_MAX}", f"ad in ad group {ag}, {p} {v!r}")
            if (rsa.get("path2") or "") and not (rsa.get("path1") or ""):
                add("block", "path2_without_path1", "path2 is set while path1 is empty", f"ad in ad group {ag}")

    pending = result.get("pending_postal_codes") or []
    if pending:
        add("block", "postal_ids_pending",
            f"{len(pending):,} ZIP code{'' if len(pending) == 1 else 's'} {'has' if len(pending) == 1 else 'have'} "
            "no Google location id yet (Google ids pending); the send stays off until each ZIP has its id "
            "from Google's geo targets list or the developer token", "locations")
    elif locations == 0:
        add("block", "no_location_target", "the campaign has no location target, so it would show worldwide", "campaign")

    if manual_cpc:
        suggested = suggested_cpc_bid(pkg)   # round 583
        for agn, bid in ag_bids.items():
            if bid and suggested and Decimal(int(bid)) / Decimal(1_000_000) > suggested * CPC_BID_WARN_RATIO:   # review N583-1
                add("warn", "cpc_bid_above_market", f"the bid {_money(Decimal(int(bid)) / Decimal(1_000_000))} is over "
                    f"{CPC_BID_WARN_RATIO} times the suggested ${suggested:,.2f} (the volume weighted top of page bid)", f"ad group {agn}")
            if not bid:
                hint = f" (suggested: ${suggested:,.2f}, the volume weighted top of page bid)" if suggested else ""
                add("block", "manual_cpc_without_bid", "manual bidding needs a cost per click bid for the ad group" + hint, f"ad group {agn}")

    for ss, n in shared_counts.items():
        if n > SHARED_LIST_MAX:
            add("block", "shared_list_too_large", f"{n:,} negatives, Google allows {SHARED_LIST_MAX:,} in one shared list",
                f"shared list {shared_names.get(ss, ss)}")

    # Negatives apply campaign wide, so every negative is checked against every positive,
    # each by its own match type (exact: same text; phrase: words in a row; broad: all words).
    pairs = []
    for pair in negative_hits(positives, negs):
        if pair not in pairs:
            pairs.append(pair)
    for neg, pos in pairs:
        add("block", "negative_blocks_keyword", f"negative {neg!r} would block keyword {pos!r}", f"negative {neg!r}")

    # Daily budget against the tier, checked from the operation itself.
    monthly = result.get("summary", {}).get("monthly_budget")
    if budget_micros is None or monthly is None:
        add("block", "budget_missing", "no campaign budget or monthly tier in the build", "campaign budget")
    else:
        m = Decimal(str(monthly))
        expected = m / _PREFLIGHT_DAYS_PER_MONTH
        actual = Decimal(int(budget_micros)) / Decimal(1_000_000)
        if abs(actual - expected) > Decimal("0.01"):
            add("block", "budget_mismatch",
                f"daily budget {_money(actual)} does not match {_money(monthly)} / 30.4 = {_money(expected.quantize(Decimal('0.01')))}",
                "campaign budget")
        cap = Decimal(str(pkg.get("max_budget_cap", TIER_CAP_DEFAULT)))
        if not TIER_MIN <= m <= cap:
            add("block", "tier_out_of_range", f"{_money(monthly)} a month is outside {_money(TIER_MIN)} to {_money(cap)}",
                "campaign budget")
        tiers = [Decimal(str(t)) for t in (pkg.get("tiers") or [])]
        if tiers and m not in tiers:
            add("warn", "tier_not_in_estimate", f"{_money(monthly)} is not one of the estimate's plans", "campaign budget")

    # Round 634: every ad group needs a keyword, or it can never serve (several
    # categories make it possible: every keyword of one category removed or
    # already in an earlier ad group).
    kw_per_group = {}
    for op in ops:
        kind, b = _kind_and_body(op)
        if kind == "ad_group_criterion" and "keyword" in b:
            kw_per_group[b.get("ad_group")] = kw_per_group.get(b.get("ad_group"), 0) + 1
    for rn, agn in ag_names.items():
        if not kw_per_group.get(rn):
            add("block", "ad_group_no_keywords", "this ad group has no keywords left (each was removed for the estimate "
                "or runs in an earlier ad group); remove the category or add a keyword to it", f"ad group {agn}")

    for kind, lst in names.items():
        keys = [_name_key(n) for n in lst]   # review B582-2: case and spacing ignored
        dupes = sorted({n for n, k in zip(lst, keys) if keys.count(k) > 1}, key=str)
        for n in dupes:
            add("block", "duplicate_name", f"two {kind.replace('_', ' ')}s in this build share the name {n!r} "
                "(case and spacing ignored)", kind.replace("_", " "))
        for n in lst:   # review N582-4: Google allows 255 characters in these names
            if len(str(n or "")) > NAME_MAX:
                add("block", "name_too_long", f"{kind.replace('_', ' ')} name is {len(str(n))} characters, limit is {NAME_MAX}",
                    f"{kind.replace('_', ' ')} {str(n)[:40]!r}")

    for rn, keys_ in group_ad_keys.items():
        ag = ag_names.get(rn, rn)
        if len(keys_) > ADS_MAX:
            add("block", "too_many_ads", f"{len(keys_)} ads, Google serves at most {ADS_MAX} responsive search ads in "
                "one ad group", f"ad group {ag}")
        if len(set(keys_)) != len(keys_):
            add("block", "duplicate_ad", "two ads in this ad group have the same headlines and descriptions "
                "(case ignored)", f"ad group {ag}")
    return findings


# ---------------------------------------------------------------- account check (round 374)

ACCOUNT_LIST_NOT_READ = ("the accounts under the manager account have not been read, "
                         "so this account cannot be confirmed")


def _fmt_customer(digits):
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}" if len(digits) == 10 else digits


def _manager_flag(v):
    """True, False, or None when the row does not say (missing, None or unreadable)."""
    if isinstance(v, bool):
        return v
    t = str(v).strip().lower() if v is not None else ""
    if t in ("true", "1", "yes"):
        return True
    if t in ("false", "0", "no"):
        return False
    return None


def _row_findings(row, where):
    out = []
    manager = _manager_flag(row.get("manager"))
    if manager is None:   # review R374: fail closed when the list does not say
        out.append(("account_manager_unknown",
                    "the account list does not say whether this is a manager account, so it cannot be confirmed"))
    elif manager:
        out.append(("account_is_manager", "this is a manager account, and a manager account cannot hold campaigns"))
    status = str(row.get("status") or "").strip()
    if status.upper() != "ENABLED":
        out.append(("account_not_enabled",
                    f"this account is {status.lower() or 'of unknown status'}, not enabled, so it cannot take a campaign"))
    return out


def account_findings(customer_id, accounts):
    """Checks that the push goes into an account that already exists under the
    connected manager account. Findings have the same shape as preflight's.

    `accounts` is the host's list of account dicts as read from customer_client:
    id (digits, dashes or spaces allowed), name, status (ENABLED, CANCELED,
    SUSPENDED, CLOSED; case ignored), manager (bool; missing or None blocks,
    fail closed). The same id listed twice blocks if any of its rows would. A dict of id to account is
    taken too. None means the list was never read. The package never creates an
    account, so an account that is not on the list is blocked, never made."""
    findings = []
    def add(code, message, where):
        findings.append({"level": "block", "code": code, "message": message, "where": where})

    if accounts is None:
        add("account_list_not_read", ACCOUNT_LIST_NOT_READ, "account")
        return findings
    try:
        cid = _customer_digits(customer_id)
    except ValueError:
        add("bad_account_id", "the Google Ads account must be 10 digits, like 123-456-7890", "account")
        return findings
    where = f"account {_fmt_customer(cid)}"
    rows = list(accounts.values()) if isinstance(accounts, dict) else list(accounts or [])
    matches = []
    for a in rows:
        if not isinstance(a, dict):
            continue
        try:
            if _customer_digits(a.get("id")) == cid:
                matches.append(a)
        except ValueError:
            continue
    if not matches:
        add("account_not_under_manager",
            "this account is not one of the accounts under the manager account; a push only sends into an "
            "account that already exists there and never creates one", where)
        return findings
    # Review R374: the same id listed twice blocks when any of its rows would block.
    seen = set()
    for row in matches:
        for code, message in _row_findings(row, where):
            if (code, message) not in seen:
                seen.add((code, message))
                add(code, message, where)
    return findings


# ---------------------------------------------------------------- shared lists already in the account

SHARED_LISTS_NOT_READ = ("the shared negative lists already in this account have not been read, so a list with the "
                         "same name could clash; read them before sending")
SHARED_SET_NAME_MAX = NAME_MAX
_SHARED_SET_RN = re.compile(r"customers/([0-9]{10})/sharedSets/([1-9][0-9]{0,18})")   # fullmatch, ASCII digits (N582-2)
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _iso_date(value):
    """The estimate date as YYYY-MM-DD when it is a real calendar date, else "" (N582-3)."""
    import datetime
    d = str(value or "").strip()
    if not _DATE_RE.fullmatch(d):
        return ""
    try:
        datetime.date.fromisoformat(d)
    except ValueError:
        return ""
    return d


def _name_key(name):
    return " ".join(str(name or "").split()).casefold()


def _neg_key(text, match_type):
    return (" ".join(str(text or "").split()).casefold(), str(match_type or "").upper())


def reconcile_shared_lists(result, existing, *, estimate_date):
    """Plan the build's shared negative lists against the lists already in the
    account (round 582, the owner's decision of Oct 13 2026). Returns
    (new_result, findings); the result passed in is never changed.

    `existing` is the account's shared sets as the sending step reads them:
    dicts with resource_name ("customers/<id>/sharedSets/<n>", same account),
    name, type, status and negatives (a list of {text, match_type}). None, or
    anything that is not a list of rows, means the lists were not read, which
    blocks.

    For each list the build would create:
    * a list in the account with the same name (case and spacing ignored), of
      type NEGATIVE_KEYWORDS, not REMOVED, holding exactly the same negatives
      (text with case and spacing ignored, and match type; order ignored) is
      reused: its create and its negatives leave the build, and the campaign
      attaches the existing list;
    * otherwise, when the name is taken, the new list is named
      "<name> <estimate date>"; if that name is taken too, or the date is not
      YYYY-MM-DD, or the name runs over 255 characters, it blocks.
    Rows for another account or with a broken resource name are skipped. A row
    whose negatives cannot be read is never reused (only renamed around)."""
    findings = []
    def add(code, message, where):
        findings.append({"level": "block", "code": code, "message": message, "where": where})

    out = json.loads(json.dumps(result))
    if not isinstance(existing, (list, tuple)):   # None, or anything that is not a list of rows: fail closed
        add("shared_lists_not_read", SHARED_LISTS_NOT_READ, "shared lists")
        return out, findings
    cid = out.get("customer_id")
    rows = []
    for row in existing:
        if not isinstance(row, dict):
            continue
        m = _SHARED_SET_RN.fullmatch(str(row.get("resource_name") or ""))
        if not m or m.group(1) != cid:
            continue
        rows.append(row)
    taken = {_name_key(r.get("name")) for r in rows}

    def contents(row):
        negs = row.get("negatives")
        if not isinstance(negs, (list, tuple)):
            return None
        keys = set()
        for n in negs:
            if not isinstance(n, dict) or not isinstance(n.get("text"), str):
                return None
            keys.add(_neg_key(n.get("text"), n.get("match_type")))
        return keys

    ops = out.get("operations", [])
    built = {}   # temp resource name -> {"name", "negs"}
    for op in ops:   # review B582-1: lists first, then their negatives, whatever the order of the operations
        kind, b = _kind_and_body(op)
        if kind == "shared_set":
            if b.get("resource_name") in built:   # review B582-3: one temporary name, two lists
                add("shared_list_build_broken", "two shared lists in the build use the same temporary resource name",
                    f"shared list {b.get('name')}")
                continue
            built[b.get("resource_name")] = {"name": b.get("name"), "negs": set()}
    for op in ops:
        kind, b = _kind_and_body(op)
        if kind == "shared_criterion":
            if b.get("shared_set") not in built:
                add("shared_list_build_broken", "a negative points at a shared list the build does not create",
                    f"shared list {b.get('shared_set')}")
                continue
            kw = b.get("keyword") or {}
            built[b["shared_set"]]["negs"].add(_neg_key(kw.get("text"), kw.get("match_type")))
    keys_seen = {}
    for rn, info in built.items():
        if not info["negs"]:
            add("shared_list_build_broken", "the build creates a shared list with no negatives", f"shared list {info['name']}")
        k = _name_key(info["name"])
        if k in keys_seen:   # review B582-2: names that differ only in case or spacing
            add("duplicate_name", f"two shared lists in this build have the same name once case and spacing are "
                f"ignored: {keys_seen[k]!r} and {info['name']!r}", "shared list")
        keys_seen.setdefault(k, info["name"])
    if findings:
        return out, findings

    reuse, rename = {}, {}
    # Every name the build keeps as it is counts as planned before any rename,
    # so a dated name can never land on a later list's own name.
    planned = {_name_key(i["name"]) for i in built.values() if _name_key(i["name"]) not in taken}
    for rn, info in built.items():
        key = _name_key(info["name"])
        if key not in taken:
            continue
        same = [r for r in rows if _name_key(r.get("name")) == key
                and str(r.get("type") or "").upper() == "NEGATIVE_KEYWORDS"
                and str(r.get("status") or "").upper() == "ENABLED"   # N582-1: fail closed on an unknown status
                and contents(r) == info["negs"]]
        if same:
            reuse[rn] = same[0]["resource_name"]
            continue
        where = f"shared list {info['name']}"
        date = _iso_date(estimate_date)
        if not date:
            add("shared_list_name_taken", f"a list named {info['name']!r} is already in the account with other "
                "negatives, and the estimate has no date (YYYY-MM-DD) to add to the new list's name", where)
            continue
        dated = f"{info['name']} {date}"
        if _name_key(dated) in taken:
            add("shared_list_name_taken", f"lists named {info['name']!r} and {dated!r} are both already in the "
                "account; rename one in Google Ads or change the category name", where)
            continue
        if _name_key(dated) in planned:   # N582-5: another list in this build already has that name
            add("shared_list_name_taken", f"another list in this build is already named {dated!r}; "
                "change one of the category names", where)
            continue
        if len(dated) > SHARED_SET_NAME_MAX:
            add("shared_list_name_taken", f"the dated name runs over {SHARED_SET_NAME_MAX} characters", where)
            continue
        rename[rn] = dated
        planned.add(_name_key(dated))

    new_ops = []
    counts = out.get("summary", {}).get("counts", {})
    for op in ops:
        kind, b = _kind_and_body(op)
        if kind == "shared_set" and b.get("resource_name") in reuse:
            counts["shared_sets"] = counts.get("shared_sets", 0) - 1
            continue
        if kind == "shared_criterion" and b.get("shared_set") in reuse:
            counts["shared_negatives"] = counts.get("shared_negatives", 0) - 1
            continue
        if kind == "shared_set" and b.get("resource_name") in rename:
            b["name"] = rename[b["resource_name"]]
        if kind == "campaign_shared_set" and b.get("shared_set") in reuse:
            b["shared_set"] = reuse[b["shared_set"]]
        new_ops.append(op)
    pairs = [(b.get("campaign"), b.get("shared_set")) for b in
             (_kind_and_body(op)[1] for op in new_ops if _kind_and_body(op)[0] == "campaign_shared_set")]
    if len(pairs) != len(set(pairs)):   # review B582-3: Google refuses the same list on one campaign twice
        add("shared_list_build_broken", "the same shared list would be attached to the campaign twice", "shared lists")
        return json.loads(json.dumps(result)), findings
    out["operations"] = new_ops
    out.setdefault("summary", {})["shared_lists"] = {
        "reused": sorted(reuse.values()),
        "renamed": sorted(rename.values()),
        "checked": True,
    }
    return out, findings


# ---------------------------------------------------------------- sending step checks (round 611)
# Decisions Oct 28 2026 item 7c, first part: the checks the sending step runs
# right before and right after its one write. Plain functions over plain data:
# the host reads the account and hands the answers in; nothing here sends,
# reads Google or holds a credential. Findings have preflight's shape.

ACCOUNT_NAMES_NOT_READ = ("the account's campaigns and budgets could not be read, so a name clash cannot be ruled "
                          "out; try again")
ANSWER_LOST = ("a send to this account was started and its answer was lost, so it may have gone through. It is never "
               "repeated by itself: check the account in Google Ads, then mark that send resolved")
SEND_IN_FLIGHT = "a send to this account is already under way; wait for its answer"
SEND_DONE = "this estimate version was already sent to this account; a second send would build it twice"
SEND_STATES = ("sending", "done", "rejected", "unknown", "resolved")
_REFS = ("campaign", "campaign_budget", "ad_group", "shared_set")


def name_clash_findings(result, existing):
    """Before the send: a campaign or budget in the account with the same name
    as one this build creates (case and spacing ignored) blocks, because a
    second push of the same estimate and tier would clash. `existing` is
    {"campaigns": [names], "budgets": [names]} as read from the account right
    before the send: every campaign and budget that is not removed, with no
    limit or page cut. None, or any row that is not a name, means the read
    failed, which blocks too."""
    findings = []
    def add(code, message, where):
        findings.append({"level": "block", "code": code, "message": message, "where": where})
    if not isinstance(existing, dict):
        add("account_names_not_read", ACCOUNT_NAMES_NOT_READ, "account")
        return findings
    have = {}
    for kind, key in (("campaign", "campaigns"), ("campaign_budget", "budgets")):
        rows = existing.get(key)
        if not isinstance(rows, (list, tuple, set)):
            add("account_names_not_read", ACCOUNT_NAMES_NOT_READ, "account")
            return findings
        if not all(isinstance(n, str) and n.strip() for n in rows):   # review R611-1: never compare nothing
            add("account_names_not_read", ACCOUNT_NAMES_NOT_READ, "account")
            return findings
        have[kind] = {_name_key(n) for n in rows}
    for op in result.get("operations", []):
        kind, body = _kind_and_body(op)
        if kind in have and _name_key(body.get("name")) in have[kind]:
            label = "campaign" if kind == "campaign" else "campaign budget"
            add(f"{kind}_name_taken", f"the account already has a {label} named {body.get('name')!r}; rename the "
                f"estimate or pick another plan", kind)
    return findings


def resend_findings(attempts, customer_id, key):
    """Never repeat a lost create. `attempts` is every send attempt the host
    recorded for this account, whatever the estimate, oldest first: dicts with
    customer_id, state (one of SEND_STATES) and key (the estimate id and
    version it built). The host writes "sending" with a compare and set before
    the write, so two tabs cannot both start; it records "rejected" only when
    Google refused the whole atomic request, and a timeout, a server error or
    any unclear answer as "unknown".

    For this account: the newest open attempt of any estimate ("sending", or
    "unknown" not yet followed by "resolved") blocks, because a lost create
    may not show in the account yet (review R611-2); "done" for this same key
    blocks a second build; "resolved" is read only right after "unknown"
    (R611-3), anywhere else the log cannot be trusted. A log that cannot be
    read blocks."""
    findings = []
    def add(code, message):
        findings.append({"level": "block", "code": code, "message": message, "where": "send"})
    unreadable = ("the account's send log has a row that cannot be read, so a repeat cannot be ruled out")
    try:
        cid = _customer_digits(customer_id)
    except ValueError:
        add("bad_account_id", "the Google Ads account must be 10 digits, like 123-456-7890")
        return findings
    if not isinstance(key, str) or not key.strip():
        add("send_log_not_read", "the send has no estimate key, so a second build cannot be ruled out")
        return findings
    if not isinstance(attempts, (list, tuple)):
        add("send_log_not_read", "the account's send log could not be read, so a repeat cannot be ruled out; try again")
        return findings
    last, done_here = None, False
    for a in attempts:
        if not isinstance(a, dict) or a.get("state") not in SEND_STATES:
            add("send_log_not_read", unreadable)
            return findings
        try:
            mine = _customer_digits(a.get("customer_id")) == cid
        except ValueError:
            add("send_log_not_read", unreadable)
            return findings
        if not mine:
            continue
        st = a["state"]
        if st == "resolved" and last != "unknown":
            add("send_log_not_read", unreadable)
            return findings
        if st in ("sending", "done") and (not isinstance(a.get("key"), str) or not a["key"].strip()):
            add("send_log_not_read", unreadable)   # recheck: a build row without its key cannot be matched
            return findings
        if st == "done" and a["key"] == key:
            done_here = True
        last = st
    if last == "unknown":
        add("answer_lost", ANSWER_LOST)
    elif last == "sending":
        add("send_in_flight", SEND_IN_FLIGHT)
    if done_here:
        add("already_sent", SEND_DONE)
    return findings


def _same(want, got):
    if got is None and want in (False, 0, "") and not isinstance(want, float):
        return True   # review R611-4: Google's JSON leaves out a field at its default
    if isinstance(want, bool) or isinstance(got, bool):
        return want is got
    if isinstance(want, (int, float)) and isinstance(got, (int, float, str)):
        try:
            return Decimal(str(want)) == Decimal(str(got))
        except (ArithmeticError, ValueError):
            return False
    return want == got


def _compare(want, got, path, real, out):
    """Every field the create set, against what was read back. Temporary
    resource names in references are mapped to the real ones first."""
    if isinstance(want, dict):
        if got is None and not want:
            return   # an empty message, such as Maximize clicks with no ceiling, is left out on read
        if not isinstance(got, dict):
            out.append((path, "missing"))
            return
        for k, v in want.items():
            if k == "resource_name":
                continue
            if k in _REFS and isinstance(v, str):
                v = real.get(v, v)
            _compare(v, got.get(k), f"{path}.{k}" if path else k, real, out)
    elif isinstance(want, list):
        if not isinstance(got, list) or len(got) != len(want):
            out.append((path, f"{len(want)} expected, {len(got) if isinstance(got, list) else 0} read"))
            return
        for i, (w, g) in enumerate(zip(want, got)):
            _compare(w, g, f"{path}[{i}]", real, out)
    elif path.endswith("keyword.text") and isinstance(want, str) and isinstance(got, str):
        if _name_key(want) != _name_key(got):   # review R611-5: spacing and case do not change matching
            out.append((path, f"{want!r} expected, {got!r} read"))
    elif not _same(want, got):
        out.append((path, f"{want!r} expected, {got!r} read"))


def readback_findings(result, returned, readback):
    """After the send: `returned` is the resource names Google answered, one
    per operation in send order; `readback` maps each resource name to its
    fields as read back, converted by the host to the same snake case names
    as the operations and keyed by the real resource names. Every
    field the build set must read back the same, references included, and
    everything that has a status must read back paused or as created. Any
    difference blocks: the host shows it and turns nothing on."""
    findings = []
    def add(code, message, where):
        findings.append({"level": "block", "code": code, "message": message, "where": where})
    ops = result.get("operations", [])
    if not isinstance(returned, (list, tuple)) or len(returned) != len(ops) or \
            not all(isinstance(r, str) and r for r in returned):
        add("answer_incomplete", f"Google answered for {len(returned) if isinstance(returned, (list, tuple)) else 0} "
            f"of {len(ops)} operations; check the account in Google Ads before anything else", "send")
        return findings
    if not isinstance(readback, dict):
        add("readback_not_read", "what was created could not be read back; check the account in Google Ads", "send")
        return findings
    real = {}
    for op, rn in zip(ops, returned):
        temp = _kind_and_body(op)[1].get("resource_name")
        if isinstance(temp, str):
            real[temp] = rn
    for i, (op, rn) in enumerate(zip(ops, returned), 1):
        kind, body = _kind_and_body(op)
        got = readback.get(rn)
        if not isinstance(got, dict):
            add("not_found", f"operation {i} ({kind}) answered {rn} but it could not be read back", kind)
            continue
        diffs = []
        _compare(body, got, "", real, diffs)
        for path, what in diffs[:5]:
            add("readback_differs", f"operation {i} ({kind}) {path}: {what}", kind)
    return findings


# ---------------------------------------------------------------- dry run text

def _line(op):
    kind, b = _kind_and_body(op)
    if kind == "campaign_budget":
        return f"CREATE campaign budget  {b['name']}  ${b['amount_micros'] / 1_000_000:,.2f}/day  {b['delivery_method']}  not shared"
    if kind == "campaign":
        bid = "maximize clicks" if "target_spend" in b else "manual cpc" if "manual_cpc" in b else "unknown bidding"
        return (f"CREATE campaign  {b['name']}  {b['status']}  {b['advertising_channel_type']}  {bid}  "
                f"Google search only  presence only")
    if kind == "campaign_criterion":
        if "proximity" in b:
            p = b["proximity"]
            g = p["geo_point"]
            return (f"CREATE location  radius {p['radius']:g} {p['radius_units'].lower()} around "
                    f"{g['latitude_in_micro_degrees'] / 1e6:.6f}, {g['longitude_in_micro_degrees'] / 1e6:.6f}")
        if "location" in b:
            return f"CREATE location  {b['location']['geo_target_constant']}"
        if "language" in b:
            return f"CREATE language  {b['language']['language_constant']}"
        if "keyword" in b:
            return f"CREATE campaign negative  {b['keyword']['text']}  {b['keyword']['match_type']}"
    if kind == "ad_group":
        bid = f"  bid ${b['cpc_bid_micros'] / 1_000_000:,.2f}" if "cpc_bid_micros" in b else ""
        return f"CREATE ad group  {b['name']}  {b['status']}  {b['type']}{bid}"
    if kind == "ad_group_criterion":
        return f"CREATE keyword  {b['keyword']['text']}  {b['keyword']['match_type']}  {b['status']}"
    if kind == "shared_set":
        return f"CREATE negative list  {b['name']}  {b['type']}"
    if kind == "shared_criterion":
        return f"CREATE list negative  {b['keyword']['text']}  {b['keyword']['match_type']}"
    if kind == "campaign_shared_set":
        return f"ATTACH negative list  {b['shared_set']}  to  {b['campaign']}"
    if kind == "ad_group_ad":
        rsa = b["ad"]["responsive_search_ad"]
        path = "/".join(x for x in (rsa.get("path1"), rsa.get("path2")) if x)
        return (f"CREATE responsive search ad  {b['status']}  {len(rsa['headlines'])} headlines  "
                f"{len(rsa['descriptions'])} descriptions  {', '.join(b['ad']['final_urls'])}"
                + (f"  path /{path}" if path else ""))
    return f"CREATE {kind.replace('_', ' ')}"


def dry_run_text(result, findings, *, account_checked=False, approval_checked=False):
    s = result["summary"]
    c = s["counts"]
    out = [DRY_RUN_NOTE, "",
           f"Account {result['customer_id']}  plan {_money(s['monthly_budget'])} a month  "
           f"daily budget ${s['daily_budget']:,.2f}  {len(result['operations'])} operations", "",
           "Operations, in the order they would be sent:"]
    for n, op in enumerate(result["operations"], 1):
        out.append(f"{n:>4}  {_line(op)}")
    out += ["", "Counts:"]
    labels = [("campaigns", "campaigns"), ("campaign_budgets", "campaign budgets"), ("ad_groups", "ad groups"),
              ("keywords", "keywords"), ("shared_sets", "shared negative lists"),
              ("shared_negatives", "negatives in shared lists"), ("campaign_shared_sets", "lists attached to the campaign"),
              ("rsas", "responsive search ads"), ("campaign_negatives", "campaign negatives"),
              ("location_criteria", "location targets"), ("language_criteria", "language targets")]
    for key, label in labels:
        out.append(f"  {label}: {c[key]}")
    out.append(f"  statuses on campaign, ad groups and ads: {', '.join(s['statuses'])}")
    pending = result.get("pending_postal_codes") or []
    if pending:
        out.append(f"  ZIP codes with Google ids pending (not sent): {len(pending)}")
        for i in range(0, len(pending), 12):
            out.append("    " + " ".join(pending[i:i + 12]))
    blocks = [f for f in findings if f["level"] == "block"]
    warns = [f for f in findings if f["level"] == "warn"]
    out += ["", f"Checks: {len(blocks)} blocking, {len(warns)} warnings"]
    if not findings:
        out.append("  No findings.")
    for f in blocks + warns:
        out.append(f"  {f['level'].upper()} {f['code']}: {f['message']} ({f['where']})")
    lists = s.get("shared_lists")
    if lists and lists.get("checked"):
        out.append("  Shared lists already in the account were checked: "
                   f"{len(lists.get('reused', []))} reused, {len(lists.get('renamed', []))} new with the estimate date in the name.")
        for rn in lists.get("reused", []):
            out.append(f"    reused {rn}")
        for nm in lists.get("renamed", []):
            out.append(f"    new list named {nm!r}")
        out.append("  Not checked here: whether the final URL loads, and campaign or budget names already in the account.")
    else:
        out.append("  Not checked here: whether the final URL loads, and name clashes with what is already in the account.")
    if not account_checked:
        out.append("  The account was not checked against the manager account (no account list was given).")
    if not approval_checked:
        out.append("  The estimate approval was not checked (a package file, not a saved version).")
    ready = "Ready to send." if approval_checked else "Ready once the saved version is approved."
    out += ["", ready if not blocks else "Not ready: fix the blocking checks first.", DRY_RUN_NOTE]
    return "\n".join(out)


# ---------------------------------------------------------------- CLI

def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Dry run of a push to account. Never sends anything.")
    ap.add_argument("package", help="estimate package JSON")
    ap.add_argument("--tier", required=True, help="monthly plan budget, e.g. 5000")
    ap.add_argument("--customer", required=True, help="Google Ads customer id, e.g. 123-456-7890")
    ap.add_argument("--bid-strategy", default="MAXIMIZE_CLICKS", choices=sorted(BID_STRATEGIES))
    ap.add_argument("--cpc-bid", default=None,
                    help="ad group bid in dollars, needed with MANUAL_CPC; 'suggested' uses the volume weighted top of page bid")
    ap.add_argument("--accounts", default=None,
                    help="JSON list of the accounts under the manager account (id, name, status, manager)")
    ap.add_argument("--shared-lists", default=None,
                    help="JSON list of the shared lists already in the account (resource_name, name, type, status, negatives)")
    ap.add_argument("--json", action="store_true", help="print the operations and findings as JSON")
    a = ap.parse_args(argv)
    with open(a.package, encoding="utf-8") as fh:
        pkg = json.load(fh)
    accounts = None
    if a.accounts is not None:
        try:
            with open(a.accounts, encoding="utf-8") as fh:
                accounts = json.load(fh)
            if not isinstance(accounts, (list, dict)):
                raise ValueError("the account file must hold a JSON list of accounts")
        except (OSError, ValueError) as e:
            print(DRY_RUN_NOTE, file=sys.stderr)
            print(f"Error: {e}", file=sys.stderr)
            return 2
    existing = None
    if a.shared_lists is not None:
        try:
            with open(a.shared_lists, encoding="utf-8") as fh:
                existing = json.load(fh)
            if not isinstance(existing, list):
                raise ValueError("the shared list file must hold a JSON list of shared lists")
        except (OSError, ValueError) as e:
            print(DRY_RUN_NOTE, file=sys.stderr)
            print(f"Error: {e}", file=sys.stderr)
            return 2
    cpc_bid = a.cpc_bid
    if isinstance(cpc_bid, str) and cpc_bid.strip().lower() == "suggested":   # round 583
        cpc_bid = suggested_cpc_bid(pkg)
        if cpc_bid is None:
            print(DRY_RUN_NOTE, file=sys.stderr)
            print("Error: no suggested bid: the package has no keyword with both a top of page bid and searches", file=sys.stderr)
            return 2
    try:
        result = build_operations(pkg, a.tier, a.customer, bid_strategy=a.bid_strategy, cpc_bid=cpc_bid)
    except ValueError as e:
        print(DRY_RUN_NOTE, file=sys.stderr)
        print(f"Error: {e}", file=sys.stderr)
        return 2
    list_findings = []
    if a.shared_lists is not None:
        result, list_findings = reconcile_shared_lists(result, existing,
                                                       estimate_date=(pkg.get("estimate") or {}).get("date"))
    findings = preflight(pkg, result) + list_findings
    checked = a.accounts is not None
    if checked:
        findings = findings + account_findings(result["customer_id"], accounts)
    if a.json:
        print(json.dumps({"dry_run": True, "note": DRY_RUN_NOTE, **result, "findings": findings,
                          "account_checked": checked}, indent=2))
    else:
        print(dry_run_text(result, findings, account_checked=checked))
    return 1 if any(f["level"] == "block" for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
