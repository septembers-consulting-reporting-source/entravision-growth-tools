"""Creative lineage as follow ups (round 132, WS-E's module: L14, L34, L55, L59, L73, L78).

Three producers, one readback and one measure, on the engine in loops.py:

  asset          (L34, L73) which ads use each Studio asset version
                 (creative_lineage.py). One loop per asset version that an
                 ad uses; each consuming ad, asset group or link is its own
                 consumer with its own scope and is measured on its own once
                 a person confirms it on the lineage page (the drawer's fix
                 opens it). An asset no ad uses opens nothing and has no
                 result.
  fatigue        (L14) the fatigue policy (fatigue.evaluate) over the
                 freshest seven day read per Meta ad. The way out is a brief
                 (the existing brief form), then a task for a person: build
                 the replacement in Ads Manager (there is no Meta ad creation
                 here) and enter its ad id on the replacement page. The
                 original and the replacement are then two changes with two
                 scopes, read back (a Graph ad read: the same account, ACTIVE,
                 created after the brief) and measured separately; a budget
                 change in those windows is a confounder, never hidden.
  creative_test  (L55, L59, L78) the tests a person created
                 (clients/<slug>/creative_tests, briefs.new_test). Never
                 created here. Each test ad a person adds is a change on its
                 test, measured on this account's own results only; the public
                 signals that inspired the test (competitor dates, a saved
                 hook, a private save) are context and never enter a verdict.

  READBACKS  {"asset": read_asset}   dispatches on the change's scope role:
             consumer, original, replacement, test_ad
  MEASURES   {"asset": measure_asset}

Every change here is recorded by a person (path drawer_attestation: the
person who confirmed it), and every kind waits for a person. Readbacks and
measures run with loops.readonly(ctx): Google Ads SELECT and Graph GET only.
A client that reads only some campaigns of a shared account gets no live
read of it (src/accounts.write_refusal): its readbacks answer unreadable and
its routes refuse, in words.

The two pages this module adds (install_routes) are for an agency person
who may decide the follow up: the replacement page (L14) and the lineage
page (L34, L73). Neither writes to an ad account.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import hmac
import html
import re
import urllib.parse

try:
    import loops as LO, loop_hooks as LH, creative_lineage as CL, fatigue as FT, briefs as BR
except ImportError:  # pragma: no cover - package layout
    from portal import loops as LO, loop_hooks as LH, creative_lineage as CL, fatigue as FT, briefs as BR

e = html.escape
DEFAULT_TZ = "America/Los_Angeles"
RESULT_DAYS = 14
TESTS_READ = 200
FACT_CONSUMERS = 20

# How a change here is measured. Owned results only; money stays in its own
# account's currency. Link click through rate is kept in percent so the
# drawer's two decimals read as 1.23, not 0.01.
GOOGLE_SPEC = {"metric": "cpa", "label": "cost per conversion where the ad serves", "better": "lower",
               "window_days": 14, "lag_days": 7, "min_volume": 10, "band": 0.10, "volume": "conversions",
               "unit": "money"}
META_SPEC = {"metric": "link_ctr", "label": "link click through rate, percent, where the ad serves",
             "better": "higher", "window_days": 14, "lag_days": 3, "min_volume": 1000, "band": 0.10,
             "volume": "impressions", "unit": "percent"}
FATIGUE_REPLACEMENT_SPEC = {"metric": "link_ctr", "better": "higher", "window_days": 14, "lag_days": 3,
                            "label": "link click through rate, percent, the original ad before and the replacement after",
                            "min_volume": 1000, "band": 0.10, "volume": "impressions", "unit": "percent",
                            "confound_kinds": ["creative", "budget", "pause"]}
FATIGUE_ORIGINAL_SPEC = dict(FATIGUE_REPLACEMENT_SPEC,
                             label="link click through rate, percent, of the original ad on its own")
LIVE_WAIT = ("PAUSED", "PENDING_REVIEW", "IN_PROCESS", "PREAPPROVED", "CAMPAIGN_PAUSED", "ADSET_PAUSED",
             "PENDING_BILLING_INFO", "WITH_ISSUES")
SYSTEM_ACTORS = ("", "system", "policy", "write_log", "lineage", "brain", "sweep")


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _tzname(client: dict) -> str:
    return str((client or {}).get("tz") or DEFAULT_TZ)


def _today(now: dt.datetime, tzname: str) -> dt.date:
    return now.astimezone(LO._tz(tzname)).date()


def _money(v, currency) -> str:
    if v is None:
        return "not read"
    return f"{currency + ' ' if currency else ''}{v:,.2f}" + ("" if currency else " (currency not read)")


def _result_line(r: dict | None) -> str:
    if not r or r.get("state") == "unavailable":
        return "its result could not be read" + (f" ({r.get('why')})" if r and r.get("why") else "")
    bits = [f"{_money(r.get('spend'), r.get('currency'))} spend"]
    if r.get("conversions") is not None:
        bits.append(f"{r['conversions']:,.0f} conversions")
    if r.get("impressions") is not None:
        bits.append(f"{r['impressions']:,.0f} impressions")
    if r.get("link_clicks") is not None:
        bits.append(f"{r['link_clicks']:,.0f} link clicks")
    return ", ".join(bits)


def _stream(col, limit):
    try:
        return col.limit(limit).stream()
    except AttributeError:
        return list(col.stream())[:limit]


def _held(db, slug, kind) -> dict:
    """This client's loops of one kind. A failed read raises: a producer
    that cannot see its own loops decides nothing (a resolved loop sighted
    again would reopen for nothing)."""
    return {r["id"]: r for r in LO.list_loops(db, slug) if r.get("kind") == kind}


def _recorded_refs(rec: dict | None) -> set:
    out = set()
    for c in (rec or {}).get("changes") or []:
        for n in (c.get("receipt") or {}).get("resource_names") or []:
            out.add(str(n))
    return out


def _settled(rec: dict | None, premise: dict) -> bool:
    """A measured loop that already resolved (or closed) on the same premise
    is left alone: sighting it again would reopen it for nothing."""
    return bool(rec) and rec.get("state") in ("resolved", "closed") and \
        (rec.get("evidence") or {}).get("premise") == LO.fingerprint(premise)


# ------------------------------------------------------------------ producer: asset (L34, L73)

def _compact(c: dict, result: dict | None) -> dict:
    keep = ("platform", "ref", "link", "via", "field_types", "status", "live", "campaign_id", "ad_group_id",
            "asset_group_id", "ad_id", "container", "own", "since", "since_basis", "label")
    out = {k: copy.deepcopy(c.get(k)) for k in keep if c.get(k) not in (None, "", [])}
    if result is not None:
        out["result"] = {k: result.get(k) for k in ("spend", "impressions", "clicks", "conversions", "link_clicks",
                                                     "currency", "state", "why") if k in result}
    return out


def asset_sighting(slug: str, client: dict, version: dict, found: list, results: dict, rec: dict | None,
                   window: tuple) -> dict:
    tzname = _tzname(client)
    lid = LO.loop_id(slug, "asset", version["id"])
    recorded = _recorded_refs(rec)
    pending = [c for c in found if c.get("since") and c["ref"] not in recorded]
    href = f"/c/{slug}/creative-lineage/{lid}"
    lines = []
    for c in found[:8]:
        state = "measured on its own" if c["ref"] in recorded else (
            "can be measured on its own" if c.get("since") else
            "started before the change history reaches, so no before and after is measured")
        lines.append(f"{CL.PLATFORM_LABEL.get(c['platform'], c['platform'])} {c.get('label') or c['ref']} "
                     f"({str(c.get('status') or 'status unknown').lower()}): {_result_line(results.get(c['ref']))}"
                     f" over {window[0].isoformat()} to {window[1].isoformat()}; {state}.")
    if len(found) > 8:
        lines.append(f"And {len(found) - 8} more on the lineage page." if len(found) <= FACT_CONSUMERS else
                     f"And {len(found) - 8} more; the lineage page shows {FACT_CONSUMERS} of the {len(found)} at a "
                     "time, those not yet confirmed first.")
    roll = CL.rollup(found, results)
    n = len(found)
    if pending:
        recommend = {"kind": "approved_path", "path": "creative_lineage", "automatic": False, "href": href,
                     "label": "Confirm the ads that use it, so each is measured on its own"}
    else:
        recommend = {"kind": "watch", "automatic": False, "label": "Each ad that uses it is measured on its own"}
    return {"kind": "asset", "key": version["id"], "severity": "low",
            "title": f"Studio asset {version['name']}: {n} {'ad uses' if n == 1 else 'ads use'} it",
            "sentence": ("Each ad, asset group or link that uses this asset is followed on its own scope and measured "
                         "on this account's own results. A library asset no ad uses has no result."),
            "lines": lines,
            "facts": {"asset": version["id"], "name": version["name"], "kind": version["kind"],
                      "refs": CL.platform_refs(version), "youtube": version.get("youtube") or "",
                      "window": {"start": window[0].isoformat(), "end": window[1].isoformat()},
                      "consumers": [_compact(c, results.get(c["ref"])) for c in (
                          found if len(found) <= FACT_CONSUMERS else
                          sorted(found, key=lambda c: c not in pending))[:FACT_CONSUMERS]],
                      "rollup": {k: roll.get(k) for k in ("used", "ads", "by_currency", "totals", "why")}},
            "premise": {"consumers": sorted(c["ref"] for c in found)},
            "scope": {"asset": version["id"], "timezone": tzname},
            "recommend": recommend,
            "links": {"ads_that_use_it": href, "library": f"/c/{slug}/creative"}}


def asset(ctx, slug, client, parts, now):
    """L34, L73: the library's pushed assets traced to the ads that use
    them. Unused media opens nothing; a platform that could not be read
    makes the read partial and claims nothing about it."""
    db = ctx["db"]
    out = {"read": "complete", "kinds": ["asset"], "sightings": [], "retired": {}}
    try:
        vers = [v for v in CL.versions(db, slug) if CL.platform_refs(v)]
    except Exception as exc:  # noqa: BLE001
        return {"read": "unavailable", "kinds": ["asset"], "sightings": [], "why": type(exc).__name__}
    if not vers:
        return out
    tzname = _tzname(client)
    today = _today(now, tzname)
    window = (today - dt.timedelta(days=RESULT_DAYS), today - dt.timedelta(days=1))
    try:
        held = _held(db, slug, "asset")
    except Exception as exc:  # noqa: BLE001
        return {"read": "unavailable", "kinds": ["asset"], "sightings": [], "why": type(exc).__name__}
    traced = CL.trace_all(client, ctx.get("search"), ctx.get("graph"), vers, today)
    todo = []
    for v in vers:
        t = traced.get(v["id"]) or {"state": "unavailable", "consumers": []}
        if t["state"] != "complete":
            out["read"] = "partial"
        found = t.get("consumers") or []
        rec = held.get(LO.loop_id(slug, "asset", v["id"]))
        if not found:
            if rec and rec.get("state") in LO.LIVE and t["state"] == "complete":
                out["retired"][v["id"]] = "No ad uses this asset any more; the results already measured stay."
            continue
        if not _settled(rec, {"consumers": sorted(c["ref"] for c in found)}):
            todo.append((v, found, rec))
    # Own results are read only for what is shown: one read per kind of
    # consumer, each distinct resource once.
    used = CL.dedupe([c for _v, found, _r in todo for c in found])
    results = CL.own_results(client, ctx.get("search"), ctx.get("graph"), used, *window) if used else {}
    for v, found, rec in todo:
        out["sightings"].append(asset_sighting(slug, client, v, found, results, rec, window))
    return out


# ------------------------------------------------------------------ producer: fatigue (L14)

def fatigue_sql(dash) -> str:
    p = f"{getattr(dash, 'GCP_PROJECT', '')}.{getattr(dash, 'BQ_DATASET', '')}"
    return f"""
      SELECT ad_id, ad_name, adset_id, campaign_id, frequency AS freq_7, impressions AS impr_7,
             link_clicks AS clicks_7, spend AS spend_7,
             CAST(date AS STRING) AS f7_date, CAST(since AS STRING) AS f7_since, CAST(until AS STRING) AS f7_until,
             CAST(baseline_since AS STRING) AS baseline_since, CAST(baseline_until AS STRING) AS baseline_until,
             baseline_impressions, baseline_link_clicks, report_timezone, report_run_id, report_complete,
             report_pulled_at
      FROM `{p}.meta_ads_7d`
      WHERE client_slug=@slug AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 2 DAY)
      QUALIFY ROW_NUMBER() OVER (PARTITION BY ad_id ORDER BY date DESC, report_pulled_at DESC) = 1
    """


def _params(dash, slug):
    p = getattr(dash, "_p", None)
    return [p("slug", slug)] if callable(p) else [("slug", slug)]


def briefs_by_ad(db, slug) -> dict:
    """{ad id: the latest brief for it} from the existing brief system."""
    out = {}
    col = db.collection("clients").document(slug).collection("creative_briefs")
    for snap in _stream(col, 500):
        b = snap.to_dict() or {}
        aid = str(b.get("ad_id") or "")
        if aid and str(b.get("created_at") or "") >= str((out.get(aid) or {}).get("created_at") or ""):
            out[aid] = b
    return out


def fatigue_key(ad_id) -> str:
    return f"meta:{_digits(ad_id)}"


def cycle_start(rec: dict | None) -> str:
    """When this fatigue flag's current spell began: after the last time a
    read resolved it ("" for the first spell). A brief or a replacement
    from an earlier spell does not answer a flag that came back."""
    for h in reversed((rec or {}).get("history") or []):
        if str(h.get("what") or "").startswith("resolved:"):
            return str(h.get("at") or "")
    return ""


def current_brief(briefs: dict, rec: dict | None, ad_id: str) -> dict | None:
    b = briefs.get(_digits(ad_id))
    if b and str(b.get("created_at") or "") > cycle_start(rec):
        return b
    return None


def _replacement(rec: dict | None) -> dict | None:
    start = cycle_start(rec)
    for c in reversed((rec or {}).get("changes") or []):
        if (c.get("scope") or {}).get("role") == "replacement" and str(c.get("applied_at") or "") > start:
            return c
    return None


def fatigue_sighting(slug: str, client: dict, row: dict, policy: dict, brief: dict | None, rec: dict | None) -> dict:
    ad_id = _digits(row.get("ad_id"))
    key = fatigue_key(ad_id)
    lid = LO.loop_id(slug, "fatigue", key)
    acct = _digits(client.get("meta_ad_account_id"))
    repl = _replacement(rec)
    page = f"/c/{slug}/creative-fatigue/{lid}"
    if repl:
        rid = (repl.get("scope") or {}).get("replacement_ad_id")
        step = f"Replacement ad {rid} entered; the original and the replacement are measured separately."
        recommend = {"kind": "watch", "automatic": False,
                     "label": "The original and the replacement are measured separately"}
    elif brief:
        step = (f"Brief {str(brief.get('id') or '')[:8]} saved {str(brief.get('created_at') or '')[:10]}. Next: build "
                "the replacement in Ads Manager, then enter its ad id.")
        recommend = {"kind": "external_task", "automatic": False, "screen": "Meta Ads Manager", "href": page,
                     "label": "Build the replacement in Ads Manager (there is no Meta ad creation here), then enter "
                              "its ad id"}
    else:
        step = "Next: a variant brief for this ad (keep the message, change one thing)."
        recommend = {"kind": "approved_path", "automatic": False, "path": "creative_briefs",
                     "href": f"/c/{slug}/creative-briefs?ad={ad_id}", "label": "Write a variant brief for this ad"}
    return {"kind": "fatigue", "key": key, "severity": "medium",
            "title": f"Creative fatigue: {str(row.get('ad_name') or '').strip() or 'ad ' + ad_id}",
            "sentence": ("Seven day frequency is over 2.5 and link CTR is more than 15% below this ad's own days 8 to 30. "
                         "A signal proposes a fresh variant of the same message; it never pauses the ad."),
            "lines": [str(policy.get("reason") or "")[:300], f"Read {policy.get('period')}", step],
            "facts": {"ad_id": ad_id, "adset_id": _digits(row.get("adset_id")), "campaign_id": _digits(row.get("campaign_id")),
                      "frequency": policy.get("frequency"), "ctr": policy.get("ctr"),
                      "baseline_ctr": policy.get("baseline_ctr"), "period": policy.get("period"),
                      "impressions": CL._num(row.get("impr_7")), "brief_id": (brief or {}).get("id"),
                      "brief_at": (brief or {}).get("created_at"),
                      "replacement_ad_id": (repl.get("scope") or {}).get("replacement_ad_id") if repl else None},
            "premise": {"signal": "refresh signal", "ad": ad_id},
            "scope": {"platform": "meta", "account": acct, "timezone": str(row.get("report_timezone") or _tzname(client)),
                      "ad_id": ad_id, "campaign_id": _digits(row.get("campaign_id")),
                      "adset_id": _digits(row.get("adset_id"))},
            "recommend": recommend,
            "links": {"brief": f"/c/{slug}/creative-briefs?ad={ad_id}", "replacement": page,
                      "ads_manager": f"https://adsmanager.facebook.com/adsmanager/manage/ads?act={acct}"}}


def fatigue(ctx, slug, client, parts, now):
    """L14: the primary fatigue policy over the freshest seven day read per
    ad. A refresh signal opens (or refreshes) the ad's loop; "not triggered"
    or "no delivery" on a current completed read clears it; an ad missing
    from a current read did not deliver and is cleared too. An unavailable,
    expired or thin read decides nothing."""
    out = {"read": "unavailable", "kinds": ["fatigue"], "sightings": [], "cleared": {}}
    if not _digits(client.get("meta_ad_account_id")):
        return {"read": "complete", "kinds": ["fatigue"], "sightings": [], "cleared": {}, "applicable": [],
                "retire_why": "Meta is not connected for this client, so no ad is read for fatigue."}
    dash = ctx.get("dash")
    try:
        rows = dash._rows(fatigue_sql(dash), _params(dash, slug), ctx.get("token")) or []
    except Exception as exc:  # noqa: BLE001 - nothing is decided on an unread warehouse
        return dict(out, why=type(exc).__name__)
    db = ctx["db"]
    try:
        briefs = briefs_by_ad(db, slug)
    except Exception:  # noqa: BLE001 - then the next step reads as the brief
        briefs = {}
    try:
        held = _held(db, slug, "fatigue")
    except Exception as exc:  # noqa: BLE001
        return dict(out, why=type(exc).__name__)
    current, seen = False, set()
    for r in rows:
        ad_id = _digits(r.get("ad_id"))
        if not ad_id:
            continue
        key = fatigue_key(ad_id)
        seen.add(key)
        policy = FT.evaluate(r, now)
        if policy.get("period") and policy.get("completed") and not policy.get("expired"):
            current = True
        if policy["state"] == "refresh signal":
            rec = held.get(LO.loop_id(slug, "fatigue", key))
            out["sightings"].append(fatigue_sighting(slug, client, r, policy, current_brief(briefs, rec, ad_id), rec))
        elif policy["state"] in ("not triggered", "no delivery"):
            out["cleared"][key] = f"Fatigue {policy['state']} on the seven days {policy.get('period')}: " \
                                  f"{str(policy.get('reason') or '')[:240]}"
    if not current:
        out["read"] = "partial"
        out["cleared"] = {}
        return out
    out["read"] = "complete"
    for rec in held.values():
        if rec.get("key") not in seen and rec.get("state") in LO.LIVE:
            out["cleared"][rec["key"]] = ("Not in the latest complete seven day read: the ad did not deliver in those "
                                          "seven days.")
    return out


# ------------------------------------------------------------------ producer: creative_test (L55, L59, L78)

def creative_test_sighting(slug: str, client: dict, test: dict) -> dict:
    tid = str(test.get("id") or "")
    ads = [a for a in test.get("consuming_ads") or [] if a.get("ref")]
    signals = [s for s in test.get("sources") or [] if s.get("kind") == "public_signal"]
    page = f"/c/{slug}/creative-intelligence/tests/{tid}/view"
    lines = [f"Hypothesis: {str(test.get('hypothesis') or '')[:240]}"]
    if signals:
        lines.append(f"Inspired by {len(signals)} public signal{'s' if len(signals) != 1 else ''}: what a public "
                     "library showed (copy and dates), never performance and never part of the result.")
    lines.append(f"{len(ads)} test ad{'s' if len(ads) != 1 else ''} added" if ads else "No test ad added yet.")
    if ads:
        recommend = {"kind": "watch", "automatic": False, "label": "Each test ad is measured on its own"}
    else:
        recommend = {"kind": "external_task", "automatic": False, "href": page, "screen": "the ad platform",
                     "label": "Build the test ad on its platform, then add its id to the test"}
    return {"kind": "creative_test", "key": tid, "severity": "low",
            "title": f"Creative test: {str(test.get('name') or tid)[:120]}",
            "sentence": ("An owned test of one hypothesis, created by a person. It is measured on this account's own "
                         "results only; the public signals that inspired it never enter the result."),
            "lines": lines,
            "facts": {"test": tid, "brief": {k: (test.get("brief") or {}).get(k) for k in ("kind", "id")},
                      "lineage_id": test.get("lineage_id") or "", "origin": test.get("origin") or {},
                      "consuming_ads": [{k: a.get(k) for k in ("platform", "ref", "ad_id")} for a in ads][:20],
                      "public_signals": len(signals), "created_by": test.get("created_by")},
            "premise": {"ads": sorted(a["ref"] for a in ads)},
            "scope": {"test": tid, "timezone": _tzname(client)},
            "recommend": recommend,
            "links": {"test": page}}


def creative_tests(ctx, slug, client, parts, now):
    """The tests people created, as loops. Reads only: a test is created by
    a person on its page, never here."""
    db = ctx["db"]
    try:
        tests = BR.list_tests(db, "clients", slug, TESTS_READ)
        held = _held(db, slug, "creative_test")
    except Exception as exc:  # noqa: BLE001
        return {"read": "unavailable", "kinds": ["creative_test"], "sightings": [], "why": type(exc).__name__}
    out = {"read": "complete", "kinds": ["creative_test"], "sightings": []}
    for t in tests:
        if not t.get("id"):
            continue
        rec = held.get(LO.loop_id(slug, "creative_test", t["id"]))
        premise = {"ads": sorted(a["ref"] for a in t.get("consuming_ads") or [] if a.get("ref"))}
        if _settled(rec, premise):
            continue
        out["sightings"].append(creative_test_sighting(slug, client, t))
    return out


# ------------------------------------------------------------------ readback

def _meta_ad(ctx, client, ad_id) -> dict:
    graph = ctx.get("graph")
    if not graph:
        raise CL.Unreadable("Meta cannot be read from here.")
    # Round 453 (review R453-1): the ad's own status too, so a replacement
    # switched on inside a paused campaign (effective CAMPAIGN_PAUSED) reads
    # as on. Read only.
    return graph(client)("GET", _digits(ad_id), {
        "fields": "id,account_id,status,effective_status,created_time,adset_id,campaign_id,name"}) or {}


def _stamp(value) -> dt.datetime | None:
    text = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", str(value or "").strip())
    try:
        t = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def judge_meta_ad(client: dict, node: dict, *, after=None, want_ad=None) -> dict:
    """A Graph ad read, judged: the same account, ACTIVE, created after
    `after` (the brief) when given."""
    acct = _digits(client.get("meta_ad_account_id"))
    observed = {k: node.get(k) for k in ("id", "account_id", "status", "effective_status", "created_time",
                                         "adset_id", "campaign_id")}
    if not node.get("id") or (want_ad and _digits(node.get("id")) != _digits(want_ad)):
        return {"state": "mismatch", "observed": observed, "why": "The ad was not found in the account."}
    if _digits(node.get("account_id")) != acct:
        return {"state": "mismatch", "observed": observed,
                "why": "The ad belongs to another ad account than this client's."}
    if after:
        made, brief = _stamp(node.get("created_time")), _stamp(after)
        if made is None or brief is None or made <= brief:
            return {"state": "mismatch", "observed": observed,
                    "why": "The ad was created before the brief, so it is not the replacement the brief asked for."}
    status = str(node.get("effective_status") or "")
    if status == "ACTIVE":
        return {"state": "verified", "observed": observed, "why": "The ad is active in this client's account."}
    if status in LIVE_WAIT:
        return {"state": "uncertain", "observed": observed, "why": f"The ad is {status.lower()}; read again later."}
    return {"state": "mismatch", "observed": observed, "why": f"The ad is {status.lower() or 'not active'}."}


def _read_replacement(ctx, client, scope) -> dict:
    why = CL.refusal(client, "meta")
    if why:
        return {"state": "unreadable", "why": why}
    node = _meta_ad(ctx, client, scope.get("replacement_ad_id"))
    return judge_meta_ad(client, node, after=scope.get("brief_at"), want_ad=scope.get("replacement_ad_id"))


def _read_google_ad(ctx, client, ref) -> dict:
    why = CL.refusal(client, "google")
    if why:
        return {"state": "unreadable", "why": why}
    if not re.fullmatch(r"customers/\d+/adGroupAds/\d+~\d+", str(ref or "")):
        return {"state": "mismatch", "why": "The ad reference is not a Google Ads ad."}
    rows = ctx["search"](client, "SELECT ad_group_ad.resource_name, ad_group_ad.status, ad_group.id, campaign.id "
                                 f"FROM ad_group_ad WHERE ad_group_ad.resource_name = '{ref}'", timeout=(4, 20)) or []
    if not rows:
        return {"state": "mismatch", "why": "The ad was not found in the account."}
    status = str((rows[0].get("adGroupAd") or {}).get("status") or "")
    observed = {"status": status, "ad_group_id": str((rows[0].get("adGroup") or {}).get("id") or ""),
                "campaign_id": str((rows[0].get("campaign") or {}).get("id") or "")}
    if status == "ENABLED":
        return {"state": "verified", "observed": observed, "why": "The ad is enabled in the account."}
    if status == "PAUSED":
        return {"state": "uncertain", "observed": observed, "why": "The ad is paused; read again later."}
    return {"state": "mismatch", "observed": observed, "why": f"The ad is {status.lower() or 'not enabled'}."}


def _read_consumer(ctx, client, scope, now) -> dict:
    refs = scope.get("asset_refs") or {}
    version = {"id": scope.get("asset") or "asset", "kind": "", "google": refs.get("google") or "",
               "meta_image_hash": (refs.get("meta") or {}).get("image_hash") or "",
               "meta_video_id": (refs.get("meta") or {}).get("video_id") or ""}
    platform = scope.get("platform")
    if platform == "google":
        version["meta_image_hash"] = version["meta_video_id"] = ""
    else:
        version["google"] = ""
    why = CL.refusal(client, platform)
    if why:
        return {"state": "unreadable", "why": why}
    got = CL.trace_all(client, ctx.get("search"), ctx.get("graph"), [version],
                       _today(now, scope.get("timezone") or _tzname(client))).get(version["id"]) or {}
    if got.get("state") == "unavailable":
        return {"state": "unreadable", "why": got.get("why") or "The account could not be read."}
    hit = next((c for c in got.get("consumers") or [] if c.get("ref") == scope.get("ad_ref")), None)
    if not hit:
        if got.get("state") != "complete":
            return {"state": "unreadable", "why": got.get("why") or "The read was partial."}
        return {"state": "mismatch", "why": "The account does not show this asset in that ad any more."}
    observed = {"status": hit.get("status"), "ref": hit.get("ref")}
    if hit.get("live"):
        return {"state": "verified", "observed": observed, "why": "The asset serves in that ad."}
    return {"state": "uncertain", "observed": observed,
            "why": f"The asset is in that ad, which is {str(hit.get('status') or 'not live').lower()}."}


def read_asset(ctx, slug, client, rec, change, now):
    """READBACKS["asset"]: read one recorded creative change back from the
    account, by its role."""
    scope = change.get("scope") or {}
    role = scope.get("role")
    try:
        if role in ("replacement", "original"):
            return _read_replacement(ctx, client, scope)
        if role == "consumer":
            return _read_consumer(ctx, client, scope, now)
        if role == "test_ad":
            if scope.get("platform") == "google":
                return _read_google_ad(ctx, client, scope.get("ad_ref"))
            why = CL.refusal(client, "meta")
            if why:
                return {"state": "unreadable", "why": why}
            return judge_meta_ad(client, _meta_ad(ctx, client, scope.get("ad_id")), want_ad=scope.get("ad_id"))
    except CL.Unreadable as exc:
        return {"state": "unreadable", "why": str(exc)[:300]}
    return {"state": "unreadable", "why": "This change does not say what it is, so it cannot be read back."}


# ------------------------------------------------------------------ measure

def window_values(spec: dict, start, end, totals: dict | None, own: dict | None = None) -> dict:
    """One window for the engine: the metric from owned totals, its volume,
    and the totals it came from. Missing stays None, never zero."""
    out = {"start": str(start), "end": str(end)}
    t = totals or {}
    metric = spec.get("metric")
    for k in ("spend", "impressions", "clicks", "conversions", "link_clicks", "currency"):
        out[k] = t.get(k)
    if metric == "cpa":
        conv, spend = t.get("conversions"), t.get("spend")
        out["cpa"] = (spend / conv) if spend is not None and conv else None
        out["volume"] = conv
    elif metric == "link_ctr":
        imp, lc = t.get("impressions"), t.get("link_clicks")
        out["link_ctr"] = (100.0 * lc / imp) if lc is not None and imp else None
        out["volume"] = imp
    if own is not None:
        out["own"] = {k: own.get(k) for k in ("spend", "impressions", "clicks", "conversions", "link_clicks",
                                              "currency")}
    return out


def _totals(ctx, client, platform, entity, key, start, end) -> dict:
    if platform == "google":
        return CL.google_totals(ctx.get("search"), client, entity, [key], start, end).get(str(key)) or {}
    return CL.meta_totals(ctx.get("graph"), client, "node", [key], start, end).get(_digits(key)) or {}


def measure_asset(ctx, slug, client, rec, change, now):
    """MEASURES["asset"]: before and after on owned results only.

    consumer, test_ad  the container the ad serves in (the ad group, the
                       campaign of an asset group or a campaign link, the
                       Meta ad set) before and after the day it went live,
                       with the ad's own result beside the after window
    replacement        the original ad before and the replacement after
                       (the creative slot the brief replaced)
    original           the original ad on its own, before and after
    Nothing here reads a public signal: a competitor's dates or longevity
    never enter a verdict."""
    scope = change.get("scope") or {}
    m = change.get("measurement") or {}
    spec = m.get("spec") or {}
    w = m.get("windows") or {}
    tzname = scope.get("timezone") or _tzname(client)
    today = _today(now, tzname)
    try:
        b0, b1 = dt.date.fromisoformat(w["baseline"]["start"]), dt.date.fromisoformat(w["baseline"]["end"])
        f0, f1 = dt.date.fromisoformat(w["followup"]["start"]), dt.date.fromisoformat(w["followup"]["end"])
        mature_on = dt.date.fromisoformat(w["mature_on"])
    except (KeyError, TypeError, ValueError):
        return {"state": "unavailable", "why": "The change has no windows yet."}
    mature = today >= mature_on
    if not mature:
        f1 = min(f1, today - dt.timedelta(days=1))
    role = scope.get("role")
    platform = scope.get("platform")
    try:
        if role in ("consumer", "test_ad"):
            cont = scope.get("container") or {}
            own = scope.get("own") or {}
            before = _totals(ctx, client, platform, cont.get("entity"), cont.get("id"), b0, b1)
            after = _totals(ctx, client, platform, cont.get("entity"), cont.get("id"), f0, f1) if f1 >= f0 else None
            own_key = own.get("ref") or own.get("id")
            same = (own.get("entity"), str(own_key)) == (cont.get("entity"), str(cont.get("id")))
            own_after = after if same else (
                _totals(ctx, client, platform, own.get("entity"), own_key, f0, f1) if f1 >= f0 else None)
            why = (f"Where the ad serves ({cont.get('entity', '').replace('_', ' ')} {cont.get('id')}), before and after "
                   f"it went live; the ad's own result is beside the after window.")
            return {"state": "mature" if mature else "provisional",
                    "baseline": window_values(spec, b0, b1, before),
                    "followup": window_values(spec, f0, f1, after, own_after),
                    "why": why}
        if role in ("replacement", "original"):
            orig, repl = scope.get("original_ad_id"), scope.get("replacement_ad_id")
            before = _totals(ctx, client, "meta", "ad", orig, b0, b1)
            after_ad = repl if role == "replacement" else orig
            after = _totals(ctx, client, "meta", "ad", after_ad, f0, f1) if f1 >= f0 else None
            why = ("The original ad before and the replacement after." if role == "replacement" else
                   "The original ad on its own, before and after the replacement went live.")
            return {"state": "mature" if mature else "provisional",
                    "baseline": window_values(spec, b0, b1, before), "followup": window_values(spec, f0, f1, after),
                    "why": why}
    except CL.Unreadable as exc:
        return {"state": "unavailable", "why": str(exc)[:300]}
    return {"state": "unavailable", "why": "This change does not say what it is, so nothing is measured."}


PRODUCERS = (("asset", asset), ("fatigue", fatigue), ("creative_test", creative_tests))
READBACKS = {"asset": read_asset}
MEASURES = {"asset": measure_asset}


# ------------------------------------------------------------------ changes a person records

def person(actor) -> str:
    a = str(actor or "").strip()
    if a.lower() in SYSTEM_ACTORS:
        raise LO.LoopError("Only a person records this.")
    return a[:160]


def consumer_change(rec: dict, consumer: dict, actor: str, client: dict) -> dict:
    """The change a person confirms on the lineage page: this consumer went
    live with the asset on the day lineage read (the ad's created time or
    the account's change history). Its own scope, its own measurement."""
    if not consumer.get("since"):
        raise LO.LoopError("This one started before the change history reaches, so there is no before to measure.")
    platform = consumer.get("platform")
    facts = (rec.get("evidence") or {}).get("facts") or {}
    tzname = (rec.get("scope") or {}).get("timezone") or _tzname(client)
    run_id = "la_" + CL.change_key(rec.get("key") or "", consumer["ref"])
    acct = _digits(client.get("gads_customer_id") if platform == "google" else client.get("meta_ad_account_id"))
    scope = {"role": "consumer", "platform": platform, "account": acct, "timezone": tzname,
             "ad_ref": consumer["ref"], "own": copy.deepcopy(consumer.get("own") or {}),
             "container": copy.deepcopy(consumer.get("container") or {}), "asset": rec.get("key"),
             "asset_refs": copy.deepcopy(facts.get("refs") or {}), "since_basis": consumer.get("since_basis")}
    if consumer.get("campaign_id"):
        scope["campaign_ids"] = [str(consumer["campaign_id"])]
    if consumer.get("ad_group_id"):
        scope["ad_group_ids"] = [str(consumer["ad_group_id"])]
    return {"id": "ch_" + CL.change_key("consumer", run_id)[:16], "kind": "asset", "path": "drawer_attestation",
            "run_id": run_id, "receipt": {"resource_names": [consumer["ref"]],
                                          "platform_answer": "confirmed by a person from the lineage read"},
            "applied_at": LO._midnight(consumer["since"], LO._tz(tzname)), "applied_day": consumer["since"],
            "by": person(actor), "scope": scope, "before": {},
            "after": {"consumer": consumer["ref"], "status": consumer.get("status")},
            "measure": dict(GOOGLE_SPEC if platform == "google" else META_SPEC)}


def replacement_changes(rec: dict, brief: dict, node: dict, actor: str, client: dict) -> list:
    """The two changes a replacement ad entered on the replacement page:
    the original on its own scope, then the replacement on its own. One pair
    id joins them (each keeps its own run id, so a kept change never
    overwrites the other); the replacement is recorded last, so the drawer
    shows it."""
    scope = rec.get("scope") or {}
    orig = _digits(scope.get("ad_id") or (rec.get("evidence") or {}).get("facts", {}).get("ad_id"))
    rid = _digits(node.get("id"))
    if not orig or not rid or rid == orig:
        raise LO.LoopError("Enter the id of the new ad, not the fatigued one.")
    acct = _digits(client.get("meta_ad_account_id"))
    tzname = scope.get("timezone") or _tzname(client)
    made = _stamp(node.get("created_time"))
    if made is None:
        raise LO.LoopError("The ad's created time could not be read.")
    day = made.astimezone(LO._tz(tzname)).date().isoformat()
    pair = "fr_" + hashlib.sha256(f"{rec.get('id')}|{rid}".encode()).hexdigest()[:20]
    camps = sorted({x for x in (_digits(scope.get("campaign_id")), _digits(node.get("campaign_id"))) if x})
    sets = sorted({x for x in (_digits(scope.get("adset_id")), _digits(node.get("adset_id"))) if x})
    common = {"platform": "meta", "account": acct, "timezone": tzname, "campaign_ids": camps, "ad_group_ids": sets,
              "original_ad_id": orig, "replacement_ad_id": rid, "brief_id": str(brief.get("id") or ""),
              "brief_at": str(brief.get("created_at") or ""), "original_adset_id": _digits(scope.get("adset_id")),
              "replacement_adset_id": _digits(node.get("adset_id")), "pair": pair}
    by = person(actor)
    out = []
    for role, ad, spec in (("original", orig, FATIGUE_ORIGINAL_SPEC), ("replacement", rid, FATIGUE_REPLACEMENT_SPEC)):
        out.append({"id": "ch_" + hashlib.sha256(f"{role}|{pair}".encode()).hexdigest()[:16], "kind": "asset",
                    "path": "drawer_attestation", "run_id": f"{pair}_{role[0]}",
                    "receipt": {"resource_names": [f"act_{acct}/ads/{ad}"],
                                "platform_answer": "entered by a person from Ads Manager"},
                    "applied_at": LO._iso(made), "applied_day": day, "by": by, "scope": dict(common, role=role),
                    "before": {"ad": orig}, "after": {"ad": rid, "brief": common["brief_id"]},
                    "measure": dict(spec)})
    return out


def creative_test_ad_change(test: dict, platform: str, observed: dict, actor: str, client: dict, now: dt.datetime) -> dict:
    """The change a test ad adds to its creative test. observed: what the
    live read of the ad showed (the route reads it; the browser only names
    the ad)."""
    tid = str(test.get("id") or "")
    tzname = _tzname(client)
    if platform == "google":
        ref = observed["ref"]
        group, camp = observed.get("ad_group_id") or "", observed.get("campaign_id") or ""
        acct = _digits(client.get("gads_customer_id"))
        own, cont = {"entity": "ad_group_ad", "ref": ref}, {"entity": "ad_group", "id": group}
        day = _today(now, tzname).isoformat()
        basis = "the day it was added to the test"
        ad_id = ref.rsplit("~", 1)[-1]
    else:
        acct = _digits(client.get("meta_ad_account_id"))
        ad_id = _digits(observed.get("id"))
        ref = f"act_{acct}/ads/{ad_id}"
        group, camp = _digits(observed.get("adset_id")), _digits(observed.get("campaign_id"))
        own, cont = {"entity": "ad", "id": ad_id}, {"entity": "adset", "id": group}
        made = _stamp(observed.get("created_time"))
        day = (made.astimezone(LO._tz(tzname)).date() if made else _today(now, tzname)).isoformat()
        basis = "the ad's created time" if made else "the day it was added to the test"
    run_id = "ct_" + hashlib.sha256(f"{tid}|{ref}".encode()).hexdigest()[:20]
    scope = {"role": "test_ad", "platform": platform, "account": acct, "timezone": tzname, "ad_ref": ref,
             "ad_id": ad_id, "own": own, "container": cont, "test": tid, "since_basis": basis}
    if camp:
        scope["campaign_ids"] = [str(camp)]
    if group:
        scope["ad_group_ids"] = [str(group)]
    return {"id": "ch_" + hashlib.sha256(f"test_ad|{run_id}".encode()).hexdigest()[:16], "kind": "asset",
            "path": "drawer_attestation", "run_id": run_id,
            "receipt": {"resource_names": [ref], "platform_answer": "added by a person to the test"},
            "applied_at": LO._midnight(day, LO._tz(tzname)), "applied_day": day, "by": person(actor), "scope": scope,
            "before": {}, "after": {"test": tid, "ad": ref},
            "measure": dict(GOOGLE_SPEC if platform == "google" else META_SPEC)}


def test_outcome(db, slug: str, tid: str) -> list:
    """Each test ad's state and result, read from the test's loop: the
    outcome that returns to the hypothesis. Empty when the loop cannot be
    read (never invented)."""
    try:
        rec = LO.get(db, slug, LO.loop_id(slug, "creative_test", str(tid)))
    except Exception:  # noqa: BLE001
        return []
    out = []
    for c in (rec or {}).get("changes") or []:
        m, rb = c.get("measurement") or {}, c.get("readback") or {}
        out.append({"ref": ((c.get("receipt") or {}).get("resource_names") or [""])[0],
                    "readback": rb.get("state"), "state": m.get("state"), "result": m.get("result"),
                    "relative": m.get("relative"), "confounded": bool(m.get("confounded")),
                    "mature_on": m.get("mature_on"), "finding_id": c.get("finding_id"), "why": _measure_line(c)})
    return out


def live_readers():
    """(search, graph) a route reads the account with: the Studio's Google Ads
    search (fenced for split clients) and the Meta Graph (GET only here)."""
    try:
        import studio_host as sh, meta_manage_api as MA
    except ImportError:  # pragma: no cover - package layout
        from portal import studio_host as sh, meta_manage_api as MA
    return sh._gads_search, MA.Graph


def read_test_ad(client: dict, platform: str, value: str) -> dict:
    """What a route shows before a test ad is recorded: the live ad, in this
    client's own account. Raises ValueError with the reason."""
    if platform not in ("google", "meta"):
        raise ValueError("Choose Google Ads or Meta.")
    why = CL.refusal(client, platform)
    if why:
        raise ValueError(why)
    search, graph = live_readers()
    if platform == "google":
        ref = str(value or "").strip()
        m = re.fullmatch(r"customers/(\d+)/adGroupAds/(\d+)~(\d+)", ref)
        if not m or m.group(1) != _digits(client.get("gads_customer_id")):
            raise ValueError("Enter the ad's resource name in this client's Google Ads account "
                             "(customers/<id>/adGroupAds/<ad group>~<ad>).")
        rows = search(client, "SELECT ad_group_ad.resource_name, ad_group_ad.status, ad_group.id, campaign.id "
                              f"FROM ad_group_ad WHERE ad_group_ad.resource_name = '{ref}'") or []
        if not rows:
            raise ValueError("That ad is not in this client's Google Ads account.")
        return {"ref": ref, "status": (rows[0].get("adGroupAd") or {}).get("status"),
                "ad_group_id": str((rows[0].get("adGroup") or {}).get("id") or m.group(2)),
                "campaign_id": str((rows[0].get("campaign") or {}).get("id") or "")}
    ad_id = _digits(value)
    if not ad_id or len(ad_id) > 40:
        raise ValueError("Enter the Meta ad id (digits).")
    node = graph(client)("GET", ad_id, {"fields": "id,account_id,effective_status,created_time,adset_id,campaign_id,name"})
    if _digits((node or {}).get("account_id")) != _digits(client.get("meta_ad_account_id")):
        raise ValueError("That ad is not in this client's Meta ad account.")
    return node


# ------------------------------------------------------------------ pages

def _measure_line(c: dict) -> str:
    m = c.get("measurement") or {}
    rb = c.get("readback") or {}
    head = {"pending": "waiting to be read back", "verified": "read back: live in the account",
            "mismatch": "read back: the account does not show it", "uncertain": "not live yet, read again later",
            "unverified": "could not be read back"}.get(rb.get("state"), rb.get("state") or "")
    if m.get("state") in ("mature", "inconclusive") and m.get("why"):
        tail = m["why"]
    elif m.get("state") == "provisional":
        tail = ((m.get("preview") or {}).get("why") or "Provisional.") + f" Mature on {m.get('mature_on')}."
    elif m.get("state") == "scheduled":
        tail = f"First read {m.get('first_read')}, mature on {m.get('mature_on')}."
    else:
        tail = m.get("why") or ""
    conf = [x for x in m.get("confounders") or [] if x.get("title")]
    if conf:
        tail += " Other changes in these windows: " + "; ".join(
            f"{x.get('at')} {x.get('title')}" + (" (same scope)" if x.get("same_scope") else "") for x in conf[:4]) + "."
    own = (m.get("followup") or {}).get("own") if isinstance(m.get("followup"), dict) else None
    if own:
        tail += f" The ad's own result after: {_result_line(own)}."
    return f"{head}. {tail}".strip()


def _changes_html(rec: dict, role=None) -> str:
    items = ""
    for c in reversed(rec.get("changes") or []):
        s = c.get("scope") or {}
        if role and s.get("role") not in role:
            continue
        name = ((c.get("receipt") or {}).get("resource_names") or [""])[0]
        label = {"original": "Original ad", "replacement": "Replacement ad", "consumer": "Consumer",
                 "test_ad": "Test ad"}.get(s.get("role"), "Change")
        items += (f"<li><b>{e(label)}</b> {e(name)} &middot; from {e(c.get('applied_day') or '')} &middot; "
                  f"{e(c.get('by') or '')}<br><span class='lp-meta'>{e(_measure_line(c))}</span></li>")
    return f"<ul class='lp-changes'>{items}</ul>" if items else ""


def fatigue_page(slug: str, rec: dict, brief: dict | None, token: str, msg: str = "") -> str:
    facts = (rec.get("evidence") or {}).get("facts") or {}
    ad = facts.get("ad_id") or (rec.get("scope") or {}).get("ad_id") or ""
    body = [f"<h1>{e(rec.get('title') or 'Creative fatigue')}</h1>"]
    if msg:
        body.append(f"<p class='lp-msg'>{e(msg)}</p>")
    body.append(f"<p>{e(rec.get('sentence') or '')}</p>")
    body.append("<ul class='lp-lines'>" + "".join(f"<li>{e(x)}</li>" for x in (rec.get("evidence") or {}).get("lines") or [])
                + "</ul>")
    if brief:
        body.append(f"<h2>The brief</h2><p>Saved {e(str(brief.get('created_at') or '')[:16])} by "
                    f"{e(brief.get('created_by') or '')}. Proposed change: {e(brief.get('proposed_change') or '')}</p>")
    else:
        body.append(f"<h2>The brief</h2><p>No brief yet. <a href='/c/{e(slug)}/creative-briefs?ad={e(ad)}'>Write the "
                    "variant brief</a> first; the replacement must be created after it.</p>")
    body.append("<h2>The replacement</h2><p>Meta ads are built in Ads Manager (there is no Meta ad creation here). "
                "Build the replacement there, then enter its ad id. It is read back from the account (the same "
                "account, active, created after the brief) before anything is measured, and the original and the "
                "replacement are measured separately.</p>")
    if token and brief:
        body.append(f"<form method='post' class='card'><input type='hidden' name='t' value='{e(token, quote=True)}'>"
                    "<label>Replacement ad id<input name='ad_id' inputmode='numeric' pattern='[0-9]{1,40}' required>"
                    "</label><button class='btn' type='submit'>Record the replacement</button></form>")
    changes = _changes_html(rec, ("original", "replacement"))
    if changes:
        body.append("<h2>Measured separately</h2>" + changes)
    return "<div class='lp-page'>" + "".join(body) + "</div>"


def lineage_page(slug: str, rec: dict, token: str, msg: str = "") -> str:
    facts = (rec.get("evidence") or {}).get("facts") or {}
    recorded = _recorded_refs(rec)
    body = [f"<h1>{e(rec.get('title') or 'Studio asset')}</h1>"]
    if msg:
        body.append(f"<p class='lp-msg'>{e(msg)}</p>")
    body.append(f"<p>{e(rec.get('sentence') or '')}</p>")
    w = facts.get("window") or {}
    rows = ""
    for c in facts.get("consumers") or []:
        ref = c.get("ref") or ""
        if ref in recorded:
            pick = "measured on its own"
        elif c.get("since"):
            pick = (f"<label><input type='checkbox' name='ref' value='{e(ref, quote=True)}'> measure from "
                    f"{e(c['since'])}</label>" if token else f"can be measured from {e(c['since'])}")
        else:
            pick = "started before the change history reaches; no before and after"
        rows += (f"<tr><td>{e(CL.PLATFORM_LABEL.get(c.get('platform'), c.get('platform') or ''))}</td>"
                 f"<td>{e(c.get('label') or ref)}<br><span class='lp-meta'>{e(ref)}</span></td>"
                 f"<td>{e(str(c.get('status') or '').lower())}</td><td>{e(_result_line(c.get('result')))}</td>"
                 f"<td>{pick}</td></tr>")
    roll = facts.get("rollup") or {}
    body.append(f"<h2>Ads that use it</h2><p class='lp-meta'>Own results over {e(w.get('start') or '')} to "
                f"{e(w.get('end') or '')}, each in its account's currency.</p>")
    table = ("<table class='tbl'><thead><tr><th>Platform</th><th>Where</th><th>Status</th><th>Own result</th>"
             "<th>Measured</th></tr></thead><tbody>" + rows + "</tbody></table>")
    if token:
        body.append(f"<form method='post'><input type='hidden' name='t' value='{e(token, quote=True)}'>{table}"
                    "<button class='btn' type='submit'>Measure the chosen ads, each on its own</button></form>")
    else:
        body.append(table)
    if roll.get("totals"):
        t = roll["totals"]
        body.append(f"<p>Across {int(roll.get('ads') or 0)} distinct consumers: {e(_result_line(t))}.</p>")
    elif roll.get("why"):
        body.append(f"<p class='lp-meta'>{e(roll['why'])}</p>")
    changes = _changes_html(rec, ("consumer",))
    if changes:
        body.append("<h2>Measured, each on its own</h2>" + changes)
    return "<div class='lp-page'>" + "".join(body) + "</div>"


def install_routes(app, host_module) -> None:
    """The replacement page (L14) and the lineage page (L34, L73). Both are
    for an agency person who may decide the follow up, with their own
    token. host_module() returns the portal (resolved at request time)."""
    from flask import abort, redirect, request

    def host():
        h = host_module()
        if h is None or not hasattr(h, "_can"):
            abort(404)
        return h

    def agency(h, slug) -> bool:
        fn = getattr(h, "_loop_agency", None)
        try:
            return bool(fn and fn(slug))
        except Exception:  # noqa: BLE001 - unknown is not agency
            return False

    def load(h, slug, lid, kind):
        h.require_key(slug)
        if not re.fullmatch(r"[0-9a-f]{24}", lid or "") or not agency(h, slug):
            abort(404)
        rec = LO.get(h._db(), slug, lid)
        if not rec or rec.get("kind") != kind:
            abort(404)
        actor = h._can(slug, LO.KINDS[kind]["decide"]) or ""
        return rec, actor

    def checked(h, slug, actor):
        if not actor or not hmac.compare_digest(str(request.form.get("t") or ""), h.mark_sign(slug, actor)):
            abort(403)

    def back(slug, lid, prefix, msg):
        return redirect(f"/c/{slug}/{prefix}/{lid}?msg=" + urllib.parse.quote(msg[:300]), code=303)

    def page(h, slug, title, body):
        client = h._client_row(slug) or {}
        return h._page(client.get("client_name") or slug, body, title=title)

    @app.route("/c/<slug>/creative-fatigue/<lid>", methods=["GET", "POST"], endpoint="creative_fatigue_replacement")
    def fatigue_replacement(slug, lid):
        h = host()
        rec, actor = load(h, slug, lid, "fatigue")
        db = h._db()
        ad = _digits(((rec.get("evidence") or {}).get("facts") or {}).get("ad_id") or (rec.get("scope") or {}).get("ad_id"))
        try:
            brief = current_brief(briefs_by_ad(db, slug), rec, ad)
        except Exception:  # noqa: BLE001 - said on the page
            brief = None
        if request.method == "POST":
            checked(h, slug, actor)
            client = h._client_row(slug) or {}
            if not brief:
                return back(slug, lid, "creative-fatigue", "Not saved: write the variant brief first.")
            why = CL.refusal(client, "meta")
            if why:
                return back(slug, lid, "creative-fatigue", f"Not saved: {why}")
            rid = _digits(request.form.get("ad_id"))
            if not rid or len(rid) > 40:
                return back(slug, lid, "creative-fatigue", "Not saved: enter the replacement's ad id (digits).")
            try:
                _search, graph = live_readers()
                node = graph(client)("GET", rid, {"fields": "id,account_id,effective_status,created_time,adset_id,"
                                                            "campaign_id,name"}) or {}
                judged = judge_meta_ad(client, node, after=brief.get("created_at"), want_ad=rid)
                if judged["state"] == "mismatch":
                    return back(slug, lid, "creative-fatigue", f"Not saved: {judged['why']}")
                changes = replacement_changes(rec, brief, node, actor, client)
            except LO.LoopError as exc:
                return back(slug, lid, "creative-fatigue", f"Not saved: {exc}")
            except Exception as exc:  # noqa: BLE001 - said, never a 500
                return back(slug, lid, "creative-fatigue", f"Not saved: the ad could not be read ({type(exc).__name__}).")
            done = [LH.record_change(db, slug, kind="fatigue", key=rec["key"], change=ch, actor=actor)
                    for ch in changes]
            if any(d is None for d in done):
                return back(slug, lid, "creative-fatigue", "Kept: the store did not take it; the Brain's next pass "
                                                           "records it.")
            return back(slug, lid, "creative-fatigue", "Recorded: the replacement is read back from the account, then "
                                                       "the original and the replacement are measured separately.")
        token = h.mark_sign(slug, actor) if actor else ""
        return page(h, slug, "Replacement", fatigue_page(slug, rec, brief, token, request.args.get("msg", "")[:300]))

    @app.route("/c/<slug>/creative-lineage/<lid>", methods=["GET", "POST"], endpoint="creative_lineage_page")
    def lineage(slug, lid):
        h = host()
        rec, actor = load(h, slug, lid, "asset")
        if request.method == "POST":
            checked(h, slug, actor)
            client = h._client_row(slug) or {}
            picked = set(request.form.getlist("ref"))
            facts = (rec.get("evidence") or {}).get("facts") or {}
            chosen = [c for c in facts.get("consumers") or [] if c.get("ref") in picked]
            if not chosen:
                return back(slug, lid, "creative-lineage", "Not saved: choose at least one ad.")
            done, refused = 0, []
            for c in chosen:
                why = CL.refusal(client, c.get("platform"))
                if why:
                    refused.append(why)
                    continue
                try:
                    ch = consumer_change(rec, c, actor, client)
                except LO.LoopError as exc:
                    refused.append(str(exc))
                    continue
                if LH.record_change(h._db(), slug, kind="asset", key=rec["key"], change=ch, actor=actor) is not None:
                    done += 1
            msg = f"Recorded {done}: each is read back, then measured on its own." if done else "Not saved."
            if refused:
                msg += " " + refused[0]
            return back(slug, lid, "creative-lineage", msg)
        token = h.mark_sign(slug, actor) if actor else ""
        return page(h, slug, "Ads that use it", lineage_page(slug, rec, token, request.args.get("msg", "")[:300]))
