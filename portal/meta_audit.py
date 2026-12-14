"""Meta audit, first slice: the pixel and events rules (Meta 4c, round 349).

Dormant until Meta 4d puts Meta's audit page in the menu. Pure code over one
snapshot read from the warehouse, never from Meta on a page request, on the
same check shape as the Google and Microsoft audits (ads_audit.C, ent, ok,
na, need, alert):

  snapshot = {"pixels": rows of dashboard._PIXEL_SQL (k "px" and "ev"),
              "custom_conversions": rows of meta_custom_conversions
                        (custom_id, name, event_type, rule_event),
              "adset_config": rows of meta_adset_config (round 343;
                        optimization_goal and promoted_event read by
                        MS02, round 354; promoted_custom_conversion_id
                        read by MS02, round 355),
              "pixels_in_use": the set of non empty promoted_pixel_id of
                        the delivering ad sets in adset_config, read by
                        MP01; Meta 4d's reader builds it with
                        pixels_in_use(adset_config rows) (round 355); None
                        when not read,
              "adset_spend": {adset_id: spend in the audit window},
              "ads_7d": rows of loop_creative.fatigue_sql (the freshest
                        meta_ads_7d row per ad, round 351),
              "ad_rankings": rows of RANKINGS_SQL (one per ad: the window's
                        spend and impressions, Meta's latest rankings,
                        round 352),
              "slices": rows of SLICES_SQL (one per campaign, kind and
                        slice over the window: placement, age and gender,
                        device, as two raw columns slice_a and slice_b;
                        spend and the default result, round 353),
              "goal_action": the client's Meta result action, the
                        primary_action meta_enrich reads (round 354),
              "errors": {read: reason} for a read that did not answer}

Counts are what Meta received over the last seven UTC days, before Meta
removes duplicates between the browser pixel and the Conversions API server,
exactly as the Pixel and events page shows them. A pixel's state follows the
page's order (Unavailable, then Counts not readable, then Silent), so the audit
and the page never disagree. A pixel this sign in may list but not read never
counts as silent or as sending nothing: the note says it was not checked.

For Meta 4d's reader: custom_conversions must be the latest pull only (the
table keeps a row per pull date), as business_dna reads it. Every name,
evidence, key and note here is raw text; the page escapes it.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re

try:
    import ads_audit as AA
    import fatigue as FT
except ImportError:  # repo layout
    from portal import ads_audit as AA
    from portal import fatigue as FT

VERSION = "meta-7"
WINDOW_DAYS = 7
META_CATEGORIES = (("pixel", "Pixel and events"), ("delivery", "Delivery and learning"), ("setup", "Setup"))
_N = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731


def _when_hours(ts, now: dt.datetime):
    """Hours since Meta's last fired time, or None when never or unreadable."""
    t = str(ts or "").strip()
    if not t:
        return None
    try:
        when = dt.datetime.strptime(t, "%Y-%m-%dT%H:%M:%S%z").astimezone(dt.timezone.utc).replace(tzinfo=None)
    except ValueError:
        try:
            when = dt.datetime.strptime(t[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return None
    return max(0.0, (now - when).total_seconds() / 3600)


def _pixels(s):
    return [r for r in (s.get("pixels") or []) if r.get("k") == "px"]


def _unreadable_counts():
    return {"status": "data_needed", "entities": [],
            "note": "This sign in may list the pixels but not read their counts. Give the ad account's business "
                    "access to the pixel to check its events."}


def _readable(s):
    return [p for p in _pixels(s) if str(p.get("stats_access")) == "ok" and str(p.get("is_unavailable")) != "yes"]


def _events(s, pid):
    """{event: {"browser": n, "server": n}} for one pixel over the window."""
    out = {}
    for e in s.get("pixels") or []:
        if e.get("k") != "ev" or str(e.get("pixel_id") or "") != pid:
            continue
        row = out.setdefault(str(e.get("event") or "(no name)"), {"browser": 0.0, "server": 0.0})
        row["server" if str(e.get("source")) == "server" else "browser"] += _N(e.get("n"))
    return out


def _name(p):
    return str(p.get("pixel_name") or "Unnamed pixel")


def _pixel_reads(s):
    """None when the pixel read answered, else the result to return."""
    if "pixels" in (s.get("errors") or {}) or s.get("pixels") is None:
        return AA.need("pixels")
    if not _pixels(s):
        return AA.na("No pixel was found on this ad account in the last pull.")
    return None


def _unread_note(s, what=""):
    n = sum(1 for p in _pixels(s) if str(p.get("stats_access")) != "ok" and str(p.get("is_unavailable")) != "yes")
    if not n:
        return ""
    return (f"{n} pixel{'s' if n != 1 else ''} could not be read with this sign in, so "
            + (f"{what} not checked." if what else f"{'their' if n != 1 else 'its'} events are not checked."))


def p01_silent(s, p, x):
    early = _pixel_reads(s)
    if early:
        return early
    now = x["now"]
    # None: which pixels the ad sets use was not read, so every silent pixel
    # stays critical (a missed alarm costs more than an extra one).
    raw_use = s.get("pixels_in_use")
    in_use = None if raw_use is None else {str(i) for i in raw_use}
    out, firing = [], False
    for px in _pixels(s):
        pid = str(px.get("pixel_id") or "")
        hours = _when_hours(px.get("last_fired_time"), now)
        # The page's order: Unavailable, then Counts not readable, then Silent.
        if str(px.get("is_unavailable")) == "yes":
            why = "Meta marks this pixel unavailable."
        elif str(px.get("stats_access")) != "ok":
            why = ""
        elif hours is None:
            why = ("It has never fired." if not str(px.get("last_fired_time") or "").strip()
                   else "Its last fired time could not be read.")
        elif hours > 24 * WINDOW_DAYS:
            why = f"It last fired {int(hours // 24)} days ago."
        else:
            why, firing = "", True
        if why:
            out.append((pid, px, why))
    ents = []
    for pid, px, why in out:
        # An old pixel left on the account while another fires is worth a
        # look, not an alarm; one the campaigns use (when known) always is.
        quiet_extra = firing and in_use is not None and pid not in in_use
        ents.append(AA.ent(pid, _name(px), "pixel", pixel_id=pid,
                           evidence=why + (" Another pixel on this ad account is firing." if quiet_extra else ""),
                           severity="recommendation" if quiet_extra else "critical"))
    return AA.alert(ents, _unread_note(s, "whether it fires is"))


def _per_event(s, p, x, test):
    early = _pixel_reads(s)
    if early:
        return early
    readable = _readable(s)
    if not readable:
        return _unreadable_counts()
    out = []
    for px in readable:
        pid = str(px.get("pixel_id") or "")
        for event, v in sorted(_events(s, pid).items()):
            why = test(v, p, event)
            if why:
                out.append(AA.ent(f"{pid}:{event}", event, "event", evidence=why, pixel_id=pid,
                                  pixel_name=_name(px)))
    return AA.alert(out, _unread_note(s))


# Page views, and the events Meta's pixel gathers by itself from the page
# (Microdata, SubscribedButtonClick), only exist in the browser, so they are
# never flagged as browser only.
BROWSER_ONLY_EXEMPT = frozenset({"PageView", "Microdata", "SubscribedButtonClick"})


def _browser_only(v, p, event=""):
    if event in BROWSER_ONLY_EXEMPT:
        return ""
    if v["browser"] >= p["min_events"] and not v["server"]:
        return f"{v['browser']:,.0f} from the browser and none from the server in the last {WINDOW_DAYS} days."
    return ""


def _apart(v, p, event=""):
    hi, lo = max(v["browser"], v["server"]), min(v["browser"], v["server"])
    if lo > 0 and hi >= p["min_events"] and lo / hi < p["share"]:
        return (f"Browser {v['browser']:,.0f}, server {v['server']:,.0f} in the last {WINDOW_DAYS} days: the smaller "
                f"is {lo / hi:.0%} of the larger.")
    return ""


def p02_browser_only(s, p, x):
    return _per_event(s, p, x, _browser_only)


def p03_apart(s, p, x):
    return _per_event(s, p, x, _apart)


def p04_custom_never(s, p, x):
    early = _pixel_reads(s)
    if early:
        return early
    if "custom_conversions" in (s.get("errors") or {}) or s.get("custom_conversions") is None:
        return AA.need("custom conversions")
    ccs = s.get("custom_conversions") or []
    if not ccs:
        return AA.na("This ad account has no custom conversions.")
    readable = _readable(s)
    if not readable:
        return _unreadable_counts()
    # When any pixel could not be read, an event missing from the readable ones
    # may well arrive on that one: those are not checked rather than alerted.
    partial = len(readable) < len(_pixels(s))
    seen = set()
    for px in readable:
        seen |= {e for e, v in _events(s, str(px.get("pixel_id") or "")).items() if v["browser"] or v["server"]}
    out, unread, unsure = [], 0, 0
    for cc in ccs:
        ev = cc.get("rule_event")
        if ev is None or not str(ev).strip():
            unread += 1  # the rule was not read, or names no event: nothing to check against
            continue
        if str(ev).strip() not in seen and partial:
            unsure += 1
        elif str(ev).strip() not in seen:
            out.append(AA.ent(str(cc.get("custom_id") or ""), str(cc.get("name") or "Unnamed custom conversion"),
                              "custom_conversion", evidence=f"It counts {str(ev).strip()}, which no pixel on this ad "
                              f"account received in the last {WINDOW_DAYS} days.", rule_event=str(ev).strip()))
    note = " ".join(n for n in (
        _unread_note(s),
        f"{unsure} custom conversion{'s' if unsure != 1 else ''} whose event may arrive on a pixel this "
        f"sign in cannot read or Meta marks unavailable "
        f"{'were' if unsure != 1 else 'was'} not checked." if unsure else "",
        f"{unread} custom conversion{'s' if unread != 1 else ''} whose rule is not one event "
        f"{'were' if unread != 1 else 'was'} not checked." if unread else "") if n)
    return AA.alert(out, note)


# Ad sets that can deliver: ACTIVE, and WITH_ISSUES (still delivering while
# Meta flags a problem). IN_PROCESS is a brief state after an edit, which
# restarts learning anyway.
DELIVERING = frozenset({"ACTIVE", "WITH_ISSUES"})
STALE_DAYS = 2


def pixels_in_use(adset_config_rows) -> set:
    """Round 355: the pixels the delivering ad sets optimize for, the
    snapshot's "pixels_in_use" for MP01: every non empty promoted_pixel_id
    (as stripped text) of an ad set whose effective_status is in
    DELIVERING. Rows that are not dicts are skipped."""
    out = set()
    for r in adset_config_rows if isinstance(adset_config_rows, (list, tuple)) else []:
        if not isinstance(r, dict) or str(r.get("effective_status") or "").strip().upper() not in DELIVERING:
            continue
        pid = r.get("promoted_pixel_id")
        pid = str(pid).strip() if isinstance(pid, (str, int)) and not isinstance(pid, bool) else ""
        if pid:
            out.add(pid)
    return out


def _delivering_settings(s, x, stale_tail):
    """(rows, early): the ad sets that can deliver from meta_adset_config,
    or early, the result to return when the read did not answer, no ad set
    can deliver, or the settings are older than STALE_DAYS (ML01, MS01)."""
    if "adset_config" in (s.get("errors") or {}) or s.get("adset_config") is None:
        return [], AA.need("ad set settings")
    rows = [r for r in s.get("adset_config") or []
            if isinstance(r, dict) and str(r.get("effective_status") or "").upper() in DELIVERING]
    if not rows:
        return [], AA.na("No active ad set in the last pull.")
    newest = max((str(r.get("read_at") or "")[:19] for r in rows), default="")
    now = x["now"].astimezone(dt.timezone.utc).replace(tzinfo=None) if x["now"].tzinfo else x["now"]
    try:
        # The pipeline writes "YYYY-MM-DD HH:MM:SS" (UTC); a T is read the same.
        age = (now - dt.datetime.strptime(newest.replace("T", " "), "%Y-%m-%d %H:%M:%S")).total_seconds() / 86400
    except ValueError:
        age = None
    if age is not None and age > STALE_DAYS:
        return [], {"status": "data_needed", "entities": [],
                    "note": f"The ad set settings were last read {newest[:10]}, so {stale_tail}"}
    return rows, None


def l01_learning_limited(s, p, x):
    """Round 350: ad sets that can deliver and Meta reports as learning
    limited (its learning stage status FAIL), from meta_adset_config (round
    343). With spend known, only ad sets that spent in the window are judged."""
    rows, early = _delivering_settings(s, x, "learning is not judged on them.")
    if early:
        return early
    known = [r for r in rows if str(r.get("learning_status") or "").strip()]
    if not known:
        # The settings read fell back to plain fields: no learning stage came.
        return AA.need("ad set learning stage")
    spend = s.get("adset_spend")
    out, idle = [], 0
    for r in known:
        if str(r.get("learning_status")).upper() != "FAIL":
            continue
        aid = str(r.get("adset_id") or "")
        if spend is not None and _N(spend.get(aid)) <= 0:
            idle += 1  # on, but spent nothing in the window: nothing to tell the client
            continue
        n = _N(r.get("learning_conversions"))
        out.append(AA.ent(aid, str(r.get("adset_name") or "Unnamed ad set"), "adset",
                          campaign_id=str(r.get("campaign_id") or ""),
                          spend=_N(spend.get(aid)) if spend is not None else 0.0,
                          evidence=f"Meta says learning limited; it has counted {n:,.0f} optimization events "
                                   f"toward learning."))
    unknown = len(rows) - len(known)
    note = " ".join(n_ for n_ in (
        f"{unknown} active ad set{'s' if unknown != 1 else ''} had no learning stage in the last pull."
        if unknown else "",
        f"{idle} learning limited ad set{'s' if idle != 1 else ''} spent nothing in this window and "
        f"{'are' if idle != 1 else 'is'} left out." if idle else "") if n_)
    return AA.alert(out, note)


# Round 351 (Meta 4c, third slice): fatigue and frequency against the goal,
# from meta_ads_7d (Meta's own deduplicated seven day frequency per ad, which
# daily rows cannot give) judged by fatigue.evaluate, the same policy as the
# Creative review cards, so the audit and the page never disagree.
AWARENESS_GOALS = frozenset({"REACH", "AD_RECALL_LIFT", "IMPRESSIONS"})


def _num(v):
    """A warehouse number, or None when it is missing or unreadable."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _ads_7d(s):
    """(rows, early): early is the result to return when the read is missing.
    One row per ad (the freshest period), whatever the reader hands over."""
    if "ads_7d" in (s.get("errors") or {}) or s.get("ads_7d") is None:
        return [], AA.need("seven day ad frequency")
    best = {}
    for i, r in enumerate(s.get("ads_7d") or []):
        k = str(r.get("ad_id") or "") or f"#{i}"  # a row with no id stays its own
        if k not in best or str(r.get("f7_until") or "") > str(best[k].get("f7_until") or ""):
            best[k] = r
    rows = list(best.values())
    if not rows:
        return [], AA.na("No ad delivered in the last seven complete days.")
    return rows, None


def _judged(rows, x):
    """Every ad's fatigue.evaluate policy, sorted three ways: judged (the
    policy could decide), current without a baseline (a current, completed
    read but no positive days 8 to 30, as for an ad under eight days old:
    its frequency is still good), and not usable (expired, unconfirmed or
    incomplete), which is never a pass and never an alert."""
    now = x["now"]
    now = now.astimezone(dt.timezone.utc) if now.tzinfo else now.replace(tzinfo=dt.timezone.utc)
    good, nobase, bad = [], [], 0
    for r in rows:
        pol = FT.evaluate(r, now=now)
        if pol["state"] != "unavailable":
            good.append((r, pol))
        elif (pol.get("age") is not None and pol.get("completed") and not pol.get("expired")
              and pol.get("frequency") is not None):
            nobase.append((r, pol))
        else:
            bad += 1
    note = (f"{bad} ad{'s' if bad != 1 else ''} had no current completed seven day read, so "
            f"{'they were' if bad != 1 else 'it was'} not checked." if bad else "")
    return good, nobase, note


def _ad_ent(r, evidence):
    raw = r.get("spend_7") if r.get("spend_7") not in (None, "") else r.get("spend")
    return AA.ent(str(r.get("ad_id") or ""), str(r.get("ad_name") or "Unnamed ad"), "ad",
                  campaign_id=str(r.get("campaign_id") or ""), spend=max(0.0, _num(raw) or 0.0),
                  adset_id=str(r.get("adset_id") or ""), evidence=evidence)


def _join(*parts):
    return " ".join(n_ for n_ in parts if n_)


def l02_fatigue(s, p, x):
    """Ads whose seven day frequency is over 2.5 and whose link CTR is more
    than 15% under the ad's own days 8 to 30 (fatigue.evaluate's refresh
    signal, the Creative review cards' own policy, so the two never
    disagree). A read that cannot be used is never a pass."""
    rows, early = _ads_7d(s)
    if early:
        return early
    good, nobase, note = _judged(rows, x)
    nb = len(nobase)
    note = _join(note, f"{nb} ad{'s' if nb != 1 else ''} had no days 8 to 30 baseline yet, so "
                       f"{'they were' if nb != 1 else 'it was'} not checked." if nb else "")
    if not good:
        return {"status": "data_needed", "entities": [], "note": note}
    out = []
    for r, pol in good:
        if pol["state"] != "refresh signal":
            continue
        out.append(_ad_ent(r, f"Seven day frequency {pol['frequency']:.2f}; link CTR {pol['ctr'] * 100:.2f}% "
                              f"against its own {pol['baseline_ctr'] * 100:.2f}% on days 8 to 30."))
    return AA.alert(out, note)


def _goals(s, x):
    """({ad set id: optimization goal}, why): why says the goals could not
    be used (the settings read did not answer, or is older than ML01 trusts)."""
    if "adset_config" in (s.get("errors") or {}) or s.get("adset_config") is None:
        return {}, "The ad set settings read did not answer"
    rows = s.get("adset_config") or []
    newest = max((str(r.get("read_at") or "")[:19] for r in rows), default="")
    try:
        now = x["now"].astimezone(dt.timezone.utc).replace(tzinfo=None) if x["now"].tzinfo else x["now"]
        age = (now - dt.datetime.strptime(newest.replace("T", " "),
                                                                    "%Y-%m-%d %H:%M:%S")).total_seconds() / 86400
    except ValueError:
        age = None
    if age is not None and age > STALE_DAYS:
        return {}, f"The ad set settings were last read {newest[:10]}"
    return {str(c.get("adset_id") or ""): str(c.get("optimization_goal") or "").strip().upper() for c in rows}, ""


def l03_frequency(s, p, x):
    """Ads whose seven day frequency is over the ceiling for their ad set's
    optimization goal: awareness goals (reach, ad recall, impressions) pay to
    find new people, so their ceiling is lower (never above the general one).
    Ads under 1,000 impressions are left out, as in fatigue.evaluate. With
    the goal unknown, an ad over the general ceiling alerts; one that is only
    over the awareness ceiling is not checked, never passed."""
    rows, early = _ads_7d(s)
    if early:
        return early
    good, nobase, note = _judged(rows, x)
    if not good and not nobase:
        return {"status": "data_needed", "entities": [], "note": note}
    goals, why = _goals(s, x)
    ceiling = p["ceiling"]
    aware_ceiling = min(p["awareness_ceiling"], ceiling)
    out, unknown, unchecked = [], 0, 0
    for r, pol in good + nobase:
        freq = pol.get("frequency")
        if freq is None or (_num(r.get("impr_7")) or 0.0) < 1000:
            continue
        goal = goals.get(str(r.get("adset_id") or ""), "")
        if not goal:
            unknown += 1
            if aware_ceiling < freq <= ceiling:
                unchecked += 1
        aware = goal in AWARENESS_GOALS
        limit = aware_ceiling if aware else ceiling
        if freq <= limit:
            continue
        kind = "an awareness goal" if aware else ("its goal" if goal else "an unknown goal")
        out.append(_ad_ent(r, f"Seven day frequency {freq:.2f}, over {limit:g} for {kind}"
                              + (f" ({goal.replace('_', ' ').lower()})." if goal else ".")))
    if unknown:
        head = (f"{why}, so " if why else "")
        note = _join(note, f"{head}{unknown} ad{'s' if unknown != 1 else ''} had no ad set goal and "
                           f"{'were' if unknown != 1 else 'was'} judged against the general ceiling"
                           + (f"; {unchecked} of them could be over an awareness ceiling and "
                              f"{'were' if unchecked != 1 else 'was'} not checked." if unchecked else "."))
    if not out and unchecked:
        return {"status": "data_needed", "entities": [], "note": note}
    return AA.alert(out, note)


# Round 352 (Meta 4c, fourth slice): Meta's three ad rankings, and one
# attribution setting across ad sets.

# For Meta 4d's reader (not run anywhere yet): one row per ad over the audit
# window, its spend and impressions summed, each ranking the latest one Meta
# reported that is neither empty nor UNKNOWN, and the ad's latest name,
# campaign and ad set. Two rows on the same date: the costlier, then the one
# with more impressions, then the value itself, so the pick never wanders.
RANKINGS_SQL = """
SELECT
  ad_id,
  ARRAY_AGG(NULLIF(TRIM(ad_name), '') IGNORE NULLS
            ORDER BY date DESC, spend DESC, impressions DESC, ad_name LIMIT 1)[SAFE_OFFSET(0)] AS ad_name,
  ARRAY_AGG(NULLIF(TRIM(campaign_id), '') IGNORE NULLS
            ORDER BY date DESC, spend DESC, impressions DESC, campaign_id LIMIT 1)[SAFE_OFFSET(0)] AS campaign_id,
  ARRAY_AGG(NULLIF(TRIM(adset_id), '') IGNORE NULLS
            ORDER BY date DESC, spend DESC, impressions DESC, adset_id LIMIT 1)[SAFE_OFFSET(0)] AS adset_id,
  SUM(IFNULL(spend, 0)) AS spend,
  SUM(IFNULL(impressions, 0)) AS impressions,
  ARRAY_AGG(NULLIF(NULLIF(UPPER(TRIM(quality_ranking)), ''), 'UNKNOWN') IGNORE NULLS
            ORDER BY date DESC, spend DESC, impressions DESC, quality_ranking LIMIT 1)[SAFE_OFFSET(0)]
    AS quality_ranking,
  ARRAY_AGG(NULLIF(NULLIF(UPPER(TRIM(engagement_rate_ranking)), ''), 'UNKNOWN') IGNORE NULLS
            ORDER BY date DESC, spend DESC, impressions DESC, engagement_rate_ranking LIMIT 1)[SAFE_OFFSET(0)]
    AS engagement_rate_ranking,
  ARRAY_AGG(NULLIF(NULLIF(UPPER(TRIM(conversion_rate_ranking)), ''), 'UNKNOWN') IGNORE NULLS
            ORDER BY date DESC, spend DESC, impressions DESC, conversion_rate_ranking LIMIT 1)[SAFE_OFFSET(0)]
    AS conversion_rate_ranking
