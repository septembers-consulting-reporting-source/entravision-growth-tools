"""The account audit: one catalog of checks and two scores (round 139).

Jefe, Sep 28 2026: "It should be two audit a check score and a money score
... I sent you a Google ads checklist which we do have some already built
... as well as what this company has" (Adalysis). The catalog here is:

  * the setup checks already built (setup_audit.py S1 to S6: the defects
    that hurt Example Nonprofit), run on the same reads and keyed to the same follow
    ups, so the audit and the Brain never disagree about them;
  * his method rules (rules_bank.py: the three month review, impression
    share, keyword discipline, customer exclusions, the spend surge rule F2,
    which nothing ran until now), keyed to the same follow ups as the Brain;
  * the checklist the n8n audit carried (lookback, primary actions, value
    bidding, networks, assets, ad strength, policy);
  * what an Adalysis audit checks, written again in our words and with our
    rules: keyword mining, duplicates, negative conflicts, ad tests, budget
    and rank loss, the quality score parts.

Two scores, never one grade:

  check score  checks passed out of checks that ran. A check that could not
               run (its read failed, it does not apply, a person muted it)
               is left out and listed, never counted as passed.
  money score  the share of the last 30 days' spend of the campaigns running
               now that no open critical or error finding touches. An
               account wide finding (no primary conversion, auto tagging off)
               touches every dollar; a campaign finding its campaign; a
               finding below the campaign its own spend, and only the largest
               one per campaign counts, so a keyword named twice is not
               counted twice. Recommendations never lower it: they are
               upside, not exposure.

Every check is code over the neutral snapshot (ads_reads.py), so the same
account always gets the same verdict, with the numbers it was reached from.
Nothing here reads or writes an account.
"""
from __future__ import annotations

import datetime as dt
import math

try:
    import ads_insights as AI
    import ads_reads as AR
    import rules_bank as RB
    import search_policy as SP
    import setup_audit as SA
except ImportError:  # pragma: no cover - package layout
    from portal import ads_insights as AI, ads_reads as AR, rules_bank as RB, search_policy as SP, setup_audit as SA

VERSION = "audit-2026-09-29.1"
# Round 142 (Codex): a tracking or configuration finding says how far the
# measurement can be trusted, not how much money was lost. Its spend is shown
# as measurement exposure, apart from the money score.
MEASUREMENT_CATS = ("tracking",)
TERM_RECORDS_KEPT = 4000
SEVERITIES = ("critical", "error", "recommendation")
SEV_RANK = {"critical": 0, "error": 1, "recommendation": 2}
STATUSES = ("alert", "pass", "data_needed", "not_applicable")
ENTITIES_KEPT = 25
CATEGORIES = (
    ("tracking", "Tracking and conversions"),
    ("settings", "Campaign settings"),
    ("structure", "Account structure"),
    ("ads", "Ads and assets"),
    ("mining", "Keyword mining"),
    ("budget", "Budget and reach"),
    ("quality", "Quality score"),
    ("method", "Method rules"),
)
SOURCES = {"setup": "Setup check", "method": "Method rule", "audit": "Audit check"}
SEARCH = "SEARCH"


def _f(v):
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _cur(x) -> str:
    return x.get("currency") or ""


def _m(v, x) -> str:
    return AI.money(v, _cur(x))


def ent(key, name, level, *, campaign_id="", spend=0.0, evidence="", **extra) -> dict:
    out = {"key": str(key)[:160], "name": str(name)[:200], "level": level, "campaign_id": str(campaign_id or ""),
           "spend": round(_f(spend) or 0.0, 2), "evidence": str(evidence)[:400]}
    out.update({k: v for k, v in extra.items() if v not in (None, "")})
    return out


def need(*reads):
    """A check's result when a read it depends on did not answer, or (round
    140) was too long to read whole and so was withheld: either way it was
    not read in full, and the run line says which."""
    return {"status": "data_needed", "entities": [], "note": "Not read in full this run: " + ", ".join(reads) + "."}


def ok(note=""):
    return {"status": "pass", "entities": [], "note": note}


def na(note):
    return {"status": "not_applicable", "entities": [], "note": note}


def alert(entities, note=""):
    return {"status": "alert", "entities": entities, "note": note} if entities else ok(note)


def _camps(s):
    return s.get("campaigns") or {}


def _search(s):
    return [c for c in _camps(s).values() if c.get("channel") == SEARCH]


def _goal(c, x):
    return AI.goal_for(c, x.get("profile_cpa"), x.get("account_cpa"))


# ------------------------------------------------------------------ tracking (setup checks mapped)

SETUP_MAP = {"T01": "S1", "T02": "S2", "T03": "S3", "T04": "S4", "T05": "S6", "G01": "S5"}
SETUP_READS = {"S1": ("actions",), "S2": ("actions",), "S3": ("actions",), "S4": ("customer",),
               "S5": ("campaigns",), "S6": ("actions", "action_daily")}
SEV_FROM_SETUP = {"critical": "critical", "high": "error", "medium": "recommendation", "info": "recommendation"}


def _setup_items(s, x):
    if "_setup" not in x:
        actions, camps = s.get("actions"), s.get("campaigns")
        cust = s.get("account") or {}
        x["_setup"] = SA.evaluate(actions or [], s.get("action_daily"),
                                  ({"auto_tagging": cust.get("auto_tagging")} if cust.get("auto_tagging") is not None
                                   else None),
                                  list((camps or {}).values()), None, "", "", x["today"]) if camps is not None else []
    return x["_setup"]


def _setup_check(sid):
    def run(s, p, x):
        missing = [r for r in SETUP_READS[sid]
                   if (s.get(r) if r != "customer" else (s.get("account") or {}).get("auto_tagging")) is None]
        if missing:
            return need(*missing)
        items = [it for it in _setup_items(s, x) if it.get("id") == sid]
        out = []
        for it in items:
            entity = str(it.get("entity") or "account")[:100]
            level = {"S1": "account", "S2": "category", "S3": "action", "S4": "account", "S5": "campaign",
                     "S6": "action"}[sid]
            camp = entity if sid == "S5" else ""
            spend = (_camps(s).get(camp) or {}).get("cost", 0.0) if camp else x["spend"]
            extra = counting_states(s, entity, x) if sid == "S3" else {}
            out.append(ent(entity, (_camps(s).get(camp) or {}).get("name") or entity, level, campaign_id=camp,
                           spend=spend, evidence=it.get("evidence") or "",
                           severity=SEV_FROM_SETUP.get(it.get("severity"), "recommendation"),
                           loop_key=f"audit:{sid}:{entity}", action=it.get("action") or "", **extra))
        if sid == "S3":
            return counting_verdict(out)
        return alert(out)
    return run


EXPORT_SAYS = {
    "GOOGLE_PAID_CHANNELS": (
        "GA4 counts once per session, but this property shares only Google paid channels with Google Ads, so the "
        "count stays a Google Ads setting for this action. Set its Count to One in Google Ads (Goals, Conversions, "
        "this action). This change is made in Google Ads by a person; the next audit reads it."),
    "PAID_AND_ORGANIC_CHANNELS": (
        "GA4 counts this key event once per session. With paid and organic attribution, the conversion's Counting "
        "method is managed in Google Analytics. Review it under Advertising, Conversion management, the conversion's menu "
        "(three dots), Google Analytics. The key event setting alone does not confirm one per click in Google Ads. "
        "Google Ads still reports every conversion; this finding stays open until a later audit confirms the "
        "intended setting, or a person mutes it with a reason."),
    "unread": (
        "GA4 counts once per session. Google Ads still reports a different count setting. Which channels the "
        "property shares with Google Ads was not read, so where this count is managed is not known: with Google "
        "paid channels it is set in Google Ads, with paid and organic channels Google says it is managed in "
        "Google Analytics. Review the action in Google Ads; waiting alone does not confirm one per click."),
}
EXPORT_SAYS["NOT_SELECTED_YET"] = EXPORT_SAYS["unread"]


def counting_verdict(entities):
    """Round 142 (Codex): a counting finding clears only when its own
    required setting is confirmed. An imported action's setting lives in GA4:
    GA4 once-per-session alone does not clear an Ads counting finding.
    Both reported settings must match before it clears."""
    keep, notes = [], []
    for e in entities:
        if e.get("managed_in") == "ga4" and e.get("ga4_export") == "GOOGLE_PAID_CHANNELS":
            # Round 142c: with Google paid channels the count of an imported
            # action stays a Google Ads setting, so the GA4 key event does
            # not decide it and no GA4 change is offered for it.
            if e.get("ads_state") == "ONE_PER_CLICK":
                continue
            keep.append(dict(e, managed_in="google_ads_import", intended="ONE_PER_CLICK", review_ads=True,
                             waiting=False, action="", evidence=EXPORT_SAYS["GOOGLE_PAID_CHANNELS"]))
            continue
        if e.get("managed_in") == "ga4" and e.get("ga4_state") == "ONCE_PER_SESSION":
            notes.append(f"{e['name']}: GA4 counts once per session (read from the property). "
                         "Google Ads counting is separate; a GA4 change does not confirm one per click.")
            if e.get("ads_state") == "ONE_PER_CLICK":
                continue
            # Keep the unresolved Ads setting actionable without offering
            # another GA4 write or implying automatic convergence. Round
            # 142c: the property's export scope says where the count lives.
            e = dict(e, waiting=False, review_ads=True, action="", evidence=EXPORT_SAYS.get(
                e.get("ga4_export") or "unread", EXPORT_SAYS["unread"]))
        keep.append(e)
    return alert(keep, " ".join(notes))


def t06_lookback(s, p, x):
    acts = s.get("actions")
    if acts is None:
        return need("conversion actions")
    prim = [a for a in acts if a["primary"] and a["include"]]
    known = [a for a in prim if a.get("lookback") is not None]
    if not prim or not known:
        return na("No primary action reports a click window.")
    return alert([ent(a.get("id") or a["name"], a["name"], "action", spend=x["spend"],
                      evidence=f"Counts clicks from the last {_window(a['lookback'])}; conversions after that are "
                               "not credited to the ad that brought them.")
                  for a in known if a["lookback"] < p["min_days"]])


def _window(days) -> str:
    """A click window in words. Whole days read as before ("30 days");
    Microsoft can set a window in minutes (round 186), so under a day it is
    hours."""
    if days < 1:
        hours = max(1, round(days * 24))
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{days:.0f} days" if days == int(days) else f"{days:.1f} days"


# Round 186: Microsoft's own tracking status of a goal, shown as evidence on
# T07 (it never replaces the count).
MS_TRACKING_SAYS = {"norecentconversions": "no recent conversions", "taginactive": "the tag is inactive",
                    "inactiveduetotagunavailable": "the tag is inactive", "tagunverified": "the tag is not verified",
                    "recordingconversions": "recording conversions"}


def _tracking(a) -> str:
    said = MS_TRACKING_SAYS.get(str(a.get("tracking_status") or "").strip().lower())
    return f" Microsoft says: {said}." if said else ""


def t07_silent(s, p, x):
    acts, daily = s.get("actions"), s.get("action_daily")
    if acts is None or daily is None:
        return need(*[n for n, v in (("conversion actions", acts), ("daily conversions", daily)) if v is None])
    prim = [a for a in acts if a["primary"] and a["include"]]
    if not prim:
        return na("No primary action to look at (the check for no primary action covers it).")
    got, by_id = {}, {}
    for d in daily:
        got[d["action"]] = got.get(d["action"], 0.0) + (d.get("conversions") or 0.0)
        if d.get("goal_id"):
            by_id[d["goal_id"]] = by_id.get(d["goal_id"], 0.0) + (d.get("conversions") or 0.0)
    # Round 186 review: Microsoft's daily rows carry the goal id, so two goals
    # sharing a name are counted apart. Google's rows match by name, as before.
    zero = [a for a in prim if not (by_id.get(a["id"]) if a.get("origin") == "MICROSOFT" and a.get("id")
                                    else got.get(a["name"]))]
    # Microsoft's tracking status covers a goal across the whole account, so
    # it is evidence only when the client is that whole account.
    said = _tracking if s.get("goals_live") == "full" else (lambda _a: "")
    all_zero = len(zero) == len(prim) and x["spend"] >= p["min_spend"]
    return alert([ent(a.get("id") or a["name"], a["name"], "action", spend=x["spend"],
                      severity="error" if all_zero else "recommendation",
                      evidence=("No primary action recorded anything in 30 days while the account spent "
                                f"{_m(x['spend'], x)}." if all_zero else
                                "Recorded nothing in 30 days; bidding counts it as a goal.") + said(a))
                  for a in zero])


VALUE_BIDDING = ("TARGET_ROAS", "MAXIMIZE_CONVERSION_VALUE")


