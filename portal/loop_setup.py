"""Setup audit, rules, Manage changes and reach as follow ups (round 132, WS-A's module: L22, L32, L76).

  PRODUCERS  setup (L22): parts["checks"], the setup audit and the rules bank
             the scheduled pass has just run. Keys audit:{id}:{entity} and
             rule:{id}:{scope}. Complete only when the checks are this pass's
             and neither the audit nor the rules state is unavailable; a key
             absent from a complete run is cleared, and only when the read it
             depends on answered (an unread auto tagging read clears nothing).
             Auto tagging (S4) is an approved path: the Manage approval with
             the plan update-account autoTagging true, opened with this
             follow up as its origin. Conversion action settings (S1, S2, S3,
             S6) and the location option (S5) are external tasks: there is no
             writer for them here. Rules are links.
             manage_writes (L32): the backstop. A Manage write found in
             write_log for a follow up that exists but does not hold it (its
             hook was lost, or it came with no origin) is adopted with its own
             run id. It speaks for no kind and never clears.
             reach (L76): each enabled Search campaign's rank and budget loss,
             14 complete days against the 14 before
             (reach_diagnosis.diagnose); a loss that grew by REACH_POINTS or
             more is a sighting. Device bid modifiers are the supported
             change (the bid modifier approval on the Optimization tab); ad
             schedule, location presence and location modifiers are external
             tasks.
  READBACKS  {"manage": read_manage}: per plan action, the resources the
             approval returned read from the account (status, presence or
             absence, the ad's text, the account setting).
             {"bid_modifier": read_bid_modifier}: the device
             campaign_criterion.bid_modifier against the approved value.
  MEASURES   {"manage": measure_manage}: the changed entity's campaign or ad
             group totals (cost, conversions, cost per conversion), 14 days
             before and after, mature 7 days later.
             {"bid_modifier": measure_bid_modifier}: the changed devices'
             segment cost per conversion in the same campaign.

trace() follows one mutation both ways: from a follow up to its run id and
its approval, and from a write_log row's run id back to its follow up, its
readback and its result. Nothing here writes to an account.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import urllib.parse

try:
    import loops as LO
    import loop_search as LS
    import reach_diagnosis as RD
except ImportError:  # pragma: no cover - package layout
    from portal import loops as LO, loop_search as LS, reach_diagnosis as RD

FRESH_HOURS = 6
REACH_POINTS = 5.0
WRITES_DAYS = 7

DEVICE_SPEC = {"metric": "cpa", "label": "device cost per conversion", "better": "lower", "window_days": 14,
               "lag_days": 7, "min_volume": 10, "band": 0.10, "volume": "conversions"}
MANAGE_SPEC = {"metric": "cpa", "label": "cost per conversion", "better": "lower", "window_days": 14,
               "lag_days": 7, "min_volume": 10, "band": 0.10, "volume": "conversions"}
UNSUPPORTED_MODIFIER = ("A bid modifier for an ad schedule, a location or location presence is not applied from "
                        "here; only device modifiers are. Make that change in Google Ads. Nothing was changed.")
DEVICES = ("MOBILE", "DESKTOP", "TABLET")

# The read each audit check depends on (setup_audit.run's errors); a check
# whose read failed decides nothing about its follow up.
AUDIT_READS = {"S1": "actions", "S2": "actions", "S3": "actions", "S4": "customer", "S5": "campaigns",
               "S6": "daily", "S8": None}
SEVERITY = {"critical": "critical", "high": "high", "medium": "medium"}
_ID = re.compile(r"[0-9]{1,20}")


def _bid_note(strategy) -> str:
    """Round 997 (O9): the reach follow up's line for a strategy where a
    device modifier is not a plain bid adjustment, else ""."""
    try:
        import bid_modifiers as _bm
    except ImportError:
        from portal import bid_modifiers as _bm
    return _bm.follow_up_note(strategy)


def _external(label: str, screen: str, href: str = "") -> dict:
    return {"kind": "external_task", "automatic": False, "label": label, "screen": screen, "href": href}


def _audit_recommend(slug: str, iid: str) -> dict:
    s = urllib.parse.quote(slug)
    if iid == "S4":
        return {"kind": "approved_path", "automatic": False, "path": "manage_approval",
                "label": "Turn on auto tagging through the Manage approval",
                "href": f"/c/{s}/optimize?fix=autotag#fix", "plan": {"action": "update-account", "autoTagging": True}}
    if iid == "S3":
        # Round 142 (Codex): the count lives in GA4 for an imported action
        # (Google Ads refuses the change there) and in Google Ads for its own.
        # The audit's T03 names which, and carries the one fix for it.
        return {"kind": "link", "automatic": False,
                "label": "Fix the count where it lives: the audit names GA4 or Google Ads",
                "href": f"/c/{s}/ads/gads/audit?open=T03"}
    if iid in ("S1", "S2"):
        return _external({"S1": "Make the one real conversion primary in Google Ads",
                          "S2": "Keep one primary conversion action per result in Google Ads"}[iid],
                         "Google Ads: Goals, Conversions, Summary", "https://ads.google.com/aw/conversions")
    if iid == "S5":
        return _external("Switch the location option to presence only in Google Ads",
                         "Google Ads: the campaign's Settings, Locations, Location options",
                         "https://ads.google.com/aw/campaigns")
    if iid == "S6":
        return _external("Check the last Tag Manager publish and the landing page",
                         "Google Tag Manager: Versions", "https://tagmanager.google.com/")
    if iid == "S8":
        return {"kind": "link", "automatic": False, "label": "Set the Meta result event in client settings",
                "href": f"/admin/{s}"}
    return {"kind": "link", "automatic": False, "label": "Read the check on the Brain", "href": f"/admin/{s}/brain"}


def _scope(client, tz, **extra) -> dict:
    out = {"platform": "google", "account": LS.digits((client or {}).get("gads_customer_id")), "timezone": tz}
    out.update({k: v for k, v in extra.items() if v})
    return out


def audit_sighting(slug: str, client: dict, it: dict, checked_at: str, tz: str) -> dict:
    iid = str(it.get("id") or "")
    entity = str(it.get("entity") or "account")[:100]
    cur = str((client or {}).get("gads_currency") or "")
    dollars = LO._num(it.get("dollars_at_risk"))
    lines = [str(it.get("evidence") or "")[:300], "What to do: " + str(it.get("action") or "")[:300]]
    if dollars:
        lines.append(f"Spend exposed to it over the last 30 days: {cur} {dollars:,.2f}".replace("  ", " "))
    return {"kind": "setup", "key": f"audit:{iid}:{entity}", "read": "complete",
            "title": str(it.get("title") or iid)[:200], "sentence": str(it.get("evidence") or "")[:600],
            "severity": SEVERITY.get(it.get("severity"), "low"), "lines": lines,
            "facts": {"source": "setup_audit", "id": iid, "entity": entity, "dollars_at_risk": dollars,
                      "action": it.get("action"), "checked_at": checked_at},
            "premise": {"id": iid, "entity": entity, "title": it.get("title")},
            "scope": _scope(client, tz, campaign_ids=[entity] if iid == "S5" and _ID.fullmatch(entity) else None),
            "measure": None, "recommend": _audit_recommend(slug, iid)}


def rule_sighting(slug: str, client: dict, r: dict, checked_at: str, tz: str) -> dict:
    rid, where = str(r.get("id") or ""), str(r.get("scope") or "account")[:100]
    return {"kind": "setup", "key": f"rule:{rid}:{where}", "read": "complete",
            "title": (f"{where}: " if where != "account" else "") + (str(r.get("rule") or rid)[:160]),
            "sentence": str(r.get("evidence") or "")[:600], "severity": "medium",
            "lines": [str(r.get("evidence") or "")[:300]] + ([f"What to do: {str(r.get('action'))[:300]}"]
                                                              if r.get("action") else []),
            "facts": {"source": "rules_bank", "id": rid, "scope": where, "version": r.get("version"),
                      "checked_at": checked_at},
            "premise": {"id": rid, "scope": where, "version": r.get("version")},
            "scope": _scope(client, tz), "measure": None, "recommend": _rule_recommend(slug, rid, where, r)}


# Round 676 (circles audit Oct 31, rank 13): the rules the rules bank scopes
# to one campaign (its scope is the campaign's name); M1 and the keyword,
# exclusion and spend rules name the account or a keyword, never a campaign.
CAMPAIGN_RULES = frozenset({"M2", "M3", "M4", "M5", "M6", "M7", "M8"})
# Round 728 (circles audit Nov 7, rank 16): the keyword, exclusion and ad group
# rules open the Manage view they act in (Manage's own open= views), not the Brain.
VIEW_RULES = {"K1": ("keywords", "Open the keywords in Manage"),
              "K2": ("keywords", "Open the keywords in Manage"),
              "F2": ("keywords", "Open the keywords in Manage"),
              "X1": ("neglists", "Open the negative lists in Manage"),
              "F1": ("adgroups", "Open the ad groups in Manage")}


def _rule_recommend(slug: str, rid: str, where: str, r: dict) -> dict:
    """A rule that names a campaign opens Manage at its campaign view (the
    Manage door's own URL, /c/<slug>/manage?open=campaigns; Manage takes no
    campaign in its URL, and no rule today names an ad group). Round 728: the
    keyword, exclusion and ad group rules open their own Manage view
    (VIEW_RULES); M1, the account's macro review, still reads on the Brain."""
    if rid in CAMPAIGN_RULES and where and where != "account":
        return {"kind": "link", "automatic": False,
                "label": str(r.get("action") or "Open the campaign view in Manage")[:200],
                "href": f"/c/{urllib.parse.quote(slug)}/manage?open=campaigns"}
    if rid in VIEW_RULES:   # round 728
        view, label = VIEW_RULES[rid]
        return {"kind": "link", "automatic": False, "label": str(r.get("action") or label)[:200],
                "href": f"/c/{urllib.parse.quote(slug)}/manage?open={view}"}
    return {"kind": "link", "automatic": False,
            "label": str(r.get("action") or "Read the rule and its numbers on the Brain")[:200],
            "href": f"/admin/{urllib.parse.quote(slug)}/brain"}


