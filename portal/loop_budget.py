"""Budgets as follow ups (round 132, WS-B's module: L17).

Round 124's pacing producer moved here from loop_producers.py
(loop_producers.pacing still names it, so older callers keep working). Round
132 builds the whole budget circle on the engine (loops.py) without touching
the engine:

  evidence     pacing(): a budget line under or over pace on a completed day,
               now with the campaign's cost per goal, its budget lost
               impression share (Google) and the plan revision beside it, and
               the reviewed findings about earlier budget changes it cites
  decision     a person reviews the plan (/c/<slug>/budgets); the intents
               (budgets.platform_change_intents) carry the campaign id, the
               findings they cite and the last measured result, and nothing
               changes an amount by itself
  action       the budget approval (app.client_budget_apply), one campaign at a
               time with its confirmation, writes with run id "bg_" + uuid and
               then record_apply() records the change on the pacing loop
               (opening it from the current pacing line when none is on record)
  readback     read_budget(): Google campaign_budget.amount_micros, Meta
               daily_budget or lifetime_budget by a Graph GET, against the
               after value; a different amount reopens the loop
  measurement  measure_budget(): 14 days against the 14 before, lag 7, over
               the fixed scope (the campaign, its budget resource): cost per
               goal (lower is better), goal results and spend per day, and for
               Google the budget lost impression share. Spend per day is the
               mechanism check: when it did not move with the change, the
               budget did not bind and nothing is concluded. Meta results count
               only when the goal's Meta action is resolved. Another budget
               mark on the same campaign confounds the result (the engine)
  finding      the engine makes a candidate of a mature result; a person
               accepts it; the next intents for that campaign cite it

A readback and a measure are fn(ctx, slug, client, rec, change, now) -> dict
and run with loops.readonly(ctx): reads only (PASS3-ENGINE.md). Money stays in
the ad account's own currency and is never added across currencies; a value
that could not be read is None, never zero.
"""
from __future__ import annotations

import datetime as dt
import re
import sys
from decimal import Decimal, InvalidOperation

try:
    import loops as LO
except ImportError:  # pragma: no cover - package layout
    from portal import loops as LO

# How a budget change is measured. The volume is the goal's results; under
# ten in either window is inconclusive (the engine says so).
BUDGET_SPEC = {"metric": "cost_per_goal", "label": "cost per goal", "better": "lower", "window_days": 14,
               "lag_days": 7, "min_volume": 10, "band": 0.10, "volume": "goal results",
               "secondary": ["goal_per_day", "spend_per_day", "budget_lost_is"]}
# Spend per day has to move at least this much, in the change's direction,
# for the budget to count as binding.
BIND_BAND = 0.05
PLATFORM_WORD = {"gads": "Google Ads", "google": "Google Ads", "meta": "Meta"}
_BUDGET_RES = re.compile(r"customers/\d+/campaignBudgets/\d+")
_ID = re.compile(r"[0-9]{1,24}")


# ------------------------------------------------------------------ small helpers

def _prm(name, value, kind="STRING") -> dict:
    return {"name": name, "parameterType": {"type": kind}, "parameterValue": {"value": str(value)}}


def _p(dash) -> str:
    return f"{getattr(dash, 'GCP_PROJECT', '') or ''}.{getattr(dash, 'BQ_DATASET', '') or 'sept_reporting'}"


def _num(value):
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def _dec(value):
    try:
        if isinstance(value, bool) or value in (None, ""):
            return None
        out = Decimal(str(value))
        return out if out.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _day(value):
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _tz(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(name)) if name else dt.timezone.utc
    except Exception:  # noqa: BLE001 - an unknown zone reads in UTC and says nothing wrong
        return dt.timezone.utc


def money(value, currency: str) -> str:
    """One amount in its own currency, or "not read". Never a guessed symbol."""
    v = _num(value)
    if v is None:
        return "not read"
    code = str(currency or "").upper()
    return f"{code} {v:,.2f}" if code else f"{v:,.2f}"


def _pct(value) -> str:
    v = _num(value)
    if v is None:
        return "not read"
    return f"{v * 100:.0f}%" if v <= 1 else f"{v:.0f}%"


def _fence(client: dict, platform: str) -> str:
    """Why a live read of this platform is not made for this client, or "".
    A client that reads only some campaigns of a shared account gets no live
    read of the account from here (src/accounts.write_refusal, the same rule
    studio_host._gads_search applies)."""
    try:
        from src import accounts
    except ImportError:  # pragma: no cover - layout
        return ""
    try:
        return accounts.write_refusal(client or {}, "meta" if platform == "meta" else "gads")
    except Exception as exc:  # noqa: BLE001 - an unreadable scope refuses
        return f"The client's account scope could not be read ({type(exc).__name__})."


def _goal(ctx, slug) -> dict:
    """The effective goal the Brain's briefing holds (clients/<slug>/brain/
    briefing), read only. {} when it cannot be read."""
    try:
        snap = ctx["db"].collection("clients").document(slug).collection("brain").document("briefing").get()
        doc = snap.to_dict() if getattr(snap, "exists", False) else None
        return dict((doc or {}).get("effective_goal") or {})
    except Exception:  # noqa: BLE001 - unread goal: nothing is counted for Meta
        return {}


