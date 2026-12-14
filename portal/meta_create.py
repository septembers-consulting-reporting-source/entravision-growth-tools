"""Meta Create campaign, the create rules (round 396, decisions Oct 17 2026
section 9, Meta round B). Pure: no network, no store, nothing sends.

check(ask, ...) turns what a person asked for into the exact bodies for one
paused campaign, one paused ad set and one or more paused ads, or raises
CreateRefused with the reason in plain words. Nothing calls it yet: the
owner and admin routes with Meta's validate_only come in round C, the send
behind meta_create_send in round D, the page in round E.

The rules:
  * everything is created PAUSED; an ask that names any other status is
    refused, never quietly changed
  * ad set budget only (never a campaign budget), a whole number of the
    currency's smallest unit, at or above the account's minimum daily budget
    read from Meta; an unread minimum is a refusal
  * the bid strategy is one of three; a cost per result goal or a bid cap
    needs a bid, above zero and not above the daily budget; highest volume
    takes no bid
  * special ad categories must be given, even as an empty list
  * objective Traffic (default) or Leads; Leads needs the Facebook page, an
    existing instant form per ad, and is sent as an on ad lead form
  * creative only from what is already there: an existing post of the page,
    or an image already in the account with its link and text; nothing new is
    written or uploaded here
  * names: 1 to 200 characters, no line breaks; the run id rides at the end
    of the campaign name (" r <run id>") so a lost answer can be found by name
    and is never created twice (find_by_run)
  * on the Meta test client the campaign name must start with TEST and a space,
    then the name (round 411)

Meta's field names follow the Marketing API as the survey recorded them, to
be confirmed by Meta's own validate_only answer in round C.
"""
import datetime as dt
import hashlib
import json
import re

OBJECTIVES = {"traffic": "OUTCOME_TRAFFIC", "leads": "OUTCOME_LEADS"}
DEFAULT_OBJECTIVE = "traffic"   # survey question 1, recommendation (Jefe has not answered)
GOALS = {"OUTCOME_TRAFFIC": ("LINK_CLICKS", "LANDING_PAGE_VIEWS"),
         "OUTCOME_LEADS": ("LEAD_GENERATION",)}
SPECIAL_CATEGORIES = ("HOUSING", "EMPLOYMENT", "CREDIT", "ISSUES_ELECTIONS_POLITICS",
                      "FINANCIAL_PRODUCTS_SERVICES")
STRATEGIES = {"cost_cap": "COST_CAP", "bid_cap": "LOWEST_COST_WITH_BID_CAP",
              "highest_volume": "LOWEST_COST_WITHOUT_CAP"}
NEEDS_BID = ("COST_CAP", "LOWEST_COST_WITH_BID_CAP")
STRATEGY_WORDS = {"COST_CAP": "Cost per result goal", "LOWEST_COST_WITH_BID_CAP": "Bid cap",
                  "LOWEST_COST_WITHOUT_CAP": "Highest volume"}
AGE_MIN, AGE_MAX = 18, 65
ADV_AGE_MIN_MAX = 25   # with Advantage audience on, the youngest age Meta keeps as a hard limit is at most 25
MAX_ADS = 6
MAX_COUNTRIES = 25
NAME_MAX = 200
TEXT_MAX = 2000
BUDGET_MAX = 10**9   # sanity ceiling in minor units; Meta's own answer is the real limit
START_GRACE = dt.timedelta(minutes=5)
START_MAX = dt.timedelta(days=366)   # review R396-S8
END_MIN = dt.timedelta(hours=24)   # an end time at least a day after the start
END_MAX = dt.timedelta(days=366)
TEST_PREFIX = "TEST "   # the same prefix as meta_manage.TEST_PREFIX (checked by the round test)


def is_test_name(name):
    """Round 411 (decisions Oct 18 2026): a test client campaign name is
    uppercase TEST, one space, then a name. "TEST spring sale" passes;
    "TESTIMONIAL sale", "TEST2 x", "test spring", " TEST x" and a bare
    "TEST " (no name after the prefix) do not. The same rule as
    meta_manage.is_test_name."""
    return isinstance(name, str) and name.startswith(TEST_PREFIX) and name[len(TEST_PREFIX):].strip() != ""


KINDS = ("campaign", "adset", "ad")   # the only objects this ever creates
PAUSED = "PAUSED"