def _rule_read(rid: str) -> str:
    return "months" if rid.startswith("M") else "exclusions" if rid.startswith("X") else "keywords"


def _evaluable(key: str, audit: dict, rules: dict) -> bool:
    """Whether a complete run decided this key: its check ran on a read that
    answered, and a rule that said it lacks data decided nothing."""
    kind, _, rest = key.partition(":")
    iid = rest.split(":", 1)[0]
    if kind == "audit":
        if iid not in AUDIT_READS:
            return False
        read = AUDIT_READS[iid]
        return read is None or read not in (audit.get("errors") or {})
    if kind == "rule":
        if _rule_read(iid) in (rules.get("errors") or {}):
            return False
        return not any(r.get("id") == iid and r.get("status") == "data_needed" for r in rules.get("results") or [])
    return False


def setup(ctx, slug, client, parts, now):
    """L22's producer (see the module docstring)."""
    out = {"read": "unavailable", "kinds": ["setup"], "sightings": [], "cleared": {}}
    checks = (parts or {}).get("checks") or {}
    at = LO._when(checks.get("checked_at"))
    if not checks or at is None or now - at > dt.timedelta(hours=FRESH_HOURS) or at > now + dt.timedelta(minutes=5):
        out["why"] = "The setup checks were not run in this pass, so nothing is decided from them."
        return out
    audit, rules = checks.get("audit") or {}, checks.get("rules") or {}
    tz = str((client or {}).get("tz") or "")
    day = at.date().isoformat()
    flagged = set()
    for it in audit.get("items") or []:
        s = audit_sighting(slug, client, it, day, tz)
        if s["key"] not in flagged:
            flagged.add(s["key"])
            out["sightings"].append(s)
    for r in rules.get("results") or []:
        if r.get("status") != "flag":
            continue
        s = rule_sighting(slug, client, r, day, tz)
        if s["key"] not in flagged:
            flagged.add(s["key"])
            out["sightings"].append(s)
    complete = audit.get("state") not in (None, "unavailable") and rules.get("state") not in (None, "unavailable")
    if complete:
        for rec in LO.list_loops(ctx["db"], slug):
            key = str(rec.get("key") or "")
            if rec.get("kind") != "setup" or rec.get("state") not in LO.LIVE or key in flagged:
                continue
            if _evaluable(key, audit, rules):
                out["cleared"][key] = f"The setup checks on {day} no longer show it."
    out["read"] = "complete" if complete else "partial"
    return out