# ------------------------------------------------------------------ the warehouse reads

def campaign_totals(dash, token, slug: str, platform: str, start, end, *, cid: str = "", action: str = "") -> dict | None:
    """{campaign id: {cost, results, days, currency, currencies, lost_is}} over
    start to end from the warehouse (gads_campaigns, or meta_campaigns with
    meta_actions for `action`). None when the read failed; a campaign with no
    rows is absent (not zero). Meta results are None without an action."""
    rows_fn = getattr(dash, "_rows", None)
    if rows_fn is None or not start or not end:
        return None
    p = _p(dash)
    params = [_prm("slug", slug), _prm("s", start, "DATE"), _prm("e", end, "DATE")]
    one = ""
    if cid:
        if not _ID.fullmatch(str(cid)):
            return None
        one = " AND campaign_id=@cid"
        params.append(_prm("cid", cid))
    out: dict = {}
    try:
        if platform in ("gads", "google"):
            rows = rows_fn(
                f"SELECT campaign_id AS id, SUM(cost) AS cost, SUM(conversions) AS conv, "
                f"SUM(IF(search_budget_lost_impression_share IS NULL, 0, search_budget_lost_impression_share * cost)) "
                f"AS lost_w, SUM(IF(search_budget_lost_impression_share IS NULL, 0, cost)) AS lost_cost, "
                f"COUNT(DISTINCT date) AS days, UPPER(ANY_VALUE(customer_currency_code)) AS cur, "
                f"COUNT(DISTINCT UPPER(IFNULL(customer_currency_code, ''))) AS curs "
                f"FROM `{p}.gads_campaigns` WHERE client_slug=@slug AND date BETWEEN @s AND @e{one} "
                f"GROUP BY campaign_id", params, token)
            for r in rows or []:
                lost_cost = _num(r.get("lost_cost"))
                out[str(r.get("id") or "")] = {
                    "cost": _num(r.get("cost")), "results": _num(r.get("conv")), "days": int(_num(r.get("days")) or 0),
                    "currency": str(r.get("cur") or "").upper(), "currencies": int(_num(r.get("curs")) or 0),
                    "lost_is": (_num(r.get("lost_w")) / lost_cost) if lost_cost else None}
        else:
            rows = rows_fn(
                f"SELECT campaign_id AS id, SUM(spend) AS cost, COUNT(DISTINCT date) AS days, "
                f"UPPER(ANY_VALUE(currency)) AS cur, COUNT(DISTINCT UPPER(IFNULL(currency, ''))) AS curs "
                f"FROM `{p}.meta_campaigns` WHERE client_slug=@slug AND date BETWEEN @s AND @e{one} "
                f"GROUP BY campaign_id", params, token)
            for r in rows or []:
                out[str(r.get("id") or "")] = {
                    "cost": _num(r.get("cost")), "results": None, "days": int(_num(r.get("days")) or 0),
                    "currency": str(r.get("cur") or "").upper(), "currencies": int(_num(r.get("curs")) or 0),
                    "lost_is": None}
            if action and out:
                acts = rows_fn(
                    f"SELECT campaign_id AS id, SUM(actions) AS n FROM `{p}.meta_actions` "
                    f"WHERE client_slug=@slug AND action_type=@act AND date BETWEEN @s AND @e{one} "
                    f"GROUP BY campaign_id", params + [_prm("act", action)], token)
                got = {str(r.get("id") or ""): _num(r.get("n")) for r in acts or []}
                for k, v in out.items():
                    # The action read answered: a campaign with no row for the
                    # action recorded none of it in the window.
                    v["results"] = got.get(k) if got.get(k) is not None else 0.0
    except Exception:  # noqa: BLE001 - an unread warehouse is None, never zero
        return None
    out.pop("", None)
    return out


# ------------------------------------------------------------------ pacing (the producer)

def _findings_for(db, slug, cid: str, today) -> list:
    """The reviewed findings about budget changes on this campaign (usable
    now: accepted, not expired, not contested)."""
    try:
        import findings as F
    except ImportError:  # pragma: no cover
        from portal import findings as F
    try:
        held = F.list_findings(db, slug)
    except Exception:  # noqa: BLE001 - unread knowledge cites nothing
        return []
    items = F.for_prompt(held, 20, slug=slug, today=today, premises=None,
                         applies={"kinds": ["pacing", "manage_change"], "campaign_ids": [cid]})
    return [it for it in items if cid in {str(x) for x in ((it.get("applies_to") or {}).get("campaign_ids") or [])}
            and ((it.get("applies_to") or {}).get("change_kind") == "budget"
                 or (it.get("applies_to") or {}).get("kind") == "pacing")]