_RUN = re.compile(r"[a-z0-9]{6,16}")
_DIGITS = re.compile(r"[0-9]{1,20}")
_POST = re.compile(r"([0-9]{1,20})_([0-9]{1,20})")
_HASH = re.compile(r"[0-9a-f]{32}")
_COUNTRY = re.compile(r"[A-Z]{2}")
_WHOLE = re.compile(r"[0-9]{1,15}")
_CTRL = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]")   # review R396-S7, F8
_CTRL_TEXT = re.compile(r"[\x00-\x09\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")   # ad text keeps joiners and marks real copy uses
_LINK = re.compile(r"https://[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?::([0-9]{2,5}))?(?:[/?#][^\s]*)?")
CTAS = ("LEARN_MORE", "SHOP_NOW", "SIGN_UP", "CONTACT_US", "GET_QUOTE", "BOOK_TRAVEL", "APPLY_NOW", "SUBSCRIBE")


class CreateRefused(ValueError):
    """The ask breaks a create rule; the message is for the person."""


def _no(msg):
    raise CreateRefused(msg)


def _name(v, what):
    if not isinstance(v, str):
        _no(what + " must be text.")
    if _CTRL.search(v):
        _no(what + " must be one line of plain text.")
    t = " ".join(v.split())
    if not 1 <= len(t) <= NAME_MAX:
        _no(what + " must be 1 to %d characters." % NAME_MAX)
    return t


def _text(v, what, need=True):
    if v is None or v == "":
        if need:
            _no(what + " is needed.")
        return None
    if not isinstance(v, str) or _CTRL_TEXT.search(v):
        _no(what + " must be plain text.")
    if len(v) > TEXT_MAX * 2:
        _no(what + " must be 1 to %d characters." % TEXT_MAX)
    t = v.strip()
    if not t or len(t) > TEXT_MAX:
        _no(what + " must be 1 to %d characters." % TEXT_MAX)
    return t


def _id(v, what):
    t = str(v if v is not None else "").strip()
    if isinstance(v, bool) or not _DIGITS.fullmatch(t) or int(t) == 0:
        _no(what + " must be the number Meta shows for it.")
    return t


def _minor(v, what):
    t = str(v if v is not None else "").strip()
    if isinstance(v, (bool, float)) or not _WHOLE.fullmatch(t):
        _no(what + " must be a whole number of the smallest unit of the currency.")
    return int(t)


def _when(v, what):
    if not isinstance(v, dt.datetime) or v.tzinfo is None or v.utcoffset() is None:
        _no(what + " must be a time with its time zone.")
    return v.astimezone(dt.timezone.utc)


def _stamp(t):
    return t.strftime("%Y-%m-%dT%H:%M:%S+0000")


def _https(v, what):
    t = _text(v, what)
    if not _link_ok(t):
        _no(what + " must be a full https address of a public website.")
    return t


def _link_ok(t):
    m = _LINK.fullmatch(t) if isinstance(t, str) else None
    return bool(m) and len(t) <= 1000 and not (m.group(1) and not 1 <= int(m.group(1)) <= 65535)


def _plain(v, limit):
    return isinstance(v, str) and 1 <= len(v) <= limit and v.strip() == v and not _CTRL_TEXT.search(v)


def _status(ask):
    for k in ("status", "campaign_status", "adset_status", "ad_status", "configured_status"):
        if k in ask and (not isinstance(ask[k], str) or ask[k] != PAUSED):
            _no("Everything made here is created paused. Turn it on in Meta Ads Manager after you have checked it.")