FROM `{p}.meta_ads`
WHERE client_slug = @slug AND date BETWEEN @start AND @end AND ad_id IS NOT NULL AND ad_id != ''
GROUP BY ad_id
"""

RANKINGS = (("quality_ranking", "Quality ranking"), ("engagement_rate_ranking", "Engagement rate ranking"),
            ("conversion_rate_ranking", "Conversion rate ranking"))
_BELOW = "BELOW_AVERAGE"
_RANKED = frozenset({"ABOVE_AVERAGE", "AVERAGE"})


def _ranking(v):
    """Meta's ranking as text, upper case; anything unreadable is empty."""
    return v.strip().upper() if isinstance(v, str) else ""


def _below_words(v):
    """(words, worst): words for a below average ranking, and whether it is
    the bottom 10% of ads."""
    tail = v[len(_BELOW):].strip("_")
    if tail.isdigit():
        return f"bottom {int(tail)}% of ads", int(tail) <= 10
    return "below average", False


def _one_per_ad(rows):
    """One row per ad id (the one with the most impressions, then the most
    spend); rows that are not dicts are skipped, a row with no id stays its
    own."""
    best = {}
    for i, r in enumerate(rows):
        if not isinstance(r, dict):
            continue
        k = str(r.get("ad_id") or "") or f"#{i}"
        rank = ((_num(r.get("impressions")) or 0.0), (_num(r.get("spend")) or 0.0))
        if k not in best or rank > best[k][0]:
            best[k] = (rank, r)
    return [r for _, r in best.values()]


