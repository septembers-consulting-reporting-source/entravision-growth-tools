"""Business DNA: the business profile the product works out for itself
(round 112).

Jefe, Sep 24: "nobody and i mean nobody is going to like looking at this
thing, ai should do all of this, it should be automatic including the
business context etc for funnel studio". The round 111 Brain asked a person
to type the goal event, the brand terms, the cities and the target before it
could think. Every one of those is already written in the client's own data:
the goal is the conversion Google and Meta are both told to optimize for, the
brand terms are the client's name as searchers type it, the business model is
what GA4 and the conversion categories record, the places are where the
sessions come from, the pages are where the ads land.

So this reads the warehouse and works the profile out, and every fact
carries three things so nothing is a guess dressed up as knowledge:

  value       what it concluded
  confidence  high (several sources agree), medium (one clear source),
              low (a weak signal, shown so a person can correct it)
  evidence    the numbers it concluded from, in plain words

A fact a person has confirmed always wins over an inferred one, and the
target cost is never inferred: the account's own current cost per goal is
shown as the anchor, and a target stays a person's decision (round 84's
rule, kept on purpose).

  gather(dash, slug, token, today)   the evidence, each read failing alone
  infer(evidence, client, cfg)       the DNA (pure; tested)
  effective(dna, confirmed)          the profile every other module reads
  context_fill(dna, context)         the empty business context fields the
                                     evidence can fill, with provenance
  load / save                        clients/{slug}/brain/dna
"""
from __future__ import annotations

import datetime as dt
import json
import re

VERSION = "dna-round116-codex-v1"
WINDOW_DAYS = 90

# Events that are steps or noise, never a business goal on their own.
MICRO_EVENTS = {
    "page_view", "session_start", "first_visit", "user_engagement", "scroll", "click",
    "view_search_results", "file_download", "video_start", "video_progress", "video_complete",
    "form_start", "view_item", "view_item_list", "select_item", "add_to_cart", "view_cart",
    "begin_checkout", "add_shipping_info", "add_payment_info", "remove_from_cart",
    "select_promotion", "view_promotion", "login", "search", "select_content", "share",
    "add_to_wishlist", "view_promotion", "screen_view", "app_remove", "notification_receive",
}
LEAD_WORDS = ("lead", "signup", "sign_up", "register", "registration", "form_submit", "submit",
              "contact", "quote", "book", "appointment", "schedule", "apply", "application",
              "enquir", "inquir", "consult", "qualif", "eligib", "request")
SAAS_WORDS = ("trial", "demo", "activat", "onboard", "subscri", "upgrade", "workspace")
INFO_WORDS = ("webinar", "masterclass", "course", "coaching", "strategy_call", "booked_call",
              "vsl", "optin", "opt_in")
CALL_WORDS = ("call", "phone", "directions", "get_directions", "tel_click")
DONATE_WORDS = ("donat", "volunteer", "give")
GOOGLE_LEAD = {"SUBMIT_LEAD_FORM", "SIGNUP", "CONTACT", "PHONE_CALL_LEAD", "IMPORTED_LEAD",
               "QUALIFIED_LEAD", "CONVERTED_LEAD", "BOOK_APPOINTMENT", "REQUEST_QUOTE", "LEAD"}
GOOGLE_LOCAL = {"GET_DIRECTIONS", "PHONE_CALL_LEAD", "STORE_VISIT"}
GOOGLE_COMMERCE = {"PURCHASE", "STORE_SALE"}
PAID_GROUPS = {"Paid Search", "Paid Social", "Paid Shopping", "Paid Video", "Paid Other",
               "Cross-network", "Display", "Audio"}
META_LEADS = ("lead", "complete_registration", "submit_application", "contact", "schedule")
META_PURCHASE = ("purchase",)

MODEL_PHRASE = {
    "ecommerce": "an online store", "lead_gen": "a lead generation business",
    "saas": "a software business", "local_service": "a local service business",
    "info_product": "an info product or coaching business", "nonprofit": "a nonprofit or public program",
}
MODEL_WITH = {
    "ecommerce": "an online store", "lead_gen": "lead generation", "saas": "trials or demos",
    "local_service": "local calls and visits", "info_product": "webinars or applications",
    "nonprofit": "a public program",
}
MODEL_LABELS = {
    "ecommerce": "Online store",
    "lead_gen": "Lead generation",
    "saas": "Software (trial or demo)",
    "local_service": "Local service business",
    "info_product": "Info product or coaching",
    "nonprofit": "Nonprofit or public program",
}


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _key(s) -> str:
    return "".join(ch for ch in str(s or "").lower() if ch.isalnum())


def _words(s) -> str:
    return " ".join("".join(ch if ch.isalnum() else " " for ch in str(s or "").lower()).split())


try:
    import money as M
except ImportError:  # pragma: no cover - package layout
    from portal import money as M
try:
    from src import measurement as MM
except ImportError:  # pragma: no cover - container layout
    import measurement as MM  # type: ignore

CURRENCY = M.SYMBOLS
symbol = M.symbol
PURCHASE_KEYS = {"purchase", "purchases", "ecommercepurchase", "order", "ordercompleted", "checkoutcompleted"}
LEAD_KEYS = {"generatelead", "lead", "submitleadform", "formsubmit", "completeregistration", "signup"}


def fact(value, confidence: str, evidence: list, source: str) -> dict:
    return {"value": value, "confidence": confidence,
            "evidence": [str(x) for x in evidence if x][:6], "source": source}


# ------------------------------------------------------------------ evidence

def _truth(v) -> bool:
    return (str(v).lower() == "true") if isinstance(v, str) else bool(v)


def _catalog_row(j) -> dict | None:
    """One gads_conversion_catalog row as evidence. A part the pipeline did
    not read stays None (send_to, ga4_event): unknown, never empty."""
    try:
        x = json.loads(j) if isinstance(j, str) else dict(j or {})
    except (TypeError, ValueError):
        return None
    if not x.get("name"):
        return None
    st = x.get("send_to")
    prim = x.get("primary_for_goal")
    return {"id": str(x.get("conversion_action_id") or ""), "name": x["name"],
            "category": str(x.get("category") or "").upper(), "status": x.get("status") or "",
            "primary": None if prim is None else _truth(prim),
            "send_to": None if st is None else [v for v in str(st).split(",") if v],
            "ga4_event": x.get("ga4_event_name"), "ga4_property_id": x.get("ga4_property_id") or ""}


def gather(dash, slug: str, token: str, today: dt.date) -> dict:
    """Every read the inference needs, over the trailing WINDOW_DAYS. Each
    read fails alone and is recorded in `errors`, never read as empty."""
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    end = today - dt.timedelta(days=1)
    start = end - dt.timedelta(days=WINDOW_DAYS - 1)
    params = [dash._p("slug", slug), dash._p("s", start, "DATE"), dash._p("e", end, "DATE")]
    ev = {"window": {"start": start.isoformat(), "end": end.isoformat()}, "errors": {}}
    w = "client_slug=@slug AND date BETWEEN @s AND @e"
    sqls = _statements(p, w)
    # Every read at once: thirteen small reads in sequence cost a page
    # several seconds; together they cost the slowest one.
    import concurrent.futures as _cf
    results = {}

    def one(name):
        try:
            return name, dash._rows(sqls[name], params, token), None
        except Exception as exc:  # noqa: BLE001 - recorded, never an empty
            return name, None, f"{type(exc).__name__}: {str(exc)[:120]}"
    with _cf.ThreadPoolExecutor(max_workers=8) as pool:
        for name, rows, err in pool.map(one, list(sqls)):
            results[name] = rows
            if err:
                ev["errors"][name] = err

    def read(name, _sql=None):
        return results.get(name)

    r = read("key_events")
    ev["key_events"] = None if r is None else [
        {"name": x.get("name") or "", "count": _f(x.get("n")), "key": _f(x.get("k"))} for x in r]
    r = read("traffic")
    ev["traffic"] = None if r is None else {
        x.get("ch") or "(not set)": {"sessions": _f(x.get("s")), "users": _f(x.get("u")),
                                     "new_users": _f(x.get("nu")), "key_events": _f(x.get("k")),
                                     "purchases": _f(x.get("p")), "revenue": _f(x.get("rv"))} for x in r}
    r = read("google_actions")
    ev["google_actions"] = None if r is None else [
        {"name": x.get("name") or "", "category": (x.get("cat") or "").upper(),
         "conversions": _f(x.get("c")), "value": _f(x.get("v"))} for x in r]
    r = read("google_campaigns")
    ev["google_campaigns"] = None if r is None else [
        {"id": str(x.get("id") or ""), "name": x.get("name") or "", "channel": x.get("ch") or "",
         "bidding": x.get("bid") or "", "cost": _f(x.get("cost")), "conversions": _f(x.get("conv")),
         "value": _f(x.get("val")), "clicks": _f(x.get("clicks")), "impressions": _f(x.get("imp")),
         "budget_lost": None if x.get("bl") in (None, "") else _f(x.get("bl")),
         "currency": str(x.get("cur") or "").upper()} for x in r]
    r = read("search_terms")
    ev["search_terms"] = None if r is None else [
        {"term": x.get("t") or "", "campaign": x.get("c") or "", "cost": _f(x.get("cost")),
         "clicks": _f(x.get("clicks")), "impressions": _f(x.get("imp")),
         "conversions": _f(x.get("conv"))} for x in r]
    r = read("meta_actions")
    ev["meta_actions"] = None if r is None else [
        {"type": x.get("t") or "", "count": _f(x.get("n")), "value": _f(x.get("v"))} for x in r]
    r = read("meta_campaigns")
    ev["meta_campaigns"] = None if r is None else [
        {"id": str(x.get("id") or ""), "name": x.get("name") or "", "objective": x.get("obj") or "",
         "spend": _f(x.get("spend")), "currency": str(x.get("cur") or "").upper()} for x in r]
    r = read("meta_custom")
    ev["meta_custom"] = None if r is None else [
        {"id": str(x.get("id") or ""), "name": x.get("name") or "", "rule_event": x.get("rule_event")} for x in r]
    r = read("gtm_map")
    ev["gtm_map"] = None if r is None else [
        dict(x, paused=_truth(x.get("paused")), dynamic_event_name=_truth(x.get("dynamic_event_name"))) for x in r]
    r = read("google_catalog")
    ev["google_catalog"] = None if r is None else [c for c in (_catalog_row(x.get("j")) for x in r) if c]
    r = read("geo")
    ev["geo"] = None if r is None else [
        {"country": x.get("country") or "", "region": x.get("region") or "", "city": x.get("city") or "",
         "sessions": _f(x.get("s")), "key_events": _f(x.get("k"))} for x in r]
    r = read("pages")
    ev["pages"] = None if r is None else [
        {"page": x.get("page") or "(not set)", "channel": x.get("ch") or "(not set)",
         "sessions": _f(x.get("s")), "key_events": _f(x.get("k")), "revenue": _f(x.get("rv"))} for x in r]
    r = read("devices")
    ev["devices"] = None if r is None else {x.get("d") or "(not set)": _f(x.get("s")) for x in r}
    r = read("items")
    ev["items"] = None if r is None else [
        {"id": x.get("id") or "", "name": x.get("name") or "", "category": x.get("cat") or "",
         "revenue": _f(x.get("rv")), "purchased": _f(x.get("pu")), "viewed": _f(x.get("vw")),
         "carted": _f(x.get("ca"))} for x in r]
    r = read("hourly")
    ev["hourly"] = None if r is None else [
        {"dow": str(x.get("dow") or ""), "hour": str(x.get("hour") or ""), "sessions": _f(x.get("s")),
         "key_events": _f(x.get("k"))} for x in r]
    return ev