# ------------------------------------------------------------------ Manage writes: the adoption backstop (L32)

def _change_kind(action: str) -> str:
    return "negative" if action in ("add-negative", "exclude-campaign-term", "exclude-term") else \
        "budget" if action == "set-budget" else "manage"


def manage_writes(ctx, slug, client, parts, now):
    """A Manage write in write_log that a follow up which exists does not
    hold yet (the one its resources name, or the auto tagging setup check),
    adopted with the row's own time and run id. It speaks for no kind, so its
    complete read clears and closes nothing: it only adopts."""
    out = {"read": "complete", "kinds": [], "sightings": [], "adopt": []}
    dash = (ctx or {}).get("dash")
    if dash is None or not hasattr(dash, "fetch_writes") or LS.fence(client):
        return dict(out, read="unavailable")
    try:
        try:
            import loop_hooks as LH
        except ImportError:  # pragma: no cover
            from portal import loop_hooks as LH
        rows = dash.fetch_writes(slug, ctx.get("token"), (now - dt.timedelta(days=WRITES_DAYS)).date(), now.date(),
                                 limit=200)
        recs = LO.list_loops(ctx["db"], slug)
    except Exception as exc:  # noqa: BLE001 - adopted on a later pass
        return dict(out, read="unavailable", why=type(exc).__name__)
    live = {(r.get("kind"), str(r.get("key"))): r for r in recs if r.get("state") in LO.LIVE}
    held = {k: {c.get("run_id") for c in r.get("changes") or [] if c.get("run_id")} for k, r in live.items()}
    tz = str((client or {}).get("tz") or "")
    customer = LS.digits((client or {}).get("gads_customer_id"))
    for row in rows or []:
        run_id = str(row.get("run_id") or "")
        if row.get("action") != "manage_campaign" or row.get("status") != "APPLIED" or not run_id.startswith("ap_"):
            continue
        try:
            names = [str(n) for n in json.loads(row.get("resource_names") or "[]") if n]
        except ValueError:
            continue
        action = str(row.get("message") or "")
        payload = str(row.get("payload") or "")
        target = None
        if action == "update-account" and '"autoTaggingEnabled": true' in payload and \
                ("setup", "audit:S4:account") in live:
            target = ("setup", "audit:S4:account")
            plan = {"action": "update-account", "autoTagging": True}
        elif ("manage_change", LH._key_for(names, run_id)) in live:
            target = ("manage_change", LH._key_for(names, run_id))
            plan = {"action": action}
        if not target or run_id in held[target]:
            continue
        ts = str(row.get("ts") or "").replace(" ", "T")
        change = {"kind": _change_kind(action), "path": "manage_approval", "run_id": run_id,
                  "receipt": {"approval_id": "", "resource_names": names, "platform_answer": "APPLIED"},
                  "applied_at": ts if LO._when(ts) else None, "by": str(row.get("actor") or "write_log"),
                  "scope": LH.manage_scope(plan, names, customer, tz), "after": {"plan": plan, "from": "write_log"}}
        held[target].add(run_id)
        out["adopt"].append({"kind": target[0], "key": target[1], "change": change})
    return out


