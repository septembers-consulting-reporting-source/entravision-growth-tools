"""Conversion and targeting setup audit, ranked by dollars at risk (round 111).

Adapted from the n8n Google Ads audit Jefe reviewed, keeping its setup checks
and dropping its letter grade: a 300 point score looks precise and says
nothing about money. Every finding here carries the spend exposed to it over
the last 30 days, so the list sorts itself by what it costs.

These are the defects that already hurt a live account: purchases counted
twice by two primary actions (fixed on Example Nonprofit Aug 12), an account with no
conversion goal for four days (CPCs collapsed and about $343 bought nothing),
a location setting that let ads leak outside the target cities, and a Meta
result lens left on purchase for a lead generation account.

Pure checks over shaped rows; read() runs the live reads through the search
callable the portal already uses (studio_host._gads_search).
"""
from __future__ import annotations

import datetime as dt

LEAD_CATEGORIES = {
    "SUBMIT_LEAD_FORM", "SIGNUP", "CONTACT", "BOOK_APPOINTMENT", "REQUEST_QUOTE",
    "QUALIFIED_LEAD", "CONVERTED_LEAD", "IMPORTED_LEAD", "PHONE_CALL_LEAD", "GET_DIRECTIONS",
}
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "info": 3}


def _f(v):
    try:
        return float(v) if v not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _item(cid, severity, title, evidence, dollars, action, entity="account"):
    # Round 132 (L22): the entity names what the finding is about (the
    # account, a conversion category or action, a campaign id), so its follow
    # up is keyed audit:{id}:{entity} and one campaign's fix clears only it.
    return {"id": cid, "severity": severity, "title": title, "evidence": evidence,
            "dollars_at_risk": round(dollars or 0.0, 2), "action": action, "entity": str(entity or "account")}


def evaluate(actions: list, daily: list, customer: dict | None, campaigns: list,
             profile: dict | None = None, meta_primary_action: str = "",
             business_model: str = "", today: dt.date | None = None,
             *, meta_primary_action_set: bool = False) -> list[dict]:
    """actions:   [{name, category, primary, counting_type, include, origin}]
    daily:     [{action, date, conversions}] (all_conversions per action per day)
    customer:  {auto_tagging: bool} or None when unread
    campaigns: [{id, name, channel, geo_type, cost}] enabled, last 30 days"""
    today = today or dt.date.today()
    out = []
    spend = sum(_f(c.get("cost")) for c in campaigns)
    primary = [a for a in actions if a.get("primary") and a.get("include", True)]

    if not primary:
        out.append(_item("S1", "critical", "No primary conversion action is counting",
                         "No enabled action is primary for goals, so bidding has nothing to aim at. "
                         "On one account this collapsed CPCs to cents and bought clicks that produced nothing.",
                         spend, "Set the one real conversion as primary before the next day of spend."))

    by_cat: dict = {}
    for a in primary:
        by_cat.setdefault(a.get("category") or "DEFAULT", []).append(a)
    for cat, acts in by_cat.items():
        if len(acts) > 1:
            names = ", ".join(sorted(a.get("name", "") for a in acts))
            out.append(_item("S2", "critical" if cat == "PURCHASE" else "high",
                             f"{len(acts)} primary actions count the same kind of result ({cat.lower()})",
                             f"Primary together: {names}. One act recorded by two tags or two actions "
                             f"counts twice, and bidding optimizes toward the inflated number.",
                             spend, "Keep one primary action per act; make the others secondary.",
                             entity=str(cat).lower()))

    for a in primary:
        cat, ct = a.get("category") or "", a.get("counting_type") or ""
        if cat in LEAD_CATEGORIES and ct == "MANY_PER_CLICK":
            out.append(_item("S3", "high", f"\"{a.get('name')}\" counts every lead per click",
                             "A lead counted many per click inflates lead counts whenever one person "
                             "submits twice.", spend, "Set counting to one per click for lead actions.",
                             entity=a.get("name") or "action"))

    if customer is not None and customer.get("auto_tagging") is False:
        out.append(_item("S4", "critical", "Auto tagging is off",
                         "Without auto tagging there is no click id on the landing page, so offline "
                         "conversion imports and the person to ad join cannot work.",
                         spend, "Turn on auto tagging in account settings."))

    for c in campaigns:
        if (c.get("geo_type") or "") == "PRESENCE_OR_INTEREST" and _f(c.get("cost")) > 0:
            out.append(_item("S5", "high", f"\"{c.get('name')}\" also reaches people outside the target area",
                             "Location option is presence or interest, so people merely interested in the "
                             "area can see the ads. Local and holdout tests need presence only.",
                             _f(c.get("cost")), "Switch the location option to presence only.",
                             entity=c.get("id") or c.get("name") or "campaign"))

    # S6: a primary action that stopped recording while money kept going out.
    if daily is not None:
        days = sorted({str(d.get("date"))[:10] for d in daily})
        recent = {(today - dt.timedelta(days=i)).isoformat() for i in range(1, 4)}
        before = {(today - dt.timedelta(days=i)).isoformat() for i in range(4, 15)}
        for a in primary:
            name = a.get("name")
            r = sum(_f(d.get("conversions")) for d in daily
                    if d.get("action") == name and str(d.get("date"))[:10] in recent)
            b = sum(_f(d.get("conversions")) for d in daily
                    if d.get("action") == name and str(d.get("date"))[:10] in before)
            if b >= 5 and r == 0 and spend > 0:
                per_day = spend / 30
                out.append(_item("S6", "critical", f"\"{name}\" stopped recording three days ago",
                                 f"{b:.0f} conversions in the 11 days before, none in the last 3, while the "
                                 f"account kept spending. A tag or page change is the usual cause.",
                                 per_day * 3, "Check the last Tag Manager publish and the landing page, then "
                                 "record the cause in the change log.", entity=name or "action"))

    model = (business_model or (profile or {}).get("business_model") or "").lower()
    if (meta_primary_action == "omni_purchase" and model and "ecom" not in model
            and not meta_primary_action_set):
        out.append(_item("S8", "high", "Confirm the Meta reporting result",
                         "Meta reporting uses omni_purchase without a recorded result selection. "
                         "Choose the platform result to count; it can differ from the business goal.",
                         0.0, "Confirm the Meta result event in client settings.", entity="meta"))

    out.sort(key=lambda i: (SEVERITY_ORDER.get(i["severity"], 9), -i["dollars_at_risk"]))
    return out