def _statements(p: str, w: str) -> dict:
    """The evidence reads, by name."""
    return {
        "key_events": (f"SELECT eventName AS name, SUM(eventCount) AS n, SUM(keyEvents) AS k "
                           f"FROM `{p}.ga4_key_events` WHERE {w} GROUP BY 1 ORDER BY n DESC LIMIT 200"),
        "traffic": (f"SELECT IFNULL(sessionDefaultChannelGroup,'(not set)') AS ch, SUM(sessions) AS s, "
                        f"SUM(totalUsers) AS u, SUM(newUsers) AS nu, SUM(keyEvents) AS k, "
                        f"SUM(ecommercePurchases) AS p, SUM(purchaseRevenue) AS rv "
                        f"FROM `{p}.ga4_traffic` WHERE {w} GROUP BY 1"),
        "google_actions": (f"SELECT conversion_action_name AS name, "
                               f"ANY_VALUE(conversion_action_category) AS cat, SUM(conversions) AS c, "
                               f"SUM(conversions_value) AS v FROM `{p}.gads_conversion_actions` "
                               f"WHERE {w} GROUP BY 1 ORDER BY c DESC LIMIT 60"),
        "google_campaigns": (f"SELECT campaign_id AS id, ANY_VALUE(campaign_name) AS name, "
                                 f"ANY_VALUE(campaign_advertising_channel_type) AS ch, "
                                 f"ANY_VALUE(campaign_bidding_strategy_type) AS bid, SUM(cost) AS cost, "
                                 f"SUM(conversions) AS conv, SUM(conversions_value) AS val, "
                                 f"SUM(clicks) AS clicks, SUM(impressions) AS imp, "
                                 f"AVG(search_budget_lost_impression_share) AS bl, "
                                 f"ANY_VALUE(customer_currency_code) AS cur "
                                 f"FROM `{p}.gads_campaigns` WHERE {w} GROUP BY 1 ORDER BY cost DESC LIMIT 100"),
        "search_terms": (f"SELECT search_term_view_search_term AS t, ANY_VALUE(campaign_name) AS c, "
                             f"SUM(cost) AS cost, SUM(clicks) AS clicks, SUM(impressions) AS imp, "
                             f"SUM(conversions) AS conv FROM `{p}.gads_search_terms` WHERE {w} "
                             f"GROUP BY 1 ORDER BY cost DESC LIMIT 400"),
        "meta_actions": (f"SELECT action_type AS t, SUM(actions) AS n, SUM(value) AS v "
                             f"FROM `{p}.meta_actions` WHERE {w} GROUP BY 1 ORDER BY n DESC LIMIT 80"),
        "meta_campaigns": (f"SELECT ANY_VALUE(objective) AS obj, SUM(spend) AS spend, "
                               f"campaign_id AS id, ANY_VALUE(campaign_name) AS name, ANY_VALUE(currency) AS cur "
                               f"FROM `{p}.meta_campaigns` WHERE {w} GROUP BY campaign_id"),
        # Round 115: the rule's pixel event, read through JSON so the read
        # works before and after /setup adds the column (NULL = unread).
        # Round 116: the NEWEST row per custom conversion, never ANY_VALUE,
        # so renamed conversions use the latest snapshot. The parser marker
        # is also needed: the newest row may predate a successful strict-parser
        # sync. Freshness and parser provenance answer different questions.
        "meta_custom": (f"SELECT id, latest.name AS name, latest.rule_event AS rule_event FROM ("
                            f"SELECT custom_id AS id, ARRAY_AGG(STRUCT(t.name AS name, "
                            f"IF(JSON_VALUE(TO_JSON_STRING(t), '$.rule_scope') = 'event_only_v1', "
                            f"JSON_VALUE(TO_JSON_STRING(t), '$.rule_event'), NULL) AS rule_event) "
                            f"ORDER BY t.date DESC LIMIT 1)[OFFSET(0)] AS latest "
                            f"FROM `{p}.meta_custom_conversions` t WHERE client_slug=@slug AND @s <= @e "
                            f"GROUP BY custom_id)"),
        # Round 115 (the identity cheat code): the live GTM map and the
        # Google Ads conversion catalog. Configuration, not counts, so not
        # windowed.
        "gtm_map": (f"SELECT source, event_name, same_act_group, paused, dynamic_event_name, confidence, "
                        f"tag_name, trigger_names, firing_trigger_ids FROM `{p}.measurement_map` "
                        f"WHERE client_slug=@slug AND @s <= @e"),
        "google_catalog": (f"SELECT TO_JSON_STRING(t) AS j FROM `{p}.gads_conversion_catalog` t "
                               f"WHERE client_slug=@slug AND @s <= @e"),
        "geo": (f"SELECT country, region, city, SUM(sessions) AS s, SUM(keyEvents) AS k "
                    f"FROM `{p}.ga4_geo` WHERE {w} GROUP BY 1,2,3 ORDER BY s DESC LIMIT 80"),
        "pages": (f"SELECT landingPage AS page, IFNULL(sessionDefaultChannelGroup,'(not set)') AS ch, "
                      f"SUM(sessions) AS s, SUM(keyEvents) AS k, SUM(purchaseRevenue) AS rv "
                      f"FROM `{p}.ga4_overview_pages` WHERE {w} GROUP BY 1,2 ORDER BY s DESC LIMIT 300"),
        "devices": (f"SELECT IFNULL(deviceCategory,'(not set)') AS d, SUM(sessions) AS s "
                        f"FROM `{p}.ga4_overview` WHERE {w} GROUP BY 1"),
        "items": (f"SELECT itemId AS id, ANY_VALUE(itemName) AS name, ANY_VALUE(itemCategory) AS cat, "
                      f"SUM(itemRevenue) AS rv, SUM(itemsPurchased) AS pu, SUM(itemsViewed) AS vw, "
                      f"SUM(itemsAddedToCart) AS ca FROM `{p}.ga4_items` WHERE {w} "
                      f"GROUP BY 1 ORDER BY rv DESC LIMIT 60"),
        "hourly": (f"SELECT dayOfWeek AS dow, hour, SUM(sessions) AS s, SUM(keyEvents) AS k "
                       f"FROM `{p}.ga4_hourly` WHERE {w} GROUP BY 1,2"),
    }


# ------------------------------------------------------------------ inference

def _is_micro(name: str) -> bool:
    return name.lower() in MICRO_EVENTS


def _has(name: str, words) -> bool:
    k = name.lower()
    return any(w in k for w in words)