def t08_values(s, p, x):
    rows = [c for c in _camps(s).values() if c.get("bidding") in VALUE_BIDDING or c.get("target_roas")]
    if not rows:
        return na("No campaign bids on conversion value.")
    return alert([ent(c["id"], c["name"], "campaign", campaign_id=c["id"], spend=c["cost"],
                      evidence=f"{AI.bidding_label(c)} with {c['conversions']:,.1f} conversions and no conversion "
                               "value in 30 days: it is bidding toward values that are not arriving.")
                  for c in rows if (c.get("conversions") or 0) >= 1 and (c.get("value") or 0) <= 0])


def t09_currency(s, p, x):
    acct = (s.get("account") or {}).get("currency") or ""
    mine = str(x.get("client_currency") or "").upper()
    if not acct:
        return need("account settings")
    if not mine:
        return na("No reporting currency is recorded for this client.")
    if acct != mine:
        return alert([ent("account", "Account", "account", spend=x["spend"],
                          evidence=f"The account reports in {acct}; this client's reports are set to {mine}.")])
    return ok(f"Both are {acct}.")


def t10_ecl(s, p, x):
    acts, ecl = s.get("actions"), (s.get("account") or {}).get("ecl")
    if acts is None:
        return need("conversion actions")
    leads = [a for a in acts if a["primary"] and a["include"] and a.get("category") in SA.LEAD_CATEGORIES]
    if not leads:
        return na("No primary lead action.")
    if ecl is None:
        return need("enhanced conversions setting")
    if ecl is False:
        return alert([ent("account", "Account", "account", spend=x["spend"],
                          evidence=f"{len(leads)} primary lead action{'s' if len(leads) != 1 else ''} and enhanced "
                                   "conversions for leads is off, so a lead a person closes later cannot be "
                                   "matched back without a click id.")])
    return ok("Enhanced conversions for leads is on.")


# ------------------------------------------------------------------ settings

MS_G02_EVIDENCE = ("Also shows audience ads on the Microsoft Audience Network, where people browse rather than "
                   "search.")


def g02_display(s, p, x):
    rows = _search(s)
    if not rows:
        return na("No search campaign.")
    # Round 193: Microsoft's Display is its Audience Network (audience ads).
    said = MS_G02_EVIDENCE if s.get("platform") == "msads" else \
        "Also shows on the Display Network, where people browse rather than search."
    return alert([ent(c["id"], c["name"], "campaign", campaign_id=c["id"], spend=c["cost"], evidence=said)
                  for c in rows if c.get("display")])


def g03_partners(s, p, x):
    rows = [c for c in _search(s) if c.get("partners")]
    if not rows:
        return na("No search campaign runs on search partners.")
    nets = s.get("networks")
    if nets is None:
        return need("network results")
    out = []
    for c in rows:
        n = nets.get(c["id"]) or {}
        g, sp = n.get("SEARCH") or {}, n.get("SEARCH_PARTNERS") or {}
        if not sp.get("cost") or sp["cost"] < p["min_share"] * (c.get("cost") or 0):
            continue
        g_cpa = (g["cost"] / g["conversions"]) if g.get("conversions") else None
        sp_cpa = (sp["cost"] / sp["conversions"]) if sp.get("conversions") else None
        goal = _goal(c, x)
        if not sp.get("conversions") and goal and sp["cost"] >= goal["cpa"]:
            why = f"Partners spent {_m(sp['cost'], x)} with no conversion ({goal['basis']} is {_m(goal['cpa'], x)})."
        elif sp_cpa and g_cpa and sp_cpa >= p["worse"] * g_cpa:
            # Round 194: Microsoft's own search is its sites and select traffic.
            home = "Microsoft's own search" if s.get("platform") == "msads" else "Google search"
            why = (f"Partners cost {_m(sp_cpa, x)} per conversion against {_m(g_cpa, x)} on {home}, on "
                   f"{_m(sp['cost'], x)} of spend.")
        else:
            continue
        out.append(ent(c["id"], c["name"], "campaign", campaign_id=c["id"], spend=sp["cost"], evidence=why))
    return alert(out)


MS_G04_EVIDENCE = ("No negative keyword on the campaign, on an attached negative keyword list or in any of its active "
                   "ad groups. Account level negative keywords are not read here; if the account has them, they "
                   "cover this campaign too.")
MS_G04_UNSURE = ("A spending search campaign's negatives could not all be read (a list Microsoft gives no count for, "
                 "or more ad groups than this run reads), so this is not a pass.")


def ms_g04(s):
    """Round 195: Microsoft's G04 from the live negative read (a per campaign
    True, False or None). The texts are not read, so the conflict check (S07)
    keeps waiting."""
    has = s.get("ms_negatives")
    if has is None:
        return need("negative keywords")
    rows = [c for c in _search(s) if (c.get("cost") or 0) > 0]
    if not rows:
        return na("No search campaign spent in 30 days.")
    got = alert([ent(c["id"], c["name"], "campaign", campaign_id=c["id"], spend=c["cost"], evidence=MS_G04_EVIDENCE)
                 for c in rows if has.get(c["id"]) is False])
    if got["status"] == "pass" and any(has.get(c["id"]) is None for c in rows):
        return {"status": "data_needed", "entities": [], "note": MS_G04_UNSURE}
    return got


def g04_negatives(s, p, x):
    if s.get("platform") == "msads":
        return ms_g04(s)
    own, shared, agn = s.get("campaign_negatives"), s.get("shared_negatives"), s.get("ag_negatives")
    if own is None or shared is None or agn is None:
        return need("negative keywords")
    rows = [c for c in _search(s) if (c.get("cost") or 0) > 0]
    if not rows:
        return na("No search campaign spent in 30 days.")
    below = {}
    for n in agn:
        below[n["campaign_id"]] = below.get(n["campaign_id"], 0) + 1
    return alert([ent(c["id"], c["name"], "campaign", campaign_id=c["id"], spend=c["cost"],
                      evidence="No negative keyword at the campaign, on an attached list or in any of its ad groups.")
                  for c in rows if not (own.get(c["id"]) or shared.get(c["id"]) or below.get(c["id"]))])


CLICK_BIDDING = ("MANUAL_CPC", "ENHANCED_CPC", "TARGET_SPEND", "MAXIMIZE_CLICKS")


def g05_clicks(s, p, x):
    rows = [c for c in _camps(s).values() if c.get("bidding") in CLICK_BIDDING]
    if not rows:
        return na("No campaign bids for clicks.")
    return alert([ent(c["id"], c["name"], "campaign", campaign_id=c["id"], spend=c["cost"],
                      evidence=f"{AI.bidding_label(c)} on a campaign with {c['conversions']:,.0f} conversions in 30 "
                               "days: enough for conversion bidding to price each auction on what converts.")
                  for c in rows if (c.get("conversions") or 0) >= p["min_conv"]])


def g06_locations(s, p, x):
    camps = _camps(s)
    if any(c.get("locations") is None for c in camps.values()):
        return need("location targeting")
    places = x.get("ad_geos")
    # Round 187: Microsoft reads the campaign's own locations; an ad group can
    # carry its own, so the evidence says where it looked.
    lead = ("No location is set on the campaign, so unless an ad group sets its own it can serve in every country"
            if s.get("platform") == "msads" else "No location is targeted, so it can serve in every country")
    return alert([ent(c["id"], c["name"], "campaign", campaign_id=c["id"], spend=c["cost"],
                      # Round 187 review: on Microsoft an ad group's own places
                      # are not read, so it never rises above a recommendation.
                      severity="error" if places and s.get("platform") != "msads" else "recommendation",
                      evidence=(lead + (f", while the business serves {places}." if places else ".")))
                  for c in camps.values() if (c.get("cost") or 0) > 0 and not c.get("locations")
                  and c.get("channel") in (SEARCH, "DISPLAY", "PERFORMANCE_MAX", "SHOPPING", "DEMAND_GEN", "VIDEO")])


# ------------------------------------------------------------------ structure

def _ag(s, gid):
    return (s.get("ad_groups") or {}).get(gid) or {}


def s01_no_ads(s, p, x):
    groups, ads = s.get("ad_groups"), s.get("ads")
    if groups is None or ads is None:
        return need(*[n for n, v in (("ad groups", groups), ("ads", ads)) if v is None])
    has = {a["ad_group_id"] for a in ads}
    rows = [g for g in groups.values() if g.get("channel") == SEARCH and g.get("type") == "SEARCH_STANDARD"]
    if not rows:
        return na("No search ad group.")
    return alert([ent(g["id"], g["name"], "ad_group", campaign_id=g["campaign_id"], spend=g["cost"],
                      evidence=f"In {g['campaign']}: no enabled ad, so its keywords cannot serve.")
                  for g in rows if g["id"] not in has])


def s02_single_ad(s, p, x):
    groups, ads = s.get("ad_groups"), s.get("ads")
    if groups is None or ads is None:
        return need("ads")
    n = {}
    for a in ads:
        if a.get("type") == "RESPONSIVE_SEARCH_AD":
            n[a["ad_group_id"]] = n.get(a["ad_group_id"], 0) + 1
    return alert([ent(g["id"], g["name"], "ad_group", campaign_id=g["campaign_id"], spend=g["cost"],
                      evidence=f"In {g['campaign']}: one responsive search ad over {g['impressions']:,.0f} "
                               "impressions, so nothing is being tested against it.")
                  for g in groups.values() if n.get(g["id"]) == 1 and (g.get("impressions") or 0) >= p["min_impr"]])


def s03_many_keywords(s, p, x):
    kws = s.get("keywords")
    if kws is None:
        return need("keywords")
    n = {}
    for k in kws:
        n[k["ad_group_id"]] = n.get(k["ad_group_id"], 0) + 1
    return alert([ent(gid, _ag(s, gid).get("name") or gid, "ad_group", campaign_id=_ag(s, gid).get("campaign_id", ""),
                      spend=_ag(s, gid).get("cost", 0.0),
                      evidence=f"{count} enabled keywords in one ad group; one set of ads cannot speak to all of them.")
                  for gid, count in n.items() if count > p["max_keywords"]])


def s04_term_overlap(s, p, x):
    terms = s.get("search_terms")
    if terms is None:
        return need("search terms")
    seen = {}
    for t in terms:
        if t.get("channel") != SEARCH or not t.get("impressions"):
            continue
        slot = seen.setdefault((t["campaign_id"], AR.norm(t["term"])), {"groups": set(), "cost": 0.0})
        slot["groups"].add(t["ad_group_id"])
        slot["cost"] += t.get("cost") or 0.0
    by_c = {}
    for (cid, term), v in seen.items():
        if len(v["groups"]) >= 2:
            by_c.setdefault(cid, []).append((term, v))
    out = []
    for cid, items in by_c.items():
        items.sort(key=lambda it: -it[1]["cost"])
        c = _camps(s).get(cid) or {}
        out.append(ent(cid, c.get("name") or cid, "campaign", campaign_id=cid, spend=sum(v["cost"] for _t, v in items),
                       count=len(items),
                       evidence=f"{len(items)} search term{'s' if len(items) != 1 else ''} served by more than one "
                                "ad group, for example " + ", ".join(f"“{t}”" for t, _v in items[:3]) + "."))
    return alert(out)


def s05_duplicate_keywords(s, p, x):
    kws = s.get("keywords")
    if kws is None:
        return need("keywords")
    seen = {}
    for k in kws:
        seen.setdefault((k["campaign_id"], AR.norm(k["text"]), k["match"]), set()).add(k["ad_group_id"])
    by_c = {}
    for (cid, text, match), groups in seen.items():
        if len(groups) >= 2:
            by_c.setdefault(cid, []).append((text, match))
    return alert([ent(cid, (_camps(s).get(cid) or {}).get("name") or cid, "campaign", campaign_id=cid,
                      spend=(_camps(s).get(cid) or {}).get("cost", 0.0), count=len(items),
                      evidence=f"{len(items)} keyword{'s' if len(items) != 1 else ''} in more than one ad group, for "
                               "example " + ", ".join(f"“{t}” ({m.lower()})" for t, m in items[:3]) + ".")
                  for cid, items in by_c.items()])


def s06_rarely_served(s, p, x):
    kws = s.get("keywords")
    if kws is None:
        return need("keywords")
    n = {}
    for k in kws:
        if k.get("serving") == "RARELY_SERVED":
            n[k["ad_group_id"]] = n.get(k["ad_group_id"], 0) + 1
    return alert([ent(gid, _ag(s, gid).get("name") or gid, "ad_group", campaign_id=_ag(s, gid).get("campaign_id", ""),
                      count=count, evidence=f"{count} keyword{'s' if count != 1 else ''} Google rarely serves (low "
                                            "search volume).")
                  for gid, count in n.items() if count >= p["min_count"]])


