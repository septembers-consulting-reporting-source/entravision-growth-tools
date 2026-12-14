"""The outcome to campaign join (round 111).

Jefe: Google and Meta are "not a 10/10" until the ad table shows what the
CRM says happened to the people each campaign brought in. The platform ranks
campaigns by its own cost per conversion; the business ranks them by cost per
customer won. When those two rankings disagree, the platform is optimizing
toward the wrong thing, and that is the most useful sentence this product can
say about an account.

What this does:

  campaign_counts  the collector's per campaign stage counts (measurement_v2
                   pipeline_campaigns_sql), for one channel and one touch
                   model, turned into won, lost, open and decided with the
                   client's own stage names (store.pipeline_totals).
  attach           those totals onto the Manage table's campaign rows,
                   matched by campaign id first and by name second, and the
                   rank flip: platform rank by cost per conversion against
                   CRM rank by cost per won.

Honest limits, said in the table note every time:

  The stored touch's campaign is whatever utm_campaign carried. On Google it
  is the numeric campaign id when the final URL suffix sets
  utm_campaign={campaignid}; on Meta, the id when ads carry
  utm_campaign={{campaign.id}}. A name matches only when exactly one row
  carries that name. Anything else stays unmatched and is counted in the note,
  never assigned by a guess.

  Counts are each person's latest stage transition inside the window, the
  same rule as the Measurement page. A count, not an attribution credit.
"""
from __future__ import annotations

import datetime as dt

CRM_KEYS = ("crm_people", "crm_won", "cost_per_won", "crm_rank")
CHANNELS = {"google": "google_ads", "meta": "meta_ads"}
MODELS = ("first", "last")
FLIP_GAP = 2


def _store():
    try:
        from src import store
    except ImportError:  # pragma: no cover - container layout
        import store
    return store


def _norm(s) -> str:
    return " ".join(str(s or "").lower().split())


def window(date_range: str, account_today: str) -> tuple[str, str]:
    """The Manage table's own date range as (start, end) ISO dates on the
    account's date, including the ranges still filling."""
    today = dt.date.fromisoformat(str(account_today))
    # Round 146: an explicit "<from>..<to>" window (the date control's Last 28
    # days, Last 90 days, This month or a range of your own) is its own dates.
    first, sep, last = str(date_range or "").partition("..")
    if sep:
        a, b = dt.date.fromisoformat(first), dt.date.fromisoformat(last)
        if a > b:
            raise ValueError("The window's first date is after its last.")
        return a.isoformat(), b.isoformat()
    chosen = str(date_range or "").upper()
    if chosen == "TODAY":
        return today.isoformat(), today.isoformat()
    if chosen == "THIS_WEEK_SUN_TODAY":
        sunday = today - dt.timedelta(days=(today.weekday() + 1) % 7)
        return sunday.isoformat(), today.isoformat()
    if chosen == "THIS_MONTH":
        return today.replace(day=1).isoformat(), today.isoformat()
    try:
        from manage_campaign import comparison_windows
    except ImportError:  # pragma: no cover
        from portal.manage_campaign import comparison_windows
    current, _prev, _eq = comparison_windows(chosen, today.isoformat())
    start, _sep, end = current.partition("..")
    return start, end