def _targeting(t):
    if not isinstance(t, dict):
        _no("Choose where and to whom the ads show.")
    extra = set(t) - {"countries", "age_min", "age_max", "advantage_audience"}
    if extra:
        _no("Only countries, age and Advantage audience can be set here.")
    cs = t.get("countries")
    if not isinstance(cs, (list, tuple)) or not cs:
        _no("Choose at least one country.")
    out = []
    for c in cs:
        if not isinstance(c, str) or not c.isascii() or not _COUNTRY.fullmatch(c.strip().upper()):   # review R396-F5
            _no("A country must be its two letter code, for example US.")
        c = c.strip().upper()
        if c not in out:
            out.append(c)
    if len(out) > MAX_COUNTRIES:
        _no("Choose at most %d countries." % MAX_COUNTRIES)
    lo, hi = t.get("age_min", AGE_MIN), t.get("age_max", AGE_MAX)
    if isinstance(lo, bool) or isinstance(hi, bool) or not isinstance(lo, int) or not isinstance(hi, int):
        _no("Ages must be whole numbers.")
    if not AGE_MIN <= lo <= hi <= AGE_MAX:
        _no("Ages must be between %d and %d, the youngest first." % (AGE_MIN, AGE_MAX))
    adv = t.get("advantage_audience", True)
    if not isinstance(adv, bool):
        _no("Advantage audience is on or off.")
    if adv and (hi != AGE_MAX or lo > ADV_AGE_MIN_MAX):
        # review R396-F6a, to be confirmed by Meta's validate_only in round C
        _no("With Advantage audience on, Meta treats the age range as a suggestion: the oldest age must be 65 and "
            "the youngest at most %d. Turn Advantage audience off for a strict age range." % ADV_AGE_MIN_MAX)
    return {"geo_locations": {"countries": out}, "age_min": lo, "age_max": hi,
            "targeting_automation": {"advantage_audience": 1 if adv else 0}}


def _creative(a, page_id, leads, i):
    w = "Ad %d" % i
    if not isinstance(a, dict):
        _no(w + " was not read.")
    extra = set(a) - {"name", "post_id", "image_hash", "link", "message", "headline", "call_to_action", "lead_form_id", "status"}
    if extra:
        _no(w + " has settings that are not offered here.")
    if "status" in a and (not isinstance(a["status"], str) or a["status"] != PAUSED):
        _no("Everything made here is created paused. Turn it on in Meta Ads Manager after you have checked it.")
    name = _name(a.get("name"), w + " name")
    post, img = a.get("post_id"), a.get("image_hash")
    if (post in (None, "")) == (img in (None, "")):
        _no(w + ": choose an existing post of the page or an image already in the account, one of the two.")
    cta = a.get("call_to_action", "SIGN_UP" if leads else "LEARN_MORE")
    if not isinstance(cta, str) or cta not in CTAS:
        _no(w + ": that button is not offered here.")
    form = None
    if leads:
        form = _id(a.get("lead_form_id"), w + " instant form")
    elif a.get("lead_form_id") not in (None, ""):
        _no(w + ": an instant form belongs to a Leads campaign.")
    if post not in (None, ""):
        m = _POST.fullmatch(str(post).strip())
        if not m or int(m.group(1)) == 0 or int(m.group(2)) == 0:
            _no(w + ": the post must be Meta's post id, the page number and the post number joined by an underscore.")
        if m.group(1) != page_id:
            _no(w + ": the post is not from the chosen Facebook page.")
        if any(a.get(k) not in (None, "") for k in ("link", "message", "headline")):
            _no(w + ": an existing post keeps its own link and text; they are not changed here.")
        spec = {"object_story_id": m.group(0)}
        if leads:
            spec["call_to_action"] = {"type": cta, "value": {"lead_gen_form_id": form}}
        elif "call_to_action" in a:
            _no(w + ": an existing post keeps its own button.")
        return name, spec
    h = str(img).strip().lower()
    if not _HASH.fullmatch(h):
        _no(w + ": the image must be one already in the ad account (its image hash).")
    link = _https(a.get("link"), w + " link")
    value = {"link": link}
    if leads:
        value = {"lead_gen_form_id": form}
    data = {"image_hash": h, "link": link, "message": _text(a.get("message"), w + " text"),
            "call_to_action": {"type": cta, "value": value}}
    head = _text(a.get("headline"), w + " headline", need=False)
    if head:
        if len(head) > 255:
            _no(w + " headline must be at most 255 characters.")
        data["name"] = head
    return name, {"object_story_spec": {"page_id": page_id, "link_data": data}}