def _line_sighting(slug, p, line, view, *, account="", tz="", facts=None, lines=None, cites=None) -> dict:
    """The pacing sighting for one line (any tone: the producer sends only
    lines under or over pace; the budget approval opens a loop from the
    current line whatever its tone)."""
    key = str(line.get("id") or "")
    cid = key.split(":", 1)[1] if ":" in key else ""
    tone = line.get("tone")
    href = f"/c/{slug}/budgets?platform={p}"
    word = {"warn": "under pace", "neg": "over pace", "pos": "on pace"}.get(tone, str(line.get("status") or "pacing"))
    plan = (view or {}).get("plan") or {}
    scope = {"platform": p, "line": key, "period": [line.get("start"), line.get("end")]}
    if account:
        scope["account"] = account
    if tz:
        scope["timezone"] = tz
    if cid and cid != "account":
        scope["campaign_id"], scope["campaign_ids"] = cid, [cid]
    f = {"status": line.get("status"), "ratio": line.get("ratio"), "spent": line.get("spent"),
         "budget": line.get("budget"), "expected": line.get("expected"), "through": line.get("through"),
         "plan_revision": plan.get("revision")}
    f.update(facts or {})
    s = {"kind": "pacing", "key": key, "severity": "medium",
         "title": f"{line.get('label')}: {word}",
         "sentence": (f"{line.get('label')} has spent {line.get('spent')} of {line.get('budget')} through "
                      f"{line.get('through')}, {line.get('ratio')} of what the plan expects by now "
                      f"({line.get('expected')})."),
         "lines": [f"Period {line.get('start')} to {line.get('end')}; daily to finish {line.get('daily')}; "
                   f"projected {line.get('forecast')}.", str(line.get("detail") or "")] + list(lines or []),
         "scope": scope, "facts": f,
         # The premise is round 124's (status and period): the plan revision
         # is a fact beside it, so a line marked not a problem is not reopened
         # by this round's extra facts.
         "premise": {"status": line.get("status"), "period": [line.get("start"), line.get("end")]},
         "recommend": {"kind": "budget_review", "automatic": False,
                       "label": "Review the budget plan and approve a change if one is needed", "href": href},
         "links": {"budget": href, "pacing": f"/c/{slug}/pacing"}}
    if cid and cid != "account":
        s["measure"] = dict(BUDGET_SPEC, currency=str(plan.get("currency") or ""))
        s["cites"] = list(cites or [])
    return s


def _account_of(doc: dict, platform: str) -> str:
    block = (doc or {}).get(platform) or {}
    raw = block.get("customer_id") if platform == "gads" else block.get("ad_account_id")
    return re.sub(r"\D", "", str(raw or ""))


# Round 1029 (circles audit Dec 5, rank 6): with meta_budget_send off the
# Budgets page refuses a Meta send (round 1011), so a Meta pacing follow up
# is a task for Meta Ads Manager instead of a Fix it that leads there.
META_SEND_OFF_TASK = "Meta budget changes are off for this client, so change this budget in Meta Ads Manager."


def _meta_send_on(host, client) -> bool:
    """Round 1029 (circles audit Dec 5, rank 6): the round 1011 switch
    (meta_budget_send), read by the host's own reader when it has one (the
    portal's _meta_budget_send_on), otherwise the same way that reader does.
    A read that fails is off: no Fix it link."""
    try:
        reader = getattr(host, "_meta_budget_send_on", None)
        if callable(reader):
            return bool(reader(client))
        try:
            import meta_manage as _mm, studio_host as _sh
        except ImportError:  # pragma: no cover - package layout
            from portal import meta_manage as _mm, studio_host as _sh
        return bool(_sh._truthy((client or {}).get(_mm.SEND_FLAG)))
    except Exception:  # noqa: BLE001 - unread switch: off
        return False


def _as_meta_task(s: dict) -> dict:
    """Round 1029 (circles audit Dec 5, rank 6): the sighting's next step as
    an external task in Meta Ads Manager, with no action toward Budgets."""
    s["recommend"] = {"kind": "external_task", "automatic": False, "screen": "Meta Ads Manager", "href": "",
                      "label": META_SEND_OFF_TASK}
    s["links"] = {k: v for k, v in (s.get("links") or {}).items() if k != "budget"}
    return s