def _goal(ev: dict, cfg: dict, client: dict | None = None) -> tuple:
    """The one conversion the business counts. A GA4 key event scores for
    every ad platform action that carries the same name, for being the
    configured KPI, and for a volume that behaves like an outcome rather than
    a page view."""
    kes = ev.get("key_events") or []
    gacts = ev.get("google_actions") or []
    macts = ev.get("meta_actions") or []
    custom = ev.get("meta_custom") or []
    traffic = ev.get("traffic") or {}
    sessions = sum(v.get("sessions", 0) for v in traffic.values()) or None
    configured = str(((cfg or {}).get("primary_kpi") or {}).get("event")
                     or ((cfg or {}).get("primary_kpi") or {}).get("ga4_event") or "")
    candidates = [k for k in kes if k.get("key", 0) > 0 or k.get("name") == configured]
    scored = []
    for k in candidates:
        name = k["name"]
        s, why = 0, []
        if _is_micro(name):
            s -= 3
        g = [a for a in gacts if _key(a["name"]) and (_key(a["name"]) == _key(name)
                                                      or _key(name) in _key(a["name"]))]
        res = _resolve(ev, name, client) if (ev.get("gtm_map") or ev.get("google_catalog")) else None
        ident = res["ident"] if res else None
        tied = 0.0
        if ident:
            g = [a for a in g if a["name"] not in ident["google_reject"]]
            if ident["google_candidates"]:
                g = []
        if g:
            s += 3
            why.append(f"Google Ads counts it as \"{g[0]['name']}\" ({g[0]['conversions']:,.0f} in 90 days)")
        elif ident and ident["google_candidates"]:
            # Configuration ties Google Ads conversions to this event, whatever
            # they are called: evidence it is an outcome the business counts,
            # whether or not the reference is settled.
            s += 3
            how = "tied by the GTM trigger" if ident["google_basis"] != "ga4_import" else "imported from GA4"
            if ident["google"]:
                tied = _google_count(gacts, ident["google"])
                why.append(f"Google Ads counts it as \"{ident['google'][0]}\" ({tied:,.0f} in 90 days), {how}")
            else:
                why.append(f"Google Ads conversions are tied to it by configuration "
                           f"({', '.join(ident['google_candidates'])}); which one is the reference needs a person")
        mc = [c for c in custom if _key(c["name"]) and (_key(c["name"]) == _key(name)
                                                        or _key(name) in _key(c["name"]))]
        if ident and (ident["meta"] or ident["meta_review"]):
            mc = []
        if ident and any(f"offsite_conversion.custom.{c['id']}" in ident["meta_reject"] for c in mc):
            mc = [c for c in mc if f"offsite_conversion.custom.{c['id']}" not in ident["meta_reject"]]
        if mc:
            s += 2
            why.append(f"Meta has a custom conversion named \"{mc[0]['name']}\"")
        elif ident and ident["meta"]:
            s += 2
            tied += sum(a["count"] for a in macts if a["type"] == ident["meta"])
            why.append(f"Meta counts it as {ident['meta']}, tied by the GTM trigger")
        if name == configured:
            s += 2
            why.append("it is the report's configured KPI")
        if name == "purchase" and any(a["category"] in GOOGLE_COMMERCE for a in gacts):
            s += 2
            why.append("Google Ads counts purchases")
        if sessions and 0 < k["count"] <= sessions * 0.5:
            s += 1
        elif sessions and k["count"] > sessions * 0.5:
            s -= 2
        if _has(name, LEAD_WORDS + SAAS_WORDS + INFO_WORDS + DONATE_WORDS) or name == "purchase":
            s += 1
        ad = sum(a["conversions"] for a in g) + tied
        for c in mc:
            ad += sum(a["count"] for a in macts if a["type"] == f"offsite_conversion.custom.{c['id']}")
        if name == "purchase":
            ad += sum(a["count"] for a in macts if a["type"] in ("offsite_conversion.fb_pixel_purchase", "omni_purchase"))
        scored.append([s, k, why, ad])
    # The goal the ADS are buying: the candidate the platforms report the
    # most of (Example Nonprofit's ads buy signups; its store also sells). A store
    # that also takes signups, where the ads buy the signup, is judged on
    # the signup.
    driven = sorted((t for t in scored if t[3] > 0), key=lambda t: -t[3])
    if driven and (len(driven) == 1 or driven[0][3] >= driven[1][3] * 1.2):
        driven[0][0] += 2
        driven[0][2].append(f"the ads report more of it than of any other goal ({driven[0][3]:,.0f} in 90 days)")
    objectives = {str(c.get("objective") or "").upper() for c in (ev.get("meta_campaigns") or [])}
    for t in scored:
        n = t[1]["name"]
        if ("OUTCOME_LEADS" in objectives or "LEAD_GENERATION" in objectives) and _has(n, LEAD_WORDS):
            t[0] += 1
            t[2].append("Meta runs lead campaigns")
        if "OUTCOME_SALES" in objectives and n == "purchase":
            t[0] += 1
            t[2].append("Meta runs sales campaigns")
    scored = [tuple(t[:3]) for t in scored]
    scored.sort(key=lambda t: (-t[0], -t[1]["count"]))
    return scored


def _meta_goal(ev: dict, goal: str) -> tuple:
    custom = ev.get("meta_custom") or []
    macts = {a["type"]: a for a in ev.get("meta_actions") or []}
    for c in custom:
        if goal and _key(c["name"]) and (_key(c["name"]) == _key(goal) or _key(goal) in _key(c["name"])):
            t = f"offsite_conversion.custom.{c['id']}"
            n = (macts.get(t) or {}).get("count")
            return t, (f"Meta custom conversion \"{c['name']}\" ({t})"
                       + (f", {n:,.0f} recorded in 90 days" if n else ", not yet recorded in the window"))
    if goal == "purchase":
        for t in ("offsite_conversion.fb_pixel_purchase", "omni_purchase", "purchase"):
            if t in macts:
                return t, f"Meta records {t} ({macts[t]['count']:,.0f} in 90 days)"
    if _key(goal) in LEAD_KEYS:
        # Only a standard lead event maps to Meta's standard lead actions. A
        # custom goal (Qualified_Signup) is never substituted with a generic
        # lead action: unmapped stays unmapped (Codex N03).
        for t in ("offsite_conversion.fb_pixel_lead", "lead", "onsite_conversion.lead_grouped",
                  "offsite_conversion.fb_pixel_complete_registration"):
            if t in macts and macts[t]["count"] > 0:
                return t, f"Meta records {t} ({macts[t]['count']:,.0f} in 90 days), its standard action for this event"
    return "", ""


def _action_key(s) -> str:
    """The matching rule every Google reader shares (signal_watch.action_key):
    lower case ASCII letters and digits only."""
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _google_goal(gacts: list, goal: str) -> list:
    # A step such as "Qualified Signup Form Start" is not the signup.
    # Keep resolution as strict as the readers that consume this list.
    key = re.sub(r"[^a-z0-9]", "", str(goal or "").lower())
    return list(dict.fromkeys(a["name"] for a in gacts if key and
                             re.sub(r"[^a-z0-9]", "", str(a.get("name") or "").lower()) == key))


