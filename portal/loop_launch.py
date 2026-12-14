"""Launches, the overview, products and the geo holdout as follow ups (round
132, WS-B's module: L30, L06, L42, L43).

  L30 launches   A Performance Max publish that succeeded opens a launch
                 follow up keyed by the campaign resource (on_publish, the
                 success hook in pmax_host.publish), carrying the approval's
                 fingerprint. The campaign is created paused, so the follow up
                 waits for activation (through the Manage set status approval)
                 and nothing is observed. The launches producer reads the
                 campaign live: once it is enabled with impressions on a
                 completed day, that day's launch change is recorded (adopt)
                 with the publish receipt; READBACKS["launch"] verifies the
                 delivery again, and only then does the observation start.
                 MEASURES["launch"] reads the account's cost per conversion
                 before and after, with the new campaign's own figures and the
                 approved plan beside it. /pmax/publish stays blocked in
                 production by standing rule: this hook runs only where a
                 publish already succeeds.
  L06 overview   The goal card's cost per goal, 28 days against the 28 before:
                 15 percent or more worse, with at least 20 goal results in each
                 window and every report collected, opens one follow up with one
                 assigned link (the lead factor of diagnose.decompose). While a
                 person is fixing it, changes recorded on the client's other
                 follow ups are linked, and the goal is measured after the first
                 of them (the engine's windows and verdict); the observation is
                 shown on the card, a result becomes a candidate finding, and the
                 next sighting cites the accepted finding.
  L42 products   product_graph.opportunities, keyed {kind}:{item id}; money in
                 each currency on its own (never a total across two); a feed
                 item that matches nothing on the site is an external task in
                 Merchant Center, and the next product read that matches it
                 resolves the follow up with the product's figures.
  L43 holdout    The readout of the design in the business profile, read
                 through the due day, versioned (clients/<slug>/
                 holdout_designs), with the pretrend and coverage checks: an
                 invalid pretrend or missing days give no estimate; a valid
                 readout whose interval leaves out zero is a candidate finding
                 scoped to the cities.

Engine gaps worked around here (reported, not changed): the engine keys a
measurement by change kind and makes candidates only from a change's mature
result, so the overview and the holdout measure in their producers and write
their candidate findings themselves (idempotent by id, status candidate, a
person accepts). A producer otherwise only reads.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import math
import re
import sys

try:
    import loops as LO
except ImportError:  # pragma: no cover - package layout
    from portal import loops as LO

APPROVALS = "pmax_v2_approvals"
LAUNCH_LOOKBACK_DAYS = 120
LAUNCH_READS_PER_PASS = 10
LAUNCH_SPEC = {"metric": "cpa", "label": "account cost per conversion", "better": "lower", "window_days": 14,
               "lag_days": 7, "min_volume": 10, "band": 0.10, "volume": "conversions",
               "secondary": ["campaign_cost", "campaign_conversions", "campaign_cpa"]}
OVERVIEW_SPEC = {"metric": "cost_per_goal", "label": "cost per goal", "better": "lower", "window_days": 28,
                 "lag_days": 3, "min_volume": 20, "band": 0.10, "volume": "goal results"}
OVERVIEW_WINDOW = 28
OVERVIEW_WORSE = 0.15
OVERVIEW_MIN_RESULTS = 20
# A day is due for collection this many days after it ends (coverage.
# LAG_DAYS): the overview and the holdout read only through the due day, so
# every day they read can be proven collected.
DUE_LAG_DAYS = 2
FACTOR_LINKS = {"cpm": ("Review the audiences, bids and budgets in Manage", "/c/{slug}/manage"),
                "ctr": ("Review the creative that serves", "/c/{slug}/creative"),
                "cvr": ("Review the landing page and the lead flow", "/c/{slug}/optimize"),
                "qual": ("Review lead quality in the customer list", "/c/{slug}/crm")}
_CAMPAIGN_RN = re.compile(r"customers/(\d+)/campaigns/(\d+)")
# Round 544: a Meta Create launch is keyed meta:<ad account>/<campaign id>.
_META_KEY = re.compile(r"meta:([0-9]{1,20})/([0-9]{1,20})")
META_PLANS = "meta_create_plans"   # clients/<slug>/meta_create_plans (meta_create_api.collection)
BUILD_SENDS = "build_sends"   # clients/<slug>/build_sends (campaign_management.build.build_sends.COLLECTION), round 890
BUILD_LAUNCH_MAX = 50   # campaigns opened from one build send; a build holds one campaign per category
BUILD_HOOK_MAX = 10   # review N890-3: campaigns the send request itself opens; the producer opens the rest
BUILD_SENDS_MAX = 200   # review N890-2: build send records one pass reads for a client
# Round 899 (Codex C890-1): the pass reads the newest finished sends within the lookback first, then a
# page from a cursor kept per client, so later sends are never starved behind the first BUILD_SENDS_MAX.
BUILD_SENDS_NEWEST = 100   # newest sends inside the lookback, read every pass
BUILD_SENDS_PAGE = BUILD_SENDS_MAX - BUILD_SENDS_NEWEST   # the cursor's page, oldest first, wraps to the start
BUILD_SENDS_SCAN_MAX = 2000   # a store that cannot be queried: records looked at, at most
BUILD_CURSORS = "launch_cursors"   # clients/<slug>/launch_cursors/build_sends: the page cursor, never a send
e = html.escape


# ------------------------------------------------------------------ helpers

def _tz(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(name)) if name else dt.timezone.utc
    except Exception:  # noqa: BLE001
        return dt.timezone.utc


def _day(value):
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _num(value):
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


def _lb():
    try:
        import loop_budget as LB
    except ImportError:  # pragma: no cover
        from portal import loop_budget as LB
    return LB


def _F():
    try:
        import findings as F
    except ImportError:  # pragma: no cover
        from portal import findings as F
    return F


def _today(now, tz) -> dt.date:
    return now.astimezone(_tz(tz)).date()


def _loops(db, slug) -> list:
    try:
        return LO.list_loops(db, slug)
    except Exception:  # noqa: BLE001 - an unread store decides nothing
        return []


def _write_candidate(db, slug, cand) -> str:
    """The candidate a producer measured, written once (its id is the same
    for the same loop and source), unless a reviewed finding on the same
    scope already holds the same result (then that one is observed instead,
    as the engine's step 5 does). Returns the finding id, or ""."""
    F = _F()
    try:
        if F.get(db, slug, cand["id"]):
            return cand["id"]
        for f in F.list_findings(db, slug):
            if f.get("id") == cand["id"] or not F.same_applies(f.get("applies_to"), cand["applies_to"]):
                continue
            what, changed = F.later_result(f, result=cand["result"], on_date=cand["first_recorded"],
                                           note=f"a later measured result: {cand['claim']}")
            if what:
                F.put(db, slug, changed)
                if what == "observed":
                    return changed["id"]
        F.put(db, slug, cand)
        return cand["id"]
    except Exception as exc:  # noqa: BLE001 - kept for the next pass
        print(f"candidate not written for {slug}: {type(exc).__name__}: {str(exc)[:160]}", file=sys.stderr)
        return ""


# ------------------------------------------------------------------ L30: the launch

# Round 543 (audit rank 24, round A): the Search and standard builders open
# the same launch follow up as a Performance Max publish. Each source names
# where its approvals live, the change path its launch is recorded under and
# the words a person reads. The follow up itself is one kind, "launch", keyed
# by the campaign resource, so the producer, the read back and the measure
# are shared.
LAUNCH_SOURCES = {
    "pmax": {"collection": APPROVALS, "path": "pmax_publish", "run": "pm_",
             "label": "Performance Max", "approval": "the Performance Max approval",
             "links": {"pmax": "/c/{slug}/pmax"}},
    "standard": {"collection": "standard_campaign_approvals", "path": "standard_publish", "run": "sc_",
                 "label": "", "approval": "the campaign builder approval", "links": {}},
    "studio": {"collection": "studio_approvals", "path": "studio_publish", "run": "studio-",
               "label": "", "approval": "the campaign studio approval", "links": {}},
    # Round 544 (rank 24, round B part 1): a Meta Create plan sent whole. Its
    # plans live under the client (clients/<slug>/meta_create_plans), not in
    # a top level approvals collection, so _applied_approvals reads them on
    # their own (_meta_plans). Delivery is not read from Meta yet (round C).
    "meta_create": {"collection": META_PLANS, "path": "meta_create", "run": "mc_", "label": "Meta",
                    "approval": "the Meta Create campaign check", "links": {"meta_create": "/c/{slug}/meta/create"},
                    "platform": "meta"},
    # Round 890 (circles audit Nov 21, rank 2): a build sent from the search estimate through campaign
    # management (lms_host's build send, round 856). Its send records live under the client
    # (clients/<slug>/build_sends), so _applied_approvals skips it and _build_sends reads them. Every
    # campaign it created opens its own launch follow up, keyed by the campaign, under the build send's
    # own run id, so the launch change joins the build send's write log row and its mark.
    "lms_build": {"collection": BUILD_SENDS, "path": "lms_build_send", "run": "lmsb_", "label": "",
                  "approval": "the build review", "links": {"builds": "/c/{slug}/manage/builds"}},
}
_TYPE_LABEL = {"SEARCH": "Search", "PERFORMANCE_MAX": "Performance Max", "DEMAND_GEN": "Demand Gen",
               "SHOPPING": "Shopping", "DISPLAY": "Display", "STANDARD": "Campaign"}


def _source(name) -> str:
    return name if name in LAUNCH_SOURCES else "pmax"


def _plan_of(record: dict, approval_id: str, source: str = "pmax") -> dict:
    record = record or {}
    fp = record.get("fingerprint") or {}
    try:
        parsed = json.loads(record.get("plan_json") or "{}") or {}
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    campaign = parsed.get("campaign") if isinstance(parsed.get("campaign"), dict) else {}
    name = str(parsed.get("name") or campaign.get("name") or "")
    ctype = str(fp.get("type") or record.get("type") or campaign.get("type") or "").upper()
    budget = fp.get("budgetMicros") if fp.get("budgetMicros") is not None else record.get("budget_micros")
    return {"approval_id": str(approval_id or "")[:64],
            "operations_sha256": str(fp.get("operationsSha256") or record.get("plan_digest") or ""),
            "context_revision": str(record.get("context_revision") or "")[:64],
            "budget_micros": budget, "name": name[:120],
            "customer": str(fp.get("customerId") or record.get("customer_id") or ""),
            "source": _source(source), "type": ctype[:40],
            # Round 774 (audit portal31-5): the builder's own run id, the one
            # its write log rows carry, so the launch change joins its run.
            # A record from before round 774 has none; the change then keeps
            # the prefixed id it always had.
            "run_id": _run_text(record.get("run_id"))}


def _run_text(value) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return text if re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", text) else ""


def _launch_run(plan: dict, prefix: str) -> str:
    """The run id a launch change carries: the builder's own (round 774),
    or, for a plan recorded before it, the prefixed approval id."""
    return _run_text((plan or {}).get("run_id")) or prefix + str((plan or {}).get("approval_id") or "")[:20]


def _kind_label(plan: dict) -> str:
    src = LAUNCH_SOURCES[_source(plan.get("source"))]
    return src["label"] or _TYPE_LABEL.get(str(plan.get("type") or "").upper()) or "Campaign"


def _campaign_rn(names) -> str:
    return next((str(n) for n in names or [] if _CAMPAIGN_RN.fullmatch(str(n))), "")


def _launch_scope(rn: str, tz: str) -> dict:
    meta = _META_KEY.fullmatch(rn or "")
    if meta:
        return {"platform": "meta", "account": meta.group(1), "timezone": tz, "campaign_id": meta.group(2),
                "campaign_ids": [meta.group(2)], "resource": rn}
    m = _CAMPAIGN_RN.fullmatch(rn or "")
    customer, cid = (m.group(1), m.group(2)) if m else ("", "")
    return {"platform": "google", "account": customer, "timezone": tz, "campaign_id": cid, "campaign_ids": [cid],
            "resource": rn}


def _launch_sighting(slug: str, rn: str, plan: dict, *, tz: str, applied_at: str, observed=None) -> dict:
    observed = observed or {}
    status = str(observed.get("status") or "PAUSED")
    src = LAUNCH_SOURCES[_source(plan.get("source"))]
    short = plan.get("approval_id", "")[:8]
    name = plan.get("name") or rn
    day = str(applied_at or "")[:10]
    meta = _source(plan.get("source")) == "meta_create"
    built = _source(plan.get("source")) == "lms_build"   # round 890
    if meta and status == "ACTIVE":
        state_line = ("Turned on in Meta, with no impressions on a completed day yet: nothing is observed until "
                      "it delivers.")
    elif meta:
        state_line = ("Created paused in Meta and awaiting activation in Meta Ads Manager: nothing is observed "
                      "until it is turned on and delivers impressions on a completed day.")
    elif status == "ENABLED":
        state_line = ("Enabled, with no impressions on a completed day yet: nothing is observed until it delivers.")
    else:
        state_line = (f"Created paused through {src['approval']} and awaiting activation: nothing is "
                      "observed until it is enabled and delivers impressions on a completed day.")
    links = {"manage": f"/c/{slug}/manage"}
    links.update({k: v.format(slug=slug) for k, v in src["links"].items()})
    if meta:
        first = (f"Checked plan {short}: {str(plan.get('operations_sha256') or '')[:16]} plan digest, "
                 f"run {plan.get('context_revision') or 'not recorded'}.")
        second = "Activation is done in Meta Ads Manager; nothing turns it on from here."
        recommend = {"kind": "external_task", "automatic": False,
                     "label": "Turn it on in Meta Ads Manager when it should start serving",
                     "href": f"/c/{slug}/meta/create"}
    elif _source(plan.get("source")) == "lms_build":
        first = (f"Sent build {plan.get('approval_id')}: {str(plan.get('operations_sha256') or '')[:16]} "
                 f"build document digest, run {plan.get('run_id') or 'not recorded'}.")
        second = "Activation goes through the Manage set status approval; nothing enables it from here."
        recommend = {"kind": "approved_path", "automatic": False, "path": "manage_approval",
                     "label": "Enable it through the Manage approval when it should start serving",
                     "href": f"/c/{slug}/manage"}
    else:
        first = (f"Approved plan {plan.get('approval_id')}: {str(plan.get('operations_sha256') or '')[:16]} "
                 f"{'plan digest' if _source(plan.get('source')) == 'studio' else 'operations fingerprint'}, "
                 f"context revision {plan.get('context_revision') or 'not recorded'}.")
        second = "Activation goes through the Manage set status approval; nothing enables it from here."
        recommend = {"kind": "approved_path", "automatic": False, "path": "manage_approval",
                     "label": "Enable it through the Manage approval when it should start serving",
                     "href": f"/c/{slug}/manage"}
    return {"kind": "launch", "key": rn, "severity": "low",
            "title": f"{_kind_label(plan)} launch: {name} ({'build' if built else 'plan'} {short})",
            "sentence": f"{name} was created on {day} from the {'sent build' if built else 'approved plan'} {short}. "
                        f"{state_line}",
            "lines": [first, second],
            "facts": {"status": status, "plan": plan, "resource": rn, "impressions": observed.get("impressions")},
            "premise": {"status": status, "plan": plan.get("approval_id")},
            "scope": _launch_scope(rn, tz), "measure": dict(LAUNCH_SPEC),
            "recommend": recommend,
            "links": links}


def on_launch(db, slug: str, actor: str, record: dict, *, approval_id: str, source: str,
              client: dict | None = None, now: dt.datetime | None = None) -> dict | None:
    """The success hook of every campaign builder (Performance Max publish,
    the standard builder, the campaign studio): opens the launch follow up
    for the created campaign (paused, awaiting activation) with the
    approval's fingerprint. It records no change: the campaign has not
    delivered, so there is nothing to read back or measure yet. A follow up
    already open for the campaign is left as it is. Never raises."""
    try:
        now = now or dt.datetime.now(dt.timezone.utc)
        rn = _campaign_rn((record or {}).get("resource_names"))
        if not rn:
            return None
        plan = _plan_of(record, approval_id, source)
        return _open_launch(db, slug, actor, rn, plan, record.get("resource_names"), client, now)
    except Exception as exc:  # noqa: BLE001 - the campaign already exists; the producer backstops
        print(f"launch hook failed for {slug}: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return None


def _open_launch(db, slug, actor, rn, plan, resource_names, client, now):
    tz = str((client or {}).get("tz") or "")
    s = _launch_sighting(slug, rn, plan, tz=tz, applied_at=LO._iso(now))
    s["facts"].update(publisher=str(actor or "")[:160], resource_names=list(resource_names or [])[:20],
                      published_at=LO._iso(now))
    return LO.mutate(db, slug, LO.loop_id(slug, "launch", rn), lambda h: LO.sight(h, slug, s, now) if not h else None)


def meta_launch(held, plan_id) -> tuple:
    """(key, plan, resource names) of a Meta Create plan that was sent whole
    (state complete, the campaign step sent with its id, on the plan's own
    ad account), or None. Anything else opens nothing."""
    if not isinstance(held, dict) or held.get("kind") != "meta_create" or held.get("state") != "complete":
        return None
    plan = held.get("plan") if isinstance(held.get("plan"), dict) else {}
    acct = str(held.get("account") or "")
    if not acct or str(plan.get("account_id") or "") != acct or not re.fullmatch(r"[0-9]{1,20}", acct):
        return None
    log = held.get("log") if isinstance(held.get("log"), dict) else {}
    ads = plan.get("ads")
    if not isinstance(ads, list) or not ads:
        return None
    ids = {}
    for step in ["campaign", "adset"] + [f"ad:{i}" for i in range(len(ads))]:
        e = log.get(step)
        if not isinstance(e, dict) or e.get("state") != "sent" or not re.fullmatch(r"[0-9]{1,20}", str(e.get("id") or "")):
            return None
        ids[step] = str(e["id"])
    if len(set(ids.values())) != len(ids):   # review R544-N2: every object is its own
        return None
    key = f"meta:{acct}/{ids['campaign']}"
    campaign = plan.get("campaign") if isinstance(plan.get("campaign"), dict) else {}
    out = {"approval_id": str(plan_id or "")[:64], "operations_sha256": str(held.get("digest") or plan.get("digest") or ""),
           "context_revision": str(plan.get("run_id") or "")[:64], "budget_micros": None,
           "name": str(campaign.get("name") or "")[:120], "customer": acct, "source": "meta_create", "type": "META",
           "run_id": _run_text(plan_id)}   # round 774: Meta Create's write log rows carry the plan id
    names = [key] + [f"meta:{acct}/{s}/{i}" for s, i in ids.items() if s != "campaign"]
    return key, out, names[:20]


def on_meta_create(db, slug: str, actor: str, held: dict, *, plan_id: str, client: dict | None = None,
                   now: dt.datetime | None = None) -> dict | None:
    """Round 544: the success hook of the Meta Create send (meta_create_send,
    round 400). When every step of a plan was sent and read back, opens the
    launch follow up for the campaign, created paused and awaiting
    activation in Meta Ads Manager. It records no change and reads nothing
    from Meta. A follow up already open for the campaign is left as it is.
    Never raises; the producer backstops a lost hook."""
    try:
        now = now or dt.datetime.now(dt.timezone.utc)
        got = meta_launch(held, plan_id)
        if not got:
            return None
        key, plan, names = got
        return _open_launch(db, slug, actor, key, plan, names, client, now)
    except Exception as exc:  # noqa: BLE001 - the campaign already exists in Meta; the producer backstops
        print(f"meta launch hook failed for {slug}: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return None


_BUILD_ID = re.compile(r"b_[0-9a-f]{20}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_CUSTOMER = re.compile(r"[0-9]{1,20}")


def build_launches(rec) -> bool:
    """Round 984 (circles audit Nov 28, Ready 4): True for a build send whose campaigns are known to be
    in the account: it finished done, or a person resolved an unclear send and found the campaign there
    (state resolved, found created; the ids they saw are its names_json). Never raises."""
    try:
        return isinstance(rec, dict) and (rec.get("state") == "done"
                                          or (rec.get("state") == "resolved" and rec.get("found") == "created"))
    except Exception:  # noqa: BLE001
        return False


def build_launch(rec, slug: str) -> list:
    """Round 890: [(campaign resource, plan, resource names)] of a build send that finished done
    (every item created and the read back matched), one per campaign it created on its own account,
    in send order, at most BUILD_LAUNCH_MAX. Round 984: also a send a person resolved as created, from
    the campaign ids they recorded. Anything else (not done, resolved as nothing, another client, an
    odd record, a name on another account) gives nothing. Never raises."""
    try:
        if not build_launches(rec):
            return []
        if not slug or rec.get("client_slug") != slug:   # review N890-5: the client is always checked
            return []
        bid, cid = str(rec.get("build_id") or ""), str(rec.get("customer_id") or "")
        if not _BUILD_ID.fullmatch(bid) or not _CUSTOMER.fullmatch(cid):
            return []
        names = json.loads(rec.get("names_json") or "[]")
        if not isinstance(names, list):
            return []
        digest = str(rec.get("document_digest") or "")
        plan = {"approval_id": bid, "operations_sha256": digest if _DIGEST.fullmatch(digest) else "",
                "context_revision": "", "budget_micros": None, "name": "", "customer": cid,
                "source": "lms_build", "type": "SEARCH", "run_id": _run_text(rec.get("run_id"))}
        out, seen = [], set()
        for n in names:
            m = _CAMPAIGN_RN.fullmatch(n) if isinstance(n, str) else None
            if not m or m.group(1) != cid or n in seen:
                continue
            seen.add(n)
            out.append((n, dict(plan), [n]))
            if len(out) >= BUILD_LAUNCH_MAX:
                break
        return out
    except Exception:  # noqa: BLE001 - an odd record opens nothing
        return []


def on_build_send(db, slug: str, actor: str, rec: dict, *, client: dict | None = None,
                  now: dt.datetime | None = None) -> list:
    """Round 890 (circles audit Nov 21, rank 2): the success hook of the estimator's build send
    (lms_host, round 856). For a send that finished done, every campaign it created (paused) opens
    its launch follow up, awaiting activation, with the build's id, digest and run id. It records no
    change and reads nothing from Google. A follow up already open for a campaign is left as it is.
    Never raises; the producer backstops a lost hook (_build_sends)."""
    opened = []
    try:
        now = now or dt.datetime.now(dt.timezone.utc)
        for rn, plan, names in build_launch(rec, slug)[:BUILD_HOOK_MAX]:
            try:
                opened.append(_open_launch(db, slug, actor, rn, plan, names, client, now))
            except Exception as exc:  # noqa: BLE001 - one campaign never hides the others
                print(f"build launch hook failed for {slug}: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - the campaigns already exist; the producer backstops
        print(f"build launch hook failed for {slug}: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
    return opened


def _finished_ts(value):
    """A build send's finished_at (ISO with its zone) as a timestamp, or None."""
    try:
        t = dt.datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        if t.tzinfo is None:
            return None
        ts = t.timestamp()
        return ts if math.isfinite(ts) else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _iso_z(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _send_cursor(col_parent):
    """(ref, finished_at, doc id) of the client's build send page cursor, or (ref or None, "", "") to
    start from the beginning of the lookback. An odd cursor starts again. Never raises."""
    try:
        ref = col_parent.collection(BUILD_CURSORS).document(BUILD_SENDS)
    except Exception:  # noqa: BLE001
        return None, "", ""
    try:
        snap = ref.get()
        d = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
        fin, sid = d.get("fin"), d.get("id")
        # review N899-2: kept as saved (any finished_at text and document id a page ended on), so an odd
        # last record never pins the cursor; only a shape that cannot be a cursor starts again
        if isinstance(fin, str) and isinstance(sid, str) and 0 < len(fin) <= 64 and 0 < len(sid) <= 200 \
                and "/" not in sid and fin.isprintable() and sid.isprintable():
            return ref, fin, sid
    except Exception:  # noqa: BLE001 - start from the beginning
        pass
    return ref, "", ""


def _send_snaps(col, low: str, high: str, after: tuple) -> tuple:
    """(newest, page) of finished sends with low <= finished_at <= high: the BUILD_SENDS_NEWEST newest,
    and BUILD_SENDS_PAGE in (finished_at, id) order after `after` (("", "") = from the start). The
    lookback is applied before the limit (finished_at is a uniform UTC text, round 856's _iso, so text
    order is time order). A store that cannot be asked that way is read whole, at most
    BUILD_SENDS_SCAN_MAX records, and the same rules applied here. A store that refuses a query raises
    (the caller opens nothing that pass), never a silent read of the whole collection."""
    try:
        where = getattr(col, "where")
    except AttributeError:   # review N899-3: only a store without queries is read whole
        where = None
    if where is not None:
        base = where("finished_at", ">=", low).where("finished_at", "<=", high)   # review N899-1
        newest = list(base.order_by("finished_at", direction="DESCENDING").limit(BUILD_SENDS_NEWEST).stream())
        q = base.order_by("finished_at").order_by("__name__")
        if after[0]:
            q = q.start_after({"finished_at": after[0], "__name__": after[1]})
        page = list(q.limit(BUILD_SENDS_PAGE).stream())
        return newest[:BUILD_SENDS_NEWEST], page[:BUILD_SENDS_PAGE]
    rows = []
    for i, snap in enumerate(col.stream()):
        if i >= BUILD_SENDS_SCAN_MAX:
            break
        try:
            fin = (snap.to_dict() or {}).get("finished_at")
        except Exception:  # noqa: BLE001
            continue
        if isinstance(fin, str) and low <= fin <= high:
            rows.append((fin, str(getattr(snap, "id", "") or ""), snap))
    rows.sort(key=lambda r: (r[0], r[1]))
    newest = [r[2] for r in sorted(rows, key=lambda r: (r[0], r[1]), reverse=True)[:BUILD_SENDS_NEWEST]]
    page = [r[2] for r in rows if not after[0] or (r[0], r[1]) > after][:BUILD_SENDS_PAGE]
    return newest, page


def _build_sends(db, slug, now) -> list:
    """Round 890: (campaign resource, plan, resource names, actor, finished) of this client's build
    sends that finished done within the lookback (the backstop when the hook was lost). A store or a
    record that cannot be read gives nothing, never fatal; one bad record never hides the others.

    Round 899 (Codex C890-1): at most BUILD_SENDS_MAX records a pass, the lookback applied before the
    limit: the newest finished sends, and a page from the client's cursor (launch_cursors/build_sends)
    that moves on each pass and starts again after the last page, so every send inside the lookback is
    reached by repeated bounded passes. A send seen twice is given once; a campaign already followed
    is skipped by the caller. A cursor that cannot be saved only means the page is read again."""
    out = []
    horizon = now.timestamp() - LAUNCH_LOOKBACK_DAYS * 86400
    latest = now.timestamp() + 86400
    try:
        parent = db.collection("clients").document(slug)
        col = parent.collection(BUILD_SENDS)
        ref, cfin, cid = _send_cursor(parent)
        newest, page = _send_snaps(col, _iso_z(horizon), _iso_z(latest), (cfin, cid))
    except Exception:  # noqa: BLE001 - an unread store opens nothing
        return out
    if ref is not None:
        nxt = {"fin": "", "id": ""}
        if len(page) >= BUILD_SENDS_PAGE:
            try:
                last = page[-1]
                nxt = {"fin": str((last.to_dict() or {}).get("finished_at") or ""), "id": str(last.id)}
            except Exception:  # noqa: BLE001 - start again next pass
                nxt = {"fin": "", "id": ""}
        if (nxt["fin"], nxt["id"]) != (cfin, cid):
            try:
                ref.set(dict(nxt, at=_iso_z(now.timestamp())))
            except Exception:  # noqa: BLE001 - the next pass reads the same page again
                pass
    seen = set()
    for snap in list(newest) + list(page):
        try:
            sid = str(getattr(snap, "id", "") or "")
            if sid in seen:
                continue
            seen.add(sid)
            d = snap.to_dict() or {}
            if not build_launches(d):   # round 984: done, or resolved as created
                continue
            fin = _finished_ts(d.get("finished_at"))
            if fin is None or not horizon <= fin <= latest:
                continue
            actor = str((d.get("resolved_by") if d.get("state") == "resolved" else "") or d.get("started_by") or "")
            for rn, plan, names in build_launch(d, slug):
                out.append((rn, plan, names, actor, fin))
        except Exception:  # noqa: BLE001
            continue
    return out


def on_publish(db, slug: str, actor: str, record: dict, *, approval_id: str, client: dict | None = None,
               now: dt.datetime | None = None) -> dict | None:
    """The success hook of pmax_host.publish (round 132), now one source of
    on_launch. Never raises."""
    return on_launch(db, slug, actor, record, approval_id=approval_id, source="pmax", client=client, now=now)


def _applied_approvals(db, slug, now) -> list:
    """(approval id, record, source) of this client's published campaign
    approvals within the lookback, from every builder (the backstop when the
    hook was lost). A source that cannot be read is skipped, never fatal."""
    out = []
    horizon = now.timestamp() - LAUNCH_LOOKBACK_DAYS * 86400
    for source, spec in LAUNCH_SOURCES.items():
        if source in ("meta_create", "lms_build"):
            continue   # read under the client by _meta_plans and _build_sends
        try:
            col = db.collection(spec["collection"])
            try:
                snaps = col.where("slug", "==", slug).stream()
            except Exception:  # noqa: BLE001 - a store without where: read and filter
                snaps = col.stream()
            for snap in snaps:
                d = snap.to_dict() or {}
                if d.get("slug") == slug and d.get("status") == "APPLIED" and float(d.get("applied_at") or 0) >= horizon:
                    out.append((snap.id, d, source))
        except Exception:  # noqa: BLE001
            continue
    return out


def _meta_account(client) -> str:
    """The client's connected Meta ad account number (the rule of
    meta_manage.account), or "" when it is not a number."""
    acct = str((client or {}).get("meta_ad_account_id") or "").removeprefix("act_")
    return acct if re.fullmatch(r"[0-9]{1,20}", acct) else ""


def _meta_plans(db, slug, now, client=None) -> list:
    """(key, plan, resource names, actor, finished) of this client's Meta
    Create plans sent whole within the lookback, on the ad account the
    client is connected to now (the backstop when the hook was lost). A
    plan or a store that cannot be read gives nothing, never fatal."""
    out = []
    acct = _meta_account(client)
    if not acct:
        return out
    horizon = now.timestamp() - LAUNCH_LOOKBACK_DAYS * 86400
    latest = now.timestamp() + 86400
    try:
        snaps = list(db.collection("clients").document(slug).collection(META_PLANS).stream())
    except Exception:  # noqa: BLE001 - an unread store opens nothing
        return out
    for snap in snaps:
        try:   # review R544-N1: one bad plan never hides the others
            d = snap.to_dict() or {}
            fin = d.get("finished")
            if isinstance(fin, bool) or not isinstance(fin, (int, float)) or not math.isfinite(fin) \
                    or not horizon <= fin <= latest:   # review R544-B2: NaN, infinite or far future
                continue
            if str(d.get("account") or "") != acct:
                continue
            got = meta_launch(d, snap.id)
            if got:
                out.append(got + (str(d.get("actor") or ""), float(fin)))
        except Exception:  # noqa: BLE001
            continue
    return out


META_GONE = ("DELETED", "ARCHIVED", "NOT_FOUND")


def _lm():
    try:
        import loop_meta as LM
    except ImportError:  # pragma: no cover - package layout
        from portal import loop_meta as LM
    return LM


def _meta_today(call, account: str, now: dt.datetime) -> tuple:
    """(today in the ad account's own time zone, its zone name). Meta counts
    a day in the ad account's time zone, so a completed day is read there.
    Raises when the account cannot be read."""
    node = call("GET", "act_" + account, {"fields": "id,account_id,timezone_name"}) or {}
    if str(node.get("account_id") or str(node.get("id") or "").removeprefix("act_")) != account:
        raise ValueError("the ad account read back as another account")
    name = str(node.get("timezone_name") or "")
    if not name:
        raise ValueError("the ad account has no time zone")
    from zoneinfo import ZoneInfo
    ZoneInfo(name)   # review R545-N5: an unknown zone raises (partial), never read as UTC
    return _today(now, name), name


def _read_meta_campaign(call, account: str, cid: str, start: dt.date, through: dt.date) -> dict:
    """{status, effective_status, days: {date: impressions}} of one Meta
    campaign, Graph GET only. OTHER_ACCOUNT when it belongs to another ad
    account; NOT_FOUND when Meta returns nothing. Raises when it cannot be
    read whole (a second page of days is not guessed)."""
    node = call("GET", cid, {"fields": "id,account_id,status,effective_status"}) or {}
    if str(node.get("id") or "") != cid:
        return {"status": "NOT_FOUND", "days": {}}
    if str(node.get("account_id") or "").removeprefix("act_") != account:
        return {"status": "OTHER_ACCOUNT", "days": {}}
    status = str(node.get("status") or "UNKNOWN").upper()
    out = {"status": status, "effective_status": str(node.get("effective_status") or "").upper(), "days": {}}
    if through >= start:   # review R545-B2: a deleted campaign's delivery is still read
        body = call("GET", f"{cid}/insights", {"fields": "impressions", "time_increment": 1, "limit": 500,
                                               "time_range": json.dumps({"since": start.isoformat(),
                                                                         "until": through.isoformat()})}) or {}
        rows = body.get("data") if isinstance(body, dict) else None
        if not isinstance(rows, list) or ((body.get("paging") or {}).get("next")):
            raise ValueError("the delivery read did not come back whole")
        for r in rows:
            d = str((r or {}).get("date_start") or "")[:10]
            if d and start.isoformat() <= d <= through.isoformat():
                out["days"][d] = out["days"].get(d, 0.0) + (_num((r or {}).get("impressions")) or 0.0)
    return out


def _meta_ready(ctx, client, key: str) -> str:
    """Why no Meta read is made for this launch ("" when it may be): the
    key, the Meta fence and a reader in this pass. Nothing is read."""
    m = _META_KEY.fullmatch(key or "")
    if not m:
        return "The follow up does not name its Meta campaign."
    why = _lm().fence(client, m.group(1))
    if why:
        return why
    if not ctx.get("graph"):
        return "No Meta reader in this pass."
    return ""


def _meta_delivery(ctx, client, key: str, start, now) -> tuple:
    """(read, why, zone name) for a Meta launch: why is set when no read is
    made (_meta_ready); read raises are left to the caller. The read starts
    a day before `start` (a UTC date), so the first day in the ad account's
    zone is never missed (review R545-N6); the campaign did not exist then."""
    why = _meta_ready(ctx, client, key)
    if why:
        return None, why, ""
    m = _META_KEY.fullmatch(key)
    account, cid = m.group(1), m.group(2)
    call = ctx["graph"](client)
    today, zone = _meta_today(call, account, now)
    start = (start - dt.timedelta(days=1)) if start else today
    return _read_meta_campaign(call, account, cid, start, today - dt.timedelta(days=1)), "", zone


def _read_campaign(search, client, rn: str, start: dt.date, through: dt.date) -> dict:
    """{status, days: {date: impressions}} of one campaign, live and read
    only. Raises when the account cannot be read."""
    rows = search(client, f"SELECT campaign.resource_name, campaign.status FROM campaign "
                          f"WHERE campaign.resource_name = '{rn}'", timeout=(4, 20))
    if not rows:
        return {"status": "NOT_FOUND", "days": {}}
    status = str(((rows[0] or {}).get("campaign") or {}).get("status") or "UNKNOWN")
    days = {}
    if through >= start:
        got = search(client, f"SELECT campaign.resource_name, segments.date, metrics.impressions FROM campaign "
                             f"WHERE campaign.resource_name = '{rn}' AND segments.date BETWEEN '{start.isoformat()}' "
                             f"AND '{through.isoformat()}'", timeout=(4, 20))
        for r in got or []:
            d = str(((r or {}).get("segments") or {}).get("date") or "")[:10]
            imp = _num(((r or {}).get("metrics") or {}).get("impressions")) or 0.0
            if d:
                days[d] = days.get(d, 0.0) + imp
    return {"status": status, "days": days}


def _first_delivery(read: dict) -> str:
    return next((d for d in sorted(read.get("days") or {}) if (read["days"][d] or 0) > 0), "")


def launches(ctx, slug, client, parts, now):
    """L30's producer: each launch awaiting activation, read live (the
    campaign's status and its impressions per completed day). The day it is
    first enabled with impressions, its launch change is recorded (adopt);
    until then its follow up waits for a person to activate it."""
    db = ctx.get("db")
    out = {"read": "complete", "kinds": ["launch"], "sightings": [], "cleared": {}, "retired": {}, "adopt": []}
    if db is None:
        return dict(out, read="unavailable")
    tz = str((client or {}).get("tz") or "")
    today = _today(now, tz)
    held = {r.get("key"): r for r in _loops(db, slug) if r.get("kind") == "launch"}
    for aid, record, source in _applied_approvals(db, slug, now):
        rn = _campaign_rn(record.get("resource_names"))
        if rn and rn not in held:
            held_now = {r.get("key") for r in out["sightings"]}
            if rn in held_now:
                continue
            at = dt.datetime.fromtimestamp(float(record.get("applied_at") or now.timestamp()), dt.timezone.utc)
            s = _launch_sighting(slug, rn, _plan_of(record, aid, source), tz=tz, applied_at=LO._iso(at))
            s["facts"].update(publisher=str(record.get("actor") or "")[:160],
                              resource_names=list(record.get("resource_names") or [])[:20], published_at=LO._iso(at))
            out["sightings"].append(s)
    for key, plan, names, actor, fin in _meta_plans(db, slug, now, client):
        if key in held or key in {r.get("key") for r in out["sightings"]}:
            continue
        try:
            at = dt.datetime.fromtimestamp(fin, dt.timezone.utc)
        except (ValueError, OverflowError, OSError):
            continue
        s = _launch_sighting(slug, key, plan, tz=tz, applied_at=LO._iso(at))
        s["facts"].update(publisher=actor[:160], resource_names=list(names), published_at=LO._iso(at))
        out["sightings"].append(s)
    for key, plan, names, actor, fin in _build_sends(db, slug, now):   # round 890
        if key in held or key in {r.get("key") for r in out["sightings"]}:
            continue
        try:
            at = dt.datetime.fromtimestamp(fin, dt.timezone.utc)
        except (ValueError, OverflowError, OSError):
            continue
        s = _launch_sighting(slug, key, plan, tz=tz, applied_at=LO._iso(at))
        s["facts"].update(publisher=actor[:160], resource_names=list(names), published_at=LO._iso(at))
        out["sightings"].append(s)
    search = ctx.get("search")
    why = _lb()._fence(client, "gads")
    reads = 0
    for rn, rec in held.items():
        if rec.get("state") not in LO.LIVE or any(c.get("kind") == "launch" for c in rec.get("changes") or []):
            continue
        if _META_KEY.fullmatch(str(rn or "")):
            # Round 545: a Meta launch is read through the Graph (GET only),
            # behind the Meta fence, its days in the ad account's time zone.
            if _meta_ready(ctx, client, rn):   # review R545-N3: no read, no read counted
                out["read"] = "partial"
                continue
            if reads >= LAUNCH_READS_PER_PASS:
                out["read"] = "partial"
                continue
            reads += 1
            facts = (rec.get("evidence") or {}).get("facts") or {}
            plan = facts.get("plan") or {}
            try:
                read, mwhy, zone = _meta_delivery(ctx, client, rn, _day(facts.get("published_at"))
                                                  or _day(rec.get("opened_at")), now)
            except Exception:  # noqa: BLE001 - unread decides nothing
                out["read"] = "partial"
                continue
            if mwhy or read is None or read["status"] == "OTHER_ACCOUNT":
                out["read"] = "partial"
                continue
            # Review R545-B2 and N8: a campaign that delivered on a completed
            # day is recorded whatever it reads now (paused or deleted after
            # delivering); its read back then says it is not serving.
            first = _first_delivery(read)
            if not first and read["status"] in META_GONE:
                out["retired"][rn] = "The campaign was deleted or archived in Meta before it delivered."
                continue
            if first:
                scope = _launch_scope(rn, zone or tz)   # review R545-N7: the ad account's own zone
                goal = _lb()._goal(ctx, slug)
                if goal.get("meta_resolved") and goal.get("meta_action"):   # review R545-B1: frozen at adopt
                    scope["goal_action"] = str(goal["meta_action"])[:80]
                out["adopt"].append({"kind": "launch", "key": rn, "change": {
                    "id": "ch_launch_" + hashlib.sha256(f"{rn}|{plan.get('approval_id')}".encode()).hexdigest()[:16],
                    "kind": "launch", "path": "meta_create",
                    "run_id": _launch_run(plan, "mc_"),
                    "receipt": {"approval_id": plan.get("approval_id"),
                                "resource_names": list(facts.get("resource_names") or [rn]), "platform_answer": "APPLIED"},
                    "applied_at": LO._iso(now), "applied_day": first, "by": facts.get("publisher") or "write_log",
                    "scope": scope, "before": {"status": "PAUSED"},
                    "after": {"status": read["status"], "first_day": first, "impressions": read["days"][first], "plan": plan},
                    "measure": dict(LAUNCH_SPEC, label="account cost per result", volume="results")}})
                continue
            s = _launch_sighting(slug, rn, plan, tz=tz, applied_at=facts.get("published_at") or rec.get("opened_at"),
                                 observed={"status": read["status"], "impressions": sum(read["days"].values())})
            s["facts"].update({k: facts.get(k) for k in ("publisher", "resource_names", "published_at")})
            out["sightings"].append(s)
            continue
        if why or not search:
            out["read"] = "partial"
            continue
        if reads >= LAUNCH_READS_PER_PASS:
            out["read"] = "partial"
            continue
        reads += 1
        facts = (rec.get("evidence") or {}).get("facts") or {}
        plan = facts.get("plan") or {}
        published = _day(facts.get("published_at")) or _day(rec.get("opened_at")) or today
        try:
            read = _read_campaign(search, client, rn, published, today - dt.timedelta(days=1))
        except Exception:  # noqa: BLE001 - unread decides nothing
            out["read"] = "partial"
            continue
        if read["status"] in ("REMOVED", "NOT_FOUND"):
            out["retired"][rn] = "The campaign was removed from the account before it delivered."
            continue
        first = _first_delivery(read) if read["status"] == "ENABLED" else ""
        if first:
            out["adopt"].append({"kind": "launch", "key": rn, "change": {
                "id": "ch_launch_" + hashlib.sha256(f"{rn}|{plan.get('approval_id')}".encode()).hexdigest()[:16],
                "kind": "launch", "path": LAUNCH_SOURCES[_source(plan.get("source"))]["path"],
                "run_id": _launch_run(plan, LAUNCH_SOURCES[_source(plan.get("source"))]["run"]),
                "receipt": {"approval_id": plan.get("approval_id"), "resource_names": list(facts.get("resource_names")
                                                                                            or [rn]),
                            "platform_answer": "APPLIED"},
                "applied_at": LO._iso(now), "applied_day": first, "by": facts.get("publisher") or "write_log",
                "scope": _launch_scope(rn, tz), "before": {"status": "PAUSED"},
                "after": {"status": "ENABLED", "first_day": first, "impressions": read["days"][first], "plan": plan},
                "measure": dict(LAUNCH_SPEC)}})
            continue
        s = _launch_sighting(slug, rn, plan, tz=tz, applied_at=facts.get("published_at") or rec.get("opened_at"),
                             observed={"status": read["status"], "impressions": sum(read["days"].values())})
        s["facts"].update({k: facts.get(k) for k in ("publisher", "resource_names", "published_at")})
        out["sightings"].append(s)
    return out


def read_launch(ctx, slug, client, rec, change, now):
    """Verified only when the campaign is enabled with impressions on a
    completed day from the change's day on; paused again is a mismatch."""
    scope = change.get("scope") or {}
    if scope.get("platform") == "meta":
        return _read_meta_launch(ctx, client, change, now)
    rn = str(scope.get("resource") or _campaign_rn((change.get("receipt") or {}).get("resource_names")))
    if not _CAMPAIGN_RN.fullmatch(rn):
        return {"state": "unreadable", "why": "The change does not name its campaign."}
    why = _lb()._fence(client, "gads")
    if why:
        return {"state": "unreadable", "why": why}
    search = ctx.get("search")
    if not search:
        return {"state": "unreadable", "why": "Google Ads cannot be read from this pass."}
    start = _day(change.get("applied_day")) or _today(now, scope.get("timezone"))
    read = _read_campaign(search, client, rn, start, _today(now, scope.get("timezone")) - dt.timedelta(days=1))
    shown = sum(read["days"].values())
    observed = {"status": read["status"], "first_day": _first_delivery(read), "impressions": shown}
    if read["status"] == "ENABLED" and shown > 0:
        return {"state": "verified", "observed": observed,
                "why": f"Enabled, with impressions from {observed['first_day']} on completed days."}
    if read["status"] == "ENABLED":
        return {"state": "uncertain", "observed": observed, "why": "Enabled, no impressions on a completed day yet."}
    return {"state": "mismatch", "observed": observed,
            "why": f"The campaign reads {read['status'].lower()}, not serving, so nothing is observed."}


def _read_meta_launch(ctx, client, change, now):
    """Round 545: a Meta launch is verified only when the campaign is active
    with impressions on a completed day (the ad account's day) from the
    change's day on; paused, deleted or another account is a mismatch."""
    key = str((change.get("scope") or {}).get("resource") or "")
    try:
        read, why, _today_ = _meta_delivery(ctx, client, key, _day(change.get("applied_day")), now)
    except Exception as exc:  # noqa: BLE001 - unread decides nothing
        return {"state": "unreadable", "why": f"Meta could not be read ({type(exc).__name__}); read again later."}
    if why or read is None:
        return {"state": "unreadable", "why": why or "Meta could not be read."}
    shown = sum(read["days"].values())
    observed = {"status": read["status"], "first_day": _first_delivery(read), "impressions": shown}
    if read["status"] == "OTHER_ACCOUNT":
        return {"state": "mismatch", "observed": observed, "why": "The campaign belongs to another ad account."}
    if read["status"] == "ACTIVE" and shown > 0:
        return {"state": "verified", "observed": observed,
                "why": f"Active in Meta, with impressions from {observed['first_day']} on completed days."}
    if read["status"] == "ACTIVE":
        return {"state": "uncertain", "observed": observed, "why": "Active, no impressions on a completed day yet."}
    return {"state": "mismatch", "observed": observed,
            "why": f"The campaign reads {read['status'].lower()} in Meta, not serving, so nothing is observed."}


def _account_totals(dash, token, slug, start, end, platform: str = "gads", action: str = "") -> dict | None:
    t = _lb().campaign_totals(dash, token, slug, platform, start, end, action=action)
    if t is None:
        return None
    curs = {v.get("currency") for v in t.values() if v.get("currency")}
    if len(curs) > 1 or any(v.get("currencies", 1) > 1 for v in t.values()):
        return {"mixed": sorted(curs)}
    cost = sum(v["cost"] for v in t.values() if v.get("cost") is not None) if t else None
    conv = sum(v["results"] for v in t.values() if v.get("results") is not None) if t else None
    return {"cost": cost, "conversions": conv, "currency": next(iter(curs), ""),
            "days": max((v.get("days") or 0 for v in t.values()), default=0)}


def _cpa_window(t, start, end) -> dict:
    out = {"start": str(start), "end": str(end), "cpa": None, "volume": None, "cost": None, "conversions": None,
           "currency": ""}
    if t is None:
        out["note"] = "The warehouse could not be read for these days."
        return out
    if t.get("mixed"):
        out["note"] = f"The account's rows are in {', '.join(t['mixed'])}; money in different currencies is never added."
        return out
    if not t.get("days"):
        out["note"] = "No campaign rows in these days: not read as zero."
        return out
    out.update(cost=t.get("cost"), conversions=t.get("conversions"), volume=t.get("conversions"),
               currency=t.get("currency") or "")
    if t.get("conversions") and t.get("cost") is not None:
        out["cpa"] = round(t["cost"] / t["conversions"], 4)
    return out


def measure_launch(ctx, slug, client, rec, change, now):
    """The account's cost per conversion (the client's own campaigns, from
    the warehouse) before and after the first delivering day, with the new
    campaign's own figures and the approved plan beside the result."""
    scope = change.get("scope") or {}
    m = change.get("measurement") or {}
    w = m.get("windows") or {}
    b, f = w.get("baseline") or {}, w.get("followup") or {}
    cid = str(scope.get("campaign_id") or "")
    today = _today(now, scope.get("timezone"))
    f_start, f_end = _day(f.get("start")), _day(f.get("end"))
    if not b or not f_start or not f_end:
        return {"state": "unavailable", "why": "The change does not carry its windows."}
    last = min(f_end, today - dt.timedelta(days=1))
    if last < f_start:
        return {"state": "unavailable", "why": "No completed day after the first delivering day yet."}
    dash, token = ctx.get("dash"), ctx.get("token")
    platform, action = "gads", ""
    if scope.get("platform") == "meta":
        # Round 545: the Meta account's cost per result, the result being the
        # client's resolved Meta goal action (the Brain's briefing, as the
        # Meta budget measure reads it). No resolved action, no result.
        platform = "meta"
        action = str(scope.get("goal_action") or "")
        if not action:
            g = _lb()._goal(ctx, slug)
            if not g:   # review R545-B1: an unread briefing is retried, never concluded
                return {"state": "unavailable", "why": "The client's goal could not be read."}
            action = str(g.get("meta_action") or "") if g.get("meta_resolved") else ""
        if not action:
            return {"state": "inconclusive",
                    "why": "the client's Meta result is not set, so a cost per result cannot be read"}
    base = _cpa_window(_account_totals(dash, token, slug, b.get("start"), b.get("end"), platform, action),
                       b.get("start"), b.get("end"))
    foll = _cpa_window(_account_totals(dash, token, slug, f.get("start"), last.isoformat(), platform, action),
                       f.get("start"), last.isoformat())
    own = (_lb().campaign_totals(dash, token, slug, platform, f.get("start"), last.isoformat(), cid=cid,
                                 action=action) or {}).get(cid)
    plan = (change.get("after") or {}).get("plan") or {}
    foll.update(campaign_cost=(own or {}).get("cost"), campaign_conversions=(own or {}).get("results"),
                campaign_cpa=(round(own["cost"] / own["results"], 4) if own and own.get("results")
                              and own.get("cost") is not None else None),
                plan_approval=plan.get("approval_id"), plan_operations_sha256=plan.get("operations_sha256"),
                plan_name=plan.get("name"))
    return {"state": "mature" if today > f_end else "provisional", "baseline": base, "followup": foll,
            "why": foll.get("note") or base.get("note") or f"Read {base['start']} to {foll['end']} from the warehouse."}


# ------------------------------------------------------------------ L06: the overview

def _coverage_ok(ctx, slug, client, start, end, today) -> tuple:
    """(complete, why): the collection receipts of every report the goal card
    reads (GA4 key events, and each connected ad platform's campaigns) cover
    every day of start to end."""
    try:
        try:
            import coverage as COV
        except ImportError:  # pragma: no cover
            from portal import coverage as COV
        rows = COV.fetch(ctx["dash"], slug, ctx.get("token"), today)
    except Exception as exc:  # noqa: BLE001 - unread coverage is not complete
        return False, f"the collection receipts could not be read ({type(exc).__name__})"
    # GA4 counts the goal; each ad platform the pipeline reads for this
    # client (coverage.connected) supplies the spend.
    reports = {"ga4": ("ga4_key_events",)}
    for platform in COV.connected(client or {}):
        if platform in ("gads", "meta"):
            reports[platform] = (f"{platform}_campaigns",)
    for platform, reps in reports.items():
        got = COV.window_state(rows, client or {}, reps, start, end, today, platform)
        if got.get("state") != "complete" or not got.get("read_complete"):
            return False, f"{COV.PLATFORM_LABEL.get(platform, platform)} is not proven collected for every day"
    return True, ""


def _overview_card(event: str) -> str:
    return f"goal:{event}:cpl"


def _cpg(t: dict):
    if not t or t.get("spend") is None or not t.get("results"):
        return None
    return t["spend"] / t["results"]


def _linked_changes(loops, own_lid: str, since: str) -> list:
    """Changes recorded on the client's other follow ups at or after `since`
    (when the overview's fix was chosen), oldest first."""
    out = []
    for r in loops:
        if r.get("id") == own_lid:
            continue
        for c in r.get("changes") or []:
            if str(c.get("applied_at") or "") >= since and c.get("applied_day"):
                out.append({"loop_id": r.get("id"), "loop_kind": r.get("kind"), "change_id": c.get("id"),
                            "kind": c.get("kind"), "applied_day": c.get("applied_day"), "run_id": c.get("run_id"),
                            "applied_at": c.get("applied_at"), "title": str(r.get("title") or "")[:120]})
    out.sort(key=lambda x: (str(x["applied_at"]), str(x["change_id"])))
    return out


def _goal_window(ctx, slug, event, start, end, client: dict | None = None) -> dict:
    try:
        import business_overview as BO
    except ImportError:  # pragma: no cover
        from portal import business_overview as BO
    dash = ctx.get("dash")
    # Review R437-1: the client's saved per platform currencies count as read.
    rec = {k: str((client or {}).get(f"{k}_currency") or "").upper() for k in ("meta", "gads")}
    return BO.goal_totals(slug, ctx.get("token"), start, end, event, getattr(dash, "GCP_PROJECT", "") or "",
                          getattr(dash, "BQ_DATASET", "") or "sept_reporting", dash._rows, rec)


def _values(t: dict) -> dict:
    return {"start": t.get("start"), "end": t.get("end"), "cost_per_goal": _cpg(t), "volume": t.get("results"),
            "spend": t.get("spend"), "goal_results": t.get("results"), "currency": t.get("currency") or "",
            "mixed": t.get("mixed") or []}


def _measure_overview(ctx, slug, rec, first, event, tz, today, parts, client: dict | None = None) -> dict:
    """The goal measured after the first linked change: the engine's windows
    and verdict (the 28 days before the change against the 28 after, lag 3),
    the other changes in the windows as confounders (the scope is the whole
    account, so any of them confounds). {state: waiting|mature, ...}."""
    spec = LO.normalize_spec(OVERVIEW_SPEC)
    w = LO.windows(spec, first["applied_day"])
    out = {"windows": w, "change": first, "state": "waiting"}
    if today <= _day(w["mature_on"]):
        return out
    # R437-5: the client's saved currencies count on the measuring path too.
    base = _values(_goal_window(ctx, slug, event, _day(w["baseline"]["start"]), _day(w["baseline"]["end"]), client))
    foll = _values(_goal_window(ctx, slug, event, _day(w["followup"]["start"]), _day(w["followup"]["end"]), client))
    if base["currency"] and foll["currency"] and base["currency"] != foll["currency"]:
        foll["cost_per_goal"] = None
    v = LO.verdict(spec, base, foll)
    marks = (parts or {}).get("marks_all") if isinstance(parts, dict) and "marks_all" in (parts or {}) else None
    conf = LO.confounders(marks, {}, w, [first.get("run_id")])
    unread = conf is None
    conf = list(conf or [])
    confounded = unread or bool(conf)
    sentence = v["why"]
    if confounded:
        sentence += (" Other changes in the account sit inside these windows (or the change log could not be read); "
                     "the goal covers the whole account, so they are named, not ruled out.")
    out.update(state="mature", baseline=base, followup=foll, result=v["result"], relative=v["relative"],
               sentence=sentence, confounders=conf[:12], confounded=confounded, unread=unread)
    return out


def _overview_candidate(slug, lid, rec, measured, event, today) -> str:
    if measured.get("result") not in ("improved", "unchanged", "worse"):
        return ""
    F = _F()
    first = measured["change"]
    pseudo = {"kind": first.get("kind"), "applied_day": first.get("applied_day"),
              "measurement": {"spec": LO.normalize_spec(OVERVIEW_SPEC), "baseline": measured["baseline"],
                              "followup": measured["followup"], "result": measured["result"],
                              "relative": measured["relative"]}}
    evidence = json.dumps({"loop": lid, "linked_change": first, "windows": measured["windows"],
                           "baseline": measured["baseline"], "followup": measured["followup"],
                           "result": measured["result"], "relative": measured["relative"],
                           "sentence": measured["sentence"],
                           "confounders": [{k: x.get(k) for k in ("at", "title", "account_level")}
                                           for x in measured.get("confounders") or []][:10]},
                          sort_keys=True, default=str)[:3900]
    return F.candidate(slug, claim=LO.claim_for({"title": rec.get("title") or ""}, pseudo), evidence=evidence,
                       applies_to={"kind": "overview", "event": event, "card": "cpl"},
                       source_ref={"loop_id": lid, "change_id": str(first.get("change_id") or "")},
                       result=measured["result"], premises={"goal_event": event}, observed_on=today.isoformat(),
                       confounded=bool(measured.get("confounded")), insight_version=rec.get("insight_version"))


def _overview_cites(db, slug, event, today) -> list:
    F = _F()
    try:
        held = F.list_findings(db, slug)
    except Exception:  # noqa: BLE001
        return []
    items = F.for_prompt(held, 20, slug=slug, today=today, premises=None, applies={"kinds": ["overview"]})
    return [it["id"] for it in items if (it.get("applies_to") or {}).get("event") == event]


def overview(ctx, slug, client, parts, now):
    """L06's producer: the goal card's cost per goal, the last 28 completed
    days against the 28 before. See the module docstring."""
    parts = parts if isinstance(parts, dict) else {}
    goal = parts.get("effective_goal") or {}
    event = str(goal.get("event") or "").strip()
    dash, db = ctx.get("dash"), ctx.get("db")
    base = {"kinds": ["overview"], "sightings": [], "cleared": {}}
    if not event or getattr(dash, "_rows", None) is None or db is None:
        return dict(base, read="unavailable")
    tz = str((client or {}).get("tz") or "")
    today = _today(now, tz)
    end = today - dt.timedelta(days=DUE_LAG_DAYS)
    start = end - dt.timedelta(days=OVERVIEW_WINDOW - 1)
    p_end = start - dt.timedelta(days=1)
    p_start = p_end - dt.timedelta(days=OVERVIEW_WINDOW - 1)
    key = _overview_card(event)
    lid = LO.loop_id(slug, "overview", key)
    loops = _loops(db, slug)
    rec = next((r for r in loops if r.get("id") == lid), None)
    cites = _overview_cites(db, slug, event, today)
    label = str(goal.get("label") or event)
    # A fix is being made: link the changes and measure after the first.
    d = (rec or {}).get("decision") or {}
    if rec and rec.get("state") == "acting" and d.get("kind") == "apply":
        linked = _linked_changes(loops, lid, str(d.get("at") or ""))
        if linked:
            measured = _measure_overview(ctx, slug, rec, linked[0], event, tz, today, parts, client)
            if measured["state"] == "mature":
                fid = ""
                cand = _overview_candidate(slug, lid, rec, measured, event, today)
                if cand:
                    fid = _write_candidate(db, slug, cand)
                tail = f" A candidate finding ({fid}) waits for a person." if fid else ""
                return dict(base, read="complete", cleared={key: measured["sentence"] + tail},
                            measured={key: dict(measured, finding_id=fid)})
            w = measured["windows"]
            s = _overview_sighting(slug, event, label, key, None, None, cites, lines=[
                f"Measuring the goal after the change of {linked[0]['applied_day']} ({linked[0]['title'] or 'a change'}): "
                f"the 28 days before against the 28 after, mature on {w['mature_on']}."],
                facts={"linked": linked[:10], "measuring": {"change": linked[0], "mature_on": w["mature_on"]}},
                premise={"measuring": linked[0]["change_id"]})
            s["links"] = {"changes": linked[:10], "follow_ups": f"/c/{slug}/follow-ups"}
            return dict(base, read="complete", sightings=[s])
    cur = _goal_window(ctx, slug, event, start, end, client)
    pri = _goal_window(ctx, slug, event, p_start, p_end, client)
    c_cpg, p_cpg = _cpg(cur), _cpg(pri)
    if cur.get("mixed") or pri.get("mixed") or (cur.get("currency") and pri.get("currency")
                                                   and cur["currency"] != pri["currency"]):
        return dict(base, read="partial")
    if c_cpg is None or p_cpg is None:
        return dict(base, read="partial")
    if not p_cpg:
        return dict(base, read="partial")  # a prior cost of zero has no ratio
    ok, why = _coverage_ok(ctx, slug, client, p_start, end, today)
    if not ok:
        return dict(base, read="partial", coverage=why)
    rel = (c_cpg - p_cpg) / p_cpg
    enough = (cur.get("results") or 0) >= OVERVIEW_MIN_RESULTS and (pri.get("results") or 0) >= OVERVIEW_MIN_RESULTS
    if rel >= OVERVIEW_WORSE and enough:
        return dict(base, read="complete", sightings=[_overview_sighting(slug, event, label, key, cur, pri, cites)])
    money = _lb().money
    return dict(base, read="complete", cleared={key: (
        f"Cost per goal {money(c_cpg, cur.get('currency'))} over {start} to {end} against {money(p_cpg, pri.get('currency'))} "
        f"the 28 days before ({rel:+.0%}): not 15% worse with at least {OVERVIEW_MIN_RESULTS} goal results in each "
        f"window.")})


def _overview_sighting(slug, event, label, key, cur, pri, cites, *, lines=None, facts=None, premise=None) -> dict:
    money = _lb().money
    link_label, href = "Open the overview", f"/c/{slug}?tab=overview"
    decomposed = {}
    body = list(lines or [])
    f = dict(facts or {})
    sentence = f"The cost per goal ({label}) is being followed."
    if cur is not None and pri is not None:
        try:
            import diagnose as DG
        except ImportError:  # pragma: no cover
            from portal import diagnose as DG
        decomposed = DG.decompose({"spend": cur.get("spend"), "impressions": cur.get("impressions"),
                                   "clicks": cur.get("clicks"), "results": cur.get("results")},
                                  {"spend": pri.get("spend"), "impressions": pri.get("impressions"),
                                   "clicks": pri.get("clicks"), "results": pri.get("results")})
        lead = decomposed.get("lead") if decomposed.get("state") == "complete" else ""
        if lead in FACTOR_LINKS:
            link_label, href = FACTOR_LINKS[lead][0], FACTOR_LINKS[lead][1].format(slug=slug)
        c_cpg, p_cpg = _cpg(cur), _cpg(pri)
        rel = (c_cpg - p_cpg) / p_cpg
        sentence = (f"Cost per goal ({label}) was {money(c_cpg, cur.get('currency'))} over {cur['start']} to "
                    f"{cur['end']}, {rel:.0%} higher than {money(p_cpg, pri.get('currency'))} the 28 days before, "
                    f"on {cur['results']:,.0f} and {pri['results']:,.0f} goal results.")
        body = [decomposed.get("sentence") or decomposed.get("reason") or "Where the cost moved could not be split.",
                "Where the cost moved, not proof of cause."] + body
        f.update(cost_per_goal=c_cpg, prior_cost_per_goal=p_cpg, relative=round(rel, 4), goal_results=cur["results"],
                 prior_goal_results=pri["results"], currency=cur.get("currency"), lead=decomposed.get("lead"),
                 windows={"current": [cur["start"], cur["end"]], "prior": [pri["start"], pri["end"]]})
    return {"kind": "overview", "key": key, "severity": "medium",
            "title": f"Cost per goal is worse: {label}", "sentence": sentence, "lines": body[:12], "facts": f,
            "premise": premise or {"event": event, "lead": decomposed.get("lead"), "state": "worse"},
            "scope": {"event": event}, "cites": list(cites or []),
            "recommend": {"kind": "link", "automatic": False, "label": link_label, "href": href},
            "links": {"overview": f"/c/{slug}?tab=overview"}}


def overview_follow(host, slug: str, event: str) -> dict:
    """{"card": "cpl", "html"} for the goal card: the drawer's chip and where
    the follow up stands, or its measured observation. {} when there is none
    or it cannot be read."""
    if not _lb()._request_ok() or not slug:
        return {}
    try:
        try:
            import loop_page as LPG
        except ImportError:  # pragma: no cover
            from portal import loop_page as LPG
        db = host._db()
        # Only the follow up about the event this card counts: a follow up
        # about another goal event is not about this card.
        rec = LO.get(db, slug, LO.loop_id(slug, "overview", _overview_card(event))) if event else None
        if not rec:
            return {}
        obs = rec.get("observation") or {}
        line = obs.get("result") if obs.get("state") in ("observed", "measured") else rec.get("sentence")
        measuring = ((rec.get("evidence") or {}).get("facts") or {}).get("measuring")
        if measuring and rec.get("state") in LO.LIVE:
            line = (f"Measuring the goal after the change of {measuring.get('change', {}).get('applied_day')}, "
                    f"mature on {measuring.get('mature_on')}.")
        return {"card": "cpl", "html": f"<p class='ov-follow small'>{e(str(line or ''))}</p>"
                                       + LPG.opener(slug, rec, host._link_key(slug))}
    except Exception:  # noqa: BLE001
        return {}


# ------------------------------------------------------------------ L42: products

PRODUCT_MISMATCHES = 20
PRODUCT_FLAGS = 6
EXTERNAL = {"feed_mismatch": ("external_task", "Make the feed's item id match the site's in Merchant Center",
                              "https://merchants.google.com/", "Merchant Center, Products"),
            "leaky_page": ("external_task", "Check the product page, its price and its stock on the site", "", "The site"),
            "checkout_drop": ("external_task", "Check shipping, the checkout price and availability", "", "The site"),
            "spend_no_sales": ("link", "Review the product in its Shopping or Performance Max campaign",
                               "/c/{slug}/manage", ""),
            "over_pushed": ("link", "Review the product in its Shopping or Performance Max campaign",
                            "/c/{slug}/manage", ""),
            "organic_hero": ("link", "Consider a Shopping or Performance Max test for it", "/c/{slug}/pmax", ""),
            "under_advertised": ("link", "Consider more of the product ad budget for it", "/c/{slug}/manage", ""),
            "ad_dependent": ("watch", "Watch it; a pause or holdout test would show how much depends on the ads",
                             "", "")}


def _product_graph(ctx, slug, client, parts, today):
    try:
        import product_graph as PG
    except ImportError:  # pragma: no cover
        from portal import product_graph as PG
    end = today - dt.timedelta(days=1)
    got = PG.fetch(ctx["dash"], slug, ctx.get("token"), end - dt.timedelta(days=29), end)
    curr = ((parts or {}).get("products") or {}).get("currencies") or {}
    graph = PG.build(got["items"], got["ads"], revenue_currency=curr.get("revenue") or (client or {}).get("ga4_currency")
                     or "", ad_currency=curr.get("ads") or (client or {}).get("gads_currency") or "")
    return PG, graph, got.get("errors") or {}


def _money_line(by: dict) -> str:
    money = _lb().money
    return "; ".join(money(v, k) for k, v in sorted(by.items())) or "none"


def products(ctx, slug, client, parts, now):
    """L42's producer: the product opportunities of the last 30 completed
    days, keyed {kind}:{item id}. Only a read of both sides (GA4 items and
    product ads) resolves anything."""
    if not ((parts or {}).get("products")) or ctx.get("dash") is None or getattr(ctx["dash"], "_rows", None) is None:
        return {"read": "unavailable", "kinds": ["product"], "sightings": []}
    today = _today(now, (client or {}).get("tz"))
    PG, graph, errors = _product_graph(ctx, slug, client, parts, today)
    complete = graph.get("state") == "complete" and graph.get("site_state") == "read" and \
        graph.get("ads_state") in ("read", "empty") and not errors
    every = PG.opportunities(graph, 10000, mismatches=True)
    # What a person is asked about: every feed item that matches nothing on
    # the site (up to PRODUCT_MISMATCHES) and the biggest other flags (up to
    # PRODUCT_FLAGS, as the briefing shows them). Only a flag absent from the
    # whole read clears its follow up, never one that fell out of the top.
    opps = [o for o in every if o["kind"] == "feed_mismatch"][:PRODUCT_MISMATCHES] + \
        [o for o in every if o["kind"] != "feed_mismatch"][:PRODUCT_FLAGS]
    present = {f"{o['kind']}:{o['id']}"[:200] for o in every if o.get("id")}
    by = PG.money_by_currency(opps)
    total = PG.one_total(by)
    out = {"read": "complete" if complete else "partial", "kinds": ["product"], "sightings": [], "cleared": {},
           "money_by_currency": by, "total": total}
    seen = set()
    for o in opps:
        if not o.get("id"):
            continue
        key = f"{o['kind']}:{o['id']}"[:200]
        if key in seen:
            continue
        seen.add(key)
        kind, label, href, screen = EXTERNAL.get(o["kind"], ("watch", "Watch it", "", ""))
        rec = {"kind": kind, "automatic": False, "label": label}
        if href:
            rec["href"] = href.format(slug=slug)
        if screen:
            rec["screen"] = screen
        money = _lb().money
        out["sightings"].append({
            "kind": "product", "key": key, "severity": "medium" if o["kind"] == "feed_mismatch" else "low",
            "title": f"{o['product']}: {PG.KIND_LABEL.get(o['kind'], o['kind']).lower()}",
            "sentence": o["sentence"],
            "lines": [f"{o['money_label'].capitalize()}: {money(o.get('money'), o.get('money_currency'))} over the last "
                      f"30 completed days.",
                      "All product opportunities, each currency on its own: " + _money_line(by)
                      + ("" if total or len(by) <= 1 else ". Money in different currencies is never added, so there "
                                                           "is no total.")],
            "facts": {"id": o["id"], "product": o["product"], "flag": o["kind"], "money": o.get("money"),
                      "money_label": o.get("money_label"), "currency": o.get("money_currency") or "",
                      "money_by_currency": by, "total": list(total) if total else None},
            "premise": {"flag": o["kind"], "id": o["id"]},
            "scope": {"segment_def": f"item:{o['id']}"},
            "recommend": rec, "links": {"products": f"/c/{slug}?tab=products"}})
    if complete:
        for r in _loops(ctx.get("db"), slug):
            if r.get("kind") != "product" or r.get("state") not in LO.LIVE or r.get("key") in present:
                continue
            flag, _, iid = str(r.get("key") or "").partition(":")
            facts = PG.product_facts(graph, iid)
            money = _lb().money
            if facts:
                body = (f"The next product read shows {facts['name']} ({facts['id']}) on the site: "
                        f"{money(facts['revenue'], facts['revenue_currency'])} in revenue, "
                        f"{(facts['purchased'] or 0):,.0f} bought; ad spend {money(facts['ad_spend'], facts['ad_currency'])}"
                        f" (each in its own currency, never added).")
                what = (" The feed item now matches the site." if flag == "feed_mismatch"
                        else f" It no longer reads as {PG.KIND_LABEL.get(flag, flag).lower()}.")
                out["cleared"][r["key"]] = body + what
            else:
                out["cleared"][r["key"]] = (f"The next product read no longer shows item {iid} as "
                                            f"{PG.KIND_LABEL.get(flag, flag).lower()}: it neither spent nor sold in the "
                                            f"last 30 completed days.")
    return out


# ------------------------------------------------------------------ L43: the geo holdout

def holdout(ctx, slug, client, parts, now):
    """L43's producer: the readout of the current design, versioned, with the
    pretrend and coverage checks. A candidate finding only from a valid
    readout; an older design's follow up is closed."""
    parts = parts if isinstance(parts, dict) else {}
    try:
        import geo_holdout as GH
        import optimization_context as OC
    except ImportError:  # pragma: no cover
        from portal import geo_holdout as GH, optimization_context as OC
    profile = parts.get("profile") or {}
    ad, hold = OC.lines(profile.get("ad_geos")), OC.lines(profile.get("holdout_geos"))
    start = _day(profile.get("holdout_start"))
    db, dash = ctx.get("db"), ctx.get("dash")
    if not (ad and hold and start) or db is None or getattr(dash, "_rows", None) is None:
        return {"read": "unavailable", "kinds": ["holdout"], "sightings": []}
    tz = str((client or {}).get("tz") or "")
    today = _today(now, tz)
    due = today - dt.timedelta(days=DUE_LAG_DAYS)
    # The readout is read here through the due day (the Brain's briefing
    # reads through yesterday, a day whose collection cannot be proven yet).
    try:
        rows, outcome = GH.fetch(dash, slug, ctx.get("token"), start - dt.timedelta(days=90), due,
                                 event=str(profile.get("goal_event") or ""))
    except Exception:  # noqa: BLE001 - unread decides nothing
        return {"read": "unavailable", "kinds": ["holdout"], "sightings": []}
    try:
        try:
            import coverage as COV
        except ImportError:  # pragma: no cover
            from portal import coverage as COV
        receipts = COV.fetch(dash, slug, ctx.get("token"), today)
        pre = start - dt.timedelta(days=min(max((due - start).days + 1, 1), 60))
        coverage = COV.window_state(receipts, client or {}, ("ga4_geo_events",) if outcome else ("ga4_geo",),
                                    pre, due, today, "ga4")
    except Exception:  # noqa: BLE001 - unread receipts: no estimate
        coverage = {"state": "unread"}
    # Round 363: the design's method (the business profile's holdout_method);
    # the default keeps every earlier design's version id.
    method = GH.method_of(profile.get("holdout_method"))
    ro = GH.readout_for(method, rows, ad, hold, start, due, outcome=outcome, coverage=coverage)
    design = GH.design(ad, hold, start, outcome, method=method)
    key = f"design:{design['version_id']}"
    lid = LO.loop_id(slug, "holdout", key)
    out = {"read": "complete", "kinds": ["holdout"], "sightings": [], "cleared": {}, "applicable": [key],
           "retire_why": "A newer holdout design replaced this one; its readout is kept in this history."}
    try:
        record = GH.save_design(db, slug, design, actor="business profile", now=now)
    except Exception:  # noqa: BLE001 - the loop still names its version
        record = {"version": None}
        out["read"] = "partial"
    ro2 = dict(ro)
    state = ro2.get("state")
    if (coverage or {}).get("state") == "unread":
        out["read"] = "partial"
    version = record.get("version")
    head = f"Geo holdout (design version {version or design['version_id']})"
    facts = {"design": design, "version": version, "state": state, "coverage": ro2.get("coverage"),
             "pretrend": {k: (ro2.get("pretrend") or {}).get(k) for k in ("valid", "ratio", "growth", "checked")}}
    if state == "complete":
        facts.update(lift=ro2.get("lift"), band=list(ro2.get("band") or []), rates=ro2.get("rates"))
        title, sentence = f"{head}: a readout is ready", ro2.get("sentence") or ""
        lines = list(ro2.get("caveats") or [])[:8]
    else:
        title = {"invalid_pretrend": f"{head}: no estimate, the cities were not tracking before the start",
                 "incomplete": f"{head}: no estimate, days are missing"}.get(state, f"{head}: not readable yet")
        sentence, lines = str(ro2.get("reason") or "The readout is not available."), []
    fid = ""
    cand = GH.candidate_for(slug, lid, design, ro2, observed_on=today.isoformat(),
                            premises={"goal_event": design["outcome"]} if design["outcome"] else None)
    if cand:
        fid = _write_candidate(db, slug, cand)
        if fid:
            lines.append(f"A candidate finding ({fid}) scoped to these cities waits for a person.")
    facts["finding_id"] = fid or None
    out["sightings"].append({
        "kind": "holdout", "key": key, "severity": "info" if state == "complete" else "low",
        "title": title, "sentence": sentence, "lines": lines, "facts": facts,
        "premise": {"design": design["version_id"], "state": state, "result": GH.result_of(ro2)},
        "scope": {"geo": ", ".join(design["ad"])[:300], "segment_def": "holdout:" + ", ".join(design["holdout"])[:280]},
        "recommend": {"kind": "watch", "automatic": False, "label": "Read it again on the next pass"},
        "links": {"brain": f"/admin/{slug}/brain"}})
    return out


PRODUCERS = (("launches", launches), ("overview", overview), ("products", products), ("holdout", holdout))
READBACKS = {"launch": read_launch}
MEASURES = {"launch": measure_launch}