def pacing(ctx, slug, client, parts, now):
    host = ctx.get("host")
    services = getattr(host, "_pacing_services", None) or {}
    if not services:
        return {"read": "unavailable", "kinds": ["pacing"], "sightings": []}
    try:
        import pacing as PA
    except ImportError:  # pragma: no cover
        from portal import pacing as PA
    doc = dict(host._client_doc(slug) or {}, slug=slug)
    parts = parts if isinstance(parts, dict) else {}
    out = {"read": "complete", "kinds": ["pacing"], "sightings": [], "cleared": {}, "applicable": [],
           "retired": {}, "retire_why": "The pacing line is no longer in the budget plan."}
    db = ctx.get("db")
    try:
        held = {r.get("id"): r for r in LO.list_loops(db, slug)} if db is not None else {}
    except Exception:  # noqa: BLE001 - the last measured line is extra, never required
        held = {}
    goal = parts.get("effective_goal") or {}
    meta_send = None   # Round 1029 (circles audit Dec 5, rank 6): read once, only for a Meta line
    for p in services["platforms"](doc):
        spend = services["read"](doc, p)
        if (spend or {}).get("state") not in ("ok",):
            out["read"] = "partial"
            continue
        view = PA.build(doc, p, spend, now=now)
        plan = view.get("plan") or {}
        tz = str(plan.get("timezone") or doc.get("tz") or (client or {}).get("tz") or "")
        account = _account_of(doc, p)
        cur = str(plan.get("currency") or "")
        acct_line = view.get("account") or {}
        action = str(goal.get("meta_action") or "") if (p == "meta" and goal.get("meta_resolved")) else ""
        totals = campaign_totals(ctx.get("dash"), ctx.get("token"), slug, p, acct_line.get("start"),
                                 acct_line.get("through"), action=action) if acct_line.get("through") else None
        today = now.astimezone(_tz(tz)).date()
        for line in [acct_line, *view.get("campaigns", [])]:
            key = str(line.get("id") or "")
            if not key:
                continue
            out["applicable"].append(key)
            if line.get("ended"):
                out["retired"][key] = (f"The budget period ended on {line.get('end')} at {line.get('ratio')} of "
                                       f"expected spend ({line.get('status')}).")
                continue
            tone = line.get("tone")
            if tone == "pos":
                out["cleared"][key] = (f"{line.get('label')} reads on pace through {line.get('through')}: "
                                       f"{line.get('ratio')} of expected spend.")
            elif tone in ("warn", "neg"):
                cid = key.split(":", 1)[1] if ":" in key else ""
                facts, extra, cites = {}, [], []
                if cid and cid != "account":
                    t = (totals or {}).get(cid) if totals is not None else None
                    facts, extra = _campaign_facts(p, t, totals is not None, cur, action, goal)
                    cites = [it["id"] for it in _findings_for(db, slug, cid, today)] if db is not None else []
                    rec = held.get(LO.loop_id(slug, "pacing", key))
                    last = result_line(rec) if rec else ""
                    if last:
                        extra.append("Last budget change: " + last)
                s = _line_sighting(slug, p, line, view, account=account, tz=tz, facts=facts, lines=extra,
                                   cites=cites)
                if p == "meta":
                    if meta_send is None:
                        meta_send = _meta_send_on(host, client)
                    if not meta_send:
                        s = _as_meta_task(s)
                out["sightings"].append(s)
    return out


def _campaign_facts(p, t, read, cur, action, goal) -> tuple:
    """(facts, lines) for one campaign line: cost per goal, goal results,
    budget lost impression share (Google), in the account's currency."""
    facts = {"currency": cur, "cost_per_goal": None, "goal_results": None, "goal_spend": None,
             "search_budget_lost_impression_share": None}
    if not read:
        return facts, ["Cost per goal: the warehouse could not be read."]
    if not t:
        return facts, ["Cost per goal: no campaign rows in the plan period so far."]
    if t.get("currencies", 1) > 1 or (cur and t.get("currency") and t["currency"] != cur):
        return facts, [f"Cost per goal: the campaign's rows are in {t.get('currency') or 'another currency'}, "
                       f"not {cur}; not shown."]
    facts["goal_spend"] = t.get("cost")
    lines = []
    if p == "meta" and not action:
        lines.append("Cost per goal: the goal's Meta action is not resolved, so Meta results are not counted.")
    else:
        facts["goal_results"] = t.get("results")
        if t.get("results"):
            facts["cost_per_goal"] = round(t["cost"] / t["results"], 4) if t.get("cost") is not None else None
        lines.append(f"Cost per goal so far: {money(facts['cost_per_goal'], cur)} "
                     f"({(t.get('results') or 0):,.0f} {'conversions' if p == 'gads' else 'goal results'}).")
    if p == "gads":
        facts["search_budget_lost_impression_share"] = t.get("lost_is")
        lines.append(f"Search impression share lost to budget: {_pct(t.get('lost_is'))}.")
    return facts, lines


# ------------------------------------------------------------------ readback