def s07_ms(s, x):
    """Round 215 (Microsoft M1): S07 from the negative texts round 205 reads
    (campaign, ad group, attached lists and, round 214, the account's own
    lists). A keyword whose negatives were not all read is skipped. Microsoft's
    keyword report lists only keywords that served and the texts are read
    only for ad groups with paid search terms, so a fully blocked keyword can
    be missing: MS_GUARD keeps a pass from standing; an alert stands."""
    kws, texts = s.get("keywords"), s.get("ms_negative_texts")
    if kws is None or not isinstance(texts, dict) or s.get("ms_account_lists_read") is not True:
        return need("keywords and negatives")
    try:
        import msads_terms as MT
    except ImportError:  # pragma: no cover - package layout
        from portal import msads_terms as MT
    maps = {m: texts.get(m) if isinstance(texts.get(m), dict) else {} for m in AR.MS_TEXT_MAPS}
    out = []
    for k in kws:
        negs = MT.applicable(k.get("campaign_id"), k.get("ad_group_id"), **maps)
        if negs is None:
            continue
        try:
            hit = MT.blocked_by(k.get("text") or "", negs)
        except MT.MsadsError:
            continue
        if hit:
            g = _ag(s, k["ad_group_id"])
            # Review R215-1: only an exact keyword is blocked whole; a phrase or
            # broad one loses the searches with its own words and may keep others.
            whole = str(k.get("match") or "").strip().lower() == "exact"
            what = ("blocks this keyword's own searches." if whole else
                    "blocks the searches with this keyword's own words; it may still serve others.")
            # Review R215-2: a row with no criterion id is keyed by its text.
            out.append(ent(f"{k['ad_group_id']}:{k.get('id') or AR.norm(k.get('text') or '')}", k["text"], "keyword",
                           campaign_id=k["campaign_id"], spend=k.get("cost", 0.0),
                           evidence=f"In {g.get('name') or k['ad_group_id']}: the negative “{hit.get('text')}” "
                                    f"({str(hit.get('match') or '').lower()}) {what}"))
    return alert(out)


def s07_conflicts(s, p, x):
    if s.get("platform") == "msads":
        return s07_ms(s, x)
    kws, agn = s.get("keywords"), s.get("ag_negatives")
    own, shared = s.get("campaign_negatives"), s.get("shared_negatives")
    if kws is None or agn is None or own is None or shared is None:
        return need("keywords and negatives")
    by_c, by_g = {}, {}
    for cid, items in list(own.items()) + list(shared.items()):
        by_c.setdefault(cid, []).extend(items)
    for n in agn:
        by_g.setdefault(n["ad_group_id"], []).append((n["text"], n["match"]))
    out = []
    for k in kws:
        negs = by_c.get(k["campaign_id"], []) + by_g.get(k["ad_group_id"], [])
        hit = next(((t, m) for t, m in negs if AI.blocks(t, m, k["text"])), None)
        if hit:
            g = _ag(s, k["ad_group_id"])
            out.append(ent(f"{k['ad_group_id']}:{k['id']}", k["text"], "keyword", campaign_id=k["campaign_id"],
                           spend=k.get("cost", 0.0),
                           evidence=f"In {g.get('name') or k['ad_group_id']}: the negative “{hit[0]}” "
                                    f"({str(hit[1]).lower()}) blocks this keyword's own searches."))
    return alert(out)


# ------------------------------------------------------------------ ads and assets

def a01_disapproved(s, p, x):
    ads = s.get("ads")
    if ads is None:
        return need("ads")
    per = {}
    for a in ads:
        per.setdefault(a["ad_group_id"], []).append(a)
    out = []
    for gid, rows in per.items():
        bad = [a for a in rows if a.get("approval") == "DISAPPROVED"]
        if not bad:
            continue
        g = _ag(s, gid)
        if len(bad) == len(rows):
            out.append(ent(gid, g.get("name") or gid, "ad_group", campaign_id=g.get("campaign_id") or bad[0]["campaign_id"],
                           spend=g.get("cost", 0.0), severity="critical",
                           evidence=f"Every enabled ad here is disapproved ({len(bad)}), so the ad group cannot serve."))
        else:
            for a in bad:
                out.append(ent(f"{gid}:{a['id']}", f"Ad {a['id']} in {g.get('name') or gid}", "ad",
                               campaign_id=a["campaign_id"], spend=a.get("cost", 0.0), severity="error",
                               evidence="Disapproved; the ad group serves its other ads."))
    return alert(out)


def a02_limited(s, p, x):
    ads = s.get("ads")
    if ads is None:
        return need("ads")
    return alert([ent(f"{a['ad_group_id']}:{a['id']}", f"Ad {a['id']} in {_ag(s, a['ad_group_id']).get('name') or a['ad_group_id']}",
                      "ad", campaign_id=a["campaign_id"], spend=a.get("cost", 0.0),
                      evidence="Approved with limits: it serves only where the policy allows.")
                  for a in ads if a.get("approval") == "APPROVED_LIMITED"])


def a03_strength(s, p, x):
    ads = s.get("ads")
    if ads is None:
        return need("ads")
    rsa = [a for a in ads if a.get("type") == "RESPONSIVE_SEARCH_AD"]
    if not rsa:
        return na("No responsive search ad.")
    return alert([ent(f"{a['ad_group_id']}:{a['id']}", f"Ad {a['id']} in {_ag(s, a['ad_group_id']).get('name') or a['ad_group_id']}",
                      "ad", campaign_id=a["campaign_id"], spend=a.get("cost", 0.0),
                      evidence="Ad strength is Poor: too few distinct headlines and descriptions for the combinations "
                               "Google tries.")
                  for a in rsa if a.get("strength") == "POOR"])


def _asset_check(field, noun, min_key="min"):
    def run(s, p, x):
        assets = s.get("assets")
        if assets is None:
            return need("assets")
        rows = [c for c in _search(s) if (c.get("cost") or 0) > 0]
        if not rows:
            return na("No search campaign spent in 30 days.")
        acct = (assets.get("account") or {}).get(field, 0)
        below = set((assets.get("ad_group_campaigns") or {}).get(field) or [])
        out = []
        for c in rows:
            n = acct + ((assets.get("campaign") or {}).get(c["id"]) or {}).get(field, 0)
            if n >= p[min_key] or c["id"] in below:
                continue
            out.append(ent(c["id"], c["name"], "campaign", campaign_id=c["id"], spend=c["cost"],
                           evidence=f"{n} {noun}{'s' if n != 1 else ''} at the account and campaign; at least "
                                    f"{p[min_key]:.0f} give the ad room to show them."))
        return alert(out)
    return run


def a07_brand(s, p, x):
    assets = s.get("assets")
    if assets is None:
        return need("assets")
    rows = _search(s)
    if not rows:
        return na("No search campaign.")
    missing = []
    for field, noun in (("BUSINESS_NAME", "business name"), ("BUSINESS_LOGO", "business logo")):
        if (assets.get("account") or {}).get(field):
            continue
        if all(((assets.get("campaign") or {}).get(c["id"]) or {}).get(field) for c in rows):
            continue
        missing.append(noun)
    if missing:
        return alert([ent("account", "Account", "account", spend=x["spend"],
                          evidence="No " + " and no ".join(missing) + " for the search ads.")])
    return ok()


def a09_tests(s, p, x):
    t = AI.ad_tests(s.get("ads"), min_impr=p["min_impr"], min_conv=p["min_conv"])
    if t["state"] != "complete":
        return need("ads")
    if not t["groups"]:
        return na("No ad group has two ads with enough impressions to compare.")
    out = []
    for l in t["losers"]:
        g = _ag(s, l["ad_group_id"])
        out.append(ent(f"{l['ad_group_id']}:{l['ad_id']}", f"Ad {l['ad_id']} in {g.get('name') or l['ad_group_id']}", "ad",
                       campaign_id=l["campaign_id"], spend=l["cost"],
                       evidence=f"{l['metric'].capitalize()} {AI.pct(l['rate'], 2)} against {AI.pct(l['best_rate'], 2)} "
                                f"for ad {l['best_ad']}, {l['confidence'] * 100:.0f}% confident over "
                                f"{l['impressions']:,.0f} impressions. Observed under the platform's rotation, not a "
                                "randomized split."))
    return alert(out, note=f"{t['groups']} ad group{'s' if t['groups'] != 1 else ''} compared.")


# ------------------------------------------------------------------ keyword mining

def k01_add_terms(s, p, x):
    terms = s.get("search_terms")
    if terms is None:
        return need("search terms")
    out = []
    for t in terms:
        if t.get("channel") != SEARCH or t.get("status") != "NONE" or (t.get("conversions") or 0) < p["min_conv"]:
            continue
        c = _camps(s).get(t["campaign_id"]) or {}
        goal = _goal(c, x)
        tcpa = t["cost"] / t["conversions"]
        if goal and tcpa > goal["cpa"]:
            continue
        out.append(ent(f"{t['ad_group_id']}:{AR.norm(t['term'])}", t["term"], "search_term",
                       campaign_id=t["campaign_id"], spend=t["cost"], ad_group=_ag(s, t["ad_group_id"]).get("name", ""),
                       evidence=f"{t['conversions']:,.1f} conversions at {_m(tcpa, x)} each in "
                                f"{_ag(s, t['ad_group_id']).get('name') or 'its ad group'}, and it is not a keyword yet."))
    out.sort(key=lambda e_: -e_["spend"])
    return alert(out)


def counting_states(s, name, x) -> dict:
    """Round 142 (Codex): three separate states for a lead action counting
    every conversion. Where the setting lives (Google Ads for its own
    actions, the GA4 key event for imported ones), what GA4 holds when it
    could be read, and what Google Ads reports."""
    a = next((a for a in s.get("actions") or [] if a.get("name") == name), None) or {}
    imported = str(a.get("type") or "").startswith("GOOGLE_ANALYTICS_4")
    ga4 = ((x.get("ga4_counting") or {}).get(a.get("ga4_property") or "") or {})
    method = ga4.get(a.get("ga4_event") or "") if isinstance(ga4, dict) else None
    return {"action_id": a.get("id") or "", "action_type": a.get("type") or "",
            "managed_in": "ga4" if imported else "google_ads",
            "ga4_property": a.get("ga4_property") or "", "ga4_event": a.get("ga4_event") or "",
            "ga4_state": (method or "unread") if imported else "",
            # Round 142c: where Google says an imported action's count lives.
            "ga4_export": (((x.get("ga4_scope") or {}).get(a.get("ga4_property") or "") or "unread")
                           if imported else ""),
            "ads_state": a.get("counting_type") or "",
            # The outcome the client means to count: one lead per person.
            "intended": "ONCE_PER_SESSION" if imported else "ONE_PER_CLICK"}