def check(ask, *, account_id, min_daily_budget, run_id, now, test_client=False):
    """The checked create plan, or CreateRefused in plain words.

    ask: what the person chose (see the module docstring and the round test).
    account_id: the client's Meta ad account number (without act_).
    min_daily_budget: the account's minimum daily budget as Meta returned it
    (minor units); None or anything unreadable is a refusal.
    run_id: 6 to 16 lowercase letters and digits, made by the caller once per
    plan; it rides at the end of the campaign name.
    now: an aware time. test_client: the client is the Meta test account."""
    if not isinstance(ask, dict):
        _no("Nothing was chosen.")
    allowed = {"name", "objective", "special_ad_categories", "adset_name", "daily_budget", "bid_strategy",
               "bid_amount", "optimization_goal", "targeting", "start_time", "end_time", "page_id", "ads",
               "status", "campaign_status", "adset_status", "ad_status", "configured_status"}
    if set(ask) - allowed:
        if set(ask) & {"lifetime_budget", "campaign_budget", "campaign_daily_budget", "campaign_lifetime_budget"}:
            _no("The budget is set on the ad set, as a daily budget. Campaign budgets are not offered here.")
        _no("Some settings are not offered here. Nothing was prepared.")   # review R396-S4: never echo the input
    _status(ask)
    acct = _id(account_id, "The ad account")
    if not isinstance(run_id, str) or not _RUN.fullmatch(run_id):
        _no("The run id is missing, so nothing could be found again after a lost answer. Nothing was prepared.")
    now = _when(now, "The current time")

    name = _name(ask.get("name"), "The campaign name")
    # round 411: the typed name is checked as typed, so a leading space is not tidied into a pass
    if test_client and not (is_test_name(ask.get("name")) and is_test_name(name)):
        _no("This client is the Meta test account: a campaign made here must have a name that starts with TEST "
            "and a space, then the name, like TEST spring sale.")
    full = name + run_suffix(run_id)
    if len(full) > NAME_MAX:   # review R396-F2: the 200 limit holds for the name Meta gets
        _no("The campaign name must be at most %d characters." % (NAME_MAX - len(run_suffix(run_id))))
    obj = ask.get("objective", DEFAULT_OBJECTIVE)
    if not isinstance(obj, str) or obj not in OBJECTIVES:   # review R396-F1
        _no("Choose Traffic or Leads.")
    objective = OBJECTIVES[obj]
    leads = objective == "OUTCOME_LEADS"

    if "special_ad_categories" not in ask:
        _no("Say whether the ads are about housing, employment, credit, financial products or politics. Choose none if they are not.")
    sc = ask["special_ad_categories"]
    if (not isinstance(sc, (list, tuple)) or any(not isinstance(c, str) or c not in SPECIAL_CATEGORIES for c in sc)
            or len(set(sc)) != len(sc)):
        _no("Choose special ad categories from the list, or none.")

    floor = min_daily_budget
    ft = str(floor if floor is not None else "").strip()
    if isinstance(floor, (bool, float)) or not _WHOLE.fullmatch(ft) or int(ft) == 0:
        _no("Meta did not return the account's minimum daily budget, so the budget cannot be checked. Nothing was prepared.")
    floor = int(ft)
    budget = _minor(ask.get("daily_budget"), "The daily budget")
    if budget < floor:
        _no("The daily budget is below this account's minimum of %d in the smallest unit of the currency." % floor)
    if budget > BUDGET_MAX:
        _no("That daily budget is far above any normal budget. Check the number; budgets are in the smallest unit of the currency.")

    s = ask.get("bid_strategy")
    if not isinstance(s, str) or s not in STRATEGIES:   # review R396-F1
        _no("Choose a bid strategy: cost per result goal, bid cap or highest volume.")
    strategy = STRATEGIES[s]
    bid = None
    if strategy in NEEDS_BID:
        bid = _minor(ask.get("bid_amount"), "The bid")
        if bid == 0:
            _no("A bid must be more than zero.")
        if bid > budget:
            _no("A bid above the daily budget leaves Meta no room to deliver. Raise the budget or choose a lower bid.")
    elif ask.get("bid_amount") not in (None, ""):
        _no("Highest volume takes no bid. Choose cost per result goal or bid cap to set one.")

    goals = GOALS[objective]
    goal = ask.get("optimization_goal", goals[0])
    if not isinstance(goal, str) or goal not in goals:
        _no("That result is not offered for this objective.")

    targeting = _targeting(ask.get("targeting"))
    start = _when(ask.get("start_time", now), "The start time")
    if start < now - START_GRACE:
        _no("The start time has passed. Choose now or a later time.")
    if start > now + START_MAX:
        _no("The start time must be within a year.")
    end = None
    if ask.get("end_time") is not None:
        end = _when(ask["end_time"], "The end time")
        if end < start + END_MIN:
            _no("The end time must be at least a day after the start.")
        if end > start + END_MAX:
            _no("The end time must be within a year of the start.")

    page = ask.get("page_id")
    ads = ask.get("ads")
    if not isinstance(ads, (list, tuple)) or not ads:
        _no("Add at least one ad.")
    if len(ads) > MAX_ADS:
        _no("Add at most %d ads." % MAX_ADS)
    page = _id(page, "The Facebook page")

    campaign = {"name": full, "objective": objective, "status": PAUSED,
                "special_ad_categories": list(sc), "buying_type": "AUCTION",
                "is_adset_budget_sharing_enabled": False}
    aname = _name(ask.get("adset_name", name), "The ad set name")
    if len(aname + run_suffix(run_id)) > NAME_MAX:
        _no("The ad set name must be at most %d characters." % (NAME_MAX - len(run_suffix(run_id))))
    # review R396-S7: the ad set carries the run id too, so a lost answer on
    # the ad set step is found under the campaign by name and never doubled
    adset = {"name": aname + run_suffix(run_id), "campaign_id": "{campaign}",
             "daily_budget": str(budget), "billing_event": "IMPRESSIONS", "optimization_goal": goal,
             "bid_strategy": strategy, "targeting": targeting, "status": PAUSED, "start_time": _stamp(start)}
    if bid is not None:
        adset["bid_amount"] = str(bid)
    if end is not None:
        adset["end_time"] = _stamp(end)
    if leads:
        adset["promoted_object"] = {"page_id": page}
        adset["destination_type"] = "ON_AD"
    out_ads, names = [], set()
    for i, a in enumerate(ads, 1):
        n, spec = _creative(a, page, leads, i)
        if n in names:
            _no("Ad %d has the same name as another ad. Give each ad its own name." % i)
        names.add(n)
        out_ads.append({"name": n, "adset_id": "{adset}", "creative": spec, "status": PAUSED})
    plan = {"account_id": acct, "run_id": run_id, "test_client": bool(test_client), "page_id": page,
            "campaign": campaign, "adset": adset, "ads": out_ads}
    plan["digest"] = digest(plan)
    recheck(plan)
    return plan