def l04_rankings(s, p, x):
    """Ads Meta ranks below average on quality, engagement rate or
    conversion rate, among those that spent and had the impressions Meta
    needs to rank an ad (500). Any bottom 10% ranking is an error. Ads Meta
    has not ranked yet are counted in the note, and never a pass."""
    if ("ad_rankings" in (s.get("errors") or {}) or s.get("ad_rankings") is None
            or not isinstance(s.get("ad_rankings"), (list, tuple))):
        return AA.need("ad rankings")
    rows = _one_per_ad(s.get("ad_rankings") or [])
    if not rows:
        return AA.na("No ad delivered in this window.")
    judged = [r for r in rows if (_num(r.get("spend")) or 0.0) > 0
              and (_num(r.get("impressions")) or 0.0) >= p["min_impressions"]]
    if not judged:
        return AA.na("No ad had the impressions Meta needs to rank it in this window.")
    out, unranked = [], 0
    for r in judged:
        vals = [(label, _ranking(r.get(k))) for k, label in RANKINGS]
        if not any(v in _RANKED or v.startswith(_BELOW) for _, v in vals):
            unranked += 1
            continue
        said, worst = [], False
        for label, v in vals:
            if v.startswith(_BELOW):
                words, bottom = _below_words(v)
                said.append(f"{label}: {words}.")
                worst = worst or bottom
        if not said:
            continue
        e = _ad_ent(r, " ".join(said))
        if worst:
            e["severity"] = "error"
        out.append(e)
    note = (f"{unranked} ad{'s' if unranked != 1 else ''} had no ranking from Meta yet." if unranked else "")
    if unranked == len(judged):
        return {"status": "data_needed", "entities": [], "note": note}
    return AA.alert(out, note)