def k02_waste_terms(s, p, x):
    """Round 142: every paid search term over the mature window, one
    decision record each (search_policy), the same records loop_search
    follows. The check alerts on Review; Watch and Data needed are counted
    in the note. Every record is kept on the run for the page."""
    d = s.get("delay") or {}
    if d.get("days") is None:
        x["_terms"] = {"state": "no_delay", "records": [], "window": None, "delay": d}
        return {"status": "data_needed", "entities": [],
                "note": d.get("why") or "The conversion delay is not established."}
    mt = s.get("mature_terms") or {}
    extra = {k: mt.get(k) for k in ("unknown", "dropped", "first_day") if mt.get(k) is not None}
    if mt.get("state") != "complete":
        x["_terms"] = dict({"state": mt.get("state") or "unavailable", "records": [], "window": mt.get("window"),
                            "delay": d}, **extra)
        return need("search terms over the mature window")
    policy = {"review": p["mult"], "watch": min(p.get("watch", SP.WATCH), p["mult"]), "min_spend": p.get("min_spend", 0.0)}
    profile_cpa = x.get("profile_cpa")
    if s.get("platform") == "msads":
        # Round 224 (review R224-5): the business context's target CPA is in
        # the client's reporting currency; it judges Microsoft's terms only
        # when the Microsoft account reports in that same currency.
        acct_cur = str((s.get("account") or {}).get("currency") or "").upper()
        if not acct_cur or acct_cur != str(x.get("client_currency") or "").upper():
            profile_cpa = None
    # Round 142b (Codex, remaining 1): a goal judges a term only when it is
    # a goal for the same outcome the term's conversions count.
    levels = s.get("goal_levels")
    compat = {}
    records = []
    for t in mt.get("terms") or []:
        if t.get("channel") != SEARCH:
            continue
        cid = t["campaign_id"]
        if cid not in compat:
            compat[cid] = SP.compatibility(_camps(s).get(cid), s.get("actions"),
                                           None if levels is None else levels.get(cid), s.get("customer_goals"))
        rec = SP.decide(t, goal_=SP.goal(_camps(s).get(cid), profile_cpa), policy=policy,
                        window_=mt.get("window"), protected_words=x.get("protected"), incompatible=compat[cid])
        rec["status"] = t.get("status") or ""
        rec["ad_group"] = _ag(s, t["ad_group_id"]).get("name", "")
        records.append(rec)
    acct = s.get("account") or {}
    context = {"customer": str(acct.get("id") or ""), "currency": x.get("currency") or "",
               "timezone": str(acct.get("timezone") or ""), "outcome": SP.outcome(s.get("actions"))}
    x["_terms"] = dict({"state": "complete", "records": records, "window": mt.get("window"), "delay": d,
                        "policy": policy, "compat": {k: v for k, v in compat.items() if v}, "context": context},
                       **extra)
    out = []
    for r in records:
        # Already a keyword or already excluded: nothing to review. Round 224:
        # on Microsoft an unknown status (the rebuild could not tell) is kept
        # on the record but never alerted.
        unknown_ok = ("NONE",) if s.get("platform") == "msads" else ("NONE", "")
        if r["verdict"] != "review" or r.get("status") not in unknown_ok:
            continue
        fit = f" Contains {', '.join(r['fit'])}, one of this client's protected words." if r["fit"] else ""
        out.append(ent(f"{r['ad_group_id']}:{AR.norm(r['term'])}", r["term"], "search_term",
                       campaign_id=r["campaign_id"], spend=r["cost"], ad_group_id=r["ad_group_id"],
                       follow_key=r["follow_key"], multiple=r["multiple"], protected=r["fit"],
                       evidence=f"Spent {_m(r['cost'], x)} from {mt['window']['start']} to {mt['window']['end']} with "
                                f"no conversion, {r['multiple']:.1f} times the goal ({r['goal']['basis']}, "
                                f"{_m(r['goal']['cpa'], x)}).{fit}"))
    out.sort(key=lambda e_: -e_["spend"])
    held = [r for r in records if r["verdict"] == "review" and r.get("status") == ""] \
        if s.get("platform") == "msads" else []
    watch = sum(1 for r in records if r["verdict"] == "watch")
    unfit = sum(1 for r in records if r.get("incompatible"))
    nogoal = sum(1 for r in records if r["verdict"] == "data" and not r.get("incompatible"))
    note = (f"{len(records):,} paid search terms from {mt['window']['start']} to {mt['window']['end']}; "
            f"{watch:,} on watch" + (f"; {nogoal:,} need a goal to be judged" if nogoal else "")
            + (f"; {unfit:,} in campaigns whose goal does not fit a cost per conversion" if unfit else "") + ".")
    zero = sum(1 for r in records if (r.get("conversions") or 0) == 0)
    if not out and (nogoal or unfit) and not any(r["verdict"] in ("review", "watch") for r in records) and \
            nogoal + unfit >= zero:
        first = next(iter(v for v in compat.values() if v), "")
        lead = ("No goal is set for this outcome: add a target CPA to the business context, or bid on one. "
                if nogoal else f"{first} ")
        return {"status": "data_needed", "entities": [], "note": lead + note}
    if held:
        # Round 224 (review R224-1): a Microsoft term over the threshold whose
        # status could not be rebuilt is never alerted, and never a pass.
        cost = sum(r["cost"] for r in held)
        words = (f"{len(held):,} {'more ' if out else ''}spent {_m(cost, x)} over the threshold, but whether each "
                 "is already a keyword or excluded could not be read, so they are not judged.")
        if not out:
            return {"status": "data_needed", "entities": [], "note": words + " " + note}
        note = note + " " + words
    return alert(out, note)


def k03_room(s, p, x):
    kws = s.get("keywords")
    if kws is None:
        return need("keywords")
    out = []
    for k in kws:
        c = _camps(s).get(k["campaign_id"]) or {}
        if c.get("channel") != SEARCH or (k.get("conversions") or 0) < 1 or k.get("is_share") is None:
            continue
        goal = _goal(c, x)
        kcpa = k["cost"] / k["conversions"]
        if goal and kcpa > goal["cpa"]:
            continue
        if k["is_share"] >= p["max_share"] or (k.get("lost_rank") or 0) < p["min_rank"]:
            continue
        b = str(c.get("bidding") or "")
        if b in ("MANUAL_CPC", "ENHANCED_CPC"):
            how = "Raise this keyword's bid."
        elif c.get("target_cpa") or c.get("target_roas") or b in ("TARGET_CPA", "TARGET_ROAS"):
            how = "The campaign's target sets this bid: a looser target or a better quality score wins more of it."
        elif b in ("MAXIMIZE_CONVERSIONS", "MAXIMIZE_CONVERSION_VALUE"):
            how = f"{AI.bidding_label(c)} sets this bid: quality score is the lever."
        else:
            how = "Quality score and the bid limit are the levers."
        out.append(ent(f"{k['ad_group_id']}:{k['id']}", k["text"], "keyword", campaign_id=k["campaign_id"],
                       spend=k["cost"], lever=how,
                       evidence=f"{k['conversions']:,.1f} conversions at {_m(kcpa, x)}, impression share "
                                f"{AI.pct(k['is_share'])}, {AI.pct(k.get('lost_rank'))} lost to rank."))
    out.sort(key=lambda e_: -e_["spend"])
    return alert(out)


def k04_surge(s, p, x):
    daily = s.get("keyword_daily")
    if daily is None:
        return need("daily keyword spend")
    days = sorted({str(r.get("date"))[:10] for r in daily})
    if len(days) < 14:
        return na("Fewer than 14 days of keyword spend.")
    last7 = set(days[-7:])
    out = []
    for r in RB.spend_anomalies(daily, min_spend=p["min_spend"]):
        kw = str(r.get("scope") or "")
        recent = sum(d.get("cost") or 0 for d in daily if d.get("keyword") == kw and str(d.get("date"))[:10] in last7)
        out.append(ent(AR.norm(kw), kw, "keyword", spend=recent, evidence=r.get("evidence") or ""))
    return alert(out)


# ------------------------------------------------------------------ budget and reach

def _lost(c) -> str:
    """How a campaign is short of budget, in the words its own data allows."""
    if c.get("lost_budget") is not None:
        return f"{AI.pct(c['lost_budget'])} of impressions lost to budget"
    return "Limited by budget, by Google's own status (it reports no search impression share)"


def _limited(c, p):
    lb = c.get("lost_budget")
    return (lb is not None and lb >= p["min_lost"]) or "BUDGET_CONSTRAINED" in (c.get("reasons") or [])


def b01_boost(s, p, x):
    rows = [c for c in _camps(s).values() if (c.get("cost") or 0) > 0 and _limited(c, p)]
    if not rows:
        return ok("No running campaign is losing much to budget.")
    out = []
    for c in rows:
        goal = _goal(c, x)
        ccpa = AI.cpa(c)
        if (c.get("conversions") or 0) < p["min_conv"] or (goal and ccpa and ccpa > goal["cpa"]):
            continue
        b = AI.boost(c, (s.get("simulations") or {}).get(c["id"]), goal, won=(x.get("won") or {}).get(c["id"]),
                     currency=_cur(x))
        out.append(ent(c["id"], c["name"], "campaign", campaign_id=c["id"], spend=c["cost"],
                       lever=AI.lever(c)["sentence"], upside=b.get("sentence") if b["state"] in ("simulated", "suggested") else "",
                       evidence=f"{_lost(c)} at {_m(ccpa, x)} per conversion"
                                + (f" ({goal['basis']} {_m(goal['cpa'], x)})." if goal else ".")))
    return alert(out)


def b02_poor(s, p, x):
    out = []
    for c in _camps(s).values():
        if (c.get("cost") or 0) <= 0 or not _limited(c, p):
            continue
        goal, ccpa = _goal(c, x), AI.cpa(c)
        if not goal:
            continue
        if not c.get("conversions") and c["cost"] >= 2 * goal["cpa"]:
            why = f"{_lost(c)}, with no conversion on {_m(c['cost'], x)}."
        elif ccpa and ccpa > p["worse"] * goal["cpa"]:
            why = f"{_lost(c)}, at {_m(ccpa, x)} per conversion against {goal['basis']} {_m(goal['cpa'], x)}."
        else:
            continue
        out.append(ent(c["id"], c["name"], "campaign", campaign_id=c["id"], spend=c["cost"], evidence=why,
                       lever="Do not add budget yet: fix what converts poorly first (search terms, ads, the page), "
                             "or lower the target so it bids for fewer, better auctions."))
    return alert(out)


def b03_rank(s, p, x):
    rows = [c for c in _search(s) if c.get("lost_rank") is not None]
    if not rows:
        return na("No search campaign competed in search auctions in 30 days.")
    floor = p["min_share"] * x["spend"]
    return alert([ent(c["id"], c["name"], "campaign", campaign_id=c["id"], spend=c["cost"],
                      lever=AI.lever(c)["sentence"],
                      evidence=f"{AI.pct(c['lost_rank'])} of impressions lost to rank under {AI.bidding_label(c).lower()}.")
                  for c in rows if c["lost_rank"] >= p["min_rank"] and (c.get("cost") or 0) >= floor])


# Round 407: the plan kinds that carry a dated account amount (budgets.dated_account_plan):
# a saved plan, or the Google Ads account budget standing as the plan.
DATED_PLAN_KINDS = ("local_plan", "google_account_budget")


def b04_plan(s, p, x):
    """Round 144 (Jefe, Oct 2): a plan is optional, so no plan covering
    today is never an alert. A saved plan covering today passes; otherwise
    the check does not apply.
    Round 407: the Google Ads account budget standing as the plan counts too."""
    plan = x.get("plan")
    if plan is None:
        return need("the budget plan")
    acct = plan.get("account") or {}
    today = x["today"].isoformat()
    # Round 407: the Google Ads account budget standing as the plan (round 405) counts too.
    if (plan.get("kind") in DATED_PLAN_KINDS
            and str(acct.get("start") or "") <= today <= str(acct.get("end") or "")):
        if plan.get("account_source") == "google_ads":
            return ok(f"The Google Ads account budget covers {acct.get('start')} to {acct.get('end')}.")
        return ok(f"A plan covers {acct.get('start')} to {acct.get('end')}.")
    return na("No plan covers today, and a plan is optional.")


# ------------------------------------------------------------------ quality score

def _part_check(part, noun):
    def run(s, p, x):
        kws = s.get("keywords")
        if kws is None:
            return need("keywords")
        groups = {}
        for k in kws:
            if not k.get("impressions") or str(k.get(part) or "") not in AI.BANDS:
                continue
            g = groups.setdefault(k["ad_group_id"], {"all": 0.0, "below": 0.0, "cost": 0.0})
            g["all"] += k["impressions"]
            g["cost"] += k.get("cost") or 0.0
            if k[part] == "BELOW_AVERAGE":
                g["below"] += k["impressions"]
        if not groups:
            return na("No keyword carries this part of the score.")
        out = []
        for gid, g in groups.items():
            if g["all"] < p["min_impr"] or g["below"] / g["all"] < p["share"]:
                continue
            info = _ag(s, gid)
            out.append(ent(gid, info.get("name") or gid, "ad_group", campaign_id=info.get("campaign_id", ""),
                           spend=g["cost"], evidence=f"{AI.pct(g['below'] / g['all'])} of its keyword impressions "
                                                     f"rate {noun} below average."))
        out.sort(key=lambda e_: -e_["spend"])
        return alert(out)
    return run


def q02_low(s, p, x):
    kws = s.get("keywords")
    if kws is None:
        return need("keywords")
    floor = max(p["min_cost"], p["min_share"] * x["spend"])
    out = []
    for k in kws:
        if k.get("qs") is None or k["qs"] > p["max_qs"] or (k.get("cost") or 0) < floor:
            continue
        parts = [label for part, label in AI.PARTS if k.get(part) == "BELOW_AVERAGE"]
        out.append(ent(f"{k['ad_group_id']}:{k['id']}", k["text"], "keyword", campaign_id=k["campaign_id"],
                       spend=k["cost"],
                       evidence=f"Quality score {k['qs']:.0f} on {_m(k['cost'], x)} of spend"
                                + (f"; below average: {', '.join(parts).lower()}." if parts else ".")))
    out.sort(key=lambda e_: -e_["spend"])
    return alert(out)


def q05_trend(s, p, x):
    hist = AI.history_series(s.get("qs_history"))
    if hist["state"] == "unavailable":
        return need("quality score history")
    start, end = s["window"]["start"], s["window"]["end"]
    full = [w for w in hist["weeks"] if w["weighted"] is not None
            and (dt.date.fromisoformat(w["week"]) + dt.timedelta(days=6)).isoformat() <= end]
    if len(full) < 5:
        return na("Fewer than five complete weeks of quality score history.")
    now, then = full[-1], full[-5]
    # Round 278 (review R278-2): the two weeks are four calendar weeks apart.
    # A week with no score drops out of `full`, and five weeks that are not
    # consecutive are not "four weeks"; that is not judged.
    if (dt.date.fromisoformat(now["week"]) - dt.date.fromisoformat(then["week"])).days != 28:
        return na("Fewer than five complete weeks of quality score history in a row.")
    drop = then["weighted"] - now["weighted"]
    if drop >= p["drop"]:
        return alert([ent("account", "Account", "account", spend=x["spend"],
                          evidence=f"Quality score weighed by impressions fell from {then['weighted']:.1f} (week of "
                                   f"{then['week']}) to {now['weighted']:.1f} (week of {now['week']}).")])
    return ok(f"{then['weighted']:.1f} to {now['weighted']:.1f} over four weeks.")