def campaign_counts(outcomes, pipeline_cfg: dict, platform: str, model: str = "first") -> dict:
    """{state, reason, by: {campaign string: totals}} for one platform."""
    channel = CHANNELS.get(platform)
    if channel is None:
        return {"state": "unavailable", "reason": f"No CRM join for {platform}."}
    if model not in MODELS:
        model = "first"
    if not isinstance(outcomes, dict) or outcomes.get("version") != 2:
        return {"state": "unavailable",
                "reason": "The CRM outcomes read did not answer, so the CRM columns are empty."}
    pipe = outcomes.get("pipeline") or {}
    if "campaign_status" not in pipe:
        return {"state": "unavailable",
                "reason": "The collector running now does not report outcomes by campaign; "
                          "it needs the round 111 deploy."}
    if pipe.get("campaign_status") != "recorded":
        return {"state": "unavailable",
                "reason": "The CRM read by campaign failed"
                          + (f" ({pipe.get('campaign_detail')})" if pipe.get("campaign_detail") else "") + "."}
    stages = (pipeline_cfg or {}).get("stages") or []
    if not stages:
        return {"state": "unavailable",
                "reason": "The client's pipeline stages are not set, so won and lost cannot be named."}
    buckets = ((pipe.get("campaigns") or {}).get(model) or {}).get(channel) or {}
    store = _store()
    by = {}
    try:
        for camp, bucket in buckets.items():
            by[str(camp)] = store.pipeline_totals(bucket.get("counts") or {}, pipeline_cfg,
                                                  bucket.get("conflicted") or 0)
    except (ValueError, KeyError, TypeError) as exc:
        return {"state": "unavailable", "reason": f"The CRM counts could not be read ({type(exc).__name__})."}
    return {"state": "recorded", "model": model, "channel": channel, "by": by}


def _add(a: dict | None, b: dict) -> dict:
    keys = ("won", "lost", "open", "total", "decided", "conflicted", "unmapped_total")
    if a is None:
        return {k: int(b.get(k) or 0) for k in keys}
    return {k: int(a.get(k) or 0) + int(b.get(k) or 0) for k in keys}


def _spend_results(row: dict, key: str):
    v = row.get(key)
    if isinstance(v, dict):
        return v.get("spend"), v.get("results")
    return None, None


def _rank(pairs: list) -> dict:
    """[(rowKey, cost per)] lowest first, ties share a rank."""
    out, last, rank = {}, None, 0
    for i, (k, v) in enumerate(sorted(pairs, key=lambda p: p[1])):
        if v != last:
            rank, last = i + 1, v
        out[k] = rank
    return out


# Round 112 (Codex R02, R03). Every campaign row carries one of these, and
# only 'id' and 'name' rows (plus 'zero' rows when coverage is complete)
# ever show a number. An unresolved identity is never a zero.
MATCH_STATES = {
    "id": "Matched by campaign id",
    "name": "Matched by name (unique in the account)",
    "zero": "No CRM outcomes, and every CRM record on this channel is accounted for",
    "ambiguous": "Name shared by more than one campaign in the account",
    "unmatched": "No CRM record carries this campaign",
    "unavailable": "The CRM read did not answer",
    "segmented": "Not split by segment",
}
UNKNOWN_BUCKETS = ("(no campaign)", "(unassigned)")


def resolve(joined: dict, catalog: list, names_ok: bool = True) -> dict:
    """Map every CRM campaign bucket to ONE account campaign, or to no
    campaign with the reason, against the whole account's campaign catalog
    ({id, name} for every campaign, whatever page or filter the table is
    on). Returns {by_id: {campaign id: totals}, how: {campaign id: 'id'|'name'},
    ambiguous_names: set, unmatched: [(key, people)], unknown_people: int,
    ambiguous_people: int}."""
    ids = {str(c.get("id")) for c in catalog if c.get("id") not in (None, "")}
    names = {}
    for c in catalog:
        names.setdefault(_norm(c.get("name")), set()).add(str(c.get("id")))
    by_id, how = {}, {}
    ambiguous_names, unmatched = set(), []
    unknown_people = ambiguous_people = 0
    for camp, t in (joined.get("by") or {}).items():
        key = str(camp).strip()
        people = int(t.get("total") or 0) + int(t.get("conflicted") or 0)
        if key in UNKNOWN_BUCKETS:
            unknown_people += people
            continue
        target, via = None, None
        if key.isdigit() and key in ids:
            target, via = key, "id"
        elif not names_ok:
            # No account wide list: a name cannot be proven unique, so it is
            # not matched at all (Codex R03), and it is counted as unmatched.
            pass
        else:
            owners = names.get(_norm(key)) or set()
            if len(owners) == 1:
                target, via = next(iter(owners)), "name"
            elif len(owners) > 1:
                ambiguous_names.add(_norm(key))
                ambiguous_people += people
                continue
        if target is None:
            if people:
                unmatched.append((key, people))
            continue
        by_id[target] = _add(by_id.get(target), t)
        how[target] = "id" if (how.get(target) == "id" or via == "id") else "name"
    return {"by_id": by_id, "how": how, "ambiguous_names": ambiguous_names,
            "unmatched": unmatched, "unknown_people": unknown_people,
            "ambiguous_people": ambiguous_people}