# ------------------------------------------------------------------ reach (L76)

REACH_TASKS = ("Ad schedule adjustments: set in Google Ads (the campaign's Ad schedule); not applied from here.",
               "Location presence: switch the location option in the campaign's settings in Google Ads; not "
               "applied from here.",
               "Location bid adjustments: set in Google Ads (the campaign's Locations); not applied from here.")


def _share_rows(read, start: str, end: str) -> dict:
    rows = read("SELECT campaign.id, campaign.name, campaign.bidding_strategy_type, "
                "metrics.search_rank_lost_impression_share, metrics.search_budget_lost_impression_share, "
                f"metrics.cost_micros FROM campaign WHERE segments.date BETWEEN '{start}' AND '{end}' "
                "AND campaign.status = 'ENABLED' AND campaign.advertising_channel_type = 'SEARCH'")
    out = {}
    for r in rows or []:
        c, m = r.get("campaign") or {}, r.get("metrics") or {}
        cid = str(c.get("id") or "")
        if _ID.fullmatch(cid):
            out[cid] = {"name": c.get("name") or cid, "strategy": c.get("biddingStrategyType") or "",
                        "lost_rank": m.get("searchRankLostImpressionShare"),
                        "lost_budget": m.get("searchBudgetLostImpressionShare"),
                        "cost": int(m.get("costMicros") or 0) / 1e6}
    return out


def reach(ctx, slug, client, parts, now):
    """L76's producer (see the module docstring)."""
    out = {"read": "unavailable", "kinds": ["geo"], "sightings": [], "cleared": {}}
    why = LS.fence(client)
    if why or not (client or {}).get("gads_customer_id") or not (ctx or {}).get("search"):
        out["why"] = why or "No Google Ads account or search here, so nothing was read."
        return out
    read = LS.reader(ctx, client)
    start, end, tz = LS.account_window(read, client, now)
    p_end = (LO._day(start) - dt.timedelta(days=1)).isoformat()
    p_start = (LO._day(start) - dt.timedelta(days=LS.WINDOW_DAYS)).isoformat()
    try:
        now_rows, was_rows = _share_rows(read, start, end), _share_rows(read, p_start, p_end)
    except Exception as exc:  # noqa: BLE001
        return dict(out, why=f"The reach read failed ({type(exc).__name__}).")
    account = LS.digits(client.get("gads_customer_id"))
    cur = str(client.get("gads_currency") or "")
    seen = set()
    for cid, row in now_rows.items():
        was = was_rows.get(cid)
        if not was or not row["cost"]:
            continue
        ident = {"customer_id": account, "level": "campaign", "resource_name": f"customers/{account}/campaigns/{cid}"}
        try:
            got = RD.diagnose(dict(ident, period=f"{start}..{end}", lost_rank=row["lost_rank"],
                                   lost_budget=row["lost_budget"]),
                              dict(ident, period=f"{p_start}..{p_end}", lost_rank=was["lost_rank"],
                                   lost_budget=was["lost_budget"]),
                              {"version": 1}, authorized_customer_id=account)
        except RD.ComparisonRefused:
            continue
        worse = [f for f in got["findings"] if f.get("state") == "complete" and f.get("direction") == "worse"
                 and (f.get("delta_pp") or 0) >= REACH_POINTS]
        if not worse:
            continue
        key = f"reach:{cid}"
        seen.add(key)
        # Round 997 (connectors review O9): Maximize clicks (TARGET_SPEND) uses
        # device bid adjustments, so it gets the bid modifier path; the line
        # for the others comes from bid_modifiers, Google's table in one place.
        note = _bid_note(row["strategy"])
        smart = bool(note)
        lines = [f"{'Rank' if f['metric'] == 'lost_rank' else 'Budget'} lost impression share: "
                 f"{f['previous'] * 100:.0f}% from {p_start} to {p_end}, {f['current'] * 100:.0f}% from {start} to "
                 f"{end}, {f['delta_pp']:.0f} points more lost." for f in worse]
        lines.append("Loss direction is not a confirmed cause, and a worsening loss is a reason to look, not a "
                     "reason to raise a budget.")
        if smart:
            lines.append(note)
        lines += list(REACH_TASKS)
        recommend = (_external("Review bids, budget and ad quality for this campaign in Google Ads",
                               "Google Ads: the campaign's Settings and Auction insights",
                               "https://ads.google.com/aw/campaigns") if smart else
                     {"kind": "approved_path", "automatic": False, "path": "bid_modifier_apply",
                      "label": "Adjust its device bid modifiers on the Optimization tab",
                      "href": f"/c/{urllib.parse.quote(slug)}/optimize?origin="
                              + urllib.parse.quote(json.dumps({"kind": "geo", "key": key}, separators=(",", ":")))
                              + f"&campaign={cid}#bid-modifiers"})
        out["sightings"].append({
            "kind": "geo", "key": key, "read": "complete", "title": f"Reach: {row['name']}"[:200],
            "sentence": "Search impression share lost to " + " and ".join(
                "rank" if f["metric"] == "lost_rank" else "budget" for f in worse)
                        + f" grew by {REACH_POINTS:.0f} points or more against the 14 days before.",
            "severity": "medium", "lines": lines,
            "facts": {"campaign_id": cid, "campaign": row["name"], "strategy": row["strategy"], "currency": cur,
                      "findings": [{k: f.get(k) for k in ("metric", "current", "previous", "delta_pp", "direction")}
                                   for f in worse], "window": {"start": start, "end": end},
                      "previous_window": {"start": p_start, "end": p_end}, "external_tasks": list(REACH_TASKS)},
            "premise": {"campaign": cid, "metrics": sorted(f["metric"] for f in worse)},
            "scope": _scope(client, tz, campaign_ids=[cid], campaign_id=cid),
            "measure": dict(DEVICE_SPEC), "recommend": recommend})
    for rec in LO.list_loops(ctx["db"], slug):
        key = str(rec.get("key") or "")
        if rec.get("kind") != "geo" or not key.startswith("reach:") or key in seen or rec.get("state") not in LO.LIVE:
            continue
        measuring = any((c.get("measurement") or {}).get("state") in ("scheduled", "provisional", "waiting_readback")
                        for c in rec.get("changes") or [])
        if key.split(":", 1)[1] in now_rows and not measuring:
            out["cleared"][key] = f"Rank and budget loss did not grow by {REACH_POINTS:.0f} points from {start} to {end}."
    out["read"] = "complete"
    return out