# Meta's attribution event types, in the order they are said.
ATTRIBUTION_WORDS = (("CLICK_THROUGH", "click"), ("ENGAGED_VIDEO_VIEW", "engaged view"), ("VIEW_THROUGH", "view"))
_ATTR_ORDER = {k: i for i, (k, _) in enumerate(ATTRIBUTION_WORDS)}


def _attribution(v):
    """The setting as (event, days) pairs in the said order, or () when
    empty. "CLICK_THROUGH:7,VIEW_THROUGH:1" and the same in another order
    are one setting."""
    pairs = set()
    for part in (v if isinstance(v, str) else "").split(","):
        ev, _, days = part.partition(":")
        ev, n = ev.strip().upper(), _num(days.strip())
        if ev:
            # 0 or unreadable days are said without a number.
            pairs.add((ev, f"{n:.0f}" if n is not None and n >= 1 and n == int(n) else ""))
    return tuple(sorted(pairs, key=lambda e: (_ATTR_ORDER.get(e[0], len(_ATTR_ORDER)), e[0], e[1])))


def _attribution_words(setting):
    said = dict(ATTRIBUTION_WORDS)
    return " and ".join((f"{d} day " if d else "") + said.get(ev, ev.lower().replace("_", " "))
                        for ev, d in setting)


def s01_attribution(s, p, x):
    """Ad sets that can deliver whose attribution setting differs from the
    main one: the one with the largest share of spend (spend unknown: the
    most ad sets; a tie goes to the first setting text). "Most" is said only
    over half.
    With spend known, only ad sets that spent in the window are compared."""
    rows, early = _delivering_settings(s, x, "attribution is not compared on them.")
    if early:
        return early
    seen, kept = set(), []
    for i, r in enumerate(rows):  # one row per ad set, the first seen; no id stays its own
        k = str(r.get("adset_id") or "") or f"#{i}"
        if k not in seen:
            seen.add(k)
            kept.append(r)
    rows = kept
    raw = s.get("adset_spend")
    spend = {str(k): v for k, v in raw.items()} if isinstance(raw, dict) else None
    if spend is not None:
        rows = [r for r in rows if (_num(spend.get(str(r.get("adset_id") or ""))) or 0.0) > 0]
        if not rows:
            return AA.na("No active ad set spent in this window.")
    known = [(r, _attribution(r.get("attribution"))) for r in rows]
    empty = sum(1 for _, a in known if not a)
    known = [(r, a) for r, a in known if a]
    note = (f"{empty} active ad set{'s' if empty != 1 else ''} had no attribution setting in the last pull."
            if empty else "")
    if not known:
        return {"status": "data_needed", "entities": [], "note": note}
    weight = {}
    for r, a in known:
        w = (_num(spend.get(str(r.get("adset_id") or ""))) or 0.0) if spend is not None else 1.0
        weight[a] = weight.get(a, 0.0) + w
    if len(weight) < 2:
        return AA.ok(note)
    order = sorted(weight, key=lambda a: (-weight[a], ",".join(f"{e}:{d}" for e, d in a)))
    main = order[0]
    said = _attribution_words(main)
    if weight[main] * 2 > sum(weight.values()):
        whose = (f"most of this account's spend uses {said}" if spend is not None
                 else f"most of this account's ad sets use {said}")
    elif weight[main] > weight[order[1]]:
        whose = (f"the largest share of this account's spend uses {said}" if spend is not None
                 else f"more ad sets use {said} than any other setting")
    else:
        whose = (f"as much of this account's spend uses {said} as any other setting" if spend is not None
                 else f"as many ad sets use {said} as any other setting")
    out = []
    for r, a in known:
        if a == main:
            continue
        aid = str(r.get("adset_id") or "")
        out.append(AA.ent(aid, str(r.get("adset_name") or "Unnamed ad set"), "adset",
                          campaign_id=str(r.get("campaign_id") or ""),
                          spend=(_num(spend.get(aid)) or 0.0) if spend is not None else 0.0,
                          evidence=f"Uses {_attribution_words(a)}; {whose}."))
    return AA.alert(out, note)