def _identity(ev: dict, goal: str, client: dict | None = None) -> dict:
    """What configuration says the goal's Google action and Meta result are,
    before any name is compared. Round 116, after Codex's round 115 review:

      candidates  Google actions the configuration ties to the goal: a tag
                  on the GA4 goal's own trigger (template tags only; custom
                  HTML is named, never proof), and imports of the GA4 goal
                  from the same GA4 property (known on both sides)
      reference   exactly one known primary candidate, with all others
                  known secondary, becomes the reporting reference. This
                  does not establish campaign bidding or deduplication.
      review      several primary candidates, none primary, or unread
                  optimization status: a person chooses the reporting
                  reference. Campaign and custom goals require inspection.
      rejected    an action whose own configuration says it is something
                  else (its tag also fires on another trigger, or it imports
                  another GA4 event or property) is never matched by name
      unknown     configuration silent (no GTM tag, catalog or rules not
                  read, a rule that is not one event): the exact name match
                  decides as before, labeled as a name match

    A trigger link is configuration, not delivery: consent, conditions and
    attribution still move each platform's count, and Signal Watch compares
    them."""
    client = client or {}
    catalog = ev.get("google_catalog")
    snippets = catalog is not None and all(c.get("send_to") is not None for c in catalog)
    prop = str(client.get("ga4_property_id") or "")
    gi = MM.goal_identity(ev.get("gtm_map") or [], goal, catalog if snippets else None,
                          ev.get("meta_custom"), ev.get("meta_actions"),
                          prefer=str(client.get("meta_primary_action") or ""))
    out = {"google": [], "google_basis": "", "google_why": [], "google_review": "", "google_candidates": [],
           "google_reject": {}, "meta": "", "meta_why": "", "meta_notes": [], "meta_review": False,
           "meta_candidates": [], "meta_reject": {}, "gtm": gi}
    why, tied = [], []
    trig = "; ".join(t for t in (gi or {}).get("triggers") or [] if t) or "its trigger"
    if gi and gi.get("paused"):
        why.append(f"the GTM tag that sends {goal} to GA4 is paused, so the container cannot tie it to the "
                   "ad platforms")
    elif gi:
        g = gi["google"]
        tied = list(g["actions"])
        if tied:
            why.append(f"the GTM trigger that sends {goal} to GA4 ({trig}) also fires the Google Ads conversion "
                       f"{', '.join(tied)}")
        for st, reason in g["unresolved"]:
            why.append(f"the goal's trigger also fires the Google Ads conversion {st}, but {reason}")
        for st, other in g["mixed"]:
            why.append(f"the Google Ads conversion {st} fires on the goal's trigger and also on "
                       f"{', '.join(other)}, so it counts more than the goal and is not counted as it")
            for c in catalog or []:
                if st in (c.get("send_to") or []):
                    out["google_reject"][c["name"]] = f"its tag also fires on {', '.join(other)}"
        for st in g.get("html") or []:
            why.append(f"custom HTML on the goal's trigger sends {st}; it is a candidate, not proof it runs for "
                       "every conversion")
    imports = MM.ga4_imports(catalog, goal, prop) if catalog else []
    if imports:
        why.append(f"Google Ads imports the GA4 event {goal} from this property as {', '.join(imports)}")
    for c in catalog or []:
        ge, pid = c.get("ga4_event"), str(c.get("ga4_property_id") or "")
        if ge and ge != goal:
            out["google_reject"].setdefault(c["name"], f"it imports the GA4 event {ge}")
        elif ge == goal and prop and pid and pid != prop:
            out["google_reject"].setdefault(c["name"], f"it imports {goal} from another GA4 property ({pid})")
        elif ge == goal and c["name"] not in imports:
            out["google_reject"].setdefault(c["name"], "its imported GA4 property is unverified")
            why.append(f"{c['name']} imports a GA4 event named {goal}, but its property could not be matched to "
                       "this client's, so it is not counted")
    cands = list(dict.fromkeys(tied + imports))
    out["google_candidates"] = cands
    if cands:
        prim = {c["name"]: c.get("primary") for c in catalog or []}
        primary = [n for n in cands if prim.get(n) is True]
        secondary = [n for n in cands if prim.get(n) is False]
        unknown = [n for n in cands if prim.get(n) is None]
        if unknown:
            out["google_review"] = "unknown"
            why.append("Primary status was not read for " + ", ".join(unknown) +
                       ". Confirm the reference action; an unknown flag is not secondary.")
        elif len(primary) == 1:
            ref = primary[0]
            out["google"], out["google_basis"] = [ref], "gtm" if ref in tied else "ga4_import"
            why.append(f"{ref} is the sole primary candidate and is the reporting reference. "
                       "Campaign goal selection and custom goals were not checked, so this does not establish bidding behavior.")
            if secondary:
                why.append(f"Secondary candidates not added to this reference: {', '.join(secondary)}. "
                           "Secondary actions can still be included in custom campaign goals.")
        elif len(primary) > 1:
            out["google_review"] = "double"
            why.append("Several configured actions are primary: " + ", ".join(primary) +
                       ". Their counts may overlap, but the flags do not prove duplicate conversions or "
                       "which campaigns bid on them. Choose a reporting reference and inspect campaign goals before changing settings.")
        else:
            out["google_review"] = "secondary"
            why.append("All configured candidates are secondary. This alone does not establish bidding: "
                       "custom goals can include secondary actions. Confirm campaign goals and the reference to report.")
        if out["google_review"]:
            out["google_review_why"] = why[-1]
        loose = [a for a in _google_goal(ev.get("google_actions") or [], goal) if a not in cands]
        if loose:
            why.append(f"{', '.join(loose)} is named like the goal but configuration does not tie it to the "
                       "goal, so it is not counted; name it in the business context if it is the goal")
    out["google_why"] = why
    if gi and not gi.get("paused"):
        m = gi["meta"]
        if m["action"]:
            out["meta"] = m["action"]
            out["meta_why"] = (f"the GTM trigger that sends {goal} to GA4 ({trig}) also fires the Meta pixel "
                               f"event {m['event']}: {m['why']}"
                               + (f"; {', '.join(m['others'])} shares the trigger and is not counted as the goal"
                                  if m["others"] else ""))
        elif m["review"]:
            out["meta_review"], out["meta_candidates"] = True, list(m["candidates"])
            out["meta_notes"].append(m["why"])
        elif m["events"]:
            out["meta_notes"].append(f"the goal's trigger fires the Meta pixel event {m['events'][0]}, but {m['why']}")
        for ev_name, other in m["mixed"]:
            out["meta_notes"].append(f"the Meta pixel event {ev_name} fires on the goal's trigger and also on "
                                     f"{', '.join(other)}, so Meta's count of it is more than the goal")
            for t, _w, _k in MM.meta_actions_for(ev_name, ev.get("meta_custom"), ev.get("meta_actions"))[0]:
                out["meta_reject"][t] = f"the pixel event {ev_name} also fires on {', '.join(other)}"
        for e_name in m.get("html") or []:
            out["meta_notes"].append(f"custom HTML on the goal's trigger sends the pixel event {e_name}; it is a "
                                     "candidate, not proof it runs for every conversion")
    return out


def _resolve(ev: dict, goal: str, client: dict | None = None) -> dict:
    """The goal's platform actions, configuration first, the name second.
    Configuration that spoke (a reference or a review) is never replaced by a
    name; a rejected action is never matched by name; silent configuration
    leaves the exact name match in place, labeled as such."""
    ident = _identity(ev, goal, client)
    gacts = ev.get("google_actions") or []
    named = _google_goal(gacts, goal)
    kept = [a for a in named if a not in ident["google_reject"]]
    dropped = [f"{a} is named like the goal, but {ident['google_reject'][a]}, so it is not counted"
               for a in named if a in ident["google_reject"]]
    if ident["google"]:
        g, gbasis = ident["google"], ident["google_basis"]
    elif ident["google_candidates"]:
        g, gbasis = [], "review"
    else:
        g, gbasis = kept, ("name" if kept else "")
    if ident["meta"]:
        mt, mbasis, mwhy = ident["meta"], "gtm", ident["meta_why"]
    elif ident["meta_review"]:
        mt, mbasis, mwhy = "", "review", ""
    else:
        mt, mwhy = _meta_goal(ev, goal)
        if mt in ident["meta_reject"]:
            ident["meta_notes"].append(f"{mt} matched the goal by name, but {ident['meta_reject'][mt]}, so it is "
                                       "not counted")
            mt, mwhy = "", ""
        mbasis = "name" if mt else ""
    return {"ident": ident, "google": g, "google_basis": gbasis, "google_dropped": dropped,
            "meta": mt, "meta_basis": mbasis, "meta_why": mwhy}


def _google_count(gacts: list, names: list) -> float:
    """The goal's Google conversions over the window: the sum over the
    distinct actions named. Actions are never combined by a maximum: counts
    in aggregate cannot show how far two actions overlap (Codex round 115)."""
    keys = {_action_key(x) for x in names or []}
    return sum(_f(a.get("conversions")) for a in gacts or [] if _action_key(a.get("name")) in keys)


def _mappings(ev: dict, names: list, client: dict | None = None) -> dict:
    """{event: {google: [actions], meta: action}} for every candidate goal,
    so a person's choice of goal gets its own platform actions instead of
    the inferred goal's (Codex N03). Empty means unmapped or under review,
    never guessed. Configuration first, the exact name second (_resolve)."""
    out = {}
    for n in names:
        if not n or n in out:
            continue
        r = _resolve(ev, n, client)
        out[n] = {"google": r["google"], "meta": r["meta"], "google_basis": r["google_basis"],
                  "meta_basis": r["meta_basis"]}
    return out


def _brand(client: dict, ev: dict) -> tuple:
    """The client's name as searchers type it: the words, the words run
    together, and the domain's root, kept only when search terms show
    people actually typing them."""
    name = str(client.get("client_name") or client.get("name") or "")
    base = _words(name)
    cands = []
    if base:
        cands += [base, base.replace(" ", "")]
        parts = base.split()
        if len(parts) > 1 and all(len(p) == 1 for p in parts[1:]):
            cands.append(parts[0] + " " + "".join(parts[1:]))
    for origin in client.get("allowed_origins") or []:
        host = re.sub(r"^https?://", "", str(origin)).split("/")[0].lower()
        root = host.split(".")
        if len(root) >= 2:
            label = root[-2] if root[-2] not in ("co", "com", "org") else root[-3] if len(root) > 2 else root[-2]
            label = label.replace("-", " ")
            if label and label not in ("www",):
                cands += [label, label.replace(" ", "")]
    cands = list(dict.fromkeys(c for c in cands if len(c) >= 3))
    raw = ev.get("search_terms")
    terms = raw or []
    seen, evidence = [], []
    for c in cands:
        squashed = c.replace(" ", "")
        hits = [t for t in terms if c in _words(t["term"]) or squashed in _words(t["term"]).replace(" ", "")]
        if hits:
            seen.append(c)
            top = sorted(hits, key=lambda t: -t["clicks"])[:2]
            evidence.append(f"\"{c}\": searched in {len(hits)} term{'s' if len(hits) != 1 else ''} "
                            f"(e.g. " + ", ".join(f"\"{t['term']}\"" for t in top) + ")")
    if seen:
        return seen, "high" if len(seen) >= 2 else "medium", evidence
    if cands and raw is not None:
        return cands[:3], "low", [f"from the client name \"{name}\"; no search term in 90 days contains it yet"]
    return cands[:3], "low", [f"from the client name \"{name}\""] if cands else []


def _location(ev: dict) -> tuple:
    geo = ev.get("geo") or []
    total = sum(g["sessions"] for g in geo)
    if not total:
        return None, "low", [], []
    by_country, by_region = {}, {}
    for g in geo:
        by_country[g["country"]] = by_country.get(g["country"], 0) + g["sessions"]
        key = (g["region"], g["country"])
        by_region[key] = by_region.get(key, 0) + g["sessions"]
    country, cs = max(by_country.items(), key=lambda kv: kv[1])
    (region, _c), rs = max(by_region.items(), key=lambda kv: kv[1])
    cities = [g for g in geo if g["city"] and g["city"] != "(not set)"][:12]
    if rs / total >= 0.6 and region and region != "(not set)":
        value = f"{region}, {country}"
        conf, why = "high" if rs / total >= 0.8 else "medium", [f"{rs / total * 100:.0f}% of sessions are in {region}"]
    else:
        value = country
        conf, why = ("high" if cs / total >= 0.8 else "medium"), [f"{cs / total * 100:.0f}% of sessions are in {country}"]
    return value, conf, why, [c["city"] for c in cities]