def read_budget(ctx, slug, client, rec, change, now):
    """The campaign budget read back from the account against the change's
    after value. Google: campaign_budget.amount_micros of the budget resource.
    Meta: the campaign's daily_budget or lifetime_budget, by a Graph GET."""
    scope = change.get("scope") or {}
    after = change.get("after") or {}
    plat = str(scope.get("platform") or "")
    cur = str(scope.get("currency") or "")
    if plat in ("gads", "google"):
        why = _fence(client, "gads")
        if why:
            return {"state": "unreadable", "why": why}
        names = (change.get("receipt") or {}).get("resource_names") or []
        resource = str(scope.get("resource") or next((n for n in names if "/campaignBudgets/" in str(n)), ""))
        plan = after.get("plan") if isinstance(after.get("plan"), dict) else {}
        want = after.get("amount_micros") if after.get("amount_micros") is not None else plan.get("amountMicros")
        if not _BUDGET_RES.fullmatch(resource) or _num(want) is None:
            return {"state": "unreadable", "why": "The change does not name its budget resource and new amount."}
        search = ctx.get("search")
        if not search:
            return {"state": "unreadable", "why": "Google Ads cannot be read from this pass."}
        rows = search(client, "SELECT campaign_budget.resource_name, campaign_budget.amount_micros FROM campaign_budget "
                              f"WHERE campaign_budget.resource_name = '{resource}'", timeout=(4, 20))
        if not rows:
            return {"state": "unreadable", "why": "The budget was not returned by the account."}
        got = _num(((rows[0] or {}).get("campaignBudget") or {}).get("amountMicros"))
        if got is None:
            return {"state": "unreadable", "why": "The account returned the budget without its amount."}
        observed = {"resource": resource, "amount_micros": int(got)}
        if int(got) == int(_num(want)):
            return {"state": "verified", "observed": observed,
                    "why": f"The account shows the daily budget at {money(got / 1e6, cur)}."}
        return {"state": "mismatch", "observed": observed,
                "why": f"The account shows {money(got / 1e6, cur)}, not {money(_num(want) / 1e6, cur)}."}
    if plat == "meta":
        why = _fence(client, "meta")
        if why:
            return {"state": "unreadable", "why": why}
        cid = str(scope.get("campaign_id") or (scope.get("campaign_ids") or [""])[0])
        field = str(after.get("field") or "daily_budget")
        want = _num(after.get("amount_minor"))
        if not _ID.fullmatch(cid) or field not in ("daily_budget", "lifetime_budget") or want is None:
            return {"state": "unreadable", "why": "The change does not name its campaign and new amount."}
        graph = ctx.get("graph")
        if not graph:
            return {"state": "unreadable", "why": "Meta cannot be read from this pass."}
        node = graph(client)("GET", cid, {"fields": "id,account_id,daily_budget,lifetime_budget"}) or {}
        acct = str((client or {}).get("meta_ad_account_id") or "").removeprefix("act_")
        if acct and str(node.get("account_id") or "") not in ("", acct):
            return {"state": "unreadable", "why": "The campaign read back belongs to another ad account."}
        got = _num(node.get(field))
        if got is None:
            return {"state": "unreadable", "why": f"Meta returned the campaign without its {field.replace('_', ' ')}."}
        observed = {"campaign_id": cid, field: int(got)}
        if int(got) == int(want):
            return {"state": "verified", "observed": observed,
                    "why": f"Meta shows the {field.replace('_', ' ')} as set."}
        return {"state": "mismatch", "observed": observed,
                "why": f"Meta shows {int(got)} in minor units, not {int(want)}."}
    return {"state": "unreadable", "why": "The change does not say which platform it was made on."}


# ------------------------------------------------------------------ measurement

def _amounts(change) -> tuple:
    """(before, after) budget amounts as numbers in the account currency."""
    b, a = change.get("before") or {}, change.get("after") or {}

    def one(x):
        v = _dec(x.get("amount"))
        if v is None and x.get("amount_micros") is not None:
            v = _dec(x.get("amount_micros"))
            v = v / Decimal(1000000) if v is not None else None
        return v
    return one(b), one(a)


def _window_values(t, read: bool, start, end, *, platform, currency, action_ok: bool) -> dict:
    s, e = _day(start), _day(end)
    days = ((e - s).days + 1) if s and e and e >= s else None
    out = {"start": str(start), "end": str(end), "days": days, "days_read": 0, "currency": currency,
           "spend": None, "goal_results": None, "volume": None, "cost_per_goal": None, "spend_per_day": None,
           "goal_per_day": None}
    if platform in ("gads", "google"):
        out["budget_lost_is"] = None
    if not read:
        out["note"] = "The warehouse could not be read for these days."
        return out
    if not t or not t.get("days"):
        out["note"] = "No rows for the campaign in these days: not read as zero."
        return out
    out["days_read"] = t["days"]
    if t.get("currencies", 1) > 1 or (currency and t.get("currency") and t["currency"] != currency):
        out["note"] = (f"The rows are in {t.get('currency') or 'more than one currency'}, not {currency}; "
                       f"money in different currencies is never compared.")
        return out
    cost = t.get("cost")
    out["spend"] = cost
    out["spend_per_day"] = round(cost / days, 4) if cost is not None and days else None
    if platform in ("gads", "google"):
        out["budget_lost_is"] = t.get("lost_is")
    if not action_ok:
        out["note"] = "The goal's Meta action is not resolved, so Meta results are not counted."
        return out
    res = t.get("results")
    out["goal_results"] = res
    out["volume"] = res
    out["goal_per_day"] = round(res / days, 4) if res is not None and days else None
    if res and cost is not None:
        out["cost_per_goal"] = round(cost / res, 4)
    return out