# Round 353 (Meta 4c, fifth slice): a placement or audience slice that costs
# far more per result than its campaign.

# For Meta 4d's reader (not run anywhere yet): one row per campaign, kind and
# slice over the audit window, from the three breakdown tables, with the
# slice's two raw columns (slice_label turns them into plain words); results
# are the client's default result (primary_conversions).
SLICES_SQL = """
SELECT 'placement' AS kind, campaign_id, ANY_VALUE(campaign_name) AS campaign_name,
  CAST(publisher_platform AS STRING) AS slice_a, CAST(platform_position AS STRING) AS slice_b,
  SUM(spend) AS spend, SUM(primary_conversions) AS results
FROM `{p}.meta_placements`
WHERE client_slug = @slug AND date BETWEEN @start AND @end
GROUP BY campaign_id, publisher_platform, platform_position
UNION ALL
SELECT 'age_gender' AS kind, campaign_id, ANY_VALUE(campaign_name) AS campaign_name,
  CAST(gender AS STRING) AS slice_a, CAST(age AS STRING) AS slice_b,
  SUM(spend) AS spend, SUM(primary_conversions) AS results
FROM `{p}.meta_age_gender`
WHERE client_slug = @slug AND date BETWEEN @start AND @end
GROUP BY campaign_id, gender, age
UNION ALL
SELECT 'device' AS kind, campaign_id, ANY_VALUE(campaign_name) AS campaign_name,
  CAST(impression_device AS STRING) AS slice_a, CAST(NULL AS STRING) AS slice_b,
  SUM(spend) AS spend, SUM(primary_conversions) AS results
FROM `{p}.meta_devices`
WHERE client_slug = @slug AND date BETWEEN @start AND @end
GROUP BY campaign_id, impression_device
"""

SLICE_KINDS = ("placement", "age_gender", "device")
PLATFORM_WORDS = {"facebook": "Facebook", "instagram": "Instagram", "audience_network": "Audience Network",
                  "messenger": "Messenger", "threads": "Threads"}
# A position's leading platform word, dropped: instagram_stories is stories.
_POSITION_PREFIXES = ("audience_network_", "facebook_", "instagram_", "messenger_", "threads_", "an_")
GENDER_WORDS = {"female": "Women", "male": "Men", "unknown": "Unknown gender"}
DEVICE_WORDS = {"iphone": "iPhone", "ipad": "iPad", "android_smartphone": "Android phone",
                "android_tablet": "Android tablet", "desktop": "Desktop", "ipod": "iPod", "other": "Other device",
                "unknown": "Unknown device"}


def _raw(v):
    return v.strip() if isinstance(v, str) else ""


def _spaced(v):
    """Underscores and hyphens as spaces, one space between words."""
    return " ".join(v.replace("_", " ").replace("-", " ").split())


def _first_up(v):
    return v[:1].upper() + v[1:]


def _age_words(v):
    low = v.lower()
    if low == "unknown":
        return "of unknown age"
    m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", v)
    if m:
        return f"{m.group(1)} to {m.group(2)}"
    m = re.fullmatch(r"(\d+)\s*\+", v)
    if m:
        return f"{m.group(1)} and over"
    return _spaced(re.sub(r"(\d)\s*-\s*(\d)", r"\1 to \2", low))


def slice_label(kind, a, b, given=""):
    """A slice in plain words from its two raw columns ("Instagram, stories",
    "Women 18 to 24", "iPhone"); an already made label is kept when the raw
    columns are empty; nothing at all is "Unknown"."""
    a, b = _raw(a), _raw(b)
    if not a and not b:
        return _raw(given) or "Unknown"
    if kind == "placement":
        pa = a.lower()
        plat = PLATFORM_WORDS.get(pa) or _first_up(_spaced(pa))
        pos = b.lower()
        for pre in ((pa + "_",) if pa else ()) + _POSITION_PREFIXES:
            if pos.startswith(pre) and len(pos) > len(pre):
                pos = pos[len(pre):]
                break
        pos = _spaced(pos)
        if not plat:
            return _first_up(pos)
        return f"{plat}, {pos}" if pos else plat
    if kind == "age_gender":
        g = GENDER_WORDS.get(a.lower()) or _first_up(_spaced(a.lower()))
        age = _age_words(b) if b else ""
        if not g:
            return "Unknown age" if age == "of unknown age" else _first_up(age)
        return f"{g} {age}" if age else g
    d = DEVICE_WORDS.get(a.lower()) or _first_up(_spaced(a.lower()))
    return d or _first_up(_spaced(b.lower()))


def _reading(v):
    """(amount, readable): a spend or result count. None, text, bools, NaN,
    inf and negatives are unreadable and read as 0."""
    if isinstance(v, bool):
        return 0.0, False
    n = _num(v)
    if n is None or n < 0:
        return 0.0, False
    return n, True


def _at_least(a, b):
    """a >= b, forgiving the last bits of float arithmetic (0.1 * 7.0)."""
    return a >= b - 1e-9 * max(abs(b), 1.0)


def _money(v):
    return f"{v:,.2f}"


def _count_words(v):
    return f"{int(v):,}" if v == int(v) else f"{v:g}"


def _slice_key(cid, kind, label):
    return f"{cid[:100]}|{kind}|{hashlib.sha256(label.encode('utf-8')).hexdigest()[:16]}"


def _finite(v):
    return v == v and v not in (float("inf"), float("-inf"))


def _plural(n, one, many):
    return f"{n} {one if n == 1 else many}"