def _model(ev: dict, cfg: dict, goal_name: str, client: dict | None = None) -> tuple:
    traffic = ev.get("traffic") or {}
    purchases = sum(v.get("purchases", 0) for v in traffic.values())
    revenue = sum(v.get("revenue", 0) for v in traffic.values())
    gacts = ev.get("google_actions") or []
    kes = ev.get("key_events") or []
    names = [k["name"] for k in kes if k.get("key", 0) > 0]
    score, why = {}, {}

    def add(model, pts, reason):
        score[model] = score.get(model, 0) + pts
        why.setdefault(model, []).append(reason)

    if purchases > 0 and revenue > 0:
        add("ecommerce", 3, f"GA4 recorded {purchases:,.0f} purchases worth {revenue:,.0f} in 90 days")
    if any(a["category"] in GOOGLE_COMMERCE and a["conversions"] > 0 for a in gacts):
        add("ecommerce", 1, "Google Ads counts purchases")
    lead = [n for n in names if _has(n, LEAD_WORDS) and not _is_micro(n)]
    if lead:
        add("lead_gen", 3, "key events such as " + ", ".join(lead[:3]))
    if any(a["category"] in GOOGLE_LEAD and a["conversions"] > 0 for a in gacts):
        add("lead_gen", 1, "Google Ads counts leads or signups")
    if [n for n in names if _has(n, SAAS_WORDS)]:
        add("saas", 3, "key events that look like trials or demos")
    if [n for n in names if _has(n, INFO_WORDS)]:
        add("info_product", 3, "key events that look like webinars, applications or booked calls")
    calls = [a for a in gacts if a["category"] in GOOGLE_LOCAL and a["conversions"] > 0]
    if calls:
        add("local_service", 2, "Google Ads counts calls or directions")
    loc, lconf, _w, _c = _location(ev)
    if calls and loc and "," in loc:
        add("local_service", 1, f"traffic concentrated in {loc}")
    if [n for n in names if _has(n, DONATE_WORDS)]:
        add("nonprofit", 3, "key events that look like donations or volunteering")
    # The goal decides which of two real models leads: a store that also
    # takes signups, where the ads optimize for the signup, is lead
    # generation first (Example Nonprofit), and the other way round.
    if goal_name == "purchase":
        add("ecommerce", 2, "the goal every platform counts is the purchase")
    elif goal_name and _has(goal_name, LEAD_WORDS + SAAS_WORDS + INFO_WORDS):
        add("lead_gen", 2, f"the goal every platform counts is {goal_name}")
    hosts = [re.sub(r"^https?://", "", str(o)).split("/")[0].lower()
             for o in (client or {}).get("allowed_origins") or []]
    if any(h.endswith(".org") for h in hosts):
        add("nonprofit", 1, "the site is a .org")
    configured = str((cfg or {}).get("business_model") or "")
    if configured:
        add(configured if configured in MODEL_LABELS else "lead_gen", 2,
            f"the report is configured as {configured.replace('_', ' ')}")
    if not score:
        return None, "low", [], []
    ranked = sorted(score.items(), key=lambda kv: -kv[1])
    top, pts = ranked[0]
    segments = [m for m, s in ranked if s >= 3]
    conf = "high" if pts >= 4 else "medium" if pts >= 3 else "low"
    evidence = why[top][:3]
    if len(segments) > 1:
        evidence.append("also " + ", ".join(MODEL_LABELS.get(m, m).lower() for m in segments[1:])
                        + ": " + "; ".join(why[m][0] for m in segments[1:]))
    return top, conf, evidence, segments


def _spend(ev: dict) -> tuple:
    """(Google spend, Meta spend) over what was read. An unread source adds
    nothing here; anything that needs to know whether a total is complete
    uses _sources(), which keeps the difference (Codex C04)."""
    g = sum(c["cost"] for c in (ev.get("google_campaigns") or []))
    m = sum(c["spend"] for c in (ev.get("meta_campaigns") or []))
    return g, m


SPEND_READS = {"google": ("google_campaigns", "cost", "google_actions", "gads_customer_id", "Google Ads"),
               "meta": ("meta_campaigns", "spend", "meta_actions", "meta_ad_account_id", "Meta")}


def _sources(ev: dict, client: dict | None = None) -> dict:
    """Round 114 (Codex C04). The read state of each ad platform's spend
    and conversions, kept apart from the numbers:

      read           the read answered; spend is its sum (a real zero when
                     the account spent nothing)
      unread         the platform is connected and the read failed: its
                     spend is unknown, never zero
      not connected  no account on the client and nothing in the warehouse

    A platform with no account id but rows in the warehouse counts as read
    (its data is there). actions_read says whether its conversion counts
    were read, separately from its spend."""
    client = client or {}
    errors = ev.get("errors") or {}
    out = {}
    for k, (table, col, acts, key, label) in SPEND_READS.items():
        rows = ev.get(table)
        connected = bool(str(client.get(key) or "").strip()) or bool(rows)
        if not connected:
            state, spend = "not connected", None
        elif rows is None:
            state, spend = "unread", None
        else:
            state, spend = "read", round(sum(_f(r.get(col)) for r in rows), 2)
        out[k] = {"state": state, "spend": spend, "label": label,
                  "actions_read": ev.get(acts) is not None,
                  "error": errors.get(table) or ""}
    return out


def _currency(ev: dict, client: dict | None = None) -> tuple:
    """(Google currency, Meta currency), each resolved for its own source
    BEFORE anything is added (Codex N04): the warehouse's code, else the
    code saved on that platform's account settings, else "" (unknown)."""
    def one(rows):
        seen = {M.norm(r.get("currency")) for r in rows or [] if M.norm(r.get("currency"))}
        return seen.pop() if len(seen) == 1 else ""
    client = client or {}
    return (one(ev.get("google_campaigns")) or M.norm(client.get("gads_currency")),
            one(ev.get("meta_campaigns")) or M.norm(client.get("meta_currency")))


def _peak_hours(ev: dict) -> tuple:
    rows = ev.get("hourly") or []
    total = sum(r["key_events"] for r in rows)
    if total < 50:
        return None, []
    by_hour = {}
    for r in rows:
        by_hour[r["hour"]] = by_hour.get(r["hour"], 0) + r["key_events"]
    ranked = sorted(by_hour.items(), key=lambda kv: -kv[1])
    top = sorted(int(h) for h, _v in ranked[:6] if str(h).isdigit())
    share = sum(v for _h, v in ranked[:6]) / total
    if not top:
        return None, []

    def label(h):
        return f"{(h % 12) or 12}{'am' if h < 12 else 'pm'}"
    return ([label(h) for h in top],
            [f"{share * 100:.0f}% of key events land in these six hours (account time)"])


def _funnel(ev: dict, model: str, goal: str) -> list:
    names = {k["name"] for k in (ev.get("key_events") or [])}
    steps = ["Sessions", "Engaged sessions"]
    if model == "ecommerce":
        for n, label in (("view_item", "Product views"), ("add_to_cart", "Add to cart"),
                         ("begin_checkout", "Checkout"), ("purchase", "Purchase")):
            if n in names or n == "purchase":
                steps.append(label)
        return steps
    for n, label in (("form_start", "Form started"), ("generate_lead", "Lead"),
                     ("form_submit", "Form submitted")):
        if n in names:
            steps.append(label)
    if goal:
        steps.append(goal.replace("_", " "))
    return steps


def _cost_per_goal(ev, src, facts, goal_name, goal_count, gcur, mcur, can_add, one, sym) -> dict:
    """Round 114 (Codex C04). The account's cost per goal: complete, or
    not given.

    blended   spend of every connected platform / the goal counted in GA4.
              Given only when every connected platform's spend was read:
              an unread platform is never zero, so a failed read can never
              make the cost look cheaper.
    platform  spend / the conversions the platforms report for the goal.
              Given only when every platform with spend had its conversions
              read and its goal action resolved, so the numerator and the
              denominator cover the same platforms.
    per_platform  each fully read platform's own ratio, named: a partial
              view, never labelled the complete cost."""
    currencies = {"google": gcur, "meta": mcur}
    gacts = ev.get("google_actions") or []
    mt = ((facts.get("meta_goal_action") or {}).get("value")) or ""
    gfact = facts.get("google_goal_actions") or {}
    conv = {"google": _google_count(gacts, gfact.get("value") or []),
            "meta": sum(a["count"] for a in (ev.get("meta_actions") or []) if mt and a["type"] == mt)}
    resolved = {"google": bool((facts.get("google_goal_actions") or {}).get("value")), "meta": bool(mt)}
    states = {k: v["state"] for k, v in src.items()}
    unread = [k for k, v in src.items() if v["state"] == "unread"]
    counted = [k for k, v in src.items() if v["state"] == "read"]
    with_spend = [k for k in counted if src[k]["spend"]]
    per = {}
    for k in with_spend:
        if src[k]["actions_read"] and resolved[k] and conv[k]:
            per[k] = {"spend": src[k]["spend"], "conversions": conv[k], "currency": currencies[k],
                      "cost": round(src[k]["spend"] / conv[k], 2)}

    def label(ks):
        return " and ".join(SPEND_READS[k][4] for k in ks)
    base = {"goals": goal_count, "goal": goal_name, "sources": states, "per_platform": per,
            "google_spend": src["google"]["spend"], "meta_spend": src["meta"]["spend"],
            "google_currency": gcur, "meta_currency": mcur}
    partial_bits = [f"{SPEND_READS[k][4]} alone: {M.fmt(v['cost'], v['currency'], 'symbol', 2)} per conversion it "
                    f"reports for the goal ({v['conversions']:,.0f}); a partial view, not the account's cost"
                    for k, v in per.items()]
    if unread:
        err = src[unread[0]]["error"]
        why = [f"{label(unread)} spend could not be read" + (f" ({err})" if err else "")
               + f", so there is no complete cost per {goal_name}: an unread platform is never counted as zero"]
        return fact(dict(base, blended=None, platform=None, spend=None, platform_goals=None, currency="",
                         complete=False, missing=unread), "low", why + partial_bits, "combined")
    if not can_add:
        return fact(dict(base, blended=None, platform=None, spend=None, platform_goals=None, currency="",
                         complete=True, missing=[]), "low",
                    [f"Google Ads spend is in {gcur or 'an unread currency'} and Meta's in {mcur or 'an unread currency'}: "
                     f"a cost per {goal_name} across both would add two units, so it is left unread until a person "
                     "sets the exchange basis"] + partial_bits, "combined")
    total = round(sum(src[k]["spend"] for k in counted), 2)
    blended = round(total / goal_count, 2) if counted and goal_count else None
    platform, pgoals = None, None
    if with_spend and all(k in per for k in with_spend):
        pgoals = sum(per[k]["conversions"] for k in with_spend)
        platform = round(total / pgoals, 2)
    why = []
    if total:
        why.append(f"{sym}{total:,.2f} spent on {label(with_spend)} in 90 days: {sym}{blended:,.2f} per "
                   f"{goal_name} across every source (GA4, {goal_count:,.0f})"
                   + (f", {sym}{platform:,.2f} per one the ad platforms report ({pgoals:,.0f})" if platform else ""))
    not_conn = [k for k, v in src.items() if v["state"] == "not connected"]
    if not_conn:
        why.append(f"{label(not_conn)} is not connected, so it is not part of this cost")
    zero = [k for k in counted if not src[k]["spend"]]
    if zero:
        why.append(f"{label(zero)} was read and spent nothing in the window")
    if with_spend and platform is None:
        gaps = [k for k in with_spend if k not in per]
        why.append(f"no cost per platform reported conversion: {label(gaps)} conversions for the goal were not "
                   "read or not mapped, and dividing every platform's spend by some platforms' conversions "
                   "would overstate it")
        why += partial_bits
    why.append("the account's own current cost, not a target: a target stays a person's decision")
    if total and not one:
        why.append("the ad account's currency was not read, so the figure carries no unit")
    return fact(dict(base, blended=blended, platform=platform, spend=total, platform_goals=pgoals,
                     currency=one, complete=True, missing=[]),
                ("high" if goal_count >= 30 else "medium") if total else "low", why, "combined")