# ------------------------------------------------------------------ method rules (rules_bank)

RULE_IDS = ("M1", "M2", "M3", "M4", "M5", "M6", "M7", "M8", "K1", "K2", "X1")
RULE_READ = {"M": "months", "K": "keywords", "X": "exclusions"}
RULE_READ_WORDS = {"months": "monthly campaign results", "keywords": "keyword spend",
                   "exclusions": "audience exclusions"}


def _rule_read_missing(s, rid) -> str:
    """Round 140 (R139-C04): the note for a method rule whose read is
    missing, or "" when it was read. rules_bank answers an unread keyword
    read with K1 alone, and a rule with no result used to pass: K2 passed on
    a keyword read that never answered."""
    r = s.get("rules") or {}
    name = RULE_READ.get(rid[:1])
    if not name or r.get(name) is not None:
        return ""
    err = (r.get("errors") or {}).get(name) or ""
    if err == RB.ROW_LIMIT:
        return (f"The {RULE_READ_WORDS[name]} read filled Google's page of {RB.PAGE:,} rows, so this rule does not "
                "judge part of the list.")
    return f"The {RULE_READ_WORDS[name]} read did not answer" + (f" ({err})." if err else ".")


def _rules(s, x):
    if "_rules" not in x:
        r = s.get("rules")
        if not r or r.get("months") is None:
            x["_rules"] = None
        else:
            x["_rules"] = RB.evaluate(r["months"], r.get("keywords"), r.get("exclusions"), x.get("profile") or {},
                                      x["today"])
    return x["_rules"]


def _rule_check(rid):
    def run(s, p, x):
        missing = _rule_read_missing(s, rid)
        if missing:
            return {"status": "data_needed", "entities": [], "note": missing}
        results = _rules(s, x)
        if results is None:
            return need("three months of campaign results")
        mine = [r for r in results if r.get("id") == rid]
        m1 = next((r for r in results if r.get("id") == "M1"), {})
        if rid.startswith("M") and rid != "M1" and m1.get("status") == "data_needed":
            return {"status": "data_needed", "entities": [], "note": m1.get("evidence") or ""}
        flags = [r for r in mine if r.get("status") == "flag"]
        if flags:
            names = {c["name"]: c for c in _camps(s).values()}
            out = []
            for r in flags:
                where = str(r.get("scope") or "account")[:100]
                c = names.get(where) or {}
                out.append(ent(where, where if where != "account" else "Account",
                               "campaign" if where != "account" else "account", campaign_id=c.get("id", ""),
                               spend=c.get("cost", x["spend"] if where == "account" else 0.0),
                               evidence=r.get("evidence") or "", action=r.get("action") or "",
                               loop_key=f"rule:{rid}:{where}"))
            return alert(out)
        needed = [r for r in mine if r.get("status") == "data_needed"]
        if needed:
            return {"status": "data_needed", "entities": [], "note": needed[0].get("evidence") or ""}
        return ok(mine[0].get("evidence") if mine else "")
    return run


# ------------------------------------------------------------------ the catalog

def C(cid, cat, sev, title, one, many, what, why, fix, fn, *, grain="entity", loop="audit", source="audit",
      params=None, link="", follow=""):
    """follow (round 141): the follow up kind another module owns for this
    check's entities, keyed by each entity's follow_key (K02: search_term)."""
    return {"id": cid, "cat": cat, "severity": sev, "title": title, "one": one, "many": many, "what": what,
            "why": why, "fix": fix, "fn": fn, "grain": grain, "loop": loop, "source": source,
            "params": params or {}, "link": link, "follow": follow}


P = lambda default, lo, hi, label: {"default": default, "min": lo, "max": hi, "label": label, "kind": "number"}  # noqa: E731
# A share of something (0.10 is 10%): shown and entered as a share, said as a percentage.
S = lambda default, lo, hi, label: {"default": default, "min": lo, "max": hi, "label": label, "kind": "share"}  # noqa: E731