# ------------------------------------------------------------------ the bid modifier route's change (L76)

def bid_change(client: dict, slug: str, campaign: dict, current: list, wanted: dict, names: list, run_id: str,
               actor: str, origin: dict | None = None, answer: str = "APPLIED") -> dict:
    """The keyword arguments app.optimize_bid_modifiers hands to
    loop_hooks.record_change after the platform answered: a bid_modifier
    change on the campaign's geo follow up (the reach follow up it came
    from, else device:{campaign}), its scope the campaign and the devices
    that changed, measured on those devices' segment."""
    cid = str(campaign.get("id") or "")
    have = {d.get("device"): d.get("bidModifier") for d in current or []}
    after = {}
    for device, raw in (wanted or {}).items():
        try:
            value = round(float(raw), 4)
        except (TypeError, ValueError):
            continue
        was = have.get(device)
        if device in DEVICES and (was is None or abs(float(was) - value) > 1e-9):
            after[device] = value
    key = f"device:{cid}"
    if origin and origin.get("kind") == "geo" and str(origin.get("key") or "").endswith(f":{cid}"):
        key = str(origin["key"])
    tz = str((client or {}).get("tz") or "")
    scope = _scope(client, tz, campaign_ids=[cid], campaign_id=cid, devices=sorted(after))
    name = str(campaign.get("name") or cid)
    change = {"kind": "bid_modifier", "path": "bid_modifier_apply", "run_id": run_id,
              "receipt": {"approval_id": "", "resource_names": [str(n) for n in names or [] if n],
                          "platform_answer": answer},
              "by": actor, "scope": scope, "before": {"devices": {d: have.get(d) for d in sorted(after)}},
              "after": {"devices": after}, "measure": dict(DEVICE_SPEC),
              "cites": list((origin or {}).get("cites") or [])}
    sighting = {"kind": "geo", "key": key, "read": "change", "severity": "low",
                "title": f"Device bid modifiers: {name}"[:200],
                "sentence": "Device bid modifiers changed through the bid modifier approval, followed until the "
                            "account shows them and their result is measured.",
                "lines": [f"{d.title()}: {have.get(d) if have.get(d) is not None else 'not set'} to {v}"
                          for d, v in sorted(after.items())],
                "facts": {"campaign_id": cid, "campaign": name, "devices": sorted(after)},
                "premise": {"campaign": cid}, "scope": _scope(client, tz, campaign_ids=[cid], campaign_id=cid),
                "measure": dict(DEVICE_SPEC)}
    return {"kind": "geo", "key": key, "change": change, "actor": actor, "sighting": sighting}