def infer(ev: dict, client: dict, cfg: dict | None = None, now: dt.datetime | None = None,
          goal: str | None = None, google_map: list | None = None) -> dict:
    """The DNA from the evidence. Pure: no reads, no clock unless given.

    `goal` is the goal a person confirmed. The inferred goal stays in
    facts['goal_event'] as a suggestion; every goal dependent fact (the
    platform actions, the cost per goal, the value per result, the funnel)
    is computed for the confirmed goal when there is one, and dna['goal_basis']
    says which (Codex N03)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    cfg = cfg or {}
    client = client or {}
    facts = {}
    traffic = ev.get("traffic") or {}
    sessions = sum(v.get("sessions", 0) for v in traffic.values())

    scored = _goal(ev, cfg, client)
    goal_name, goal_count = "", 0.0
    if scored and scored[0][0] >= 1:
        s, k, why = scored[0]
        goal_name, goal_count = k["name"], k["count"]
        conf = "high" if s >= 5 else "medium" if s >= 3 else "low"
        facts["goal_event"] = fact(goal_name, conf, [f"{k['count']:,.0f} recorded in 90 days"] + why, "combined")
        seconds = [x[1]["name"] for x in scored[1:5] if x[0] >= 1 and not _is_micro(x[1]["name"])]
        if seconds:
            facts["secondary_goals"] = fact(seconds, "medium", ["other key events that behave like outcomes"], "ga4")
    else:
        facts["goal_event"] = fact(None, "low", ["no GA4 key event behaves like a business outcome yet"], "ga4")

    model, mconf, mev, segments = _model(ev, cfg, goal_name, client)
    facts["business_model"] = fact(model, mconf, mev, "combined")
    facts["segments"] = fact(segments, mconf, [], "combined")

    candidates = [x[1]["name"] for x in scored] + ([goal] if goal else [])
    mappings = _mappings(ev, candidates, client)
    inferred_goal = goal_name
    if goal:
        basis_source = "confirmed"
        goal_name = goal
        goal_count = next((k["count"] for k in (ev.get("key_events") or []) if k.get("name") == goal), 0.0)
    else:
        basis_source = "inferred" if goal_name else ""

    gacts = ev.get("google_actions") or []
    google_map = [str(x).strip() for x in (google_map or []) if str(x).strip()]
    if goal_name:
        res = _resolve(ev, goal_name, client)
        ident = res["ident"]
        g = res["google"]
        if google_map:
            # Round 115 (Codex D01, extended): the exact name match is strict
            # on purpose, so a person can name the Google actions that ARE
            # the goal. Their list wins; an entry the account has not
            # reported in 90 days is kept and said, never dropped silently.
            # Several listed actions are summed, and may overlap.
            seen = {_action_key(a.get("name")) for a in gacts}
            g = list(dict.fromkeys(google_map))
            unseen = [x for x in g if _action_key(x) not in seen]
            tied = [x for x in ident["google_candidates"] if _action_key(x) not in {_action_key(y) for y in g}]
            facts["google_goal_actions"] = fact(
                g, "high", ["set by a person in the business context"]
                + ([f"not reported by Google Ads in the last 90 days: {', '.join(unseen)}"] if unseen else [])
                + ([f"the tag setup also ties {', '.join(tied)} to the goal; the person's list is what counts"]
                   if tied else [])
                + (["several actions are added together and can overlap"] if len(g) > 1 else []),
                "person")
            mappings[goal_name] = dict(mappings.get(goal_name) or {}, google=g, google_basis="person")
        elif res["google_basis"] in ("gtm", "ga4_import"):
            facts["google_goal_actions"] = fact(g, "high", ident["google_why"], res["google_basis"])
            if len(ident["google_candidates"]) > 1:
                facts["google_goal_actions"]["reference"] = "primary"
        elif res["google_basis"] == "review":
            facts["google_goal_actions"] = fact([], "low", ident["google_why"], "review")
            facts["google_goal_actions"].update(candidates=ident["google_candidates"], needs_review=True,
                                                review=ident["google_review"],
                                                review_why=ident.get("google_review_why") or "")
        else:
            facts["google_goal_actions"] = fact(
                g, "medium" if g else "low",
                ([f"conversion actions named {goal_name}, ignoring case and punctuation"] if g else
                 ["no Google Ads conversion action has the goal's exact name; name the actions in the business "
                  "context to map them"]) + res["google_dropped"] + ident["google_why"], "google")
        mt, msrc = res["meta"], {"gtm": "gtm", "review": "review"}.get(res["meta_basis"], "meta")
        configured_meta = str(client.get("meta_primary_action") or "")
        if mt:
            facts["meta_goal_action"] = fact(mt, "high" if msrc == "gtm" else "medium",
                                             [res["meta_why"]] + ident["meta_notes"]
                                             + ([f"the account is configured to judge Meta on {configured_meta}"]
                                                if configured_meta and configured_meta != mt else []), msrc)
        elif msrc == "review":
            facts["meta_goal_action"] = fact(None, "low", ident["meta_notes"], "review")
            facts["meta_goal_action"].update(candidates=ident["meta_candidates"], needs_review=True,
                                             review_why=(ident["meta_notes"] or [""])[0])
        else:
            facts["meta_goal_action"] = fact(None, "low", ["no Meta action carries the goal"] + ident["meta_notes"],
                                             "meta")

    gs, ms = _spend(ev)
    src = _sources(ev, client)
    gcur, mcur = _currency(ev, client)
    ga4cur = M.norm(client.get("ga4_currency"))
    spending = [(k, c) for k, c, v in (("google", gcur, gs), ("meta", mcur, ms)) if v]
    add_code = M.addable([c for _k, c in spending]) if spending else None
    can_add = len(spending) <= 1 or add_code is not None
    facts["currencies"] = fact({"google": gcur, "meta": mcur, "ga4": ga4cur}, "high" if (gcur or mcur) else "low",
                               [f"Google Ads reports in {gcur}" if gcur else ("Google Ads currency not read" if gs else ""),
                                f"Meta reports in {mcur}" if mcur else ("Meta currency not read" if ms else ""),
                                f"GA4 revenue is in {ga4cur}" if ga4cur else "",
                                "" if can_add else "spend in different or unknown currencies is never added"],
                               "combined")
    one = add_code if add_code else (spending[0][1] if len(spending) == 1 else "")
    if not spending:
        # A successful zero-spend read still has a unit. Do not invent one
        # when connected sources have unknown or different currencies.
        one = M.addable([c for k, c in (("google", gcur), ("meta", mcur))
                         if src[k]["state"] == "read"]) or ""
    if one:
        facts["currency"] = fact(one, "high", [f"every platform with spend reports in {one}"], "combined")
    sym = symbol(one)
    if goal_name and goal_count:
        facts["cost_per_goal"] = _cost_per_goal(ev, src, facts, goal_name, goal_count, gcur, mcur,
                                                can_add, one, sym)
        facts["cost_per_goal"]["value"]["window"] = dict(ev.get("window") or {})
        facts["cost_per_goal"]["value"]["google_actions"] = list(g)
        facts["cost_per_goal"]["value"]["meta_action"] = (facts.get("meta_goal_action") or {}).get("value") or ""

    purchases = sum(v.get("purchases", 0) for v in traffic.values())
    revenue = sum(v.get("revenue", 0) for v in traffic.values())
    if purchases and revenue:
        aov = round(revenue / purchases, 2)
        unit = M.fmt(aov, ga4cur, "symbol", 2)
        # Codex N02: average order value is a purchase fact. It is the value
        # of a result only when the goal IS the purchase; a signup is never
        # valued at the store's order value.
        facts["average_order_value"] = fact(
            aov, "high" if purchases >= 50 else "medium",
            [f"average order value: {unit} over {purchases:,.0f} purchases in 90 days (GA4"
             + (f", {ga4cur})" if ga4cur else ", the property's currency, not read)")], "ga4")
        facts["average_order_value"]["unit"] = ga4cur
        if goal_name and _key(goal_name) in PURCHASE_KEYS:
            facts["value_per_result"] = fact(aov, "high" if purchases >= 50 else "medium",
                                             [f"the goal is the purchase, so one result is worth the average "
                                              f"order value: {unit} (gross order value, not profit)"], "ga4")
            facts["value_per_result"]["unit"] = ga4cur

    brand, bconf, bev = _brand(client, ev)
    if brand:
        facts["brand_terms"] = fact(brand, bconf, bev, "google")

    loc, lconf, lwhy, cities = _location(ev)
    if loc:
        facts["location"] = fact(loc, lconf, lwhy, "ga4")
        facts["top_cities"] = fact(cities, "medium", ["cities with the most sessions in 90 days"], "ga4")

    pages = ev.get("pages") or []
    paid = {}
    for pg in pages:
        if pg["channel"] in PAID_GROUPS:
            slot = paid.setdefault(pg["page"], {"sessions": 0.0, "key_events": 0.0, "channels": set()})
            slot["sessions"] += pg["sessions"]
            slot["key_events"] += pg["key_events"]
            slot["channels"].add(pg["channel"])
    top_paid = sorted(paid.items(), key=lambda kv: -kv[1]["sessions"])[:6]
    if top_paid:
        facts["paid_pages"] = fact(
            [{"page": p_, "sessions": v["sessions"], "key_events": v["key_events"],
              "channels": sorted(v["channels"])} for p_, v in top_paid],
            "high", ["the landing pages paid sessions arrive on (GA4)"], "ga4")

    items = ev.get("items") or []
    if items:
        total_rev = sum(i["revenue"] for i in items) or 0
        facts["products"] = fact(
            [{"id": i["id"], "name": i["name"], "category": i["category"], "revenue": i["revenue"],
              "share": (i["revenue"] / total_rev) if total_rev else None} for i in items[:12]],
            "high", [f"{len(items)} products sold in 90 days"], "ga4")

    devices = ev.get("devices") or {}
    dtot = sum(devices.values())
    if dtot:
        top_dev, top_n = max(devices.items(), key=lambda kv: kv[1])
        facts["devices"] = fact({k: round(v / dtot, 3) for k, v in devices.items()}, "high",
                                [f"{top_n / dtot * 100:.0f}% of sessions on {top_dev}"], "ga4")

    peak, pwhy = _peak_hours(ev)
    if peak:
        facts["peak_hours"] = fact(peak, "medium", pwhy, "ga4")

    camps = [c for c in (ev.get("google_campaigns") or []) if c.get("budget_lost") is not None
             and (c.get("channel") or "").upper() == "SEARCH" and c["cost"] > 0]
    if camps:
        spend = sum(c["cost"] for c in camps)
        lost = sum(c["budget_lost"] * c["cost"] for c in camps) / spend if spend else 0
        facts["budget_room"] = fact(round(lost, 3), "medium",
                                    [f"search campaigns lost {lost * 100:.0f}% of impressions to budget "
                                     f"(spend weighted, 90 days)"], "google")

    if traffic:
        chan = {k: {"sessions_share": (v["sessions"] / sessions) if sessions else None,
                    "revenue": v["revenue"], "key_events": v["key_events"]} for k, v in traffic.items()}
        paid_share = sum(v["sessions"] for k, v in traffic.items() if k in PAID_GROUPS) / sessions if sessions else None
        facts["channels"] = fact(chan, "high",
                                 [f"{paid_share * 100:.0f}% of sessions arrive through paid channels"]
                                 if paid_share is not None else [], "ga4")

    facts["funnel"] = fact(_funnel(ev, model or "", goal_name), "medium",
                           ["ordered from the events the property records"], "ga4")

    name = client.get("client_name") or client.get("slug") or ""
    return {"version": VERSION, "inferred_at": now.isoformat(), "window": ev.get("window"),
            "facts": facts, "errors": ev.get("errors") or {}, "mappings": mappings,
            "goal_basis": {"event": goal_name, "source": basis_source, "inferred": inferred_goal,
                           "google_map": google_map},
            "key_event_counts": {k["name"]: k["count"] for k in (ev.get("key_events") or [])[:200]},
            "summary": summary(name, facts, {"event": goal_name, "source": basis_source})}


# Events that sit between a visit and the goal, per business model, in the
# order a visitor meets them. Funnel Studio's draft uses the ones the
# property actually records, and only while they narrow toward the goal.
FUNNEL_EVENTS = {
    "ecommerce": ("view_item", "add_to_cart", "begin_checkout", "add_shipping_info", "add_payment_info"),
    "lead_gen": ("form_start", "generate_lead", "form_submit", "sign_up"),
    "saas": ("sign_up", "trial_start", "form_start", "generate_lead"),
    "local_service": ("click_to_call", "phone_call", "form_start", "generate_lead", "form_submit"),
    "info_product": ("sign_up", "generate_lead", "begin_checkout"),
    "nonprofit": ("form_start", "sign_up", "generate_lead", "form_submit"),
}


def pretty_event(name) -> str:
    """Qualified_Signup reads as Qualified signup; an id shaped name
    (offsite_conversion.custom.4106) is left as it is."""
    n = str(name or "")
    if "." in n:
        return n
    words = n.replace("_", " ").split()
    return " ".join(words)[:1].upper() + " ".join(words)[1:].lower() if words else n


def effective_goal(dna: dict | None, profile: dict | None, client: dict | None = None,
                   cfg: dict | None = None) -> dict:
    """The ONE goal every part of the product reads (Codex N03): labels,
    counts, costs, the Meta mismatch check, Signal Watch, the Funnel Studio
    draft. A person's goal event wins; the DNA's inference is a suggestion.
    Each platform action is the one mapped to THAT event; a platform with
    no mapping is unresolved, never filled with another goal's action."""
    profile = profile or {}
    client = client or {}
    facts = (dna or {}).get("facts") or {}
    src = (profile.get("_sources") or {}).get("goal_event") or ""
    suggested = (facts.get("goal_event") or {}).get("value") or ""
    # Round 119: the config's key is ga4_event (store.default_config, Funnel
    # Studio and Settings write it); "event" was never written, so the
    # configured goal never reached the Brain. Both are read.
    _kpi = (cfg or {}).get("primary_kpi") or {}
    event = str(profile.get("goal_event") or _kpi.get("ga4_event") or _kpi.get("event") or "").strip()
    source = src or ("configured" if event else "")
    basis = (dna or {}).get("goal_basis") or {}
    mp = ((dna or {}).get("mappings") or {}).get(event)
    if mp is None and event and event == basis.get("event"):
        gf = facts.get("google_goal_actions") or {}
        mf = facts.get("meta_goal_action") or {}
        mp = {"google": gf.get("value") or [], "meta": mf.get("value") or "",
              "google_basis": gf.get("source") if gf.get("source") in ("person", "gtm", "ga4_import", "review")
              else ("name" if gf.get("value") else ""),
              "meta_basis": mf.get("source") if mf.get("source") in ("gtm", "review")
              else ("name" if mf.get("value") else "")}
    mp = dict(mp or {})
    # Round 116: a profile stored by round 115 may combine several actions by
    # their maximum. The autopilot rebuilds it on the version change; if that
    # rebuild fails, its combined mapping is not used (a sum would overstate
    # it and a maximum is not a total), so Google waits on the rebuild.
    if ((mp.get("google_combine") == "max" or (facts.get("google_goal_actions") or {}).get("combine") == "max")
            and len(mp.get("google") or []) > 1):
        mp["google"], mp["google_basis"] = [], "review"
    if (profile.get("_sources") or {}).get("google_goal_actions") == "confirmed":
        # Round 115: the Google actions a person named for the goal win,
        # even before the next inference recomputes the costs with them.
        named = [x.strip() for x in str(profile.get("google_goal_actions") or "").replace(",", "\n").splitlines()
                 if x.strip()]
        if named:
            mp["google"] = list(dict.fromkeys(named))
            mp["google_basis"] = "person"
    cpg = (facts.get("cost_per_goal") or {}).get("value") or {}
    return {"event": event, "label": pretty_event(event) if event else "", "source": source,
            "suggested": suggested, "google_actions": list(mp.get("google") or []),
            # Round 114 (Codex C03): the resolved actions ARE the Google
            # mapping; an unresolved goal has none and needs setup.
            "google_match": (list(mp.get("google") or []) or [""])[0],
            "google_resolved": bool(mp.get("google")),
            # Round 115/116: how each platform's action is known (person,
            # gtm, ga4_import, name) or that it waits on a person (review).
            "google_basis": mp.get("google_basis") or ("name" if mp.get("google") else ""),
            "meta_basis": mp.get("meta_basis") or ("name" if mp.get("meta") else ""),
            "meta_action": mp.get("meta") or "",
            "meta_resolved": bool(mp.get("meta")),
            "configured_meta": str(client.get("meta_primary_action") or ""),
            "configured_meta_chosen": bool(client.get("meta_primary_action_set")),
            "basis_current": bool(event) and basis.get("event") == event,
            "cost_goal": cpg.get("goal") or basis.get("event") or ""}