def l05_slices(s, p, x):
    """Placements, age and gender groups and devices whose cost per result
    is far above their campaign's. Each kind splits a campaign's spend on
    its own, so each (campaign, kind) is judged apart: its cost per result is
    its spend over its results across that kind's rows, and only one with
    min_results and a spend total above 0 is compared. A split where a row
    with results has unreadable spend is not compared. A slice alerts with
    at least min_share of that spend and a cost per result (or, with no
    results, its spend) at least multiple times the campaign's."""
    raw = s.get("slices")
    if "slices" in (s.get("errors") or {}) or raw is None or not isinstance(raw, (list, tuple)):
        return AA.need("placement and audience splits")
    names, sums, bad = {}, {}, set()
    for r in raw:
        if not isinstance(r, dict):
            continue
        kind = str(r.get("kind") or "").strip().lower()
        if kind not in SLICE_KINDS:
            continue
        cid = str(r.get("campaign_id") or "").strip()  # empty ids stay together, as their own campaign
        label = slice_label(kind, r.get("slice_a"), r.get("slice_b"), r.get("slice"))
        name = str(r.get("campaign_name") or "").strip()
        if name and not names.get(cid):
            names[cid] = name
        spend, spend_ok = _reading(r.get("spend"))
        res, _ = _reading(r.get("results"))
        if not spend_ok and res > 0:
            bad.add((cid, kind))
        got = sums.setdefault((cid, kind), {}).setdefault(label, [0.0, 0.0])
        got[0] += spend
        got[1] += res
    if not sums:
        return AA.na("No placement or audience split in this window.")
    floor, share, multiple = p["min_results"], p["min_share"], p["multiple"]
    out, compared, few, unusable = [], set(), set(), 0
    for (cid, kind), slices in sums.items():
        if (cid, kind) in bad:
            continue
        total = sum(v[0] for v in slices.values())
        results = sum(v[1] for v in slices.values())
        if not _finite(total) or not _finite(results):
            unusable += 1
            continue
        if results < floor:
            few.add(cid)
            continue
        if total <= 0:
            unusable += 1
            continue
        compared.add(cid)
        cpr = total / results
        for label, (spend, res) in slices.items():
            if spend <= 0 or not _at_least(spend, share * total):
                continue
            if res <= 0:
                if not _at_least(spend, multiple * cpr):
                    continue
                why = f"No results on {_money(spend)} spend; the campaign pays {_money(cpr)} per result."
            else:
                if not _at_least(spend / res, multiple * cpr):
                    continue
                why = (f"{_money(spend / res)} per result against {_money(cpr)} for the campaign, "
                       f"on {_money(spend)} spend.")
            out.append(AA.ent(_slice_key(cid, kind, label), f"{names.get(cid) or 'Unnamed campaign'}: {label}",
                              "slice", campaign_id=cid, spend=spend, evidence=why, kind=kind))
    left = len(few - compared)
    note = _join(
        f"{_plural(len(bad), 'campaign split had', 'campaign splits had')} unreadable spend and "
        f"{'was' if len(bad) == 1 else 'were'} not compared." if bad else "",
        f"{_plural(unusable, 'campaign split had', 'campaign splits had')} no usable spend total and "
        f"{'was' if unusable == 1 else 'were'} not compared." if unusable else "",
        f"{_plural(left, 'campaign', 'campaigns')} had fewer than {_count_words(floor)} results and "
        f"{'was' if left == 1 else 'were'} not compared." if left else "",
        "Results are the client's default result.")
    if not compared:
        if bad:
            return {"status": "data_needed", "entities": [], "note": note}
        if unusable:
            return AA.na("No campaign had spend and enough results in this window to compare its slices.")
        return AA.na("No campaign had enough results in this window to compare its slices.")
    out.sort(key=lambda e_: (-e_["spend"], e_["key"]))
    return AA.alert(out, note)


# Round 354 (Meta 4c, last slice): an ad set optimizing for another event
# than the one the client counts as a result.

# The client's result action (the primary_action meta_enrich reads), its
# leading source word and one trailing scope word dropped, to the
# custom_event_type an ad set promotes.
_GOAL_PREFIXES = ("offsite_conversion.fb_pixel_", "omni_", "onsite_web_", "onsite_conversion.")
_GOAL_SUFFIXES = ("_total", "_website", "_mobile_app", "_offline")
_CUSTOM_PREFIX = "offsite_conversion.custom."
GOAL_EVENTS = {
    "purchase": "PURCHASE", "lead": "LEAD", "lead_grouped": "LEAD",
    "complete_registration": "COMPLETE_REGISTRATION", "add_to_cart": "ADD_TO_CART",
    "initiate_checkout": "INITIATED_CHECKOUT", "initiated_checkout": "INITIATED_CHECKOUT",
    "add_payment_info": "ADD_PAYMENT_INFO", "add_to_wishlist": "ADD_TO_WISHLIST", "contact": "CONTACT",
    "schedule": "SCHEDULE", "submit_application": "SUBMIT_APPLICATION", "start_trial": "START_TRIAL",
    "subscribe": "SUBSCRIBE", "search": "SEARCH", "view_content": "CONTENT_VIEW",
    "find_location": "FIND_LOCATION", "donate": "DONATE", "customize_product": "CUSTOMIZE_PRODUCT"}
# Ad sets optimizing for these are compared by their promoted event.
CONVERSION_GOALS = frozenset({"OFFSITE_CONVERSIONS", "VALUE"})
# Instant form goals: compared only against a lead result.
LEAD_FORM_GOALS = frozenset({"LEAD_GENERATION", "QUALITY_LEAD"})
# Which lead ad sets a lead result matches: "any" (Meta's total of all
# leads: forms and website), "form" (instant forms) or "website" (the pixel,
# or a custom conversion counting LEAD).
_LEAD_KIND_BY_PREFIX = {"": "any", "omni_": "any", "onsite_conversion.": "form",
                        "offsite_conversion.fb_pixel_": "website", "onsite_web_": "website"}


def _goal_parts(action):
    """(prefix, base): the action trimmed and lower case, its first matching
    source prefix and one trailing scope suffix dropped."""
    a = action.strip().lower() if isinstance(action, str) else ""
    pre = next((p_ for p_ in _GOAL_PREFIXES if a.startswith(p_)), "")
    a = a[len(pre):]
    for suf in _GOAL_SUFFIXES:
        if a.endswith(suf):
            a = a[:-len(suf)]
            break
    return pre, a


def goal_event(action):
    """The custom_event_type a result action corresponds to, or "" when the
    action is not a conversion event Meta optimizes for. Custom conversion
    actions are read by _result_event, not here."""
    return GOAL_EVENTS.get(_goal_parts(action)[1], "")


def lead_kind(action):
    """"any", "form" or "website" for a lead result action, else ""."""
    pre, base = _goal_parts(action)
    if GOAL_EVENTS.get(base) != "LEAD":
        return ""
    if base == "lead_grouped" and not pre:
        return "form"  # Meta's grouped leads are instant form leads
    return _LEAD_KIND_BY_PREFIX.get(pre, "any")


def _event_words(v):
    return _spaced(v.lower())


_LEAD_WORDS = {"any": "lead", "form": "form leads", "website": "website leads"}


def _result_event(s):
    """(expected type, lead kind, how the client's result is said, custom, early)."""
    goal = s.get("goal_action")
    goal = goal.strip() if isinstance(goal, str) else ""
    if not goal:
        return "", "", "", False, {"status": "data_needed", "entities": [],
                                   "note": "The client's result event is not set, so the ad sets' optimization "
                                           "events are not checked."}
    if goal.lower().startswith(_CUSTOM_PREFIX):
        cid = goal[len(_CUSTOM_PREFIX):].strip()
        ccs = s.get("custom_conversions")
        unread = ("custom_conversions" in (s.get("errors") or {}) or not isinstance(ccs, (list, tuple)))
        found = None
        for cc in ([] if unread else ccs):
            if isinstance(cc, dict) and cid and str(cc.get("custom_id") or "").strip() == cid:
                ev = cc.get("event_type")
                if isinstance(ev, str) and ev.strip():
                    found = cc
                    break
        if found is None:
            return "", "", "", True, {"status": "data_needed", "entities": [],
                                      "note": "The client's result is a custom conversion this pull could not "
                                              "read, so the ad sets' optimization events are not checked."}
        want = found["event_type"].strip().upper()
        name = str(found.get("name") or "").strip()
        said = (f"the custom conversion {name}" if name else "an unnamed custom conversion")
        return want, "website" if want == "LEAD" else "", f"{said} ({_event_words(want)})", True, None
    want = goal_event(goal)
    if not want:
        return "", "", "", False, AA.na("The client's result is not an event this check can compare, so "
                                        "optimization events are not compared.")
    kind = lead_kind(goal)
    return want, kind, _LEAD_WORDS[kind] if kind else _event_words(want), False, None


