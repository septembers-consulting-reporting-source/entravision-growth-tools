"""Pass 4 and the last part built contracts as follow ups (round 137).

Each producer reads what a later outcome says and opens, refreshes or clears
a follow up for a person. None of them writes to an ad account, edits a rule,
or sends anything; every kind is policy "person".

  L46 rule_reviews        a rule whose moved people win less often, once
                          mature, than the account's own won rate over the
                          same period (collector people_workflow.quality,
                          clients/<slug>/workflow_runs/quality). A person
                          reviews it and can simulate a revision; the rule is
                          never rewritten. Cleared by a later quality read.
  L31 customer_lists      a Customer Match list whose latest upload failed or
                          partly failed, or that Google accepted and has not
                          populated after two days. Accepted is not ready;
                          only accepted and populated is. Cleared when the
                          list reads ready.
  L44 revenue_gaps        a channel with won deals and no trusted revenue: its
                          won rate moves, its money metrics stay withheld.
                          Cleared on the same key when trusted revenue for the
                          channel arrives. Round 149: read by the pass itself
                          over a fixed trailing 28 days
                          (host._measurement_gaps_read), never from a page
                          view's window.
  L47 acquisition_reviews a consented landing value on ad clicks that names
                          no campaign. Cleared once a person maps it to its
                          campaign (clients/<slug>/acquisition_repairs); the
                          collector applies the mapping to that person and
                          every later record. Query and age stay unavailable.
                          Round 548: the collector also applies it in the
                          campaign cohorts (L51) and stops listing the value,
                          so the follow up clears on that later read; a value
                          still listed after it was mapped stays open.
  L51 crm_quality         a Google Ads campaign cheaper per platform lead than
                          another but worse on the mature won rate of its
                          acquisition cohort, by the same stage definition
                          (pinned in the facts). A review; never a bid claim;
                          rows that match no campaign make no finding.
  L52 conversion_imports  an import whose approval no longer covers its
                          destinations (a recurring send stopped), or whose
                          last send a destination refused. Cleared when it is
                          approved again and the next send is clean.
  L53 import_outcomes     (round 546) what an import did to lead quality: the
                          campaigns that bid on its action against those that
                          do not, won rate and cost per customer, the 30 days
                          before the first accepted Google send against the 30
                          days after, read early at 31 days and mature at 61,
                          with what Google recorded reconciled against what it
                          accepted. A direction, never proof; it closes with
                          its result 14 days after the mature read.
"""
from __future__ import annotations

import datetime as dt
import hashlib

try:
    import loops as LO
except ImportError:  # pragma: no cover
    from portal import loops as LO

KINDS = ("rule_review", "customer_list", "revenue_gap", "acquisition", "crm_quality", "conversion_import",
         "import_outcome")
FRESH_DAYS = 14
REVENUE_DAYS = 28
UNPOPULATED_DAYS = 2
COHORT_DAYS = 90
MATURE_DAYS = 30