CATALOG = (
    # Tracking and conversions
    C("T01", "tracking", "critical", "No primary conversion action is counting",
      "No primary conversion action is counting", "No primary conversion action is counting",
      "Whether any enabled conversion action is primary for goals and included in Conversions.",
      "With nothing to aim at, Smart Bidding buys the cheapest clicks it can find. On one account this "
      "collapsed CPCs to cents for four days and bought nothing.",
      "Make the one real conversion primary in Google Ads (Goals, Conversions, Summary).",
      _setup_check("S1"), loop="setup", source="setup"),
    C("T02", "tracking", "critical", "Two primary actions count the same result",
      "{n} result counted by more than one primary action", "{n} results counted by more than one primary action",
      "Whether two or more primary actions count the same kind of result (two purchase tags, a form counted by "
      "two actions).",
      "One act counted twice doubles the number bidding optimizes toward, so it overpays for every conversion.",
      "Keep one primary action per result; make the others secondary.", _setup_check("S2"), loop="setup",
      source="setup"),
    C("T03", "tracking", "error", "A lead action counts every conversion",
      "{n} lead action counts every conversion", "{n} lead actions count every conversion",
      "Whether a primary lead action counts every conversion per click instead of one.",
      "A person who submits twice becomes two leads, and the cost per lead looks better than it is.",
      "Count lead actions one per click.", _setup_check("S3"), loop="setup", source="setup"),
    C("T04", "tracking", "critical", "Auto tagging is off", "Auto tagging is off", "Auto tagging is off",
      "Whether the account adds a click id (gclid) to its ad clicks.",
      "Without it no click can be matched to a person, so offline conversions and the CRM join stop working.",
      "Turn on auto tagging through the Manage approval.", _setup_check("S4"), loop="setup", source="setup"),
    C("T05", "tracking", "critical", "A primary action stopped recording",
      "{n} primary action stopped recording", "{n} primary actions stopped recording",
      "Whether a primary action that recorded five or more conversions in the eleven days before went silent "
      "for the last three while the account kept spending.",
      "A tag or page change usually did it, and every day of silence is spend with nothing to learn from.",
      "Check the last Tag Manager publish and the landing page, then log the cause.", _setup_check("S6"),
      loop="setup", source="setup"),
    C("T06", "tracking", "recommendation", "Short click window on a primary action",
      "{n} primary action with a short click window", "{n} primary actions with a short click window",
      "Whether a primary action credits clicks from fewer days back than the threshold.",
      "A buyer who takes longer than the window to decide is never credited to the ad that brought them, so the "
      "ads that start long decisions look worse than they are.",
      "Lengthen the click through window to cover how long your buyers take.", t06_lookback,
      params={"min_days": P(30, 1, 90, "Shortest window, days")}),
    C("T07", "tracking", "recommendation", "A primary action recorded nothing",
      "{n} primary action recorded nothing in 30 days", "{n} primary actions recorded nothing in 30 days",
      "Whether each primary action recorded at least one conversion in the window.",
      "An action that never fires still tells bidding it matters; when every primary action is silent, "
      "bidding is flying blind.",
      "Fix the tag, or make the action secondary.", t07_silent,
      params={"min_spend": P(100, 0, 100000, "Spend before a silent account is an error")}),
    C("T08", "tracking", "error", "Value bidding without conversion values",
      "{n} campaign bids on value with no value recorded", "{n} campaigns bid on value with no value recorded",
      "Whether a campaign on Target ROAS or Maximize conversion value records conversion values.",
      "Value bidding with no values is bidding on nothing: every conversion is worth zero to it.",
      "Send values with the conversion, or switch the campaign to conversion bidding.", t08_values),
    C("T09", "tracking", "recommendation", "Account currency differs from the reports",
      "Account currency differs from the reports", "Account currency differs from the reports",
      "Whether the account's currency is the currency this client's reports use.",
      "No conversion is applied anywhere, so a mismatch makes every money figure wrong in the reports.",
      "Set the client's reporting currency to the account's.", t09_currency),
    C("T10", "tracking", "recommendation", "Enhanced conversions for leads is off",
      "Enhanced conversions for leads is off", "Enhanced conversions for leads is off",
      "Whether a lead account has enhanced conversions for leads turned on.",
      "Leads closed later in a CRM can be matched to the ad by the email when the click id is lost.",
      "Turn on enhanced conversions for leads in the account's conversion settings.", t10_ecl),
    # Campaign settings
    C("G01", "settings", "error", "Location option reaches people outside the area",
      "{n} campaign reaches people outside its area", "{n} campaigns reach people outside their area",
      "Whether a campaign uses presence or interest instead of presence.",
      "People merely interested in the area see the ads; local and holdout tests need presence only.",
      "Switch the location option to presence.", _setup_check("S5"), loop="setup", source="setup"),
    C("G02", "settings", "error", "Search campaign also runs on Display",
      "{n} search campaign also runs on Display", "{n} search campaigns also run on Display",
      "Whether a search campaign is opted into the Display Network.",
      "Display placements take the search budget for people who were not searching.",
      "Turn off the Display Network in the campaign's settings, and run Display as its own campaign.", g02_display),
    C("G03", "settings", "recommendation", "Search partners cost more per conversion",
      "{n} campaign pays more on search partners", "{n} campaigns pay more on search partners",
      "Whether search partners took a real share of spend at a much worse cost per conversion than Google search.",
      "Partner sites are billed like search but often convert worse.",
      "Turn off search partners for these campaigns, or watch them under Segments, Network.", g03_partners,
      params={"min_share": S(0.10, 0.01, 1, "Share of spend on partners"),
              "worse": P(1.5, 1, 10, "Times the Google search cost per conversion")}),
    C("G04", "settings", "recommendation", "Search campaign with no negative keywords",
      "{n} search campaign has no negative keywords", "{n} search campaigns have no negative keywords",
      "Whether a search campaign has any negative keyword, on the campaign, on an attached list or in an ad group.",
      "Without negatives every broad and phrase keyword buys the searches nobody wanted.",
      "Attach the account's negative list and add the obvious exclusions.", g04_negatives),
    C("G05", "settings", "recommendation", "Bidding for clicks on a campaign that converts",
      "{n} campaign bids for clicks while it converts", "{n} campaigns bid for clicks while they convert",
      "Whether a campaign on Manual CPC, Enhanced CPC or Maximize clicks has enough conversions for conversion "
      "bidding.",
      "Click bidding pays the same for a click that converts and one that never will.",
      "Move it to Maximize conversions, with a target CPA once it is steady.", g05_clicks,
      params={"min_conv": P(15, 1, 1000, "Conversions in 30 days")}),
    C("G06", "settings", "recommendation", "Campaign targets no location",
      "{n} campaign targets no location", "{n} campaigns target no location",
      "Whether a spending campaign targets any location at all.",
      "With no location it can serve in every country.",
      "Add the places the business serves.", g06_locations),
    # Account structure
    C("S01", "structure", "error", "Ad group with no enabled ad",
      "{n} ad group has no enabled ad", "{n} ad groups have no enabled ad",
      "Whether each enabled search ad group has at least one enabled ad.",
      "Its keywords cannot serve without an ad.", "Add a responsive search ad, or pause the ad group.", s01_no_ads,
      grain="check"),
    C("S02", "structure", "recommendation", "Ad group running one ad",
      "{n} ad group runs one ad", "{n} ad groups run one ad",
      "Whether a busy search ad group has a second responsive search ad to test against.",
      "One ad has nothing to beat, so the ad group never learns a better message.",
      "Add a second responsive search ad with a different angle.", s02_single_ad, grain="check",
      params={"min_impr": P(1000, 0, 1000000, "Impressions in 30 days")}),
    C("S03", "structure", "recommendation", "Ad group with too many keywords",
      "{n} ad group has too many keywords", "{n} ad groups have too many keywords",
      "Whether an ad group holds more enabled keywords than the threshold.",
      "One set of ads cannot speak to that many searches, and the budget spreads thin (keyword bloat).",
      "Split it by theme, or cut the keywords that never convert.", s03_many_keywords, grain="check",
      params={"max_keywords": P(30, 5, 500, "Most keywords per ad group")}),
    C("S04", "structure", "recommendation", "Same search term served by several ad groups",
      "{n} campaign serves the same search term from several ad groups",
      "{n} campaigns serve the same search term from several ad groups",
      "Whether one search term was paid for in more than one ad group of the same campaign.",
      "The ad groups compete for the same search, and the one that wins may not have the best ad for it.",
      "Add the term as an exact keyword where it belongs and as a negative in the others.", s04_term_overlap,
      grain="check"),
    C("S05", "structure", "recommendation", "Duplicate keywords",
      "{n} campaign has duplicate keywords", "{n} campaigns have duplicate keywords",
      "Whether the same keyword and match type are enabled in more than one ad group of a campaign.",
      "Duplicates split the keyword's history and make the two ad groups bid against each other.",
      "Keep each keyword in one ad group.", s05_duplicate_keywords, grain="check"),
    C("S06", "structure", "recommendation", "Keywords Google rarely serves",
      "{n} ad group with keywords Google rarely serves", "{n} ad groups with keywords Google rarely serves",
      "Whether an ad group holds keywords Google marks as rarely served (low search volume).",
      "They add clutter and no reach.", "Remove them, or fold them into broader keywords.", s06_rarely_served,
      grain="check", params={"min_count": P(1, 1, 100, "Rarely served keywords per ad group")}),
    C("S07", "structure", "error", "A negative keyword blocks an active keyword",
      "{n} keyword blocked by a negative", "{n} keywords blocked by a negative",
      "Whether a negative keyword in the campaign, on an attached list or in the ad group blocks an enabled "
      "keyword's own searches.",
      "The keyword looks active and never serves.", "Remove or narrow the negative, or pause the keyword.",
      s07_conflicts, grain="check"),
    # Ads and assets
    C("A01", "ads", "error", "Disapproved ads", "{n} disapproved ad or ad group", "{n} disapproved ads or ad groups",
      "Whether an enabled ad is disapproved, and whether any ad group has only disapproved ads.",
      "A disapproved ad does not serve; an ad group of them serves nothing.",
      "Fix the policy issue named in Google Ads and resubmit.", a01_disapproved, grain="check"),
    C("A02", "ads", "recommendation", "Ads approved with limits",
      "{n} ad approved with limits", "{n} ads approved with limits",
      "Whether an enabled ad is approved only with limits.",
      "It serves only where the policy allows, often to fewer people.",
      "Read the limit in Google Ads and decide whether to rewrite the ad.", a02_limited, grain="check"),
    C("A03", "ads", "recommendation", "Responsive search ads with Poor strength",
      "{n} responsive search ad with Poor strength", "{n} responsive search ads with Poor strength",
      "Whether an enabled responsive search ad has Poor ad strength.",
      "Too few distinct headlines and descriptions leave Google little to combine and test.",
      "Add distinct headlines (aim for ten or more) and descriptions.", a03_strength, grain="check"),
    C("A04", "ads", "recommendation", "Too few sitelinks",
      "{n} search campaign with too few sitelinks", "{n} search campaigns with too few sitelinks",
      "Whether each spending search campaign has at least the threshold of sitelinks (account or campaign).",
      "Sitelinks make the ad larger and give the searcher more doors.", "Add sitelinks to the campaign or account.",
      _asset_check("SITELINK", "sitelink"), params={"min": P(4, 1, 20, "Fewest sitelinks")}),
    C("A05", "ads", "recommendation", "Too few callouts",
      "{n} search campaign with too few callouts", "{n} search campaigns with too few callouts",
      "Whether each spending search campaign has at least the threshold of callouts.",
      "Callouts carry the offer's proof points at no extra cost.", "Add callouts.",
      _asset_check("CALLOUT", "callout"), params={"min": P(4, 1, 20, "Fewest callouts")}),
    C("A06", "ads", "recommendation", "No structured snippets",
      "{n} search campaign without structured snippets", "{n} search campaigns without structured snippets",
      "Whether each spending search campaign has a structured snippet.",
      "Snippets list what is on offer before the click.", "Add a structured snippet.",
      _asset_check("STRUCTURED_SNIPPET", "structured snippet"), params={"min": P(1, 1, 10, "Fewest snippets")}),
    C("A07", "ads", "recommendation", "No business name or logo",
      "No business name or logo", "No business name or logo",
      "Whether the search ads have a business name and a business logo.",
      "Both show beside the ad and make it recognizably yours.", "Add them at the account level.", a07_brand),
    C("A08", "ads", "recommendation", "No image assets",
      "{n} search campaign without images", "{n} search campaigns without images",
      "Whether each spending search campaign has an image asset.",
      "Images make the ad stand out on mobile results.", "Add images at the account or campaign.",
      _asset_check("AD_IMAGE", "image"), params={"min": P(1, 1, 20, "Fewest images")}),
    C("A09", "ads", "recommendation", "Ads losing their ad group test",
      "{n} ad losing its ad group test", "{n} ads losing their ad group test",
      "Within each ad group with two or more responsive ads, each ad against the best one: conversions per "
      "impression when the ad group has enough conversions, else click through rate, at 95% confidence.",
      "The losing ad takes impressions the winner would convert better.",
      "Pause the loser, or rewrite it around the winner's angle.", a09_tests, grain="check",
      params={"min_impr": P(1000, 100, 1000000, "Impressions per ad"),
              "min_conv": P(30, 5, 10000, "Conversions before judging on them")}),
    # Keyword mining
    C("K01", "mining", "recommendation", "Search terms to add as keywords",
      "{n} search term to add as a keyword", "{n} search terms to add as keywords",
      "Whether a search term that converted at or under the goal is not a keyword yet.",
      "As a keyword it gets its own bid, ad and history instead of riding a broader one.",
      "Add it as an exact keyword in the ad group that served it.", k01_add_terms, grain="check",
      params={"min_conv": P(2, 1, 100, "Conversions in 30 days")}, link="manage"),
    C("K02", "mining", "recommendation", "Search terms spending without converting",
      "{n} search term spending without converting", "{n} search terms spending without converting",
      "Whether a search term spent at least the threshold times the goal cost per conversion with no conversion.",
      "Money on searches that do not convert is money not spent on ones that do.",
      "Each term to review gets its own search term follow up on the next Brain pass, judged on the same mature window; review its negative from there, or open the negative editor on it here. Terms on watch stay quiet.",
      k02_waste_terms, grain="check", loop=None, link="optimize", follow="search_term",
      params={"mult": P(3, 1, 10, "Review at this many times the goal"),
              "watch": P(2, 1, 10, "Watch from this many times the goal"),
              "min_spend": P(0, 0, 100000, "Spend at least")}),
    C("K03", "mining", "recommendation", "Keywords with room for more impression share",
      "{n} keyword with room for more impression share", "{n} keywords with room for more impression share",
      "Whether a keyword converting at or under the goal shows for less than half its searches, losing most of "
      "the rest to rank.",
      "These are proven keywords held back by ad rank.",
      "The lever depends on the bid strategy; each keyword says which.", k03_room, grain="check",
      params={"max_share": S(0.5, 0.05, 1, "Impression share below"),
              "min_rank": S(0.3, 0.05, 1, "Lost to rank at least")}),
    C("K04", "mining", "error", "Keyword spend surge without conversions",
      "{n} keyword surging without conversions", "{n} keywords surging without conversions",
      "Whether a keyword's last seven days spent three times its earlier daily average, at least the threshold, "
      "with no conversion (method rule F2).",
      "A surge like this can spend a month's budget on one keyword before anyone looks.",
      "Pause or cap it while the surge is explained.", k04_surge,
      params={"min_spend": P(100, 10, 100000, "Spend in the last 7 days")}),
    # Budget and reach
    C("B01", "budget", "recommendation", "Budget boost opportunities",
      "{n} campaign losing impressions to budget while it converts well",
      "{n} campaigns losing impressions to budget while they convert well",
      "Whether a campaign that converts at or under the goal loses impressions to budget.",
      "These campaigns would buy more conversions at a cost you already accept.",
      "Review the step Google's budget simulation supports on Budgets, then apply it through the budget approval.",
      b01_boost, params={"min_lost": S(0.10, 0.01, 1, "Lost to budget at least"),
                         "min_conv": P(5, 1, 1000, "Conversions in 30 days")}, link="budgets"),
    C("B02", "budget", "recommendation", "Limited by budget and converting poorly",
      "{n} campaign limited by budget and converting poorly", "{n} campaigns limited by budget and converting poorly",
      "Whether a campaign that loses impressions to budget converts well over the goal.",
      "More budget here buys more of what already costs too much.",
      "Fix efficiency before budget.", b02_poor,
      params={"min_lost": S(0.10, 0.01, 1, "Lost to budget at least"),
              "worse": P(1.5, 1, 10, "Times the goal cost per conversion")}),
    C("B03", "budget", "recommendation", "Losing most impressions to rank",
      "{n} campaign losing most of its impressions to rank", "{n} campaigns losing most of their impressions to rank",
      "Whether a search campaign with a real share of spend loses at least the threshold to ad rank.",
      "Budget does not win these back; the lever depends on the bid strategy.",
      "Each campaign says which lever its bid strategy leaves you.", b03_rank,
      params={"min_rank": S(0.4, 0.05, 1, "Lost to rank at least"),
              "min_share": S(0.05, 0, 1, "Share of account spend")}),
    C("B04", "budget", "recommendation", "Budget plan covers today",
      "Budget plan covers today", "Budget plan covers today",
      "Whether a saved budget plan or the Google Ads account budget covers today. A plan is optional.",
      "When a plan covers today, pacing holds spend against it.",
      "Nothing to fix: a plan is optional.", b04_plan, link="plan"),
    # Quality score
    C("Q01", "quality", "recommendation", "Ads that do not match their keywords",
      "{n} ad group whose ads do not match its keywords", "{n} ad groups whose ads do not match their keywords",
      "Whether most of an ad group's keyword impressions rate ad relevance below average.",
      "Relevance is the part of quality score the ad copy controls.",
      "Write headlines that use the ad group's keywords, or split the ad group by theme. Message Match reviews each ad against its keywords and page.",
      _part_check("rel_q", "ad relevance"), grain="check", follow="message_match",
      params={"min_impr": P(500, 0, 1000000, "Impressions in 30 days"), "share": S(0.5, 0.1, 1, "Share below average")}),
    C("Q02", "quality", "recommendation", "Low quality score on keywords that spend",
      "{n} keyword with a low quality score and real spend", "{n} keywords with a low quality score and real spend",
      "Whether a keyword at or below the threshold score spent a real share of the account.",
      "A low score raises what every click costs and loses auctions outright.",
      "Work the part of the score that is below average: ad, relevance or page.", q02_low, grain="check",
      params={"max_qs": P(4, 1, 9, "Highest score counted as low"), "min_cost": P(50, 0, 100000, "Spend at least"),
              "min_share": S(0.01, 0, 1, "Or share of account spend")}),
    C("Q03", "quality", "recommendation", "Landing page experience below average",
      "{n} ad group with a below average landing page", "{n} ad groups with a below average landing page",
      "Whether most of an ad group's keyword impressions rate the landing page below average.",
      "Google charges more for clicks it expects to disappoint.",
      "Match the page to the search, and fix speed on mobile. Message Match reviews each ad against its page and "
      "drafts the page change.", _part_check("lp_q", "landing page experience"),
      grain="check", follow="message_match", params={"min_impr": P(500, 0, 1000000, "Impressions in 30 days"),
                             "share": S(0.5, 0.1, 1, "Share below average")}),
    C("Q04", "quality", "recommendation", "Expected click rate below average",
      "{n} ad group with a below average expected click rate",
      "{n} ad groups with a below average expected click rate",
      "Whether most of an ad group's keyword impressions rate expected click through rate below average.",
      "Google expects these ads to be skipped, and prices them that way.",
      "Refresh the ad copy around the words people search.", _part_check("ctr_q", "expected click rate"),
      grain="check", params={"min_impr": P(500, 0, 1000000, "Impressions in 30 days"),
                             "share": S(0.5, 0.1, 1, "Share below average")}),
    C("Q05", "quality", "recommendation", "Quality score fell over four weeks",
      "Quality score fell over four weeks", "Quality score fell over four weeks",
      "Whether quality score weighed by impressions fell by the threshold or more from four weeks before.",
      "A falling score raises costs across the account before any single keyword looks wrong.",
      "Open Quality score for the ad groups that moved.", q05_trend,
      params={"drop": P(0.5, 0.1, 5, "Points of drop")}, link="quality"),
)