def queries(today: dt.date) -> dict:
    end = today - dt.timedelta(days=1)
    start30 = today - dt.timedelta(days=30)
    start14 = today - dt.timedelta(days=14)
    return {
        "actions": ("SELECT conversion_action.name, conversion_action.category, "
                    "conversion_action.primary_for_goal, conversion_action.counting_type, "
                    "conversion_action.include_in_conversions_metric, conversion_action.origin, "
                    "conversion_action.status FROM conversion_action "
                    "WHERE conversion_action.status = 'ENABLED'"),
        "daily": ("SELECT segments.conversion_action_name, segments.date, metrics.all_conversions "
                  f"FROM customer WHERE segments.date BETWEEN '{start14}' AND '{end}'"),
        "customer": "SELECT customer.auto_tagging_enabled FROM customer",
        "campaigns": ("SELECT campaign.id, campaign.name, campaign.advertising_channel_type, "
                      "campaign.geo_target_type_setting.positive_geo_target_type, metrics.cost_micros "
                      f"FROM campaign WHERE segments.date BETWEEN '{start30}' AND '{end}' "
                      "AND campaign.status = 'ENABLED'"),
    }


def shape(raw: dict) -> dict:
    actions = None
    if raw.get("actions") is not None:
        actions = []
        for r in raw["actions"]:
            a = r.get("conversionAction") or {}
            actions.append({"name": a.get("name") or "", "category": a.get("category") or "",
                            "primary": bool(a.get("primaryForGoal")),
                            "counting_type": a.get("countingType") or "",
                            "include": a.get("includeInConversionsMetric", True) is not False,
                            "origin": a.get("origin") or ""})
    daily = None
    if raw.get("daily") is not None:
        daily = [{"action": (r.get("segments") or {}).get("conversionActionName") or "",
                  "date": (r.get("segments") or {}).get("date") or "",
                  "conversions": _f((r.get("metrics") or {}).get("allConversions"))}
                 for r in raw["daily"]]
    customer = None
    if raw.get("customer"):
        cust = (raw["customer"][0].get("customer") or {}) if raw["customer"] else {}
        customer = {"auto_tagging": bool(cust.get("autoTaggingEnabled"))}
    campaigns = None
    if raw.get("campaigns") is not None:
        agg: dict = {}
        for r in raw["campaigns"]:
            c = r.get("campaign") or {}
            cid = str(c.get("id") or "")
            slot = agg.setdefault(cid, {"id": cid, "name": c.get("name") or "",
                                        "channel": c.get("advertisingChannelType") or "",
                                        "geo_type": ((c.get("geoTargetTypeSetting") or {})
                                                     .get("positiveGeoTargetType") or ""),
                                        "cost": 0.0})
            slot["cost"] += _f((r.get("metrics") or {}).get("costMicros")) / 1e6
        campaigns = list(agg.values())
    return {"actions": actions, "daily": daily, "customer": customer, "campaigns": campaigns}


def run(search, client: dict, profile: dict | None = None, today: dt.date | None = None) -> dict:
    today = today or dt.date.today()
    q = queries(today)
    raw, errors = {}, {}
    for key, query in q.items():
        try:
            raw[key] = search(client, query, timeout=(4, 30))
        except Exception as exc:  # noqa: BLE001 - each read fails alone
            raw[key] = None
            errors[key] = type(exc).__name__
    data = shape(raw)
    if data["actions"] is None or data["campaigns"] is None:
        return {"state": "unavailable", "items": [], "errors": errors,
                "reason": "The conversion or campaign read did not answer."}
    items = evaluate(data["actions"], data["daily"], data["customer"], data["campaigns"],
                     profile, client.get("meta_primary_action") or "",
                     ((client.get("report_config") or {}).get("business_model") or ""), today,
                     meta_primary_action_set=bool(client.get("meta_primary_action_set")))
    return {"state": "complete" if not errors else "partial", "items": items, "errors": errors,
            "spend_30d": round(sum(_f(c.get("cost")) for c in data["campaigns"]), 2)}