def _read_key(r):
    return str(r.get("read_at") or "")[:19].replace("T", " ")


def _latest_per_adset(rows):
    """One row per ad set id, the one with the latest read_at (ties: the
    first seen); rows that are not dicts are skipped, a row with no id
    stays its own."""
    best, order = {}, []
    for i, r in enumerate(rows if isinstance(rows, (list, tuple)) else []):
        if not isinstance(r, dict):
            continue
        k = str(r.get("adset_id") or "") or f"#{i}"
        if k not in best:
            order.append(k)
            best[k] = r
        elif _read_key(r) > _read_key(best[k]):
            best[k] = r
    return [best[k] for k in order]


def _id_text(v):
    """An id as stripped text; an int as its decimal text; else empty."""
    if isinstance(v, bool):
        return ""
    if isinstance(v, int):
        return str(v)
    return v.strip() if isinstance(v, str) else ""


def _custom_id(goal):
    """The custom conversion id in a result action, or empty."""
    g = goal.strip() if isinstance(goal, str) else ""
    return g[len(_CUSTOM_PREFIX):].strip() if g.lower().startswith(_CUSTOM_PREFIX) else ""


def _custom_name(s, cid):
    """The name custom_conversions gives an id (the first named row), else
    "with id <id>"."""
    ccs = s.get("custom_conversions")
    for cc in ccs if isinstance(ccs, (list, tuple)) else []:
        if isinstance(cc, dict) and _id_text(cc.get("custom_id")) == cid:
            name = str(cc.get("name") or "").strip()
            if name:
                return name
    return f"with id {cid}"


def s02_optimization_event(s, p, x):
    """Ad sets that can deliver whose optimization event (promoted_object's
    custom_event_type) is not the event the client counts as a result
    (goal_action). Ad sets optimizing for a conversion (offsite conversions
    or value) with a promoted event are compared by that event; instant form
    ad sets are compared only against a lead result: Meta's total of leads
    matches both, grouped (form) leads only forms, pixel and custom
    conversion leads only website ad sets. Each ad set is read from its
    latest settings row. With spend known, only ad sets that spent in the
    window are judged. A custom conversion result is compared by id with an
    ad set's promoted_custom_conversion_id (round 355); an ad set without
    that id falls back to its event type, and the note says so."""
    raw_rows = s.get("adset_config")
    if isinstance(raw_rows, (list, tuple)):
        s = dict(s, adset_config=_latest_per_adset(raw_rows))
    rows, early = _delivering_settings(s, x, "optimization events are not compared on them.")
    if early:
        return early
    raw = s.get("adset_spend")
    spend = {str(k): v for k, v in raw.items()} if isinstance(raw, dict) else None
    if spend is not None:
        rows = [r for r in rows if (_num(spend.get(str(r.get("adset_id") or ""))) or 0.0) > 0]
        if not rows:
            return AA.na("No active ad set spent in this window.")
    want, kind, said, custom, early = _result_event(s)
    if early:
        return early
    out, other, empty, compared, custom_match = [], 0, 0, 0, False
    goal_cid = _custom_id(s.get("goal_action")) if custom else ""
    for r in rows:
        goal = r.get("optimization_goal")
        goal = goal.strip().upper() if isinstance(goal, str) else ""
        aid = str(r.get("adset_id") or "")
        why = ""
        if want == "LEAD" and goal in LEAD_FORM_GOALS:
            compared += 1
            if kind == "website":
                why = f"Optimizes for form leads; the client's result is {said}."
        elif goal not in CONVERSION_GOALS:
            other += 1
            continue
        else:
            rid = _id_text(r.get("promoted_custom_conversion_id")) if goal_cid else ""
            if rid:
                compared += 1
                if rid != goal_cid:
                    out.append(AA.ent(aid, str(r.get("adset_name") or "Unnamed ad set"), "adset",
                                      campaign_id=str(r.get("campaign_id") or ""),
                                      spend=(_num(spend.get(aid)) or 0.0) if spend is not None else 0.0,
                                      evidence=f"Optimizes for the custom conversion {_custom_name(s, rid)}; the "
                                               f"client's result is {said}."))
                continue
            ev = r.get("promoted_event")
            ev = ev.strip().upper() if isinstance(ev, str) else ""
            if not ev:
                empty += 1
                continue
            compared += 1
            if ev == want and kind != "form":  # a form result: website lead ad sets alert
                custom_match = custom_match or custom
                continue
            words = "website leads" if ev == "LEAD" and want == "LEAD" else _event_words(ev)
            why = f"Optimizes for {words}; the client's result is {said}."
        if not why:
            continue
        out.append(AA.ent(aid, str(r.get("adset_name") or "Unnamed ad set"), "adset",
                          campaign_id=str(r.get("campaign_id") or ""),
                          spend=(_num(spend.get(aid)) or 0.0) if spend is not None else 0.0, evidence=why))
    note = _join(
        "Ad sets with no custom conversion id in the last pull count as matching when they optimize for the same "
        "event type." if custom_match else "",
        f"{_plural(other, 'active ad set optimizes', 'active ad sets optimize')} for a goal other than a conversion "
        f"and {'was' if other == 1 else 'were'} not compared." if other else "",
        f"{_plural(empty, 'ad set', 'ad sets')} had no optimization event in the last pull." if empty else "")
    if not compared:
        if empty:
            return {"status": "data_needed", "entities": [], "note": note}
        return AA.na("No active ad set optimizes for a conversion.")
    out.sort(key=lambda e_: (-e_["spend"], e_["key"]))
    return AA.alert(out, note)