# (title, one, many, what was checked, what to do). The why is the rule
# itself, as the method states it (rules_bank.RULES).
RULE_TEXT = {
    "M1": ("Monthly review: results fell", "Monthly review: results fell", "Monthly review: results fell",
           "The last three complete months at monthly grain: conversions down a fifth or cost per conversion up a "
           "fifth.", "Compare month over month before reading any week."),
    "M2": ("Costs up while conversions fall", "{n} campaign with costs up while conversions fall",
           "{n} campaigns with costs up while conversions fall",
           "Cost per click and cost per conversion up while conversions fell, month over month.",
           "Rule out structural edits in change history, then confirm the competition."),
    "M3": ("Impression share fell", "{n} campaign lost ten points of impression share",
           "{n} campaigns lost ten points of impression share",
           "Search impression share down ten points or more, month over month.",
           "Find whether budget or rank took the share."),
    "M4": ("Top of page up while share falls", "{n} campaign rising at the top while its share falls",
           "{n} campaigns rising at the top while their share falls",
           "Top of page rate up while impression share fell.", "Read it against the share lost to budget."),
    "M5": ("Budget is not the constraint", "{n} campaign where budget is not the constraint",
           "{n} campaigns where budget is not the constraint",
           "Little lost to budget while spend runs well under what the budget allows.",
           "Look at rank, targeting or bids, not budget."),
    "M6": ("Share lost to rank doubled", "{n} campaign whose share lost to rank doubled",
           "{n} campaigns whose share lost to rank doubled", "Impression share lost to rank at least doubled.",
           "Refresh the ad copy around the winning keywords."),
    "M7": ("Outbid while costs climb", "{n} campaign being outbid while costs climb",
           "{n} campaigns being outbid while costs climb", "Share lost to rank up while cost per click climbs.",
           "Confirm the pressure in Auction Insights before moving money."),
    "M8": ("Budget binds and cannot grow", "{n} campaign bound by a budget that cannot grow",
           "{n} campaigns bound by a budget that cannot grow",
           "Twenty percent or more lost to budget while the business context says budget cannot grow.",
           "Run the peak conversion hours only, and watch pacing daily."),
    "K1": ("Keyword bloat", "Keyword bloat", "Keyword bloat",
           "More than 150 keywords spending over 90 days, or more than 40% of keyword spend converting nothing.",
           "Consolidate onto the keywords that convert."),
    "K2": ("Keywords spent twice the goal without converting", "Keywords spent twice the goal without converting",
           "Keywords spent twice the goal without converting",
           "Keywords that spent twice the goal cost per conversion over 90 days with no conversion.",
           "Open their search terms and CRM outcomes before cutting."),
    "X1": ("Existing customers are not excluded", "Existing customers are not excluded",
           "Existing customers are not excluded", "Search campaigns that exclude no customer list.",
           "Upload the customer list and exclude it."),
}
CATALOG = CATALOG + tuple(
    C(rid, "method", "recommendation", RULE_TEXT[rid][0], RULE_TEXT[rid][1], RULE_TEXT[rid][2], RULE_TEXT[rid][3],
      RB.RULES.get(rid, ""), RULE_TEXT[rid][4], _rule_check(rid), loop="setup", source="method")
    for rid in RULE_IDS)
BY_ID = {c["id"]: c for c in CATALOG}


# ------------------------------------------------------------------ evaluation

def params_for(check: dict, settings: dict | None) -> dict:
    """The check's thresholds: the defaults, with a person's saved values
    where they are in range."""
    saved = ((settings or {}).get("params") or {}).get(check["id"]) or {}
    out = {}
    for name, spec in check["params"].items():
        v = _f(saved.get(name))
        out[name] = v if v is not None and spec["min"] <= v <= spec["max"] else spec["default"]
    return out


def headline(check: dict, n: int, platform: str = "gads") -> str:
    key = "one" if n == 1 else "many"
    said = MS_TEXT.get((check["id"], key)) if platform == "msads" else None
    return (said or check[key]).replace("{n}", f"{n:,}")


def _severity(check, entities):
    worst = check["severity"]
    for e_ in entities:
        s = e_.get("severity")
        if s in SEV_RANK and SEV_RANK[s] < SEV_RANK[worst]:
            worst = s
    return worst


# ------------------------------------------------------------------ round 178: Microsoft Ads guard
#
# Microsoft's audit reads the warehouse (ads_reads.read_microsoft): reports,
# not entity reads. A report lists only what served, and it carries no network
# settings, review status, ad strength or term status. So, per check:
#   na        the platform has no such thing, so the check does not apply;
#   need      the read it needs comes with the live Microsoft reads, so it
#             could not run (never a pass on an unread setting);
#   unproven  an alert found on served rows stands, but a pass is not proof
#             (rows that did not serve are missing), so a pass is withheld.
MS_SERVED_ADS = ("The ad report lists only ads that served, so an ad group's full set of ads comes with the live "
                 "Microsoft read.")
MS_SERVED_KEYWORDS = ("The keyword report lists only keywords with impressions, so this passes only once the live "
                      "keyword read lists them all.")
MS_GUARD = {
    "A03": ("na", "Microsoft Ads has no ad strength rating."),
    # Round 193: lifted once the live ad group read answers for every search campaign.
    "G02": ("need", "Whether audience ads show comes with the live ad group read, which did not answer for every "
                    "search campaign this run; the line under Not read this run says why."),
    "G03": ("need", "Whether search partners are on comes with the live ad group read, which did not answer for "
                    "every search campaign this run; the line under Not read this run says why."),
    "A01": ("need", "Ad review status comes with the live Microsoft read."),
    "A02": ("need", "Ad review status comes with the live Microsoft read."),
    # Round 214: lifted once the rebuilt status knows enough terms (ms_k01_lifted).
    "K01": ("need", "Microsoft reports no added or excluded status for a search term. It is rebuilt from the "
                    "keyword and negative reads in the live Microsoft read."),
    "K03": ("need", "Keyword impression share is not collected for Microsoft yet."),
    "G01": ("need", "The location option of every spending campaign comes with the live location read. This run "
                    "it did not have all of them; the line under Not read this run says why."),
    # Round 180: the goal catalog carries no click window and no enhanced
    # conversions setting (per goal on Microsoft, per account on Google).
    "T06": ("need", "Microsoft's click window per goal comes with the live goal read, which did not answer for "
                    "every primary goal this run."),
    "T10": ("need", "Microsoft sets enhanced conversions per goal; that read comes with the live Microsoft read."),
    # Round 180 review: the goal results by day keep only days with a
    # conversion, and a campaign scoped client's catalog keeps only goals
    # that recorded one, so a silent goal can be missing: no pass.
    "T07": ("unproven", "Microsoft's goal results list only goals that recorded a conversion, so a silent goal can "
                        "be missing; this passes only when the live goal read lists every goal of this client's "
                        "account, which it cannot for a client that shares an account or reads several."),
    "S01": ("need", MS_SERVED_ADS),
    "S02": ("need", MS_SERVED_ADS),
    "S03": ("unproven", MS_SERVED_KEYWORDS),
    "S05": ("unproven", MS_SERVED_KEYWORDS),
    "S06": ("unproven", MS_SERVED_KEYWORDS),
    # Round 215: S07 reads the negative texts; an alert stands, a pass never does.
    "S07": ("unproven", "Microsoft's keyword report lists only keywords that served, and the negatives are read only "
                        "for ad groups with paid search terms, so a keyword a negative blocks fully can be missing; "
                        "this is not a pass."),
}
# Round 186 review: the note when T06's pass is withheld on a shared account.
MS_T06_SHARED = ("Every goal this client's catalog holds has a long enough click window, but a client that shares "
                 "an account or reads several can have a goal its catalog does not hold, so this is not a pass.")
# Round 187: a campaign with no place of its own (ads_reads.NO_LOCATION).
AR_NO_LOCATION = "NO_LOCATION"
MS_UNPROVEN = {"T06": MS_T06_SHARED,
               # Round 214: a few terms' status stayed unknown this run.
               "K01": "Every search term with a known status was checked, but a few could not be judged this run, "
                      "so this is not a pass.",
               # Round 193: an ad group and its campaign that set no audience
               # ads bid adjustment use Microsoft's default.
               "G02": "A search campaign sets no audience ads bid adjustment on its campaign or an active ad group, "
                      "so Microsoft's default applies, and that shows audience ads when the account is on the "
                      "Microsoft Audience Network; this is not a pass. Set minus 100 percent to keep them off.",
               "G03": "A search campaign has an active ad group whose network was not given or is not one this "
                      "audit knows, so this is not a pass.",
               "G01": "A spending campaign sets no location of its own, so its ad groups may set their own location "
                      "option, which this read does not cover; this is not a pass."}
MS_METHOD_NOTE = "The method rules' Microsoft reads come with the live Microsoft read."


# Microsoft's own words where a check's text names Google (round 178).
MS_TEXT = {
    # Round 224: Microsoft's negative writes and term follow ups are not built.
    ("K02", "fix"): "Review each term in Microsoft Ads and add it as a negative there if it does not fit. Terms on "
                    "watch stay quiet.",
    # Round 188: Microsoft's click id is the MSCLKID, turned on in the account's settings.
    ("T04", "what"): "Whether the account adds Microsoft's click id (MSCLKID) to its ad clicks.",
    ("T04", "fix"): "Turn on Microsoft Click ID auto tagging in the account settings in Microsoft Ads.",
    ("G01", "fix"): "In Microsoft Ads, set the campaign's location option to people in your targeted locations.",
    ("T01", "fix"): "Make the one real conversion goal count toward Conversions in Microsoft Ads (conversion goals).",
    # Round 193: Microsoft's Display is the Microsoft Audience Network.
    ("G04", "fix"): "In Microsoft Ads, attach the account's negative keyword list to the campaign and add the obvious "
                    "exclusions.",
    ("G02", "title"): "Search campaign also shows audience ads",
    ("G02", "one"): "{n} search campaign also shows audience ads",
    ("G02", "many"): "{n} search campaigns also show audience ads",
    ("G02", "what"): "Whether a search campaign also shows audience ads on the Microsoft Audience Network.",
    ("G02", "why"): "Audience ads take the search budget for people who were not searching.",
    ("G02", "fix"): "In Microsoft Ads, set the audience ads bid adjustment to minus 100 percent on the campaign and "
                    "its ad groups, and run audience ads as their own campaign.",
    ("G03", "fix"): "In Microsoft Ads, set the ad groups' network to Microsoft sites and select traffic only, or "
                    "watch the split by network.",
    ("G03", "what"): "Whether search partners took a real share of spend at a much worse cost per conversion than "
                     "Microsoft's own search sites.",
    # Round 277 (review R277-2): the agency grid's alert filter names it too.
    ("S06", "title"): "Keywords Microsoft rarely serves",
    ("S06", "what"): "Whether an ad group holds keywords Microsoft marks as rarely served (low search volume).",
    ("A01", "fix"): "Fix the policy issue named in Microsoft Ads and resubmit.",
    ("A02", "fix"): "Read the limit in Microsoft Ads and decide whether to rewrite the ad.",
    ("A03", "why"): "Microsoft Ads has no ad strength rating; ad tests (A09) compare its ads on results instead.",
    ("B01", "fix"): "Raise the budget a step at a time through the budget approval. Microsoft gives a suggested budget "
                    "per campaign, not a curve of steps, so each step is checked on the next audit.",
    ("Q03", "why"): "Microsoft charges more for clicks it expects to disappoint.",
    ("Q04", "why"): "Microsoft expects these ads to be skipped, and prices them that way.",
}


def text(check: dict, field: str, platform: str = "gads") -> str:
    """A check's what, why or fix in the platform's own words."""
    if platform == "msads":
        return MS_TEXT.get((check["id"], field)) or check[field]
    return check[field]


# Checks whose verdict rests on a campaign field a Microsoft report can leave
# out (round 178 review): the check runs only when every spending campaign
# carries it.
MS_NEEDS_FIELD = {
    "B01": ("lost_budget", "Microsoft reported no loss to budget for a spending campaign, so this cannot be judged."),
    "B02": ("lost_budget", "Microsoft reported no loss to budget for a spending campaign, so this cannot be judged."),
    "G05": ("bidding", "The bid strategy of a spending campaign was not read."),
    # Round 189: the loss to ad rank is collected from now on; the days
    # before have none, so a spending campaign without it waits.
    "B03": ("lost_rank", "Microsoft reported no loss to ad rank for a spending search campaign, so this cannot be judged."),
    "T08": ("bidding", "The bid strategy of a spending campaign was not read."),
}


def ms_goal_lifted(cid: str, s: dict):
    """Round 186: the live goal read lifts the goal guards it answers.
    T07 passes only when Microsoft listed every goal of the client ("full").
    T06 runs when every primary goal carries its click window: fully under
    "full"; under "windows" its alerts stand but a pass is withheld
    ("unproven"), because a shared account's catalog can miss a goal."""
    src = s.get("goals_live")
    if cid == "T07":
        return src == "full"
    if cid == "G01":
        # Round 187: the location option judges once every spending campaign
        # carries it from the live location read. Review: a campaign with no
        # place of its own can have ad groups with their own option, unread,
        # so then an alert stands but a pass is withheld.
        spending = [c for c in _camps(s).values() if (c.get("cost") or 0) > 0]
        if not spending or not all(c.get("geo_type") for c in spending):
            return False
        return "unproven" if any(c.get("geo_type") == AR_NO_LOCATION for c in spending) else True
    if cid in ("G02", "G03"):
        # Round 193: the live ad group read answers per search campaign. Every
        # one answered and known: judged. Answered but a setting unknown: an
        # alert stands, a pass is withheld. Any campaign not answered: waits.
        key = "display" if cid == "G02" else "partners"
        search = _search(s)
        if not search:
            return True
        if not all(c.get("ad_groups_read") for c in search):
            return False
        return True if all(c.get(key) is not None for c in search) else "unproven"
    if cid == "K01":
        return ms_k01_lifted(s)
    if cid == "T06":
        prim = [a for a in s.get("actions") or [] if a.get("primary") and a.get("include")]
        if not src or not all(a.get("lookback") is not None for a in prim):
            return False
        return True if src == "full" else "unproven"
    return False