def funnel_draft(dna: dict | None, events: list | None, goal: dict | None = None) -> dict | None:
    """The funnel the autopilot would build for Funnel Studio: the goal as
    the finish line, the model's steps the property records that narrow
    toward it, and the Meta result that carries the same goal. A draft for a
    person to load and save; it never saves itself, because the default
    funnel is what the client's charts count. No goal cost: a target is a
    person's decision."""
    facts = (dna or {}).get("facts") or {}
    g = facts.get("goal_event") or {}
    eff = goal or {}
    confirmed = eff.get("source") == "confirmed" and eff.get("event")
    goal = eff.get("event") if confirmed else g.get("value")
    if not goal:
        return None
    counts = {str(e.get("name")): float(e.get("count") or 0) for e in events or []}
    if counts and goal not in counts:
        return None  # the goal must be an event this property records
    model = (facts.get("business_model") or {}).get("value") or ""
    floor = counts.get(goal, 0.0)
    mids = [n for n in FUNNEL_EVENTS.get(model, ()) if n != goal and counts.get(n, 0.0) > floor]
    mids.sort(key=lambda n: -counts[n])
    if confirmed:
        meta_action = eff.get("meta_action") or ""
        why = [f"the goal event a person set: {goal}"]
        why += ([f"Meta's action for it: {meta_action}"] if meta_action
                else ["no Meta action is mapped to this goal, so the draft leaves Meta's result empty"])
        confidence, basis = "confirmed", "confirmed"
    else:
        meta = facts.get("meta_goal_action") or {}
        meta_action = meta.get("value") or ""
        why = list(g.get("evidence") or [])[:3]
        if meta_action:
            why += list(meta.get("evidence") or [])[:2]
        confidence, basis = g.get("confidence") or "low", "suggested"
    return {"kpi": goal, "mids": mids[:3], "kpi_label": pretty_event(goal), "meta_action": meta_action,
            "confidence": confidence, "basis": basis, "model": MODEL_LABELS.get(model, ""), "why": why}