def attach(rows: list, joined: dict, *, segmented: bool = False, catalog: list | None = None,
           population: str = "") -> str:
    """Fill the chosen CRM columns on campaign rows in place and return the
    sentence for the table note. Rows keep whatever CRM keys were chosen;
    a key not chosen is never added. Each row also carries `crm_state`.

    `catalog` is every campaign in the account ({id, name}); without it the
    rows themselves are the catalog and the note says names were checked
    against this table only. Ranks are computed over `population` (the rows
    given here), and the note names it."""
    chosen = [k for k in CRM_KEYS if any(k in r for r in rows)]
    if not chosen:
        return ""
    base = {}
    for r in rows:
        for k in chosen:
            s, c = _spend_results(r, k)
            if s is not None or c is not None:
                base[r.get("rowKey") or id(r)] = (s, c)
                break
    if segmented:
        for r in rows:
            r["crm_state"] = "segmented"
            for k in chosen:
                r[k] = MATCH_STATES["segmented"]
        return "CRM columns are not split by segment; clear the segment to read them."
    if joined.get("state") != "recorded":
        for r in rows:
            r["crm_state"] = "unavailable"
            for k in chosen:
                r[k] = "Unavailable"
        return "CRM columns: " + (joined.get("reason") or "unavailable.")
    scoped = catalog is not None
    cat = catalog if scoped else [{"id": r.get("id"), "name": r.get("name")} for r in rows]
    res = resolve(joined, cat, names_ok=scoped)
    complete = not res["unmatched"] and not res["unknown_people"] and not res["ambiguous_people"]
    plat, crm = [], []
    counted = {"id": 0, "name": 0, "zero": 0, "ambiguous": 0, "unmatched": 0}
    for r in rows:
        rk = r.get("rowKey") or id(r)
        cid = str(r.get("id") or "")
        t = res["by_id"].get(cid)
        spend, results = base.get(rk, (None, None))
        if t is not None:
            state = res["how"].get(cid, "id")
        elif _norm(r.get("name")) in res["ambiguous_names"]:
            state = "ambiguous"
        elif complete:
            state = "zero"
        else:
            state = "unmatched"
        r["crm_state"] = state
        counted[state] = counted.get(state, 0) + 1
        if state in ("ambiguous", "unmatched"):
            label = "Ambiguous name" if state == "ambiguous" else "Not matched"
            for k in chosen:
                r[k] = label
            continue
        won = int(t["won"]) if t else 0
        if "crm_people" in r:
            r["crm_people"] = int(t["total"]) if t else 0
        if "crm_won" in r:
            r["crm_won"] = won
        if "cost_per_won" in r:
            r["cost_per_won"] = (round(float(spend) / won, 2) if won and spend is not None
                                 else "No wins" if spend else None)
        try:
            if spend and results and float(results) > 0:
                plat.append((rk, float(spend) / float(results)))
        except (TypeError, ValueError):
            pass
        if spend and won:
            crm.append((rk, float(spend) / won))
    # Ranks over ONE declared population: the rows with a resolved identity
    # in this read. Both rankings use exactly the same rows.
    ranked = {rk for rk, _v in plat} & {rk for rk, _v in crm}
    pr = _rank([p for p in plat if p[0] in ranked])
    cr = _rank([c for c in crm if c[0] in ranked])
    gap = max(FLIP_GAP, round(len(ranked) * 0.25)) if ranked else FLIP_GAP
    differs = 0
    if "crm_rank" in chosen:
        for r in rows:
            if r.get("crm_state") not in ("id", "name", "zero"):
                continue
            rk = r.get("rowKey") or id(r)
            p, c = pr.get(rk), cr.get(rk)
            if p and c:
                flip = abs(p - c) >= gap
                differs += flip
                r["crm_rank"] = f"Platform #{p}, CRM #{c} of {len(ranked)}" + (" · ranking differs" if flip else "")
            elif rk in {x[0] for x in plat}:
                r["crm_rank"] = "No CRM wins yet"
            elif rk in {x[0] for x in crm}:
                r["crm_rank"] = "No platform conversions"
            else:
                r["crm_rank"] = "No conversions either side"
    total_people = sum(int(t.get("total") or 0) for t in res["by_id"].values())
    note = (f"CRM columns ({'first' if joined.get('model') == 'first' else 'last'} touch): "
            f"{counted['id'] + counted['name'] + counted['zero']} of {len(rows)} campaigns resolved "
            f"({counted['id']} by campaign id, {counted['name']} by a name unique in the account"
            + (f", {counted['zero']} with every CRM record accounted for and none of theirs" if counted['zero'] else "")
            + f"). Each person's latest stage inside this window; a count, not an attribution credit.")
    if not scoped:
        note += (" Only campaign ids were matched: the account's campaign list did not load, so no name "
                 "could be proven unique.")
    if res["unmatched"]:
        res["unmatched"].sort(key=lambda u: -u[1])
        people = sum(n for _k, n in res["unmatched"])
        note += (f" {people:,} people carry a campaign that matches no campaign in the account ("
                 + ", ".join(k for k, _n in res["unmatched"][:4])
                 + (" and more" if len(res["unmatched"]) > 4 else "")
                 + "); set utm_campaign to the campaign id so they match.")
    if res["unknown_people"]:
        note += (f" {res['unknown_people']:,} people on this channel have no campaign on their touch "
                 f"(imported without a touch, or tagged without utm_campaign), so a campaign with none "
                 f"shows Not matched, never zero.")
    if res["ambiguous_people"]:
        note += (f" {res['ambiguous_people']:,} people carry a campaign name that more than one campaign "
                 f"uses; they are not given to either.")
    if ranked and "crm_rank" in chosen:
        note += (f" Ranks compare the {len(ranked)} campaign{'s' if len(ranked) != 1 else ''}"
                 f"{' ' + population if population else ''} with both platform conversions and CRM wins.")
    if "crm_rank" in chosen and differs:
        note += (f" {differs} rank{'s' if differs != 1 else ''} at least {gap} places apart: the "
                 f"ranking differs between what the platform counts and what the business closed. "
                 f"That can be attribution, time lag or lead quality; read it before moving budget.")
    return note