def read_bid_modifier(ctx, slug, client, rec, change, now):
    """READBACKS["bid_modifier"]: each changed device's campaign criterion,
    read from the account, against the approved modifier."""
    why = LS.fence(client)
    if why:
        return {"state": "unreadable", "why": why}
    scope = change.get("scope") or {}
    cid = str(scope.get("campaign_id") or (scope.get("campaign_ids") or [""])[0])
    want = ((change.get("after") or {}).get("devices") or {})
    if not _ID.fullmatch(cid) or not want:
        return {"state": "unreadable", "why": "The change names no campaign or device to read back."}
    rows = LS.reader(ctx, client)(
        "SELECT campaign.id, campaign_criterion.criterion_id, campaign_criterion.device.type, "
        f"campaign_criterion.bid_modifier FROM campaign_criterion WHERE campaign.id = {cid} "
        "AND campaign_criterion.type = 'DEVICE'")
    have = {}
    for r in rows or []:
        crit = r.get("campaignCriterion") or {}
        have[(crit.get("device") or {}).get("type")] = LO._num(crit.get("bidModifier"))
    observed = {d: have.get(d) for d in want}
    for device, value in want.items():
        got = have.get(device)
        if got is None or abs(got - float(value)) > 1e-6:
            return {"state": "mismatch", "observed": observed,
                    "why": f"The account shows {device.title()} at {got if got is not None else 'no modifier'}, not "
                           f"{value}."}
    return {"state": "verified", "observed": observed, "why": "The account shows every changed device modifier."}


def measure_bid_modifier(ctx, slug, client, rec, change, now):
    """MEASURES["bid_modifier"]: the changed devices' segment in the same
    campaign, cost per conversion before and after (devices summed only
    with each other, inside the one campaign)."""
    why = LS.fence(client)
    if why:
        return {"state": "unavailable", "why": why}
    scope = change.get("scope") or {}
    cid = str(scope.get("campaign_id") or (scope.get("campaign_ids") or [""])[0])
    devices = [d for d in scope.get("devices") or [] if d in DEVICES]
    if not _ID.fullmatch(cid) or not devices:
        return {"state": "unavailable", "why": "The change names no campaign or device to measure."}
    w = (change.get("measurement") or {}).get("windows") or {}
    b, f = w.get("baseline") or {}, w.get("followup") or {}
    tz = LO._tz(scope.get("timezone"))
    read = LS.reader(ctx, client)
    f_end, complete = LS.clamp(f, now, tz)

    def one(start, end):
        s, e = str(LO._day(start)), str(LO._day(end))
        rows = read("SELECT segments.device, metrics.cost_micros, metrics.conversions, metrics.clicks FROM campaign "
                    f"WHERE campaign.id = {cid} AND segments.date BETWEEN '{s}' AND '{e}'")
        micros, conv, by = 0, 0.0, {}
        for r in rows or []:
            device = (r.get("segments") or {}).get("device")
            if device not in devices:
                continue
            m = LS.KA.metrics(r)
            micros += int(m["costMicros"])
            conv += m["conversions"]
            by[device] = {"cost": m["cost"], "conversions": m["conversions"]}
        cost = micros / 1e6
        return {"start": s, "end": e, "devices": by, "cost": round(cost, 2), "conversions": round(conv, 4),
                "cpa": round(cost / conv, 4) if conv > 0 else None, "volume": round(conv, 4), "campaign_id": cid}
    base = one(b.get("start"), b.get("end"))
    if f_end < str(f.get("start")):
        return {"state": "provisional", "baseline": base, "followup": {"start": f.get("start"), "end": f.get("end")},
                "why": "The follow up window has not started yet."}
    return {"state": "mature" if complete else "provisional", "baseline": base, "followup": one(f.get("start"), f_end),
            "why": "read"}


# ------------------------------------------------------------------ Manage readback and measurement (L32)

_RESOURCE = re.compile(r"customers/([0-9]{1,20})(?:/([A-Za-z]+)/([0-9A-Z_~]{1,120}))?")
TABLES = {"campaigns": ("campaign", True), "adGroups": ("ad_group", True), "adGroupAds": ("ad_group_ad", True),
          "adGroupCriteria": ("ad_group_criterion", True), "campaignCriteria": ("campaign_criterion", True),
          "sharedCriteria": ("shared_criterion", False), "sharedSets": ("shared_set", True),
          "campaignSharedSets": ("campaign_shared_set", True), "assets": ("asset", False),
          "customerAssets": ("customer_asset", True), "campaignAssets": ("campaign_asset", True),
          "adGroupAssets": ("ad_group_asset", True), "campaignBudgets": ("campaign_budget", True)}
REMOVALS = ("remove-negative", "detach-list", "unlink-asset")
ACCOUNT_FIELDS = (("autoTagging", "customer.auto_tagging_enabled", ("autoTaggingEnabled",)),
                  ("trackingUrlTemplate", "customer.tracking_url_template", ("trackingUrlTemplate",)),
                  ("finalUrlSuffix", "customer.final_url_suffix", ("finalUrlSuffix",)),
                  ("callReporting", "customer.call_reporting_setting.call_reporting_enabled",
                   ("callReportingSetting", "callReportingEnabled")),
                  ("callConversionReporting", "customer.call_reporting_setting.call_conversion_reporting_enabled",
                   ("callReportingSetting", "callConversionReportingEnabled")))


def _plan(change: dict) -> dict:
    plan = (change.get("after") or {}).get("plan") or {}
    return plan if isinstance(plan, dict) and not plan.get("cut") else {}