def measure_budget(ctx, slug, client, rec, change, now):
    """Cost per goal over the fixed scope, the 14 days before the change
    against the 14 after (the engine's windows), from the warehouse. The
    engine computes the verdict and the confounders; this reads."""
    scope = change.get("scope") or {}
    m = change.get("measurement") or {}
    w = m.get("windows") or {}
    plat = str(scope.get("platform") or "")
    cid = str(scope.get("campaign_id") or (scope.get("campaign_ids") or [""])[0])
    cur = str(scope.get("currency") or "").upper()
    b, f = w.get("baseline") or {}, w.get("followup") or {}
    if not _ID.fullmatch(cid) or not b or not f:
        return {"state": "unavailable", "why": "The change does not carry its campaign and windows."}
    today = now.astimezone(_tz(scope.get("timezone"))).date()
    f_start, f_end = _day(f.get("start")), _day(f.get("end"))
    last = min(f_end, today - dt.timedelta(days=1)) if f_end else None
    if not f_start or not last or last < f_start:
        return {"state": "unavailable", "why": "No completed day after the change yet."}
    action, action_ok = "", True
    if plat == "meta":
        action = str(scope.get("goal_action") or "")
        if not action:
            g = _goal(ctx, slug)
            action = str(g.get("meta_action") or "") if g.get("meta_resolved") else ""
        action_ok = bool(action)
    dash, token = ctx.get("dash"), ctx.get("token")
    tb = campaign_totals(dash, token, slug, plat, b.get("start"), b.get("end"), cid=cid, action=action)
    tf = campaign_totals(dash, token, slug, plat, f.get("start"), last.isoformat(), cid=cid, action=action)
    if tb is None and tf is None:
        return {"state": "unavailable", "why": "The warehouse could not be read."}
    base = _window_values((tb or {}).get(cid), tb is not None, b.get("start"), b.get("end"), platform=plat,
                          currency=cur, action_ok=action_ok)
    foll = _window_values((tf or {}).get(cid), tf is not None, f.get("start"), last.isoformat(), platform=plat,
                          currency=cur, action_ok=action_ok)
    before_amt, after_amt = _amounts(change)
    direction = 0 if before_amt is None or after_amt is None or before_amt == after_amt else (
        1 if after_amt > before_amt else -1)
    bs, fs = base.get("spend_per_day"), foll.get("spend_per_day")
    if direction and bs is not None and fs is not None:
        rel = (fs - bs) / bs if bs else (1.0 if fs > 0 else 0.0)
        bound = rel * direction > BIND_BAND
        foll["bind"] = bound
        if not bound:
            foll["cost_per_goal"] = None
            foll["note"] = (f"The budget did not bind: spend per day went from {money(bs, cur)} to {money(fs, cur)} "
                            f"({rel:+.0%}), not {'up' if direction > 0 else 'down'} with the change, so its cost per "
                            f"goal after it is not read as its result.")
    state = "mature" if today > f_end else "provisional"
    return {"state": state, "baseline": base, "followup": foll,
            "why": foll.get("note") or base.get("note") or f"Read {base['start']} to {foll['end']} from the warehouse."}


# ------------------------------------------------------------------ what the pages show

def _budget_change(rec) -> dict | None:
    for c in reversed((rec or {}).get("changes") or []):
        if c.get("kind") == "budget":
            return c
    return None


def result_line(rec, change=None) -> str:
    """One sentence for the pacing card and the budget workspace: where the
    latest budget change stands, or its measured result. Never lift."""
    c = change or _budget_change(rec)
    if not c:
        return ""
    rb, m = c.get("readback") or {}, c.get("measurement") or {}
    day = c.get("applied_day") or ""
    head = f"Budget change of {day}"
    state = m.get("state")
    if rb.get("state") in ("pending", "uncertain"):
        return f"{head}: reading it back from the account."
    if rb.get("state") == "mismatch":
        return f"{head}: the account does not show it. {rb.get('why') or ''}".strip()
    if rb.get("state") == "unverified":
        return f"{head}: it could not be read back, so nothing is measured."
    if state in ("mature", "inconclusive"):
        note = (m.get("followup") or {}).get("note") if isinstance(m.get("followup"), dict) else ""
        text = m.get("why") or ""
        if note and (m.get("followup") or {}).get("bind") is False:
            text = f"Inconclusive: {note[:1].lower() + note[1:]} {LO.OBSERVED[:1].upper() + LO.OBSERVED[1:]}."
        extra = ""
        bl, fl = (m.get("baseline") or {}).get("budget_lost_is"), (m.get("followup") or {}).get("budget_lost_is")
        if bl is not None or fl is not None:
            extra = f" Search impression share lost to budget: {_pct(bl)} before, {_pct(fl)} after."
        return f"{head}: {text}{extra}"
    if state == "provisional":
        prev = (m.get("preview") or {}).get("why") or ""
        return f"{head}: measured from {m.get('first_read')}, mature on {m.get('mature_on')}. {prev}".strip()
    if state == "scheduled":
        return f"{head}: read back; measured from {m.get('first_read')}, mature on {m.get('mature_on')}."
    if state == "cancelled":
        return f"{head}: {m.get('why') or 'not measured'}"
    return f"{head}: {state or 'recorded'}."