def attach_meta(rows: list, joined: dict, catalog: list | None = None) -> str:
    """The Meta campaign listing: the same join, reading cost and results
    from each row's reported metrics. Cells land on row['crm']. Meta loads
    in pages, so the rank is recomputed in the browser over every loaded
    row (Codex R03); the server never ranks a single page on its own."""
    shaped = []
    for r in rows:
        m = r.get("metrics") or {}
        pair = ({"spend": m.get("spend"), "results": m.get("results")}
                if m.get("state") == "reported" else {"spend": None, "results": None})
        shaped.append(dict({k: dict(pair) for k in CRM_KEYS if k != "crm_rank"},
                           id=str(r.get("id") or ""), name=r.get("name"),
                           rowKey=str(r.get("id") or "")))
    note = attach(shaped, joined, catalog=catalog)
    for r, s in zip(rows, shaped):
        r["crm"] = {k: s.get(k) for k in CRM_KEYS if k != "crm_rank"}
        r["crm"]["state"] = s.get("crm_state")
    return note


# Round 137 (L51): CRM outcomes as a campaign quality finding. A campaign
# whose platform leads are cheaper than another's but whose mature cohort
# wins less often, judged by the same stage definition (the pipeline version
# pinned in the finding), is a review for a person: budget and creative, and
# whether the qualified conversion sent back should change. Nothing here
# claims a bid; rows that match no campaign never make a finding.
QUALITY_MIN_DECIDED = 15
QUALITY_CHEAPER = 0.20   # at least a fifth cheaper per platform conversion
QUALITY_WORSE = 0.10     # at least ten points lower mature won rate