PLAN_KEYS = {"account_id", "run_id", "test_client", "page_id", "campaign", "adset", "ads", "digest"}
CAMPAIGN_KEYS = {"name", "objective", "status", "special_ad_categories", "buying_type", "is_adset_budget_sharing_enabled"}
ADSET_NEED = {"name", "campaign_id", "daily_budget", "billing_event", "optimization_goal", "bid_strategy",
              "targeting", "status", "start_time"}
ADSET_MAY = {"bid_amount", "end_time", "promoted_object", "destination_type"}
AD_KEYS = {"name", "adset_id", "creative", "status"}
LINK_KEYS = {"image_hash", "link", "message", "call_to_action", "name"}
_SENT_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+0000")
TAMPERED = "The plan holds something that was not checked here. Check it again. Nothing was sent."


def assert_paused(plan):
    """Raise unless every object in the plan is paused and only the three
    allowed kinds appear. Called by check and again before any send."""
    if not isinstance(plan, dict) or set(plan) - PLAN_KEYS:
        _no("The plan holds something that is not a campaign, an ad set or an ad. Nothing was sent.")
    ads = plan.get("ads")
    objs = [plan.get("campaign"), plan.get("adset")] + (list(ads) if isinstance(ads, (list, tuple)) else [None])
    if len(objs) < 3 or any(not isinstance(o, dict) or o.get("status") != PAUSED for o in objs):
        _no("Every object must be created paused. Nothing was sent.")
    for o in objs:
        for k in ("effective_status", "configured_status"):
            if k in o:
                _no("Every object must be created paused. Nothing was sent.")


def recheck(plan):
    """Review R396-S1: the shape of a plan read back from the server's store,
    checked again before operations are built, so a plan changed after check
    (even with its digest recomputed) cannot reach Meta with fields, paths or
    values check would refuse. Plans never leave the server; this is the
    second line, not the first."""
    assert_paused(plan)
    try:
        ok = _shape(plan)
    except (TypeError, KeyError, ValueError, AttributeError):
        ok = False
    if not ok:
        _no(TAMPERED)