def last_measured(rec) -> dict | None:
    """The last budget change on a pacing loop, for an intent: its line, its
    state and its result."""
    c = _budget_change(rec)
    if not c:
        return None
    m = c.get("measurement") or {}
    return {"line": result_line(rec, c), "state": m.get("state") or (c.get("readback") or {}).get("state"),
            "result": m.get("result"), "applied_day": c.get("applied_day"), "run_id": c.get("run_id"),
            "loop_id": (rec or {}).get("id"), "finding_id": c.get("finding_id")}


def intent_context(db, slug: str, platform: str, plan: dict, *, today=None) -> tuple:
    """(knowledge, measured) for budgets.platform_change_intents: the reviewed
    findings about budget changes on the plan's campaigns (findings.
    context_for), and each campaign's last measured budget change. An
    unreadable store gives no knowledge and no lines, never a guess."""
    try:
        import findings as F
    except ImportError:  # pragma: no cover
        from portal import findings as F
    cids = [str(a.get("campaign_id") or "") for a in (plan or {}).get("allocations") or [] if a.get("campaign_id")]
    today = today or dt.date.today()
    premises = None
    try:
        try:
            import optimization_context as OC
        except ImportError:  # pragma: no cover
            from portal import optimization_context as OC
        cur = F.premises_of(OC.read(db, slug))
        premises = {"goal_event": cur["goal_event"]} if cur.get("goal_event") else None
    except Exception:  # noqa: BLE001 - premises unread: only a finding's other checks apply
        premises = None
    knowledge = F.context_for(db, slug, tool="budget", scope={"kinds": ["pacing", "manage_change"],
                                                              "campaign_ids": cids},
                              today=today, premises=premises) if cids else {"items": [], "fingerprint": "",
                                                                             "state": "complete", "tool": "budget"}
    measured = {}
    for cid in cids:
        try:
            rec = LO.get(db, slug, LO.loop_id(slug, "pacing", f"{platform}:{cid}"))
        except Exception:  # noqa: BLE001
            rec = None
        line = last_measured(rec) if rec else None
        if line:
            measured[cid] = line
    return knowledge, measured


# ------------------------------------------------------------------ the budget approval's hook

def _current_sighting(host, slug, platform, cid, doc, client, now) -> dict | None:
    """The current pacing line of this campaign as a sighting, to open the
    loop when none is on record. None when it cannot be built."""
    try:
        import pacing as PA
    except ImportError:  # pragma: no cover
        from portal import pacing as PA
    services = getattr(host, "_pacing_services", None) or {}
    if not services:
        return None
    d = dict(doc or {}, slug=slug)
    view = PA.build(d, platform, services["read"](d, platform), now=now)
    key = f"{platform}:{cid}"
    line = next((ln for ln in view.get("campaigns") or [] if str(ln.get("id")) == key), None)
    if not line:
        return None
    plan = view.get("plan") or {}
    return _line_sighting(slug, platform, line, view, account=_account_of(d, platform),
                          tz=str(plan.get("timezone") or d.get("tz") or (client or {}).get("tz") or ""))