# Round 214 (M1): K01 judges Microsoft terms once their status is rebuilt
# (round 209). Every term in scope known: judged. Unknown terms costing at
# most this share of the search terms' spend: an alert stands (each term it
# lists is a known NONE), a pass is withheld. More: it waits.
MS_K01_UNKNOWN_SHARE = 0.10


MS_K01_WHY = {"KeywordsUnread": "their ad group's keywords were not read",
              "PausedKeyword": "only a paused keyword of their ad group matches them"}


def ms_k01_note(s: dict, base: str) -> str:
    """Review R214-2: K01's note says what this run actually lacked."""
    if "ms_terms_unknown" not in s or s.get("search_terms") is None:
        return base
    if s.get("ms_account_lists_read") is not True:
        return base + " The account's own negative keyword lists were not read this run, so a term may be blocked."
    u = s.get("ms_terms_unknown") or {}
    if not u:
        return base
    why = str(u.get("why") or "")
    reason = MS_K01_WHY.get(why) or f"the negative keyword read did not answer ({why or 'unknown'})"
    n = int(u.get("terms") or 0)
    return (base + f" {n} search term{'s' if n != 1 else ''} with {float(u.get('cost') or 0):,.2f} of spend could "
                   f"not be judged: {reason}.")


def ms_k01_lifted(s: dict):
    """Round 214: whether the rebuilt term status lifts K01's guard (True,
    "unproven" or False). The snapshot must carry the rebuild's own report
    (ms_terms_unknown, round 209); an older snapshot without it waits."""
    terms = s.get("search_terms")
    if terms is None or "ms_terms_unknown" not in s:
        return False
    camps = _camps(s)
    if not s.get("ms_terms_unknown") and not any(AR.ms_term_in_scope(t, camps) for t in terms):
        # Round 216 (round 214's open nit): no paid search term in scope, so
        # there is nothing a negative could hide and nothing to suggest; the
        # account's lists are not read then (no pairs), and are not needed.
        return True
    if s.get("ms_account_lists_read") is not True:
        # Review R214-1: the account's own negative lists apply to every
        # campaign; until they are read, a NONE term may be blocked.
        return False
    unknown = s.get("ms_terms_unknown")
    if not unknown:
        return True
    # Review R214-3: the same scope the unknown count uses.
    total = sum(float(t.get("cost") or 0) for t in terms if AR.ms_term_in_scope(t, camps))
    lost = float((unknown or {}).get("cost") or 0)
    if total <= 0:
        return "unproven" if not lost else False
    return "unproven" if lost / total <= MS_K01_UNKNOWN_SHARE else False


MS_SEARCH_ONLY = ("B03",)
# Round 193: checks whose "does not apply" rests on settings the live read can leave unknown.
MS_NA_UNPROVEN = ("G02", "G03")
# Round 193 review: when the campaign read did not answer, an ad group that
# sets no adjustment is unknown for that reason, not Microsoft's default.
MS_G02_CAMPAIGN_UNREAD = ("A search campaign's own audience ads bid adjustment was not read this run, so whether its "
                          "ad groups show audience ads is unknown; the line under Not read this run says why. This "
                          "is not a pass.")


def ms_guard(check: dict, got: dict, s: dict | None = None) -> dict:
    """A Microsoft result under MS_GUARD (round 178)."""
    field = MS_NEEDS_FIELD.get(check["id"])
    if field:
        key, note = field
        # Round 189: the loss to ad rank is a search figure (Microsoft has
        # none for Shopping), so B03 waits only on spending search campaigns.
        pool = _search(s or {}) if check["id"] in MS_SEARCH_ONLY else _camps(s or {}).values()
        if any((c.get("cost") or 0) > 0 and c.get(key) in (None, "") for c in pool):
            return {"status": "data_needed", "entities": [], "note": note}
    rule = MS_GUARD.get(check["id"])
    lifted = ms_goal_lifted(check["id"], s or {})
    if rule and lifted == "unproven":
        # Round 186 review: a shared account's catalog can miss a goal, so an
        # alert stands but a pass is not proof.
        rule = ("unproven", MS_UNPROVEN.get(check["id"], rule[1]))
        if check["id"] == "G02" and any(c.get("display") is None and not c.get("ms_audience_read")
                                        for c in _search(s or {})):
            rule = ("unproven", MS_G02_CAMPAIGN_UNREAD)
    elif rule and lifted:
        rule = None
    if rule:
        mode, note = rule
        if check["id"] == "K01":
            note = ms_k01_note(s or {}, note)
        if mode == "na":
            return na(note)
        if mode == "need":
            return {"status": "data_needed", "entities": [], "note": note}
        if got.get("status") == "pass" or (mode == "unproven" and lifted == "unproven"
                                           and check["id"] in MS_NA_UNPROVEN
                                           and got.get("status") == "not_applicable"):
            # Round 193: "no campaign has partners" is no verdict while one
            # campaign's setting is unknown.
            return {"status": "data_needed", "entities": [], "note": note}
        return got
    if check["source"] == "method" and got.get("status") == "data_needed":
        return {"status": "data_needed", "entities": [], "note": MS_METHOD_NOTE}
    return got


def evaluate(snapshot: dict, *, today: dt.date, settings: dict | None = None, profile: dict | None = None,
             client: dict | None = None, plan: dict | None = None, won: dict | None = None) -> dict:
    """Every check over one snapshot. `plan` is the saved budget plan
    (budgets.read_plan) or None when it could not be read; `won` is the CRM's
    mature won rate by campaign id, when there is one."""
    s = snapshot or {}
    camps = s.get("campaigns")
    if s.get("state") == "not_connected":
        return {"state": "not_connected", "results": [], "version": VERSION}
    if camps is None:
        return {"state": "unavailable", "results": [], "version": VERSION, "errors": s.get("errors") or {},
                "reason": s.get("reason") or "The campaign read did not answer, so there is no spend to audit against."}
    spend = round(sum(c.get("cost") or 0 for c in camps.values()), 2)
    conv = sum(c.get("conversions") or 0 for c in camps.values())
    prof = profile or {}
    x = {"today": today, "spend": spend, "account_cpa": round(spend / conv, 2) if conv else None,
         "settings": settings or {}, "protected": SP.words(((settings or {}).get("protected_words")) or []),
         "ga4_counting": s.get("ga4_counting") or {}, "ga4_scope": s.get("ga4_scope") or {},
         "profile_cpa": _f(prof.get("target_cpa")), "profile": prof, "plan": plan, "won": won or {},
         # Round 178 review: Google's currency is never Microsoft's fallback.
         "currency": (s.get("account") or {}).get("currency")
         or ("" if s.get("platform") == "msads" else str((client or {}).get("gads_currency") or "")),
         "client_currency": str((client or {}).get("gads_currency") or ""),
         "ad_geos": ", ".join(str(g).strip() for g in (prof.get("ad_geos") if isinstance(prof.get("ad_geos"), list)
                                                      else str(prof.get("ad_geos") or "").splitlines()) if str(g).strip())}
    muted = (settings or {}).get("muted") or {}
    plat = "msads" if s.get("platform") == "msads" else "gads"
    results = []
    for check in CATALOG:
        p = params_for(check, settings)
        try:
            got = check["fn"](s, p, x)
        except Exception as exc:  # noqa: BLE001 - one check failing is its own, and said
            got = {"status": "data_needed", "entities": [], "note": f"The check could not run ({type(exc).__name__})."}
        if s.get("platform") == "msads":
            got = ms_guard(check, got, s)
        entities = sorted(got.get("entities") or [],
                          key=lambda e_: (SEV_RANK.get(e_.get("severity") or check["severity"], 9), -e_.get("spend", 0)))
        n = len(entities)
        results.append({
            "id": check["id"], "cat": check["cat"], "title": text(check, "title", plat), "source": check["source"],
            "status": got["status"], "severity": _severity(check, entities) if entities else check["severity"],
            "headline": headline(check, n, plat) if got["status"] == "alert" else text(check, "title", plat),
            "count": n, "entities": entities, "entities_total": len(entities),
            "truncated": len(entities) > ENTITIES_KEPT, "note": str(got.get("note") or "")[:300],
            "params": p, "muted": muted.get(check["id"]) if check["id"] in muted else None,
            "dollars": 0.0})
    for r in results:
        if r["status"] == "alert":
            r["dollars"] = exposure([r], camps, spend)["exposed"]
            r["measurement"] = r["cat"] in MEASUREMENT_CATS
    sc = scores(results, camps, spend)
    # Display limits must not change the financial calculation.
    for r in results:
        r["entities"] = r["entities"][:ENTITIES_KEPT]
    errs = s.get("errors") or {}
    terms = x.get("_terms") or {"state": "not_run", "records": []}
    return {"terms": terms, "state": "partial" if errs else "complete", "version": VERSION, "results": results,
            "scores": sc,
            "counts": counts(results), "spend": spend, "conversions": round(conv, 2),
            "account_cpa": x["account_cpa"], "currency": x["currency"], "window": s.get("window"),
            "errors": errs, "capped": s.get("capped") or []}


def _open(r) -> bool:
    """A finding that counts: alerting and not muted. Which of its entities
    touch money is decided per entity, by severity, in exposure()."""
    return r["status"] == "alert" and not r.get("muted")


def exposure(results: list, campaigns: dict, total: float) -> dict:
    """The spend no critical or error finding in `results` touches, by the
    rule in the module docstring."""
    full, below, loose, account = set(), {}, 0.0, False
    cost = {cid: c.get("cost") or 0.0 for cid, c in (campaigns or {}).items()}
    for r in results:
        if not _open(r):
            continue
        for e_ in r.get("entities") or []:
            sev = e_.get("severity") or r["severity"]
            if sev not in ("critical", "error"):
                continue
            level, cid = e_.get("level"), e_.get("campaign_id") or ""
            if level in ("account", "action", "category"):
                account = True
            elif level == "campaign" and cid in cost:
                full.add(cid)
            elif cid in cost:
                below[cid] = max(below.get(cid, 0.0), min(e_.get("spend") or 0.0, cost[cid]))
            else:
                loose += e_.get("spend") or 0.0
    if account:
        exposed = total
    else:
        exposed = sum(cost[c] for c in full) + sum(v for c, v in below.items() if c not in full) + loose
    exposed = round(min(total, exposed), 2)
    return {"exposed": exposed, "clear": round(total - exposed, 2), "account_wide": account}


def scores(results: list, campaigns: dict, total: float) -> dict:
    """Round 142 (Codex): the money score counts observed problems only. A
    tracking or configuration finding says how far the numbers can be
    trusted, so its spend is measurement exposure, shown apart and never
    called a loss."""
    counted = [r for r in results if r["status"] in ("pass", "alert") and not r.get("muted")]
    passed = sum(1 for r in counted if r["status"] == "pass")
    money = [r for r in results if r.get("cat") not in MEASUREMENT_CATS]
    measure = [r for r in results if r.get("cat") in MEASUREMENT_CATS]
    ex = exposure(money, campaigns, total)
    mx = exposure(measure, campaigns, total)
    return {"check": {"passed": passed, "run": len(counted),
                      "pct": round(100 * passed / len(counted)) if counted else None},
            "money": {"clear": ex["clear"], "exposed": ex["exposed"], "total": round(total, 2),
                      "account_wide": ex["account_wide"],
                      "pct": round(100 * ex["clear"] / total) if total > 0 else None},
            "measurement": {"exposed": mx["exposed"], "total": round(total, 2), "account_wide": mx["account_wide"],
                            "pct": round(100 * mx["exposed"] / total) if total > 0 else None}}


def counts(results: list) -> dict:
    out = {"critical": 0, "error": 0, "recommendation": 0, "passed": 0, "not_run": 0, "not_applicable": 0,
           "muted": 0}
    for r in results:
        if r.get("muted"):
            out["muted"] += 1
        elif r["status"] == "alert":
            out[r["severity"]] += 1
        elif r["status"] == "pass":
            out["passed"] += 1
        elif r["status"] == "not_applicable":
            out["not_applicable"] += 1
        else:
            out["not_run"] += 1
    return out


def changes(previous: dict | None, current: dict) -> dict:
    """What moved since the run before: checks that alerted then and pass
    now (fixed), and checks that alert now and did not then (new)."""
    before = {r["id"]: r for r in (previous or {}).get("results") or []}
    fixed, new = [], []
    for r in current.get("results") or []:
        old = before.get(r["id"])
        if not old:
            continue
        if old.get("status") == "alert" and r["status"] == "pass":
            fixed.append({"id": r["id"], "title": r["title"], "was": old.get("headline"),
                          "dollars": old.get("dollars") or 0.0})
        elif r["status"] == "alert" and old.get("status") == "pass":
            new.append({"id": r["id"], "title": r["headline"], "severity": r["severity"]})
    return {"since": (previous or {}).get("checked_at"), "fixed": fixed, "new": new}