def _read_account(read, plan: dict) -> dict:
    wanted = [(k, f, path) for k, f, path in ACCOUNT_FIELDS if plan.get(k) is not None]
    if not wanted:
        return {"state": "unreadable", "why": "The approved account change names no setting to read back."}
    rows = read("SELECT " + ", ".join(f for _k, f, _p in wanted) + " FROM customer LIMIT 1")
    cust = ((rows or [{}])[0].get("customer") or {}) if rows else {}
    observed = {}
    for key, _f, path in wanted:
        got = cust
        for p in path:
            got = (got or {}).get(p) if isinstance(got, dict) else None
        want = plan[key]
        if isinstance(want, str):
            want = want.strip().lstrip("?&") if key == "finalUrlSuffix" else want.strip()
            got = got if got is not None else ""
        elif isinstance(want, bool):
            got = bool(got)
        observed[key] = got
        if got != want:
            return {"state": "mismatch", "observed": observed,
                    "why": f"The account shows {key} as {got!r}, not the approved {want!r}."}
    return {"state": "verified", "observed": observed, "why": "The account shows the approved setting."}


def read_back_gap(plan: dict, names) -> str:
    """Round 149 corrections: why a Manage change cannot be read back at all
    ("" when read_manage can judge it): a create has no resource name until
    Google answers, and an edited ad (ads/) or a conversion action's counting
    (conversionActions/) has no readback table. A lost answer on such a
    change goes straight to a person's check."""
    if str((plan or {}).get("action") or "") == "update-account":
        return ""
    names = [str(n) for n in names or [] if n]
    if not names:
        return "a new item has no name to read until Google answers, so no read can find it"
    for name in names:
        m = _RESOURCE.fullmatch(name)
        if not m or not m.group(2) or m.group(2) not in TABLES:
            kind = (m.group(2) if m and m.group(2) else "this resource")
            return f"no read back exists for {kind}, so no read can confirm it"
    return ""


def read_manage(ctx, slug, client, rec, change, now):
    """READBACKS["manage"]: per plan action. A removal is verified when the
    resource is gone or removed; a status change when the status is the
    approved one; an edited ad when its headlines and descriptions are the
    approved text; an account setting when the account shows it; anything
    else created or linked when it is there and not removed."""
    why = LS.fence(client)
    if why:
        return {"state": "unreadable", "why": why}
    plan = _plan(change)
    action = str(plan.get("action") or (change.get("scope") or {}).get("action") or "")
    read = LS.reader(ctx, client)
    if action == "update-account":
        return _read_account(read, plan)
    names = [str(n) for n in ((change.get("receipt") or {}).get("resource_names") or []) if n]
    if not names:
        return {"state": "unreadable", "why": "The approval returned no resource name to read back."}
    account = LS.digits((client or {}).get("gads_customer_id"))
    observed = []
    for name in names[:10]:
        m = _RESOURCE.fullmatch(name)
        if not m or not m.group(2) or m.group(2) not in TABLES:
            return {"state": "unreadable", "why": f"No readback is written for {name[:120]}."}
        if account and m.group(1) != account:
            return {"state": "mismatch", "why": "The resource belongs to another account than this client's."}
        table, has_status = TABLES[m.group(2)]
        fields = [f"{table}.resource_name"] + ([f"{table}.status"] if has_status else [])
        if action == "edit-ad" and table == "ad_group_ad":
            fields += ["ad_group_ad.ad.responsive_search_ad.headlines", "ad_group_ad.ad.responsive_search_ad.descriptions"]
        rows = read(f"SELECT {', '.join(fields)} FROM {table} WHERE {table}.resource_name = '{name}'")
        obj = (rows[0].get(LS._camel(table)) or {}) if rows else None
        status = (obj or {}).get("status")
        gone = obj is None or status == "REMOVED"
        removal = action in REMOVALS or (action == "set-status" and plan.get("status") == "REMOVED")
        if removal and not gone:
            return {"state": "mismatch", "observed": {"resource": name, "status": status},
                    "why": "The account still shows what the approval removed."}
        if not removal and gone:
            return {"state": "mismatch", "observed": {"resource": name, "status": status or "absent"},
                    "why": "The account does not show what the approval changed."}
        if action == "set-status" and not removal and status and status != plan.get("status"):
            return {"state": "mismatch", "observed": {"resource": name, "status": status},
                    "why": f"The account shows {status.lower()}, not {str(plan.get('status')).lower()}."}
        if action == "create-ad":
            # Round 1014 (O6 slice A): the new ad is in the approved ad group
            # and paused, as every new ad is created.
            group = str(plan.get("adGroupId") or "")
            if table != "ad_group_ad" or not group or not str(m.group(3) or "").startswith(group + "~"):
                return {"state": "mismatch", "observed": {"resource": name},
                        "why": "The new ad is not in the approved ad group."}
            if not status:
                return {"state": "unreadable", "observed": {"resource": name},
                        "why": "The account shows the new ad, but its status could not be read."}
            if status != "PAUSED":
                return {"state": "mismatch", "observed": {"resource": name, "status": status},
                        "why": f"The account shows the new ad {str(status).lower()}, not paused."}
        if action == "edit-ad" and plan.get("headlines") and obj:
            ad = (obj.get("ad") or {}).get("responsiveSearchAd") or {}

            def texts(items):
                return sorted(str((x or {}).get("text") or "").strip() for x in items or [])
            if texts(ad.get("headlines")) != texts(plan.get("headlines")) or \
                    texts(ad.get("descriptions")) != texts(plan.get("descriptions")):
                return {"state": "mismatch", "observed": {"resource": name},
                        "why": "The ad's headlines or descriptions are not the approved text."}
        observed.append({"resource": name, "status": status or ("absent" if gone else "present")})
    return {"state": "verified", "observed": {"resources": observed},
            "why": "The account shows the change the approval made."}