C, P, S = AA.C, AA.P, AA.S
META_CATALOG = (
    C("MP01", "pixel", "critical", "A pixel is silent or unavailable",
      "{n} pixel is silent or unavailable", "{n} pixels are silent or unavailable",
      f"Whether each pixel on the ad account fired in the last {WINDOW_DAYS} days and Meta has not marked it unavailable.",
      "Meta optimizes delivery on the events the pixel sends. A silent pixel leaves conversion campaigns guessing, "
      "and their results stop being counted.",
      "Check the pixel is on the site (Events Manager, Test events), and that the site's tag manager still fires it.",
      p01_silent),
    C("MP02", "pixel", "recommendation", "An event comes from the browser only",
      "{n} event comes from the browser only", "{n} events come from the browser only",
      "Events the browser pixel sent with nothing from the Conversions API server.",
      "Browser events are lost to ad blockers, consent banners and browser limits. Sending the same event from the "
      "server, with the same event id, lets Meta keep the ones the browser lost.",
      "Send the event from the server too (Conversions API), with the browser's event id so Meta removes duplicates.",
      p02_browser_only, params={"min_events": P(20, 1, 100000, "Events in 7 days before it counts")}),
    C("MP03", "pixel", "error", "Browser and server counts are far apart",
      "{n} event has browser and server counts far apart", "{n} events have browser and server counts far apart",
      "Events sent from both the browser and the server whose two counts differ a lot.",
      "When the same event is sent from both, the counts should be close. A large gap usually means one side "
      "misses events or sends them twice, and Meta's duplicate removal cannot fix either.",
      "Compare the two in Events Manager (Overview, the event, Event deduplication) and fix the side that is short.",
      p03_apart, params={"min_events": P(20, 1, 100000, "Events in 7 days before it counts"),
                         "share": S(0.5, 0.05, 0.95, "Smaller count under this share of the larger")}),
    C("MP04", "pixel", "error", "A custom conversion's event has not arrived in 7 days",
      "{n} custom conversion's event has not arrived in 7 days",
      "{n} custom conversions' events have not arrived in 7 days",
      f"Custom conversions whose rule counts a pixel event that no readable pixel received in the last {WINDOW_DAYS} days.",
      "A campaign optimizing for that custom conversion has nothing to learn from, and its results read zero.",
      "Fire the event the rule names, or point the custom conversion at an event the site sends.",
      p04_custom_never),
    C("ML01", "delivery", "error", "An ad set is learning limited",
      "{n} ad set is learning limited", "{n} ad sets are learning limited",
      "Active ad sets Meta reports as learning limited: they are not getting enough optimization events to "
      "finish learning.",
      "Meta needs about 50 optimization events in the week after an ad set's last significant edit to settle. Until then delivery is less steady "
      "and cost per result is usually higher.",
      "Combine ad sets with similar audiences, raise the budget, or optimize for an event that happens more often.",
      l01_learning_limited),
    C("ML02", "delivery", "recommendation", "An ad is wearing out",
      "{n} ad is wearing out", "{n} ads are wearing out",
      "Ads seen more than 2.5 times a person in the last seven complete days whose link CTR is more than 15% "
      "under their own days 8 to 30.",
      "When the same people see an ad again and again, fewer of them click, and the cost of each result rises.",
      "Launch a fresh version of the same message (new opening, image or video) beside it; do not pause the ad "
      "that is wearing out until the new one is delivering.",
      l02_fatigue),
    C("ML03", "delivery", "recommendation", "An ad's frequency is high for its goal",
      "{n} ad's frequency is high for its goal", "{n} ads' frequency is high for their goal",
      "Ads whose seven day frequency is over the ceiling for their ad set's optimization goal. Awareness goals "
      "(reach, ad recall, impressions) have the lower ceiling.",
      "An ad shown to the same people again and again has run out of new ones at its budget. On an awareness "
      "goal that spend pays to show the same people again instead of finding new ones.",
      "Widen the audience, add placements, or lower the budget; for awareness, set a frequency cap.",
      l03_frequency, params={"ceiling": P(4.0, 1.5, 20.0, "Seven day frequency ceiling"),
                             "awareness_ceiling": P(2.0, 1.0, 10.0, "Seven day ceiling for awareness goals")}),
    C("ML04", "delivery", "recommendation", "An ad has a below average ranking",
      "{n} ad has a below average ranking", "{n} ads have a below average ranking",
      "Ads with the impressions Meta needs to rank them that Meta ranks below average on quality, engagement "
      "rate or conversion rate. A bottom 10% ranking is an error.",
      "Meta ranks each ad against ads competing for the same audience. Below average quality, engagement or "
      "conversion rankings mean the ad pays more for each result than ads that rank average.",
      "Refresh the creative or the offer for that audience; check the landing page matches the ad.",
      l04_rankings, params={"min_impressions": P(500, 500, 100000, "Impressions in the window before an ad is judged")}),
    C("ML05", "delivery", "recommendation", "A placement or audience slice costs far more per result",
      "{n} placement or audience slice costs far more per result",
      "{n} placement or audience slices cost far more per result",
      "Placements, age and gender groups or devices whose cost per result is far above their campaign's.",
      "A slice that costs far more per result pulls the campaign's average up. Meta moves spend to where it expects "
      "the next result to be cheapest, so a costly slice is not always wasted: check it over a longer window before "
      "you exclude it.",
      "Exclude the placement or narrow the audience if it stays costly over 30 days, or give it its own ad set with "
      "its own budget.",
      l05_slices, params={"min_results": P(10, 1, 10000, "Campaign results before slices are compared"),
                          "min_share": S(0.10, 0.01, 0.9, "Share of the campaign's spend before a slice counts"),
                          "multiple": P(2.0, 1.2, 10.0, "Times the campaign's cost per result")}),
    C("MS01", "setup", "recommendation", "Ad sets use different attribution settings",
      "{n} ad set uses a different attribution setting", "{n} ad sets use a different attribution setting",
      "Active ad sets whose attribution setting differs from the one with the largest share of the account's "
      "spend (spend unknown: the one the most ad sets use).",
      "Results counted under different attribution windows cannot be compared: an ad set counting 7 day click "
      "and 1 day view reports more results than the same ad set on 1 day click.",
      "Use one attribution setting across ad sets you compare, normally the one the client's reporting uses.",
      s01_attribution),
    C("MS02", "setup", "error", "An ad set optimizes for a different event than the client's result",
      "{n} ad set optimizes for a different event than the client's result",
      "{n} ad sets optimize for a different event than the client's result",
      "Active ad sets whose optimization event is not the event the client counts as a result.",
      "Meta finds people likely to do the event an ad set optimizes for. Optimizing for one event while the client "
      "counts another buys the wrong people, and the client's results stay low however the ads perform.",
      "Change the ad set's optimization event to the client's result event, or change the client's result event "
      "here if it is wrong.",
      s02_optimization_event),
)


def evaluate_pixels(snapshot: dict, *, now: dt.datetime | None = None, settings: dict | None = None) -> list:
    """Every Meta rule's result (the pixel and events rules, from round
    350 the learning rule, from round 351 fatigue and frequency, from
    round 352 ad rankings and attribution settings, from round 353
    costly placement and audience slices, from round 354 the ad set
    optimization event against the client's result), in the Google and
    Microsoft audits' result shape (id, cat, title, status, severity,
    headline, count, entities, note, params). now is naive UTC (an aware
    time is read as the instant it is)."""
    s = snapshot or {}
    x = {"now": now or dt.datetime.utcnow()}
    muted = (settings or {}).get("muted") or {}
    out = []
    for check in META_CATALOG:
        p = AA.params_for(check, settings)
        try:
            got = check["fn"](s, p, x)
        except Exception as exc:  # noqa: BLE001 - one check failing is its own, and said
            got = {"status": "data_needed", "entities": [], "note": f"The check could not run ({type(exc).__name__})."}
        ents = sorted(got.get("entities") or [], key=lambda e_: (AA.SEV_RANK.get(e_.get("severity")
                                                                               or check["severity"], 9),
                                                                -(e_.get("spend") or 0)))
        n = len(ents)
        out.append({"id": check["id"], "cat": check["cat"], "title": check["title"], "source": check["source"],
                    "status": got["status"], "severity": min((e_.get("severity") or check["severity"] for e_ in ents),
                                                     key=lambda v: AA.SEV_RANK.get(v, 9)) if ents else check["severity"],
                    "headline": AA.headline(check, n) if got["status"] == "alert" else check["title"],
                    "count": n, "entities": ents[:AA.ENTITIES_KEPT], "entities_total": n,
                    "truncated": n > AA.ENTITIES_KEPT, "note": str(got.get("note") or "")[:300], "params": p,
                    "muted": muted.get(check["id"]) if check["id"] in muted else None})
    return out