def _shape(p):
    if set(p) != PLAN_KEYS or not isinstance(p["account_id"], str) or not _DIGITS.fullmatch(p["account_id"]):
        return False
    if int(p["account_id"]) == 0 or not isinstance(p["run_id"], str) or not _RUN.fullmatch(p["run_id"]):
        return False
    if not isinstance(p["test_client"], bool):
        return False
    tail = run_suffix(p["run_id"])
    c, a, ads = p["campaign"], p["adset"], p["ads"]
    if set(c) != CAMPAIGN_KEYS or c["objective"] not in GOALS or c["buying_type"] != "AUCTION":
        return False
    if c["is_adset_budget_sharing_enabled"] is not False or not isinstance(c["special_ad_categories"], list):
        return False
    if any(x not in SPECIAL_CATEGORIES for x in c["special_ad_categories"]):
        return False
    for o in (c, a):
        if not isinstance(o["name"], str) or not o["name"].endswith(tail) or len(o["name"]) > NAME_MAX or _CTRL.search(o["name"]):
            return False
    if p["test_client"] and not is_test_name(c["name"][:-len(tail)]):
        return False
    leads = c["objective"] == "OUTCOME_LEADS"
    if not ADSET_NEED <= set(a) <= ADSET_NEED | ADSET_MAY or a["campaign_id"] != "{campaign}":
        return False
    if not isinstance(a["daily_budget"], str) or not _WHOLE.fullmatch(a["daily_budget"]):
        return False
    budget = int(a["daily_budget"])
    if not 0 < budget <= BUDGET_MAX or a["billing_event"] != "IMPRESSIONS" or a["optimization_goal"] not in GOALS[c["objective"]]:
        return False
    if a["bid_strategy"] not in STRATEGY_WORDS or (a["bid_strategy"] in NEEDS_BID) != ("bid_amount" in a):
        return False
    if "bid_amount" in a and (not isinstance(a["bid_amount"], str) or not _WHOLE.fullmatch(a["bid_amount"])
                              or not 0 < int(a["bid_amount"]) <= budget):
        return False
    for k in ("start_time", "end_time"):
        if k in a and (not isinstance(a[k], str) or not _SENT_TIME.fullmatch(a[k])):
            return False
    t = a["targeting"]
    if set(t) != {"geo_locations", "age_min", "age_max", "targeting_automation"} or set(t["geo_locations"]) != {"countries"}:
        return False
    cs = t["geo_locations"]["countries"]
    if not isinstance(cs, list) or not 1 <= len(cs) <= MAX_COUNTRIES or any(not isinstance(x, str) or not _COUNTRY.fullmatch(x) for x in cs):
        return False
    if any(isinstance(t[k], bool) or not isinstance(t[k], int) for k in ("age_min", "age_max")) or not AGE_MIN <= t["age_min"] <= t["age_max"] <= AGE_MAX:
        return False
    if t["targeting_automation"] not in ({"advantage_audience": 1}, {"advantage_audience": 0}):
        return False
    page = p["page_id"]
    if not isinstance(page, str) or not _DIGITS.fullmatch(page) or int(page) == 0:
        return False
    if leads != ("promoted_object" in a) or leads != ("destination_type" in a):
        return False
    if leads and (a["promoted_object"] != {"page_id": page} or a["destination_type"] != "ON_AD"):
        return False
    if not isinstance(ads, list) or not 1 <= len(ads) <= MAX_ADS:
        return False
    pages = set()
    if len({ad.get("name") for ad in ads if isinstance(ad, dict)}) != len(ads):   # review R399-O2
        return False
    for ad in ads:
        if set(ad) != AD_KEYS or ad["adset_id"] != "{adset}" or not isinstance(ad["name"], str):
            return False
        if not 1 <= len(ad["name"]) <= NAME_MAX or _CTRL.search(ad["name"]) or " ".join(ad["name"].split()) != ad["name"]:
            return False
        cr = ad["creative"]
        if not isinstance(cr, dict):
            return False
        if "object_story_id" in cr:
            if set(cr) != ({"object_story_id", "call_to_action"} if leads else {"object_story_id"}):
                return False
            m = _POST.fullmatch(cr["object_story_id"])
            if not m:
                return False
            pages.add(m.group(1))
            if leads and not _cta_ok(cr["call_to_action"], True, None):
                return False
        else:
            if set(cr) != {"object_story_spec"} or set(cr["object_story_spec"]) != {"page_id", "link_data"}:
                return False
            sp = cr["object_story_spec"]
            ld = sp["link_data"]
            if not isinstance(sp["page_id"], str) or not _DIGITS.fullmatch(sp["page_id"]):
                return False
            pages.add(sp["page_id"])
            if not {"image_hash", "link", "message", "call_to_action"} <= set(ld) <= LINK_KEYS:
                return False
            if not isinstance(ld["image_hash"], str) or not _HASH.fullmatch(ld["image_hash"]) or not _link_ok(ld["link"]):
                return False
            if not _plain(ld["message"], TEXT_MAX) or ("name" in ld and not _plain(ld["name"], 255)):
                return False
            if not _cta_ok(ld["call_to_action"], leads, ld["link"]):
                return False
    if pages != {page}:
        return False
    return True