def cohort_totals(cohorts: dict, pipeline_cfg: dict) -> dict:
    """{campaign text: pipeline totals} from campaign_cohorts, classified by
    the stage kinds of the pipeline version given."""
    store = _store()
    out = {}
    for camp, counts in ((cohorts or {}).get("campaigns") or {}).items():
        out[camp] = store.pipeline_totals(dict(counts or {}), pipeline_cfg or {}, 0)
    return out


def campaign_quality(cohorts: dict, pipeline_cfg: dict, catalog: list, platform_rows: list) -> dict:
    """platform_rows: [{id, name, cost, conversions}] for the cohort window.
    Returns {state, stage_version, rows: {campaign id: {won_rate, decided,
    cost_per_conv}}, findings: [...], unmatched_people}. A finding names the
    campaign that is cheaper per platform lead and worse on mature won rate
    than the campaign it is compared with."""
    joined = {"by": cohort_totals(cohorts, pipeline_cfg)}
    res = resolve(joined, catalog or [], True)
    plat = {str(r.get("id")): r for r in platform_rows or []}
    rows = {}
    for cid, t in res["by_id"].items():
        decided = int(t.get("won") or 0) + int(t.get("lost") or 0)
        p = plat.get(cid) or {}
        cost, conv = p.get("cost"), p.get("conversions")
        cpc = (float(cost) / float(conv)) if cost is not None and conv not in (None, 0, 0.0) else None
        rows[cid] = {"won": int(t.get("won") or 0), "decided": decided,
                     "won_rate": (int(t.get("won") or 0) / decided) if decided >= QUALITY_MIN_DECIDED else None,
                     "cost_per_conv": cpc, "name": p.get("name") or cid, "how": res["how"].get(cid)}
    findings = []
    ready = [(cid, r) for cid, r in rows.items() if r["won_rate"] is not None and r["cost_per_conv"] is not None]
    for cid, r in ready:
        worse_than = [(oid, o) for oid, o in ready if oid != cid
                      and r["cost_per_conv"] <= o["cost_per_conv"] * (1 - QUALITY_CHEAPER)
                      and r["won_rate"] <= o["won_rate"] - QUALITY_WORSE]
        if not worse_than:
            continue
        oid, o = max(worse_than, key=lambda x: x[1]["won_rate"] - r["won_rate"])
        findings.append({"campaign_id": cid, "compared_with": oid, "name": r["name"], "other": o["name"],
                         "cost_per_conv": r["cost_per_conv"], "other_cost_per_conv": o["cost_per_conv"],
                         "won_rate": r["won_rate"], "other_won_rate": o["won_rate"],
                         "decided": r["decided"], "other_decided": o["decided"]})
    return {"state": "complete", "stage_version": int((pipeline_cfg or {}).get("version") or 0),
            "mature_days": (cohorts or {}).get("mature_days"), "rows": rows, "findings": findings,
            "unmatched_people": sum(n for _k, n in res["unmatched"]) + res["unknown_people"] + res["ambiguous_people"],
            # Round 548: people counted under a campaign through a landing
            # value a person mapped (L47), as the collector reported them.
            "repaired_people": int((cohorts or {}).get("repaired_people") or 0)}