def manage_level(scope: dict) -> tuple:
    """(level, ids) a Manage change is measured over: its ad groups for a
    change inside ad groups (a keyword, an ad, an ad group's status or
    link), else its campaigns."""
    groups, camps = LS._ids(scope.get("ad_group_ids")), LS._ids(scope.get("campaign_ids"))
    action = str(scope.get("action") or "")
    if groups and (action in ("set-status", "edit-ad", "create-ad", "add-keyword", "exclude-term", "link-asset", "unlink-asset")
                   or not camps):
        return "ad_group", groups
    if camps:
        return "campaign", camps
    return "", []


def measure_manage(ctx, slug, client, rec, change, now):
    """MEASURES["manage"]: the changed entity's campaign or ad group totals,
    cost, conversions and cost per conversion, before and after."""
    why = LS.fence(client)
    if why:
        return {"state": "unavailable", "why": why}
    scope = change.get("scope") or {}
    level, ids = manage_level(scope)
    if not ids:
        return {"state": "unavailable", "why": "The change carries no campaign or ad group to measure."}
    w = (change.get("measurement") or {}).get("windows") or {}
    b, f = w.get("baseline") or {}, w.get("followup") or {}
    read = LS.reader(ctx, client)
    f_end, complete = LS.clamp(f, now, LO._tz(scope.get("timezone")))
    base = LS.scope_totals(read, level, ids, b.get("start"), b.get("end"))
    if f_end < str(f.get("start")):
        return {"state": "provisional", "baseline": base, "followup": {"start": f.get("start"), "end": f.get("end")},
                "why": "The follow up window has not started yet."}
    return {"state": "mature" if complete else "provisional", "baseline": base,
            "followup": LS.scope_totals(read, level, ids, f.get("start"), f_end), "why": "read"}


# ------------------------------------------------------------------ both ways (L32)

_APPROVAL = re.compile(r"[0-9a-f]{64}")


def _approval(db, slug: str, approval_id: str) -> dict | None:
    if not _APPROVAL.fullmatch(str(approval_id or "")):
        return None
    try:
        snap = db.collection("manage_change_approvals").document(approval_id).get()
    except Exception:  # noqa: BLE001 - unread is unknown, never invented
        return None
    held = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    if not held or held.get("slug") != slug:
        return None
    return {"status": held.get("status"), "origin": held.get("origin"),
            "action": (held.get("plan") or {}).get("action"), "actor": held.get("actor"),
            "resource_names": ((held.get("result") or {}).get("resourceNames") or [])}


def trace(db, slug: str, *, run_id: str = "", loop_id: str = "") -> dict:
    """One mutation both ways. With run_id (a write_log row's), the follow up
    and the change that hold it; with loop_id, every change on that follow
    up. Each item carries the approval it came through (its origin and
    status), the readback and the measurement."""
    items = []
    run_id = str(run_id or "")[:120]
    try:
        recs = LO.list_loops(db, slug) if run_id else [r for r in [LO.get(db, slug, str(loop_id)[:64])] if r]
    except Exception:  # noqa: BLE001
        return {"items": [], "state": "unavailable"}
    for rec in recs:
        for c in rec.get("changes") or []:
            if run_id and c.get("run_id") != run_id:
                continue
            rb, m = c.get("readback") or {}, c.get("measurement") or {}
            items.append({"loop": rec.get("id"), "kind": rec.get("kind"), "key": rec.get("key"),
                          "title": rec.get("title"), "change": c.get("id"), "change_kind": c.get("kind"),
                          "path": c.get("path"), "run_id": c.get("run_id"),
                          "approval_id": (c.get("receipt") or {}).get("approval_id"),
                          "approval": _approval(db, slug, (c.get("receipt") or {}).get("approval_id")),
                          "resource_names": (c.get("receipt") or {}).get("resource_names") or [],
                          "readback": rb.get("state"), "measurement": m.get("state"), "result": m.get("result"),
                          "sentence": m.get("why"), "finding": c.get("finding_id"),
                          "href": f"/c/{urllib.parse.quote(slug)}/loops/{urllib.parse.quote(str(rec.get('id')))}"})
    return {"items": items, "state": "complete"}


PRODUCERS = (("setup", setup), ("manage_writes", manage_writes), ("reach", reach))
READBACKS = {"manage": read_manage, "bid_modifier": read_bid_modifier}
MEASURES = {"manage": measure_manage, "bid_modifier": measure_bid_modifier}