def _when(v):
    try:
        t = dt.datetime.fromisoformat(str(v or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _doc(db, *path):
    ref = db
    for i, part in enumerate(path):
        ref = ref.collection(part) if i % 2 == 0 else ref.document(part)
    snap = ref.get()
    return (snap.to_dict() or {}) if snap.exists else None


def _live(db, slug, kind):
    try:
        return [r for r in LO.list_loops(db, slug) if r.get("kind") == kind and r.get("state") in LO.LIVE]
    except Exception:  # noqa: BLE001 - an unread store decides nothing
        return []


def _pct(x):
    return "unknown" if x is None else f"{100 * x:.0f}%"


def _person(label, href=""):
    rec = {"kind": "external_task", "automatic": False, "label": label}
    if href:
        rec["href"] = href
    return rec


# ------------------------------------------------------------------ L46

def rule_reviews(ctx, slug, client, parts, now):
    kinds = ["rule_review"]
    db = ctx.get("db")
    if db is None:
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    try:
        q = _doc(db, "clients", slug, "workflow_runs", "quality")
    except Exception:  # noqa: BLE001
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    at = _when((q or {}).get("at"))
    if not q or q.get("state") != "complete" or at is None or now - at > dt.timedelta(days=FRESH_DAYS):
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    base = q.get("baseline")
    out = {"read": "complete", "kinds": kinds, "sightings": [], "cleared": {}}
    href = f"/c/{slug}/crm"
    for rid, row in sorted((q.get("rules") or {}).items()):
        key = f"rule:{rid}"
        if row.get("finding") == "below_account":
            decided = int(row.get("won") or 0) + int(row.get("lost") or 0)
            out["sightings"].append({
                "kind": "rule_review", "key": key, "severity": "medium",
                "title": f"Stage rule {rid}: the people it moved win less often",
                "sentence": (f"Of {decided} people this rule moved that are now decided, {_pct(row.get('won_rate'))} were won, "
                             f"against {_pct(base)} for the account over the same period. Review the rule and simulate a "
                             "revision; nothing changes until a person saves it."),
                "lines": [f"Moved {row.get('moved', 0)}, mature {row.get('mature', 0)} (at least {q.get('mature_days')} days old), "
                          f"won {row.get('won', 0)}, lost {row.get('lost', 0)}, still open {row.get('open', 0)}.",
                          f"Stages as defined in pipeline version {q.get('version')}."],
                "facts": {"rule": rid, "version": q.get("version"), "won_rate": row.get("won_rate"), "baseline": base,
                          "decided": decided},
                "premise": {"rule": rid, "version": q.get("version")},
                "scope": {"rule": rid},
                "recommend": _person("Review the rule and simulate a revision", href), "links": {"people": href}})
        elif row.get("won_rate") is not None and base is not None:
            out["cleared"][key] = (f"The quality read of {str(q.get('at'))[:10]} no longer shows rule {rid} below the account's "
                                   f"own won rate ({_pct(row.get('won_rate'))} against {_pct(base)}).")
    known = {f"rule:{r}" for r in (q.get("rules") or {})}
    for rec in _live(db, slug, "rule_review"):
        if rec.get("key") not in known:
            out["cleared"][rec["key"]] = f"The rule is no longer in the pipeline (version {q.get('version')}): it was revised."
    return out


# ------------------------------------------------------------------ L31

def customer_lists(ctx, slug, client, parts, now):
    kinds = ["customer_list"]
    host = ctx.get("host")
    refresh = getattr(host, "_cm_refresh_all", None) if host is not None else None
    if refresh is None:
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    try:
        records = refresh(slug)
    except Exception:  # noqa: BLE001
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    try:
        import customer_match as CM
    except ImportError:  # pragma: no cover
        from portal import customer_match as CM
    out = {"read": "complete", "kinds": kinds, "sightings": [], "cleared": {}}
    href = f"/c/{slug}/crm/customer-list"
    for rec in records or []:
        lid = str(rec.get("list_id") or "")
        if not lid:
            continue
        key = f"list:{lid}"
        state, sentence = CM.list_readiness(rec)
        last = (rec.get("deliveries") or [{}])[-1]
        sent_at = _when(last.get("at"))
        stale = state == "accepted" and sent_at is not None and now - sent_at >= dt.timedelta(days=UNPOPULATED_DAYS)
        name = rec.get("list_name") or lid
        if state in ("failed", "partial") or stale:
            out["sightings"].append({
                "kind": "customer_list", "key": key, "severity": "high" if state == "failed" else "medium",
                "title": f"Customer list {name}: not ready",
                "sentence": sentence,
                "lines": [f"Upload {last.get('version')} of {last.get('sent', 0):,} people on {str(last.get('at'))[:10]}: "
                          f"{state}. Population: {(rec.get('population') or {}).get('state', 'unknown')}.",
                          f"Built from cohort definition {last.get('definition') or rec.get('definition') or 'not recorded'}."],
                "facts": {"list_id": lid, "delivery": last.get("version"), "delivery_state": last.get("state"),
                          "population": (rec.get("population") or {}).get("state"), "definition": last.get("definition")},
                "premise": {"list": lid, "delivery": last.get("version"), "state": state},
                "scope": {"list_id": lid},
                "recommend": _person("Fix the upload and send the list again", href), "links": {"customer_match": href}})
        elif state == "ready":
            out["cleared"][key] = f"Customer list {name} reads ready: {sentence}"
    return out


# ------------------------------------------------------------------ L44

def _fixed_window(window) -> bool:
    """True only for a [start, end] of exactly REVENUE_DAYS days."""
    try:
        a, z = (dt.date.fromisoformat(str(x)) for x in (window or []))
    except (TypeError, ValueError):
        return False
    return (z - a).days + 1 == REVENUE_DAYS


def revenue_gaps(ctx, slug, client, parts, now):
    """Round 149 (defect 1): the pass reads the gaps itself, for one fixed
    window (the trailing REVENUE_DAYS finished days, host._measurement_gaps_read),
    and opens or resolves only from that read. A page view writes nothing,
    so the dates a viewer picks can never resolve a 28 day gap. A read of any
    other length decides nothing (rule 1: only a read resolves, and only a
    read of what the follow up is about)."""
    kinds = ["revenue_gap"]
    host = ctx.get("host")
    read = getattr(host, "_measurement_gaps_read", None) if host is not None else None
    if read is None:
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    try:
        snap = read(slug) or {}
    except Exception:  # noqa: BLE001
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    if snap.get("read") != "complete" or not _fixed_window(snap.get("window")):
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    out = {"read": "complete", "kinds": kinds, "sightings": [], "cleared": {}}
    window = " to ".join(snap.get("window") or [])
    href = f"/c/{slug}?tab=measurement"
    leads = snap.get("mode") == "leads"   # round 421 (section 8 round 6)
    for g in snap.get("gaps") or []:
        ch = str(g.get("channel") or "")
        if not ch:
            continue
        key = f"revenue:{ch}"
        if leads:
            # A Leads client does not read revenue, so won deals without it
            # are not a gap; one already open is closed with the reason.
            out["cleared"][key] = (f"This client measures leads, so won deals for {ch} without revenue are not "
                                   "raised as a gap.")
        elif g.get("state") == "won_without_revenue":
            out["sightings"].append({
                "kind": "revenue_gap", "key": key, "severity": "medium",
                "title": f"{ch}: won deals without trusted revenue",
                "sentence": (f"{g.get('won')} won of {g.get('decided')} decided ({_pct(g.get('won_rate'))}) over {window}. "
                             f"Revenue for this channel is {g.get('revenue_state')}, so money metrics stay withheld. "
                             "Missing revenue is not zero revenue."),
                "lines": [f"Won rate: won over won plus lost, from {g.get('lineage', {}).get('won')}.",
                          f"Revenue: {g.get('lineage', {}).get('revenue')}, {g.get('revenue_state')}."],
                "facts": {k: g.get(k) for k in ("channel", "won", "decided", "won_rate", "revenue_state")},
                "premise": {"channel": ch, "revenue_state": g.get("revenue_state")},
                "scope": {"channel": ch},
                "recommend": _person("Connect or repair the revenue source for this channel", href),
                "links": {"measurement": href}})
        elif g.get("state") == "money_eligible":
            out["cleared"][key] = (f"Trusted revenue for {ch} arrived over {window}: {g.get('won')} won and recorded revenue, "
                                   "so the channel's money metrics are shown and its insight was read again.")
        elif g.get("state") == "no_wins":
            out["cleared"][key] = f"{ch} has no won deals over {window}, so no revenue is missing."
    return out


# ------------------------------------------------------------------ L47

def acquisition_reviews(ctx, slug, client, parts, now):
    kinds = ["acquisition"]
    host, db = ctx.get("host"), ctx.get("db")
    call = getattr(host, "_crm_call", None) if host is not None else None
    if call is None or db is None:
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    try:
        code, data = call("GET", f"/crm/{slug}/acquisition-review", "autopilot@september.internal")
    except Exception:  # noqa: BLE001
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    if code != 200:
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    try:
        repairs = {str(d.get("from")): d for d in (s.to_dict() or {} for s in db.collection("clients").document(slug)
                   .collection("acquisition_repairs").limit(500).stream()) if d.get("from")}
    except Exception:  # noqa: BLE001
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    # Round 548 (circles audit rank 30): a collector that applies the
    # mappings says so ("repairs": "applied") and stops listing a mapped
    # value. Then the follow up clears on that later read, never on the
    # mapping alone; a value still listed after it was mapped stays open.
    # An older collector (no "repairs") keeps the round 137 rule.
    applied = (data or {}).get("repairs")
    if applied not in (None, "applied"):
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    out = {"read": "complete", "kinds": kinds, "sightings": [], "cleared": {}}
    href = f"/c/{slug}/crm"
    for v in (data or {}).get("values") or []:
        raw = str(v.get("value") or "")
        key = "landing:" + hashlib.sha256(raw.encode()).hexdigest()[:16]
        fix = repairs.get(raw)
        if fix and applied == "applied":
            out["sightings"].append({
                "kind": "acquisition", "key": key, "severity": "low",
                "title": f"A mapped landing value still names no campaign ({v.get('platform')})",
                "sentence": ((f"“{raw[:80]}” was mapped to campaign {fix.get('campaignId')} on "
                              f"{'Google Ads' if fix.get('platform') == 'gads' else 'Meta'}, but {v.get('people', 0):,} people "
                              f"still arrive with it from {'Google Ads' if v.get('platform') == 'gads' else 'Meta'} clicks, "
                              "so the mapping does not apply to them. Map it again for the platform the clicks come from.")
                             if fix.get("platform") != v.get("platform") else
                             (f"“{raw[:80]}” was mapped to campaign {fix.get('campaignId')}, but the latest read still "
                              f"lists {v.get('people', 0):,} people with it, so the mapping did not take. Map it again.")),
                "lines": [f"Seen over the last {(data or {}).get('days')} days."],
                "facts": {"value": raw, "platform": v.get("platform"), "people": v.get("people"),
                          "mapped_platform": fix.get("platform"), "mapped_campaign": fix.get("campaignId")},
                "premise": {"value": raw},
                "scope": {"landing_value": raw},
                "recommend": _person("Map this landing value to its campaign", href), "links": {"people": href}})
            continue
        if fix:
            out["cleared"][key] = (f"Mapped to campaign {fix.get('campaignId')} by {fix.get('by')} on {str(fix.get('at'))[:10]}. "
                                   "That person and every later record with this landing value now resolve to it; "
                                   "search query and age stay unavailable.")
            continue
        out["sightings"].append({
            "kind": "acquisition", "key": key, "severity": "low",
            "title": f"A landing value names no campaign ({v.get('platform')})",
            "sentence": (f"{v.get('people', 0):,} people arrived from consented ad clicks carrying “{raw[:80]}”, which does not "
                         "name a campaign. Map it to the campaign it came from; the mapping then applies to later records."),
            "lines": [f"Seen over the last {(data or {}).get('days')} days."],
            "facts": {"value": raw, "platform": v.get("platform"), "people": v.get("people")},
            "premise": {"value": raw},
            "scope": {"landing_value": raw},
            "recommend": _person("Map this landing value to its campaign", href), "links": {"people": href}})
    listed = {s_["key"] for s_ in out["sightings"]}
    for raw, fix in repairs.items():
        key = "landing:" + hashlib.sha256(raw.encode()).hexdigest()[:16]
        if key in listed:
            continue
        out["cleared"].setdefault(key, (f"Mapped to campaign {fix.get('campaignId')} by {fix.get('by')} on {str(fix.get('at'))[:10]}. "
                                        "The latest read no longer lists it: that person, every later record and the "
                                        "campaign cohorts now count it under that campaign; search query and age stay unavailable.")
                                  if applied == "applied" else f"Mapped to campaign {fix.get('campaignId')}; later records resolve to it.")
    return out


# ------------------------------------------------------------------ L51

def _gads_rows(dash, token, slug, start, end):
    p = f"{dash.GCP_PROJECT}.{dash.BQ_DATASET}"
    sql = (f"SELECT campaign_id AS id, ANY_VALUE(campaign_name) AS name, SUM(cost) AS cost, SUM(conversions) AS conversions "
           f"FROM `{p}.gads_campaigns` WHERE client_slug=@slug AND date BETWEEN @start AND @end "
           f"AND IFNULL(CAST(campaign_id AS STRING), '') != '' GROUP BY campaign_id")
    try:
        from loop_meta import _p
    except ImportError:  # pragma: no cover
        from portal.loop_meta import _p
    return dash._rows(sql, [_p(dash, "slug", slug), _p(dash, "start", start, "DATE"), _p(dash, "end", end, "DATE")], token)


def crm_quality(ctx, slug, client, parts, now):
    kinds = ["crm_quality"]
    host, dash = ctx.get("host"), ctx.get("dash")
    call = getattr(host, "_crm_call", None) if host is not None else None
    doc_of = getattr(host, "_client_doc", None) if host is not None else None
    if call is None or dash is None or doc_of is None or not (client or {}).get("gads_customer_id"):
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    today = now.date()
    end = today - dt.timedelta(days=MATURE_DAYS)
    start = end - dt.timedelta(days=COHORT_DAYS)
    try:
        pipeline = ((doc_of(slug) or {}).get("report_config") or {}).get("pipeline") or {}
        if not pipeline.get("stages"):
            return {"read": "unavailable", "kinds": kinds, "sightings": []}
        code, cohorts = call("GET", f"/crm/{slug}/campaign-cohorts", "autopilot@september.internal",
                             {"from": f"{start.isoformat()}T00:00:00+00:00", "to": f"{end.isoformat()}T00:00:00+00:00",
                              "platform": "gads", "mature": str(MATURE_DAYS)})
        if code != 200:
            return {"read": "unavailable", "kinds": kinds, "sightings": []}
        rows = [{"id": str(r.get("id")), "name": r.get("name"), "cost": r.get("cost"), "conversions": r.get("conversions")}
                for r in (_gads_rows(dash, ctx.get("token"), slug, start, end - dt.timedelta(days=1)) or [])]
    except Exception:  # noqa: BLE001
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    try:
        import crm_join as CJ
    except ImportError:  # pragma: no cover
        from portal import crm_join as CJ
    q = CJ.campaign_quality(cohorts, pipeline, [{"id": r["id"], "name": r["name"]} for r in rows], rows)
    out = {"read": "complete", "kinds": kinds, "sightings": [], "cleared": {}}
    flagged = set()
    for f in q["findings"]:
        key = f"campaign:{f['campaign_id']}"
        flagged.add(key)
        out["sightings"].append({
            "kind": "crm_quality", "key": key, "severity": "medium",
            "title": f"{f['name']}: cheaper leads that win less often",
            "sentence": (f"People acquired {start} to {end} through {f['name']} cost {f['cost_per_conv']:,.2f} per platform "
                         f"conversion against {f['other_cost_per_conv']:,.2f} for {f['other']}, and {_pct(f['won_rate'])} of "
                         f"the decided ones were won against {_pct(f['other_won_rate'])}. Review budget and creative, and "
                         "whether the conversion sent back should be the qualified stage. This is not a bid instruction."),
            "lines": [f"Mature cohorts: acquired at least {MATURE_DAYS} days ago; decided {f['decided']} and {f['other_decided']}.",
                      f"Stages as defined in pipeline version {q['stage_version']}; {q['unmatched_people']:,} people matched "
                      "no campaign and are left out."],
            "facts": dict(f, stage_version=q["stage_version"], mature_days=MATURE_DAYS),
            "premise": {"campaign": f["campaign_id"], "compared_with": f["compared_with"], "stage_version": q["stage_version"]},
            "scope": {"campaign_id": f["campaign_id"]},
            "recommend": _person("Review budget, creative and the qualified conversion"), "links": {}})
    for cid, r in q["rows"].items():
        key = f"campaign:{cid}"
        if key not in flagged and r.get("won_rate") is not None:
            out["cleared"][key] = (f"The next cohort ({start} to {end}) no longer shows {r.get('name')} cheaper and worse: "
                                   f"{_pct(r.get('won_rate'))} won of {r.get('decided')} decided.")
    return out


# ------------------------------------------------------------------ L52

def conversion_imports(ctx, slug, client, parts, now):
    kinds = ["conversion_import"]
    db = ctx.get("db")
    if db is None:
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    try:
        import conversion_imports as CI
    except ImportError:  # pragma: no cover
        from portal import conversion_imports as CI
    try:
        base = db.collection("clients").document(slug)
        imps = [dict(s.to_dict() or {}, id=s.id) for s in base.collection("conversion_imports").stream()]
        sends = sorted((dict(s.to_dict() or {}, id=s.id) for s in base.collection("conversion_sends").stream()),
                       key=lambda d: str(d.get("at") or ""), reverse=True)
    except Exception:  # noqa: BLE001
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    last = {}
    for snd in sends:
        last.setdefault(snd.get("import_id"), snd)
    out = {"read": "complete", "kinds": kinds, "sightings": [], "cleared": {}}
    href = f"/c/{slug}/crm/conversions"
    # Round 295 (review R292-S3): the approval key covers the client's
    # Microsoft Ads account.
    account = CI.msads_account(client) if any(i.get("msads") for i in imps) else ""
    for imp in imps:
        key = f"import:{imp['id']}"
        refused = [p for p in ("google", "meta") if ((last.get(imp["id"]) or {}).get(p) or {}).get("error")]
        policy = CI.policy_state(imp, account)
        if imp.get("status") == "live" and (policy == "stale" or refused):
            guide = CI.setup_guidance(imp, last.get(imp["id"]), account=account)
            out["sightings"].append({
                "kind": "conversion_import", "key": key, "severity": "high" if refused else "medium",
                "title": f"{imp.get('name') or imp['id']}: " + ("a destination refused the last send" if refused
                                                             else "the recurring send stopped"),
                "sentence": " ".join(guide) or "Review the import.",
                "lines": [f"Approval: {CI.approval_state(imp, account)}. Send policy: {policy}."],
                "facts": {"import": imp["id"], "approval": CI.approval_state(imp, account), "policy": policy,
                          "refused": refused},
                "premise": {"import": imp["id"], "key": CI.destination_key(imp, account), "refused": refused},
                "scope": {"import": imp["id"]},
                "recommend": _person("Fix the destination and approve it again", href), "links": {"conversions": href}})
        elif CI.approval_state(imp, account) == "approved" and not refused:
            out["cleared"][key] = "Approved for its current destinations, and the last send was taken."
    return out


# ------------------------------------------------------------------ L53
# Round 546 (circles audit Oct 24 rank 25; Jefe's Oct 9 decision 5): measure
# whether an offline conversion import made leads better. Day zero is the
# first send Google accepted (UTC day of the send). The window before is the
# 30 days before day zero; the window after is the 30 days after it. The
# early read comes once the window after is complete (31 days); the mature
# read once its people are 30 days old (61 days). Campaigns "with the import"
# are the campaigns that bid on its action today: a biddable campaign goal of
# the action's category and origin, the action primary for its goal. The
# rest, "without", carry the same timing and are the comparison group. Both
# groups are taken from campaigns that have people in the pipeline, never
# from the outcome being measured (review R546-B2). What Google recorded for
# the action is reconciled against what Google accepted. It shows a
# direction, never proof, and nothing is changed from it.

OUTCOME_DAYS = 30            # each window
OUTCOME_EARLY_AT = 31        # the early read, once the window after is complete (review R546-N2)
OUTCOME_MATURE_AT = 61       # the mature read, once the window after's people are 30 days old
OUTCOME_SHOW_DAYS = 14       # how long the mature result stays open before it closes with its result
OUTCOME_PER_PASS = 3         # imports read per pass (2 pipeline reads, 2 warehouse reads, 3 Google searches each)
OUTCOME_POINTS = 0.05        # five points of won rate, against the comparison group, before a direction is said
OUTCOME_RECONCILE_GAP = 0.20  # recorded more than a fifth away from accepted is said as a gap
OUTCOME_REREAD_DAYS = 7      # an early read is refreshed weekly
OUTCOME_LOOKBACK_DAYS = 90   # a sent conversion's own date can be up to Google's 90 day click window before day zero
OUTCOME_DONE = "The 60 day read is done; its result stays in this follow up's history. It showed a direction, not proof."
OUTCOME_MISSED = ("The 60 day read could not be made in time (the pipeline, the warehouse or the stage definition "
                  "could not be read), so this closes without a mature result.")


def _accepted_google(send):
    """People Google accepted in one send: accepted batches, less any
    request Google later refused whole (put back as reopened)."""
    n = sum(int(b.get("count") or 0) for b in (send.get("batches") or [])
            if isinstance(b, dict) and b.get("platform") == "google" and b.get("state") == "accepted")
    return max(0, n - int((send.get("google") or {}).get("reopened") or 0))


def _day_of(v):
    t = _when(v)
    return t.astimezone(dt.timezone.utc).date() if t else None


def first_accepted(sends, import_id):
    """(day zero, the import's accepted sends [(day, count)]) or (None, [])."""
    got = []
    for s in sends or []:
        if s.get("import_id") != import_id:
            continue
        d, n = _day_of(s.get("at")), _accepted_google(s)
        if d is not None and n > 0:
            got.append((d, n))
    got.sort()
    return (got[0][0] if got else None), got


def outcome_checkpoint(day0, today):
    """"early", "mature", "closing" or "" (nothing to read yet)."""
    if day0 is None:
        return ""
    age = (today - day0).days
    if age < OUTCOME_EARLY_AT:
        return ""
    if age < OUTCOME_MATURE_AT:
        return "early"
    if age < OUTCOME_MATURE_AT + OUTCOME_SHOW_DAYS:
        return "mature"
    return "closing"


def _lb():
    try:
        import loop_budget as LB
    except ImportError:  # pragma: no cover
        from portal import loop_budget as LB
    return LB


def _ids(imp, client):
    """(customer, action, why): digits only, or why the action is not read."""
    g = imp.get("google") or {}
    cust = "".join(ch for ch in str(g.get("customer_id") or "") if ch.isdigit())
    action = "".join(ch for ch in str(g.get("action_id") or "") if ch.isdigit())
    own = "".join(ch for ch in str((client or {}).get("gads_customer_id") or "") if ch.isdigit())
    if not cust or not action:
        return "", "", "the import has no Google action"
    if cust != own:
        return "", "", "the import sends to another Google Ads account than the client's"
    try:
        why = _lb()._fence(client, "gads")
    except Exception:  # noqa: BLE001
        why = "the client's account scope could not be read"
    return (cust, action, "") if not why else ("", "", why)


def _search(ctx, client, q):
    search = ctx.get("search")
    if search is None:
        raise LookupError("Google Ads could not be read")
    return search(client, q, timeout=(4, 30)) or []


def bidding_campaigns(ctx, client, cust, action):
    """(campaign ids that bid on the action today, why): a biddable campaign
    goal with the action's category and origin, and the action primary for
    its goal. A campaign with its own custom goal is left out of both
    groups. (None, why) when it cannot be read."""
    try:
        acts = _search(ctx, client, "SELECT conversion_action.id, conversion_action.category, conversion_action.origin, "
                                    "conversion_action.primary_for_goal, conversion_action.status FROM conversion_action "
                                    f"WHERE conversion_action.id = {action}")
        if not acts:
            return None, "the import's action is not in the account"
        ca = acts[0].get("conversionAction") or {}
        if not ca.get("primaryForGoal"):
            return {"bid": [], "own_goals": []}, "the import's action is secondary, so no campaign bids on it"
        goals = _search(ctx, client, "SELECT campaign.id, campaign.conversion_goal_config.goal_config_level, "
                                     "campaign_conversion_goal.category, campaign_conversion_goal.origin, "
                                     "campaign_conversion_goal.biddable FROM campaign_conversion_goal "
                                     f"WHERE campaign_conversion_goal.category = '{_enum(ca.get('category'))}' "
                                     f"AND campaign_conversion_goal.origin = '{_enum(ca.get('origin'))}'")
    except Exception as exc:  # noqa: BLE001 - unread decides nothing
        return None, f"Google Ads could not be read ({type(exc).__name__})"
    out, own_goals = set(), set()
    for r in goals:
        cid = "".join(ch for ch in str((r.get("campaign") or {}).get("id") or "") if ch.isdigit())
        level = str(((r.get("campaign") or {}).get("conversionGoalConfig") or {}).get("goalConfigLevel") or "")
        g = r.get("campaignConversionGoal") or {}
        if not cid:
            continue
        if level == "CAMPAIGN":
            own_goals.add(cid)
        elif g.get("biddable") and g.get("category") == ca.get("category") and g.get("origin") == ca.get("origin"):
            out.add(cid)
    return {"bid": sorted(out), "own_goals": sorted(own_goals)}, ""


def _enum(v):
    """A Google enum word (letters and underscores only), never free text."""
    return "".join(ch for ch in str(v or "") if ch.isalpha() or ch == "_")[:40] or "UNKNOWN"


def recorded_total(ctx, client, cust, action, day0, last):
    """(conversions Google recorded for the action by conversion date, from
    OUTCOME_LOOKBACK_DAYS before day zero to last, why). Another source on
    the same action is counted too; the line says so."""
    start = day0 - dt.timedelta(days=OUTCOME_LOOKBACK_DAYS)
    q = ("SELECT campaign.id, segments.conversion_action, segments.date, metrics.all_conversions_by_conversion_date "
         f"FROM campaign WHERE segments.conversion_action = 'customers/{cust}/conversionActions/{action}' "
         f"AND segments.date BETWEEN '{start.isoformat()}' AND '{last.isoformat()}'")
    try:
        rows = _search(ctx, client, q)
    except Exception as exc:  # noqa: BLE001 - unread decides nothing
        return None, f"Google Ads could not be read ({type(exc).__name__})"
    total = 0.0
    for r in rows:
        m = r.get("metrics") or {}
        v = m.get("allConversionsByConversionDate", m.get("all_conversions_by_conversion_date"))
        try:
            v = float(v or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            total += v
    return round(total, 2), ""


def _group(rows, ids, cost):
    """Won, decided, won rate (with at least crm_join.QUALITY_MIN_DECIDED
    decided), cost and cost per customer of a set of campaigns."""
    try:
        import crm_join as CJ
    except ImportError:  # pragma: no cover
        from portal import crm_join as CJ
    won = sum(int((rows.get(i) or {}).get("won") or 0) for i in ids)
    decided = sum(int((rows.get(i) or {}).get("decided") or 0) for i in ids)
    spend = [cost.get(i) for i in ids if cost.get(i) is not None]
    total = round(sum(float(x) for x in spend), 2) if spend else None
    return {"campaigns": len(ids), "won": won, "decided": decided,
            "won_rate": (won / decided) if decided >= CJ.QUALITY_MIN_DECIDED else None,
            "cost": total, "cost_per_customer": (round(total / won, 2) if total is not None and won else None)}


def _money(v):
    return "unknown" if v is None else f"{v:,.2f}"


def _points(a, b):
    return None if a is None or b is None else b - a


def outcome_direction(with_b, with_a, without_b, without_a):
    """("better" | "worse" | "unchanged" | "unknown", the difference in won
    rate points against the comparison group)."""
    dw, do = _points(with_b.get("won_rate"), with_a.get("won_rate")), \
        _points(without_b.get("won_rate"), without_a.get("won_rate"))
    if dw is None or do is None:
        return "unknown", None
    diff = dw - do
    if abs(diff) < OUTCOME_POINTS:
        return "unchanged", diff
    return ("better" if diff > 0 else "worse"), diff


def _cohort_quality(call, dash, token, slug, pipeline, start, end_excl, mature):
    """crm_join.campaign_quality for people acquired start to end (end
    exclusive), and each campaign's cost from the warehouse."""
    try:
        import crm_join as CJ
    except ImportError:  # pragma: no cover
        from portal import crm_join as CJ
    code, cohorts = call("GET", f"/crm/{slug}/campaign-cohorts", "autopilot@september.internal",
                         {"from": f"{start.isoformat()}T00:00:00+00:00", "to": f"{end_excl.isoformat()}T00:00:00+00:00",
                          "platform": "gads", "mature": str(mature)})
    if code != 200:
        raise LookupError("the pipeline could not be read")
    plat = [{"id": str(r.get("id")), "name": r.get("name"), "cost": r.get("cost"), "conversions": r.get("conversions")}
            for r in (_gads_rows(dash, token, slug, start, end_excl - dt.timedelta(days=1)) or [])]
    q = CJ.campaign_quality(cohorts, pipeline, [{"id": r["id"], "name": r["name"]} for r in plat], plat)
    return q, {r["id"]: r["cost"] for r in plat}


def _line(label, n, b, a, early):
    return (f"{label} ({n} campaigns): won rate {_pct(b['won_rate'])} of {b['decided']} decided before, "
            f"{_pct(a['won_rate'])} of {a['decided']} after; cost per customer {_money(b['cost_per_customer'])} "
            f"before, {_money(a['cost_per_customer'])} after" + (" (high early: few are won yet)" if early else "") + ".")


def import_outcomes(ctx, slug, client, parts, now):
    """L53. The read is complete when the store answered: what this producer
    decides without a platform read (closing a loop whose import or day zero
    is gone, closing after the show days) comes only from the store, and a
    checkpoint it did not read this pass (the cap, the weekly reread, an
    unread pipeline) is never cleared, so it is left exactly as it is."""
    kinds = ["import_outcome"]
    db, host, dash = ctx.get("db"), ctx.get("host"), ctx.get("dash")
    call = getattr(host, "_crm_call", None) if host is not None else None
    doc_of = getattr(host, "_client_doc", None) if host is not None else None
    if db is None:
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    try:
        base = db.collection("clients").document(slug)
        imps = [dict(s.to_dict() or {}, id=s.id) for s in base.collection("conversion_imports").stream()]
        sends = [dict(s.to_dict() or {}, id=s.id) for s in base.collection("conversion_sends").stream()]
        held = {str(r.get("key") or ""): r for r in LO.list_loops(db, slug) if r.get("kind") == "import_outcome"}
    except Exception:  # noqa: BLE001 - an unread store decides nothing
        return {"read": "unavailable", "kinds": kinds, "sightings": []}
    today = now.astimezone(dt.timezone.utc).date()
    # Every import with a first accepted send keeps its key while the import
    # exists (review R546-N6); a loop whose key no longer applies (the import
    # was removed, or the send it started from was refused whole later)
    # closes with that reason.
    out = {"read": "complete", "kinds": kinds, "sightings": [], "retired": {}, "applicable": [],
           "retire_why": "The import was removed, or the send it was measured from was refused whole later."}
    due = []
    for imp in sorted(imps, key=lambda i: str(i.get("id"))):
        day0, accepted = first_accepted(sends, imp["id"])
        if day0 is None:
            continue
        stage = outcome_checkpoint(day0, today)
        key = f"import:{imp['id']}:{day0.isoformat()}"
        out["applicable"].append(key)
        rec = held.get(key) or {}
        ev = rec.get("evidence") or {}
        if stage == "closing":
            # Review R546-B3: "done" only when a mature read was made.
            out["retired"][key] = OUTCOME_DONE if (ev.get("facts") or {}).get("stage") == "mature" else OUTCOME_MISSED
            continue
        if not stage or not imp.get("google"):
            continue
        if (ev.get("facts") or {}).get("stage") == stage:
            if rec.get("state") in ("resolved", "closed", "rejected"):
                continue   # a person already read this checkpoint; the next one opens it again
            at = _when(ev.get("at"))
            if at is not None and now - at < dt.timedelta(days=OUTCOME_REREAD_DAYS):
                continue
        else:
            at = None
        due.append((imp, day0, accepted, stage, key, at))
    if not due:
        return out
    # Review R546-N1: a mature read first, then the oldest evidence.
    due.sort(key=lambda d: (d[3] != "mature", d[5] or dt.datetime.min.replace(tzinfo=dt.timezone.utc), d[4]))
    pipeline = {}
    if call is not None and doc_of is not None and dash is not None:
        try:
            pipeline = ((doc_of(slug) or {}).get("report_config") or {}).get("pipeline") or {}
        except Exception:  # noqa: BLE001
            pipeline = {}
    if not pipeline.get("stages"):
        return out   # no stage definition: nothing is read, and an open read is left as it is
    href = f"/c/{slug}/crm/conversions"
    last = today - dt.timedelta(days=1)
    for imp, day0, accepted, stage, key, _at in due[:OUTCOME_PER_PASS]:
        early = stage == "early"
        b_start, b_end = day0 - dt.timedelta(days=OUTCOME_DAYS), day0                     # end exclusive
        a_start, a_end = day0 + dt.timedelta(days=1), day0 + dt.timedelta(days=OUTCOME_DAYS + 1)
        try:
            qb, cost_b = _cohort_quality(call, dash, ctx.get("token"), slug, pipeline, b_start, b_end, MATURE_DAYS)
            qa, cost_a = _cohort_quality(call, dash, ctx.get("token"), slug, pipeline, a_start, a_end,
                                         1 if early else MATURE_DAYS)
        except Exception:  # noqa: BLE001 - an unread pipeline or warehouse decides nothing
            continue
        rb, ra = qb.get("rows") or {}, qa.get("rows") or {}
        people = sorted(set(rb) | set(ra))   # review R546-N4: both groups from the same campaigns
        cust, action, why = _ids(imp, client)
        bid, total = None, None
        if not why:
            bid, why = bidding_campaigns(ctx, client, cust, action)
            total, rwhy = recorded_total(ctx, client, cust, action, day0, last)
        else:
            rwhy = why
        if bid is not None:
            skip, bids = set(bid.get("own_goals") or []), set(bid.get("bid") or [])
            with_ids = [c for c in people if c in bids]
            without_ids = [c for c in people if c not in bids and c not in skip]
        else:
            with_ids, without_ids = people, []
        wb, wa = _group(rb, with_ids, cost_b), _group(ra, with_ids, cost_a)
        ob, oa = _group(rb, without_ids, cost_b), _group(ra, without_ids, cost_a)
        compared = bid is not None and with_ids and without_ids
        direction, diff = outcome_direction(wb, wa, ob, oa) if compared else ("unknown", None)
        sent = sum(c for d, c in accepted if d <= last)
        when = "30 day read (early)" if early else "60 day read"
        title = f"{imp.get('name') or imp['id']}: {when} of lead quality since the first accepted send on {day0.isoformat()}"
        if bid is None:
            lines = [_line("All campaigns", wb["campaigns"], wb, wa, early),
                     f"Which campaigns bid on the import's action could not be read ({why}), so there is no "
                     "comparison group."]
        else:
            lines = [_line("Bidding on the import's action", wb["campaigns"], wb, wa, early),
                     _line("Not bidding on it", ob["campaigns"], ob, oa, early)]
            if why:
                lines.append(f"Note: {why}.")
            if bid.get("own_goals"):
                lines.append(f"{len(bid['own_goals'])} campaigns set their own goals and are left out of both groups.")
        if total is not None:
            gap = (abs(total - sent) / sent) if sent else None
            lines.append(f"Since {day0.isoformat()}, Google accepted {sent:,} people from this import and recorded "
                         f"{total:,.0f} conversions for its action dated {(day0 - dt.timedelta(days=OUTCOME_LOOKBACK_DAYS)).isoformat()} "
                         f"to {last.isoformat()}, other sources on the same action included"
                         + (" (more than a fifth apart: check the action's counting and the click dates)"
                            if gap is not None and gap > OUTCOME_RECONCILE_GAP else "") + ".")
        else:
            lines.append(f"What Google recorded could not be read ({rwhy}), so nothing is reconciled.")
        lines.append(f"Windows: people acquired {b_start.isoformat()} to {(b_end - dt.timedelta(days=1)).isoformat()} "
                     f"against {a_start.isoformat()} to {(a_end - dt.timedelta(days=1)).isoformat()}, stages as defined "
                     f"in pipeline version {qa.get('stage_version')}; which campaigns bid is read as of today."
                     + (" Early: people acquired since the send have had under 30 days to be decided; both groups "
                        "carry the same timing." if early else ""))
        if direction == "unknown":
            sentence = ("No direction yet: " + ("too few decided people in a group" if compared else
                        "there is no comparison group") + ". This shows a direction, not proof.")
        elif direction == "unchanged":
            sentence = ("Against campaigns not bidding on it, the won rate of the campaigns bidding on the import's "
                        f"action moved within {OUTCOME_POINTS * 100:.0f} points: unchanged"
                        + (" so far" if early else "") + ". This shows a direction, not proof.")
        else:
            sentence = ("Against campaigns not bidding on it, the won rate of the campaigns bidding on the import's "
                        f"action moved {abs(diff) * 100:.0f} points {'higher' if diff > 0 else 'lower'}: {direction}"
                        + (" so far" if early else "") + ". This shows a direction, not proof.")
        worse = direction == "worse" and not early
        out["sightings"].append({
            "kind": "import_outcome", "key": key, "severity": "medium" if worse else "low",
            "title": title, "sentence": sentence, "lines": lines,
            "facts": {"import": imp["id"], "day0": day0.isoformat(), "stage": stage, "direction": direction,
                      "points": (round(diff, 4) if diff is not None else None),
                      "with": {"before": wb, "after": wa, "ids": with_ids[:50]},
                      "without": {"before": ob, "after": oa, "ids": without_ids[:50]},
                      "groups_read": "complete" if bid is not None else why,
                      "sent": sent, "recorded": total, "recorded_read": "complete" if total is not None else rwhy,
                      "stage_version": qa.get("stage_version")},
            "premise": {"import": imp["id"], "day0": day0.isoformat(), "stage": stage},
            "scope": {"import": imp["id"]},
            "recommend": (_person("Review the import's trigger stage and value", href) if worse
                          else _person("Read the result; no change is needed from it", href)),
            "links": {"conversions": href}})
    return out


READBACKS = {}  # nothing here changes an account, so nothing is read back
MEASURES = {}

PRODUCERS = (("rule_reviews", rule_reviews), ("customer_lists", customer_lists), ("revenue_gaps", revenue_gaps),
             ("acquisition_reviews", acquisition_reviews), ("crm_quality", crm_quality),
             ("conversion_imports", conversion_imports), ("import_outcomes", import_outcomes))