def record_apply(host, slug: str, *, platform: str, intent: dict, plan: dict, doc: dict, client: dict, run_id: str,
                 names: list, answer: str, actor: str, now=None, lost: tuple | None = None,
                 outcome: dict | None = None) -> dict | None:
    """After the budget approval wrote the change (and write_log recorded it
    with the same run id): record it on the pacing loop of that campaign,
    opening the loop from the current pacing line when none is on record.
    Returns the loop, or None (kept in the outbox for the next pass, or
    refused). Never raises into the route.

    Round 149: `lost` = (write_log action, customer id) when the platform's
    answer to the real send was lost. The change is recorded with delivery
    unknown (lost_answers.mark): read_budget settles it, the engine writes
    the closing write_log row, and nothing is measured unless the read shows
    it landed. `outcome` as loop_hooks.record_change fills it ("saved",
    "kept", "refused" or "lost"); a failure before the record is "lost"."""
    out = outcome if isinstance(outcome, dict) else {}
    try:
        try:
            import loop_hooks as LH
        except ImportError:  # pragma: no cover
            from portal import loop_hooks as LH
        now = now or dt.datetime.now(dt.timezone.utc)
        intent = intent or {}
        cid = str(intent.get("campaign_id") or (intent.get("target_id") if platform == "meta" else "") or "")
        if not cid:
            out["state"] = "lost"
            return None
        cur = str(intent.get("currency") or "").upper()
        before, after = dict(intent.get("before") or {}), dict(intent.get("after") or {})
        b_amt, a_amt = _dec(before.get("amount")), _dec(after.get("amount"))
        tz = str((plan or {}).get("timezone") or (client or {}).get("tz") or "")
        account = str(intent.get("account_id") or "")
        scope = {"platform": platform, "account": re.sub(r"\D", "", account), "timezone": tz, "campaign_id": cid,
                 "campaign_ids": [cid], "currency": cur}
        if platform == "gads":
            scope["resource"] = str(intent.get("target_id") or "")
            b_val = {"amount": str(before.get("amount")),
                     "amount_micros": int(b_amt * 1000000) if b_amt is not None else None}
            a_val = {"amount": str(after.get("amount")), "amount_micros": after.get("amount_micros")}
        else:
            scope["resource"] = (names or [f"act_{account}/campaigns/{cid}"])[0]
            field = "lifetime_budget" if intent.get("operation") == "update_campaign_lifetime_budget" else "daily_budget"
            try:
                import budgets as B
            except ImportError:  # pragma: no cover
                from portal import budgets as B
            scale = Decimal(10) ** B.CURRENCY_SCALES.get(cur, 2)
            b_val = {"amount": str(before.get("amount")), "field": field,
                     "amount_minor": int(b_amt * scale) if b_amt is not None else None}
            a_val = {"amount": str(after.get("amount")), "field": field, "amount_minor": after.get("amount_minor")}
            try:
                g = _goal({"db": host._db()}, slug)
                if g.get("meta_resolved") and g.get("meta_action"):
                    scope["goal_action"] = str(g["meta_action"])[:80]
            except Exception:  # noqa: BLE001 - resolved at measure time instead
                pass
        a_val.update(plan_revision=(plan or {}).get("revision"), operation=intent.get("operation"))
        change = {"kind": "budget", "path": "budget_apply", "run_id": run_id,
                  "receipt": {"resource_names": [str(n) for n in names or [] if n],
                              "platform_answer": str(answer or "")[:40]},
                  "applied_at": LO._iso(now), "by": actor, "scope": scope, "before": b_val, "after": a_val,
                  "cites": [str(c) for c in intent.get("cites") or [] if c][:20],
                  "measure": dict(BUDGET_SPEC, currency=cur)}
        if lost:
            try:
                import lost_answers as LA
            except ImportError:  # pragma: no cover
                from portal import lost_answers as LA
            LA.mark(change, action=lost[0], customer_id=lost[1])
        try:
            sighting = _current_sighting(host, slug, platform, cid, doc, client, now)
        except Exception:  # noqa: BLE001 - a minimal loop is opened instead
            sighting = None
        if sighting is None:
            name = str(intent.get("name") or cid)
            sighting = {"kind": "pacing", "key": f"{platform}:{cid}", "severity": "low",
                        "title": f"{name}: budget", "read": "change",
                        "sentence": f"A budget change on {name} ({PLATFORM_WORD.get(platform, platform)}), followed "
                                    "until the account shows it and its result is measured.",
                        "lines": [], "facts": {"plan_revision": (plan or {}).get("revision")}, "premise": {},
                        "scope": {k: v for k, v in scope.items() if k not in ("resource", "currency")},
                        "measure": dict(BUDGET_SPEC, currency=cur),
                        "links": {"budget": f"/c/{slug}/budgets?platform={platform}",
                                  "pacing": f"/c/{slug}/pacing"}}
        return LH.record_change(host._db(), slug, kind="pacing", key=f"{platform}:{cid}", change=change,
                                actor=actor, sighting=sighting, now=now, outcome=out)
    except Exception as exc:  # noqa: BLE001 - the platform write already happened
        out["state"] = "lost"
        print(f"budget loop hook failed for {slug}: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return None


# ------------------------------------------------------------------ readers the pages use

def _request_ok() -> bool:
    try:
        from flask import has_request_context
        return has_request_context()
    except Exception:  # noqa: BLE001
        return False


def follow_lines(host, slug: str, platform: str, keys, *, need_request: bool = True) -> dict:
    """{line key: {"line", "opener"}} for the pacing card and the budget
    workspace: the latest budget change's line and the drawer's button.
    Unreadable claims nothing."""
    if need_request and not _request_ok():
        return {}
    try:
        try:
            import loop_page as LPG
        except ImportError:  # pragma: no cover
            from portal import loop_page as LPG
        db = host._db()
        k = host._link_key(slug)
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for key in keys or []:
        try:
            rec = LO.get(db, slug, LO.loop_id(slug, "pacing", str(key)))
        except Exception:  # noqa: BLE001
            rec = None
        if not rec:
            continue
        try:
            opener = LPG.opener(slug, rec, k)
        except Exception:  # noqa: BLE001
            opener = ""
        out[str(key)] = {"line": result_line(rec), "opener": opener}
    return out


def install(host) -> None:
    """Give the budget workspace and the overview their follow up readers,
    bound to the portal (called once from pacing_routes.register). A page
    rendered outside a request gets none."""
    try:
        import budget_ui as BUI
    except ImportError:  # pragma: no cover
        from portal import budget_ui as BUI
    BUI.follow_ups_reader = lambda slug, platform, cids: follow_lines(
        host, slug, platform, [f"{platform}:{c}" for c in cids])
    try:
        import loop_launch as LL
        import business_overview as BO
    except ImportError:  # pragma: no cover
        from portal import loop_launch as LL, business_overview as BO
    BO.follow_reader = lambda slug, event: LL.overview_follow(host, slug, event)


PRODUCERS = (("pacing", pacing),)
READBACKS = {"budget": read_budget}
MEASURES = {"budget": measure_budget}