def _cta_ok(cta, leads, link):
    """The button exactly as check builds it: a type from the list and a
    value of only the lead form (Leads) or only the ad's own link."""
    if not isinstance(cta, dict) or set(cta) != {"type", "value"} or cta["type"] not in CTAS:
        return False
    v = cta["value"]
    if not isinstance(v, dict):
        return False
    if leads:
        f = v.get("lead_gen_form_id")
        return set(v) == {"lead_gen_form_id"} and isinstance(f, str) and bool(_DIGITS.fullmatch(f)) and int(f) > 0
    return v == {"link": link}


def digest(plan):
    body = {k: v for k, v in plan.items() if k != "digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def operations(plan):
    """The calls in send order: one campaign, one ad set, then each ad. The
    ad set's campaign_id and each ad's adset_id are filled in by the sender
    from the id Meta returned for the step before, read back first."""
    recheck(plan)
    if plan.get("digest") != digest(plan):
        _no("The plan changed after it was checked. Check it again. Nothing was sent.")
    act = "act_" + plan["account_id"]
    ops = [{"kind": "campaign", "path": act + "/campaigns", "body": plan["campaign"]},
           {"kind": "adset", "path": act + "/adsets", "body": plan["adset"]}]
    ops += [{"kind": "ad", "path": act + "/ads", "body": a} for a in plan["ads"]]
    if any(o["kind"] not in KINDS for o in ops):
        _no("The plan holds something that is not a campaign, an ad set or an ad. Nothing was sent.")
    return ops


def run_suffix(run_id):
    return " r " + run_id


def find_by_run(campaigns, run_id):
    """The campaigns, from a read of the account's campaigns, whose name ends
    with this run id. Used after a lost answer before anything is sent again:
    one match means it landed, none means it did not, more than one is
    stopped for a person."""
    if not isinstance(run_id, str) or not _RUN.fullmatch(run_id):
        return []
    if not isinstance(campaigns, (list, tuple)):   # review R396-F4
        return []
    tail = run_suffix(run_id)
    return [c for c in campaigns if isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"].endswith(tail)]


def money(minor, decimals):
    """A minor unit amount in the currency's own decimals, for the preview."""
    if decimals not in (0, 2, 3):
        decimals = 2
    n = int(minor)
    return str(n) if decimals == 0 else "%d.%0*d" % (n // 10**decimals, decimals, n % 10**decimals)


def preview(plan, *, currency="USD", decimals=2):
    """Plain lines for the confirmation step."""
    c, s = plan["campaign"], plan["adset"]
    obj = "Leads" if c["objective"] == "OUTCOME_LEADS" else "Traffic"
    lines = ["Campaign: " + c["name"] + " (paused)", "Objective: " + obj,
             "Special ad categories: " + (", ".join(c["special_ad_categories"]).replace("_", " ").lower() or "none"),
             "Ad set: " + s["name"] + " (paused)",
             "Daily budget: " + money(s["daily_budget"], decimals) + " " + currency,
             "Bid strategy: " + STRATEGY_WORDS[s["bid_strategy"]] +
             (", bid " + money(s["bid_amount"], decimals) + " " + currency if "bid_amount" in s else ""),
             "Countries: " + ", ".join(s["targeting"]["geo_locations"]["countries"]) +
             "; ages %d to %d" % (s["targeting"]["age_min"], s["targeting"]["age_max"]) +
             "; Advantage audience " + ("on" if s["targeting"]["targeting_automation"]["advantage_audience"] else "off"),
             "Starts: " + s["start_time"] + ("; ends: " + s["end_time"] if "end_time" in s else "; no end time")]
    for a in plan["ads"]:
        src = "existing post" if "object_story_id" in a["creative"] else "image already in the account"
        lines.append("Ad: " + a["name"] + " from an " + src + " (paused)")
    lines.append("Nothing is turned on. Turn it on in Meta Ads Manager after you have checked it.")
    return lines