def summary(name: str, facts: dict, basis: dict | None = None) -> str:
    """One paragraph a person can read in ten seconds."""
    parts = []
    basis = basis or {}
    m = (facts.get("business_model") or {}).get("value")
    segs = (facts.get("segments") or {}).get("value") or []
    if m:
        extra = [MODEL_WITH.get(s, s) for s in segs if s != m]
        parts.append(f"{name} reads as {MODEL_PHRASE.get(m, m)}"
                     + (f" with {' and '.join(extra)}" if extra else "") + ".")
    suggested = (facts.get("goal_event") or {}).get("value")
    g = basis.get("event") or suggested
    cpg = (facts.get("cost_per_goal") or {}).get("value") or {}
    sym = symbol((facts.get("currency") or {}).get("value"))
    if g:
        cost = (f", at about {sym}{cpg['blended']:,.2f} each over the last 90 days"
                if cpg.get("blended") and cpg.get("goal") in (None, g) else "")
        if basis.get("source") == "confirmed":
            parts.append(f"The goal is {g}, as set by a person{cost}."
                         + (f" The data alone would suggest {suggested}." if suggested and suggested != g else ""))
        else:
            parts.append(f"The goal every platform should count looks like {g}{cost}.")
    loc = (facts.get("location") or {}).get("value")
    if loc:
        parts.append(f"Most traffic comes from {loc}.")
    pp = (facts.get("paid_pages") or {}).get("value") or []
    if pp:
        parts.append(f"Paid traffic lands on {pp[0]['page']}" + (f" and {pp[1]['page']}" if len(pp) > 1 else "") + ".")
    prods = (facts.get("products") or {}).get("value") or []
    if prods:
        parts.append(f"Top seller: {prods[0]['name']}.")
    return " ".join(parts)


# ------------------------------------------------------------------ use

PROFILE_KEYS = ("goal_event", "brand_terms", "ad_geos", "holdout_geos", "holdout_start",
                "budget_can_grow", "value_per_result", "target_cpa", "business_model", "growth_goal",
                "holdout_method")   # round 363: a person's choice, never inferred


def effective(dna: dict | None, confirmed: dict | None, cleared=()) -> dict:
    """The profile every module reads: a confirmed value wins; otherwise the
    inferred one; `_sources` says which for every key. A field a person
    cleared on purpose stays unknown (never refilled by inference)."""
    confirmed = confirmed or {}
    cleared = set(cleared or ())
    facts = (dna or {}).get("facts") or {}
    out, sources = {}, {}

    def inferred(key):
        f = facts.get(key) or {}
        v = f.get("value")
        if key == "brand_terms" and isinstance(v, list):
            return "\n".join(v)
        return v

    for key in PROFILE_KEYS:
        c = confirmed.get(key)
        if c not in (None, ""):
            out[key], sources[key] = c, "confirmed"
            continue
        if key in cleared:
            continue  # a person left it blank on purpose
        if key in ("target_cpa", "holdout_geos", "holdout_start", "growth_goal", "budget_can_grow",
                   "holdout_method"):
            # A target, a test design, the quarter's goal and permission to
            # spend more are a person's decisions (Codex N01): budget room is
            # an opportunity fact, never authorization.
            continue
        if key == "ad_geos":
            # Where the ads run comes from the platforms' own targeting (read
            # live by the autopilot), never from where sessions happen to be.
            f = facts.get("ad_geos") or {}
            if f.get("value") and f.get("source") == "targeting":
                out[key], sources[key] = "\n".join(f["value"]), "inferred"
            continue
        v = inferred(key)
        if v not in (None, "", []):
            out[key], sources[key] = v, "inferred"
    for key, v in confirmed.items():
        if key not in out and v not in (None, ""):
            out[key], sources[key] = v, "confirmed"
    out["_sources"] = sources
    return out


def context_fill(dna: dict | None, context: dict | None, client: dict) -> dict:
    """{field: {value, evidence}} for the business context fields that are
    empty and that the evidence establishes. Never a target, never a claim."""
    context = context or {}
    facts = (dna or {}).get("facts") or {}
    out = {}

    def empty(k):
        return context.get(k) in (None, "")

    name = client.get("client_name") or ""
    if empty("company") and name:
        out["company"] = {"value": name, "evidence": "the client's name on record"}
    m = (facts.get("business_model") or {})
    if empty("business_model") and m.get("value"):
        segs = [MODEL_LABELS.get(s, s) for s in (facts.get("segments") or {}).get("value") or []]
        out["business_model"] = {"value": " + ".join(segs) if len(segs) > 1 else MODEL_LABELS.get(m["value"], m["value"]),
                                 "evidence": "; ".join(m.get("evidence") or [])}
    g = facts.get("goal_event") or {}
    person_goal = str(context.get("goal_event") or "").strip()
    goal_ev = person_goal or g.get("value")
    if goal_ev:
        # The conversion goal line describes the goal in force: a person's
        # goal event when there is one, with that event's own platform
        # actions (unmapped stays unmapped), else the suggestion.
        mp = ((dna or {}).get("mappings") or {}).get(goal_ev) or {}
        if person_goal or goal_ev == ((dna or {}).get("goal_basis") or {}).get("event"):
            gl = mp.get("google") if mp else (facts.get("google_goal_actions") or {}).get("value") or []
            mt = mp.get("meta") if mp else (facts.get("meta_goal_action") or {}).get("value")
        else:
            gl, mt = mp.get("google") or [], mp.get("meta") or ""
        if empty("conversion_goal"):
            out["conversion_goal"] = {"value": f"{goal_ev} (GA4)" + (f"; Google Ads: {', '.join(gl[:2])}" if gl else "")
                                      + (f"; Meta: {mt}" if mt else "; Meta: not mapped"),
                                      "evidence": ("the goal event a person set" if person_goal
                                                   else "; ".join(g.get("evidence") or []))}
        if empty("goal_event") and g.get("value"):
            out["goal_event"] = {"value": g["value"], "evidence": "; ".join(g.get("evidence") or [])}
    loc = facts.get("location") or {}
    if empty("location") and loc.get("value"):
        out["location"] = {"value": loc["value"], "evidence": "; ".join(loc.get("evidence") or [])}
    b = facts.get("brand_terms") or {}
    if empty("brand_terms") and b.get("value") and b.get("confidence") in ("high", "medium"):
        out["brand_terms"] = {"value": "\n".join(b["value"]), "evidence": "; ".join(b.get("evidence") or [])}
    v = facts.get("value_per_result") or {}
    if empty("value_per_result") and v.get("value"):
        out["value_per_result"] = {"value": v["value"], "evidence": "; ".join(v.get("evidence") or [])}
    # Never filled: budget_can_grow (permission, not opportunity; Codex N01),
    # target CPA, the holdout design and the quarter's goal.
    return out


# ------------------------------------------------------------------ storage

def _ref(db, slug):
    return db.collection("clients").document(slug).collection("brain").document("dna")


def load(db, slug: str) -> dict | None:
    try:
        snap = _ref(db, slug).get()
    except Exception:  # noqa: BLE001
        return None
    return (snap.to_dict() or None) if getattr(snap, "exists", False) else None


def save(db, slug: str, dna: dict) -> None:
    _ref(db, slug).set(dna)


def age_hours(dna: dict | None, now: dt.datetime | None = None) -> float | None:
    if not dna or not dna.get("inferred_at"):
        return None
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        t = dt.datetime.fromisoformat(str(dna["inferred_at"]).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return (now - t).total_seconds() / 3600
