"""Follow ups: one loop engine for every insight (round 124).

Jefe, relayed by Codex's full circle build: "the straight lines and half
circles need to become full circles". A report that shows a problem and
stops is a straight line; one that sends it somewhere and never hears back
is a half circle. A full circle goes

    evidence -> decision -> action (or a watch) -> observation -> next assessment

and the next assessment is the same record, reading new evidence.

This module is that circle, once, instead of fifty separate ones. A
producer (loop_producers.py: collection receipts, health checks, pacing)
reports what it saw on a complete read; the engine keeps one durable record
per thing seen (clients/<slug>/loops/<id>), with

  evidence     what the latest read said, and a short trail of earlier reads
  decision     apply, keep, watch, reject or defer, with who, why and when to
               look again (a person's, or the kind's standing policy)
  action       what was done and its receipt (a re-read asked of the
               pipeline, a link to the screen where the fix is, a task for
               a person), with attempts and the next try
  observation  what the next read is expected to show, and when
  next         when the record is assessed again, and by what

What it will not do, on purpose:

  * No record closes because someone clicked. A loop is resolved only by a
    complete read that no longer shows the problem (clear()), never by a
    decision. "Fixed" means the evidence says so.
  * An unread or partial read resolves nothing and fabricates nothing: the
    record keeps its last evidence and says the check could not run.
  * It is not a second database for the features it follows. A write keeps
    its approval and its write_log row, an experiment its mm_experiments
    record, an incident its outbox record; a loop holds their ids (links)
    and its own decision and observation, nothing more.
  * Keep, watch, reject and defer are decisions like apply. A rejection
    records its premise (the evidence fingerprint) and holds until the
    premise changes; a deferral and a watch carry the day they come back.
  * Automatic actions are data repairs only (a re-read of a platform the
    client already connected). Nothing here changes an ad account, spends
    money or sends a message a person did not set up.

Pure functions first (sight, clear, decide, act_result, due), then the
store (compare and set on `revision`), then sweep(), which the Brain's
scheduled pass calls for each client inside its run lease.

Round 132 (pass 3, every insight on one engine): a loop also follows the
changes made about it, from the approval path that made them to a measured
result and a reviewed finding:

  change       what an approval path applied (record_change): its receipt
               (the run id and the resource names the platform returned),
               the scope fixed at apply, before and after, and the insight
               version it acted on. Recording a change never resolves
               anything; the account has to show it first.
  readback     a live read of the change (readback_result): verified starts
               an observation; a mismatch reopens the loop; an unreadable
               account is tried again, then the change is unverified and
               nothing is measured.
  measurement  the same scope before and after (windows, measurement_result,
               verdict): thin volume or a missing value is inconclusive, a
               change inside the band is unchanged, and every sentence says
               it was observed before and after, never proven lift. Other
               changes in the windows are listed as confounders, never hidden.
  finding      a mature result that is not inconclusive becomes a candidate
               finding (findings.candidate); only a person accepts it.

The readback and measure functions each workstream registers
(loop_registry.py) run with readonly(ctx): a context whose Google Ads and
Graph wrappers refuse anything but reads, whose store refuses writes, and
which carries no writer. Their answers are written here, with mutate().
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import math
import re

VERSION = "loop-1"
COLLECTION = "loops"
STATES = ("open", "acting", "watching", "deferred", "rejected", "blocked", "resolved", "closed")
LIVE = ("open", "acting", "watching", "deferred", "blocked")
DECISIONS = ("apply", "keep", "watch", "reject", "defer")
HISTORY_KEPT = 100
TRAIL_KEPT = 20
MAX_REVIEW_DAYS = 90
# An automatic action is tried this many times, spaced by RETRY_HOURS, before
# the loop is blocked and a person is told.
MAX_ATTEMPTS = 3
RETRY_HOURS = 6

# Round 132: the changes a loop keeps, the insight versions it remembers, and
# the per pass caps of the sweep's readbacks and measurements (live reads
# inside the Brain's run budget).
CHANGES_KEPT = 10
VERSIONS_KEPT = 20
SNAPSHOTS_KEPT = 3
READBACKS_PER_PASS = 20
MEASURES_PER_PASS = 6
# An account that answers "not yet reconciled" (a Meta item whose write
# answer was lost) is read again this many times before it is unverified.
UNCERTAIN_ATTEMPTS = 12
PROVISIONAL_EVERY_DAYS = 7
# What a registered readback or measure has not been written yet: the change
# waits this long and is asked again, never marked read.
WAIT_HOURS = 24
DEFAULT_REVIEW_DAYS = 7
OBSERVED = "observed before and after, not proven lift"
# Round 1016 (O6 slice C): a new paused ad read beside the ad it was
# suggested for, over the same days. The words a side by side verdict uses in
# place of "before" and "after"; any other comparison keeps the defaults.
SIDE_BY_SIDE = "side_by_side"
SIDE_OBSERVED = "observed side by side over the same days, not proven lift"
_WORDS = {"": {"before": "before", "after": "after", "both": "before and after", "each": "in each window",
               "observed": OBSERVED},
          SIDE_BY_SIDE: {"before": "on the serving ad", "after": "on the new ad",
                         "both": "on either ad", "each": "on each ad", "observed": SIDE_OBSERVED}}


def _words(spec) -> dict:
    """The fixed words for a verdict: side by side only when the spec says so
    exactly; every other value keeps before and after."""
    return _WORDS[SIDE_BY_SIDE] if (spec or {}).get("comparison") == SIDE_BY_SIDE else _WORDS[""]

# What each kind is and who decides it. `policy`: "automatic" kinds act on
# their own within the rules above; "person" kinds wait for a decision.
# `audience`: "agency" kinds are the agency's own quality control and never
# shown to a client; "client" kinds may be (a client viewer sees the drawer,
# never the controls). `decide`: the capability a decision needs.
# Round 132: `review_days` is when a keep or a watch comes back unless the
# person chooses a day; `resolve` is how the loop resolves: "cleared" (a later
# complete read no longer shows it) or "measured" (the mature measurement read
# of its change lands). Both are reads, never a click. Every pass 3 kind is
# declared here once, so no workstream edits this table, and every one of
# them waits for a person.
KINDS = {
    "collection": {"label": "Data collection", "policy": "automatic", "audience": "agency", "decide": "setup",
                   "watch": "Every collection receipt for this platform, on the Brain's next pass."},
    "health": {"label": "Data health", "policy": "person", "audience": "agency", "decide": "setup",
               "watch": "The same health check, on the Brain's next pass."},
    "pacing": {"label": "Budget pacing", "policy": "person", "audience": "client", "decide": "ads",
               "watch": "The same pacing line, on the next completed reporting day.",
               "contracts": ("L17",), "review_days": 7, "resolve": "cleared"},
    "search_term": {"label": "Search term", "policy": "person", "audience": "agency", "decide": "ads",
                    "watch": "The same search term in its ad group, on the next complete 14 day read.",
                    "contracts": ("L36",), "review_days": 21, "resolve": "cleared"},
    "keyword": {"label": "Keyword", "policy": "person", "audience": "agency", "decide": "ads",
                "watch": "The same keyword's totals and its queries, on the next complete read.",
                "contracts": ("L35",), "review_days": 21, "resolve": "cleared"},
    "setup": {"label": "Setup audit", "policy": "person", "audience": "agency", "decide": "setup",
              "watch": "The same setup check or rule, on the next scheduled audit.",
              "contracts": ("L22",), "review_days": 7, "resolve": "cleared"},
    "manage_change": {"label": "Manage change", "policy": "person", "audience": "agency", "decide": "ads",
                      "watch": "The changed entity, read back from the account and then measured.",
                      "contracts": ("L32",), "review_days": 21, "resolve": "measured"},
    "geo": {"label": "Reach and bid modifiers", "policy": "person", "audience": "agency", "decide": "ads",
            "watch": "The same campaign's reach and device results after the change.",
            "contracts": ("L76",), "review_days": 21, "resolve": "measured"},
    "launch": {"label": "Launch", "policy": "person", "audience": "agency", "decide": "ads",
               "watch": "The new campaign, from its first completed day with impressions.",
               "contracts": ("L30",), "review_days": 35, "resolve": "measured"},
    "overview": {"label": "Goal overview", "policy": "person", "audience": "client", "decide": "ads",
                 "watch": "The goal card, 28 days against the 28 before, on the next pass.",
                 "contracts": ("L06",), "review_days": 14, "resolve": "cleared"},
    "ga4_leak": {"label": "Funnel leak", "policy": "person", "audience": "client", "decide": "setup",
                 "watch": "The same funnel step's rate, on the next complete read.",
                 "contracts": ("L08",), "review_days": 14, "resolve": "cleared"},
    "ga4_segment": {"label": "Watched segment", "policy": "person", "audience": "client", "decide": "setup",
                    "watch": "The watched segment against its threshold, on the next complete read.",
                    "contracts": ("L09",), "review_days": 14, "resolve": "cleared"},
    "meta_result": {"label": "Meta result", "policy": "person", "audience": "agency", "decide": "ads",
                    "watch": "The same campaign under the same result lens, on the next complete read.",
                    "contracts": ("L11",), "review_days": 14, "resolve": "cleared"},
    "placement": {"label": "Placement", "policy": "person", "audience": "agency", "decide": "ads",
                  "watch": "The same placement breakdown, on the next complete read.",
                  "contracts": ("L15",), "review_days": 14, "resolve": "cleared"},
    "dual_lens": {"label": "Two lenses", "policy": "person", "audience": "agency", "decide": "ads",
                  "watch": "The gap between the two lenses for the same campaign.",
                  "contracts": ("L16",), "review_days": 14, "resolve": "cleared"},
    "meta_change": {"label": "Meta change", "policy": "person", "audience": "agency", "decide": "ads",
                    "watch": "The changed Meta entity, read back and then measured under its lens.",
                    "contracts": ("L33",), "review_days": 14, "resolve": "measured"},
    "fatigue": {"label": "Creative fatigue", "policy": "person", "audience": "agency", "decide": "ads",
                "watch": "The same ad's fatigue signals, on the next complete read.",
                "contracts": ("L14",), "review_days": 14, "resolve": "cleared"},
    "asset": {"label": "Studio asset", "policy": "person", "audience": "agency", "decide": "ads",
              "watch": "Each ad that uses the asset, measured on its own.",
              "contracts": ("L34", "L73"), "review_days": 14, "resolve": "measured"},
    "creative_test": {"label": "Creative test", "policy": "person", "audience": "agency", "decide": "ads",
                      "watch": "The test's own metrics, once the test ads are live.",
                      "contracts": ("L55", "L59", "L78"), "review_days": 14, "resolve": "measured"},
    "message": {"label": "Message match", "policy": "person", "audience": "agency", "decide": "ads",
                "watch": "The ad's assets after the approved edit, read back and then measured.",
                "contracts": ("L37",), "review_days": 21, "resolve": "measured"},
    "landing_page": {"label": "Landing page", "policy": "person", "audience": "agency", "decide": "ads",
                     "watch": "The page read again, then measured while the ad and the page stay the same.",
                     "contracts": ("L38",), "review_days": 21, "resolve": "measured"},
    "product": {"label": "Product", "policy": "person", "audience": "agency", "decide": "setup",
                "watch": "The next product read.",
                "contracts": ("L42",), "review_days": 28, "resolve": "cleared"},
    "holdout": {"label": "Geo holdout", "policy": "person", "audience": "agency", "decide": "setup",
                "watch": "The holdout readout, on the next complete read.",
                "contracts": ("L43",), "review_days": 28, "resolve": "cleared"},
    "knowledge": {"label": "Finding review", "policy": "person", "audience": "agency", "decide": "setup",
                  "watch": "The finding's premises and the later results in its scope.",
                  "contracts": ("L21", "L23"), "review_days": 30, "resolve": "cleared"},
    # Round 137: pass 4 and the rule quality return (loop_pass4.py).
    "rule_review": {"label": "Stage rule quality", "policy": "person", "audience": "agency", "decide": "setup",
                    "watch": "The rule's later outcomes, after the next full People sweep.",
                    "contracts": ("L46",), "review_days": 30, "resolve": "cleared"},
    "customer_list": {"label": "Customer list", "policy": "person", "audience": "agency", "decide": "setup",
                      "watch": "The list's latest upload and population, on the Brain's next pass.",
                      "contracts": ("L31",), "review_days": 7, "resolve": "cleared"},
    "revenue_gap": {"label": "Revenue gap", "policy": "person", "audience": "agency", "decide": "setup",
                    "watch": "The same channel's won deals and revenue, on the next Measurement read.",
                    "contracts": ("L44",), "review_days": 30, "resolve": "cleared"},
    "acquisition": {"label": "Acquisition evidence", "policy": "person", "audience": "agency", "decide": "setup",
                    "watch": "The same landing value, until it is mapped to its campaign.",
                    "contracts": ("L47",), "review_days": 30, "resolve": "cleared"},
    "crm_quality": {"label": "Campaign lead quality", "policy": "person", "audience": "agency", "decide": "ads",
                    "watch": "The next mature acquisition cohort, by the same stage definition.",
                    "contracts": ("L51",), "review_days": 30, "resolve": "cleared"},
    "conversion_import": {"label": "Conversion import", "policy": "person", "audience": "agency", "decide": "setup",
                          "watch": "The import's approval and its next send.",
                          "contracts": ("L52",), "review_days": 14, "resolve": "cleared"},
    # Round 546 (circles audit Oct 24 rank 25; Jefe's Oct 9 decision 5): what
    # an import did to lead quality, read at 30 and 60 days after its first
    # accepted Google send (loop_pass4.import_outcomes). A direction, never
    # proof; nothing is changed from it.
    "import_outcome": {"label": "Conversion import result", "policy": "person", "audience": "agency",
                       "decide": "setup", "watch": "The import's 60 day read, then it closes with its result.",
                       "contracts": ("L53",), "review_days": 14, "resolve": "cleared"},
    # Round 139: the account audit's own checks (loop_audit.py). The setup
    # checks and the method rules it shows stay the setup kind's.
    "audit": {"label": "Account audit", "policy": "person", "audience": "agency", "decide": "ads",
              "watch": "The same check on the next account audit.", "review_days": 14, "resolve": "cleared"},
    # Round 366 (Meta 5 slice A): Meta's audit checks (loop_audit.meta_audit).
    "meta_audit": {"label": "Meta audit", "policy": "person", "audience": "agency", "decide": "ads",
                   "watch": "The same check on Meta's next audit.", "review_days": 14, "resolve": "cleared"},
}

# Round 132: what a change is and the approval path that made it. A change is
# only ever recorded by the path that applied it (or found in write_log by
# its run id); nothing here writes to an account.
CHANGE_KINDS = ("negative", "budget", "manage", "meta", "launch", "bid_modifier", "page", "asset", "attested")
CHANGE_PATHS = ("manage_approval", "budget_apply", "meta_manage", "pmax_publish", "drawer_attestation",
                "bid_modifier_apply", "standard_publish", "studio_publish", "meta_create", "lms_build_send")
PATH_LABEL = {"manage_approval": "the Manage approval", "budget_apply": "the budget approval",
              "meta_manage": "the Meta Manage approval", "pmax_publish": "the Performance Max approval",
              "drawer_attestation": "a person's attestation in the follow up",
              "bid_modifier_apply": "the bid modifier approval",
              # Round 543: the standard builder and the campaign studio launches.
              "standard_publish": "the campaign builder approval", "studio_publish": "the campaign studio approval",
              # Round 544: a Meta Create plan sent whole (its delivery is recorded in round C).
              "meta_create": "the Meta Create campaign check",
              # Round 890: a build sent from the search estimate through campaign management.
              "lms_build_send": "the build review"}
CHANGE_LABEL = {"negative": "a negative keyword", "budget": "a budget change", "manage": "a Manage change",
                "meta": "a Meta change", "launch": "a launch", "bid_modifier": "a bid modifier change",
                "page": "a page change", "asset": "an asset change", "attested": "an attested change"}
READBACK_STATES = ("pending", "verified", "mismatch", "uncertain", "unverified")
MEASUREMENT_STATES = ("waiting_readback", "scheduled", "provisional", "mature", "inconclusive", "cancelled")
# The timeline mark kinds (dashboard.DECISION_KINDS) that count as the same
# kind of change for confounded: true. A spec's confound_kinds overrides it.
CONFOUND_KINDS = {"budget": ("budget",), "manage": ("pause",), "meta": ("pause", "budget"), "launch": ("pause",),
                  "page": ("creative",), "asset": ("creative",), "negative": ("other",),
                  "bid_modifier": ("other",), "attested": ()}
CONFOUND_WORDS = {"negative": "negative", "bid_modifier": "bid"}
STATE_LABEL = {"open": "Needs a decision", "acting": "Being fixed", "watching": "Watching",
               "deferred": "Deferred", "rejected": "Not a problem", "blocked": "Blocked",
               "resolved": "Resolved", "closed": "Closed"}
DECISION_LABEL = {"apply": "Fix it", "keep": "Keep as is", "watch": "Watch it", "reject": "Not a problem",
                  "defer": "Decide later"}


class LoopError(ValueError):
    """A decision the loop cannot take; the message says why, in words."""


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


_SHORT_OFFSET = re.compile(r"([+-]\d{2})(?::?(\d{2}))?$")


def _when(value) -> dt.datetime | None:
    """A timestamp as an aware time, or None. Round 133: BigQuery writes an
    offset as "+00" (write_log's ts), which Python reads only from 3.11 on;
    on 3.10 the row's own time was lost and the sweep's time used instead.
    The offset is written out in full before it is read, on every version."""
    text = str(value or "").strip().replace("Z", "+00:00")
    if len(text) > 10 and text[10] in "T ":
        text = text[:11] + _SHORT_OFFSET.sub(lambda m: f"{m.group(1)}:{m.group(2) or '00'}", text[11:])
    try:
        t = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def loop_id(slug: str, kind: str, key: str) -> str:
    """A stable id: the same client, kind and scope key, the same loop."""
    return hashlib.sha256(f"{slug}|{kind}|{key}".encode()).hexdigest()[:24]


def fingerprint(facts: dict | None) -> str:
    """The premise of a piece of evidence: what a rejection holds against.
    Only the facts a producer names as the premise, never timestamps."""
    return hashlib.sha256(json.dumps(facts or {}, sort_keys=True, default=str).encode()).hexdigest()[:16]


def review_days_for(kind: str | None) -> int:
    """Round 132: when a keep or a watch of this kind comes back by default."""
    try:
        return max(1, min(MAX_REVIEW_DAYS, int(KINDS.get(kind or "", {}).get("review_days", DEFAULT_REVIEW_DAYS))))
    except (TypeError, ValueError):
        return DEFAULT_REVIEW_DAYS


def _hist(rec: dict, now: dt.datetime, what: str, by: str = "system") -> None:
    h = list(rec.get("history") or [])
    h.append({"at": _iso(now), "what": str(what)[:400], "by": str(by)[:120]})
    rec["history"] = h[-HISTORY_KEPT:]


def _state(rec: dict, state: str, now: dt.datetime, why: str = "") -> None:
    if state not in STATES:
        raise LoopError(f"Unknown state {state}.")
    rec["state"], rec["state_at"], rec["state_why"] = state, _iso(now), str(why or "")[:400]


def new(slug: str, sighting: dict, now: dt.datetime) -> dict:
    kind, key = sighting["kind"], str(sighting["key"])
    if kind not in KINDS:
        raise LoopError(f"Unknown kind {kind}.")
    rec = {"id": loop_id(slug, kind, key), "slug": slug, "kind": kind, "key": key, "version": VERSION,
           "title": "", "sentence": "", "severity": "medium", "scope": {}, "state": "open", "state_at": _iso(now),
           "state_why": "", "opened_at": _iso(now), "updated_at": _iso(now), "resolved_at": None, "reopened": 0,
           "evidence": {}, "trail": [], "decision": None, "decisions": [], "action": None, "observation": None,
           "next": None, "links": {}, "recommend": None, "history": [], "revision": 0,
           # Round 132: the insight's versions, how its change is measured,
           # the changes made about it, and the findings its evidence used.
           "insight_version": 1, "versions": [], "measure_spec": None, "changes": [], "cites": []}
    _hist(rec, now, "opened: " + str(sighting.get("title") or kind))
    return rec


def _pass3_fields(rec: dict) -> dict:
    """A loop stored before round 132 gains the new fields, empty."""
    for k, v in (("insight_version", 1), ("versions", []), ("measure_spec", None), ("changes", []), ("cites", [])):
        if k not in rec:
            rec[k] = copy.deepcopy(v)
    return rec


def _evidence(sighting: dict, now: dt.datetime) -> dict:
    facts = dict(sighting.get("facts") or {})
    return {"at": _iso(now), "read": sighting.get("read") or "complete", "facts": facts,
            "lines": [str(x)[:300] for x in (sighting.get("lines") or [])][:12],
            "premise": fingerprint(sighting.get("premise", facts))}


def sight(rec: dict | None, slug: str, sighting: dict, now: dt.datetime) -> dict:
    """A complete read shows the problem. Opens the loop, or refreshes its
    evidence. A resolved or closed loop seen again is reopened (a
    regression, counted); a rejected one stays rejected while its premise
    holds and reopens when the premise changes; a deferred or watched one
    keeps its decision and only gets the new evidence (its review day
    brings it back)."""
    out = _pass3_fields(copy.deepcopy(rec) if rec else new(slug, sighting, now))
    ev = _evidence(sighting, now)
    old = out.get("evidence") or {}
    if old:
        trail = list(out.get("trail") or [])
        trail.append({"at": old.get("at"), "lines": list(old.get("lines") or [])[:3], "premise": old.get("premise")})
        out["trail"] = trail[-TRAIL_KEPT:]
        # Round 132: new evidence with a different premise is a new version
        # of the insight. The version it replaces is kept (the last
        # VERSIONS_KEPT), so a change or a finding can say which one it
        # acted on.
        if old.get("premise") and old.get("premise") != ev["premise"]:
            v = int(out.get("insight_version") or 1)
            versions = list(out.get("versions") or [])
            versions.append({"v": v, "premise": old.get("premise"), "at": old.get("at"),
                             "lines": list(old.get("lines") or [])[:2], "until": _iso(now)})
            out["versions"] = versions[-VERSIONS_KEPT:]
            out["insight_version"] = v + 1
            _hist(out, now, f"the evidence changed: insight version {v + 1}")
    out["evidence"] = ev
    for k in ("title", "sentence", "severity"):
        if sighting.get(k):
            out[k] = str(sighting[k])[:600]
    out["scope"] = dict(sighting.get("scope") or out.get("scope") or {})
    out["recommend"] = sighting.get("recommend") or out.get("recommend")
    if "measure" in sighting:
        out["measure_spec"] = normalize_spec(sighting.get("measure"))
    if "cites" in sighting:
        out["cites"] = [str(c)[:64] for c in (sighting.get("cites") or []) if c][:20]
    for k, v in (sighting.get("links") or {}).items():
        out.setdefault("links", {})[k] = v
    state = out.get("state")
    if state in ("resolved", "closed"):
        out["reopened"] = int(out.get("reopened") or 0) + 1
        out["decision"], out["action"], out["observation"] = None, None, None
        out["resolved_at"] = None
        _state(out, "open", now, "seen again after it was " + state)
        _hist(out, now, "seen again: reopened")
    elif state == "rejected":
        held = (out.get("decision") or {}).get("premise")
        if held and held != ev["premise"]:
            out["decision"] = None
            _state(out, "open", now, "the evidence changed since it was marked not a problem")
            _hist(out, now, "premise changed: back for a decision")
    elif state == "blocked" and (out.get("action") or {}).get("state") == "blocked":
        pass  # blocked stays blocked until a person acts or the problem clears
    out["updated_at"] = _iso(now)
    # Round 125 (Codex F04): a new read does not erase the day a decision
    # promised to come back. A watch, keep or decide later keeps its review
    # day in the next assessment the drawer shows.
    review_at = (out.get("decision") or {}).get("review_at")
    out["next"] = ({"at": review_at, "what": "Back for a decision on " + str(review_at)[:10]} if review_at
                   else {"at": None, "what": KINDS[out["kind"]]["watch"]})
    return out


def clear(rec: dict, now: dt.datetime, observed: str, *, receipt: dict | None = None) -> dict:
    """A complete read no longer shows the problem: the observation is
    recorded and the loop resolved. The only way a loop resolves."""
    out = copy.deepcopy(rec)
    if out.get("state") in ("resolved", "closed"):
        return out
    obs = dict(out.get("observation") or {})
    obs.update(state="observed", result=str(observed)[:600], at=_iso(now), receipt=receipt or obs.get("receipt"))
    out["observation"] = obs
    if out.get("action") and out["action"].get("state") not in ("verified",):
        # The fix, whatever its last known state, is what the read confirms.
        out["action"] = dict(out["action"], state="verified", verified_at=_iso(now), next_at=None)
    out["resolved_at"] = _iso(now)
    _state(out, "resolved", now, str(observed)[:400])
    _hist(out, now, "resolved: " + str(observed)[:300])
    out["updated_at"] = _iso(now)
    out["next"] = None
    return out


def retire(rec: dict, now: dt.datetime, why: str) -> dict:
    """No longer applicable (the platform was disconnected, the line was
    removed): closed, not resolved, and it says why."""
    out = copy.deepcopy(rec)
    if out.get("state") in ("resolved", "closed"):
        return out
    _state(out, "closed", now, why)
    _hist(out, now, "closed: " + str(why)[:300])
    out["updated_at"] = _iso(now)
    out["next"] = None
    return out


def decide(rec: dict, kind: str, *, by: str, reason: str, now: dt.datetime, review_days: int | None = None,
           action: dict | None = None) -> dict:
    """A person's decision (or the kind's standing policy, by="policy").

    apply   the recommended action is started (action: the kind's action
            spec, queued), or, when the fix happens elsewhere, recorded as an
            assigned task; the loop resolves only when a read shows it fixed
    keep    the condition is accepted as it is for now; looked at again on
            the review day
    watch   nothing to do yet; the next reads are watched, and the loop
            comes back on the review day if it has not cleared
    reject  not a problem; holds while the premise holds
    defer   decide later; comes back on the review day (required)
    """
    if kind not in DECISIONS:
        raise LoopError("Choose fix it, keep, watch, not a problem or decide later.")
    out = copy.deepcopy(rec)
    if out.get("state") in ("resolved", "closed"):
        raise LoopError("This follow up is already resolved; a new read reopens it if the problem comes back.")
    reason = " ".join(str(reason or "").split())[:500]
    if kind in ("reject", "keep") and not reason:
        raise LoopError("Say why, in a line: the next person reads it before this comes back.")
    if kind == "defer" and not review_days:
        raise LoopError("Choose when to look at this again.")
    if review_days is not None:
        try:
            review_days = int(review_days)
        except (TypeError, ValueError):
            raise LoopError("The review is a number of days.") from None
        if not 1 <= review_days <= MAX_REVIEW_DAYS:
            raise LoopError(f"Review between 1 and {MAX_REVIEW_DAYS} days from now.")
    review_at = _iso(now + dt.timedelta(days=review_days)) if review_days else None
    if kind == "reject":
        # Not a problem holds while its premise holds (sight() reopens it
        # when the evidence changes); a review day would promise a return
        # that nothing schedules.
        review_at = None
    # Round 132: the kind's own review day (a kept search term comes back
    # after its measurement window and lag, 21 days, not 7).
    standing_days = review_days_for(out.get("kind"))
    if kind in ("keep", "watch") and not review_at:
        review_at = _iso(now + dt.timedelta(days=standing_days))
    spec = dict(action or out.get("recommend") or {}) if kind == "apply" else {}
    if kind == "apply" and not spec.get("automatic") and not review_at:
        # A fix done elsewhere by a person is not a permanent answer either:
        # if the reads still show the problem after the kind's review days,
        # it comes back.
        review_at = _iso(now + dt.timedelta(days=standing_days))
    d = {"kind": kind, "by": str(by)[:120], "reason": reason, "at": _iso(now), "review_at": review_at,
         "premise": (out.get("evidence") or {}).get("premise")}
    out["decision"] = d
    ds = list(out.get("decisions") or [])
    ds.append(d)
    out["decisions"] = ds[-HISTORY_KEPT:]
    _hist(out, now, f"decided {DECISION_LABEL[kind].lower()}" + (f": {reason}" if reason else ""), by)
    if kind == "apply":
        if not spec.get("kind"):
            raise LoopError("There is no supported fix for this one; mark it watch or defer, or fix it where it "
                            "lives and the next read closes it.")
        a = {"kind": spec["kind"], "label": str(spec.get("label") or "")[:200], "params": dict(spec.get("params") or {}),
             "state": "queued" if spec.get("automatic") else "assigned", "at": _iso(now), "attempts": 0,
             "next_at": _iso(now) if spec.get("automatic") else None, "receipt": None, "why": "",
             "href": str(spec.get("href") or "")[:600], "by": d["by"]}
        out["action"] = a
        _state(out, "acting", now, a["label"] or "fixing")
    elif kind in ("keep", "watch"):
        _state(out, "watching", now, reason or "watching the next reads")
    elif kind == "reject":
        _state(out, "rejected", now, reason)
    else:
        _state(out, "deferred", now, reason or "decide later")
    out["next"] = {"at": review_at, "what": ("Back for a decision on " + review_at[:10]) if review_at
                   else KINDS[out["kind"]]["watch"]}
    out["updated_at"] = _iso(now)
    return out


def act_result(rec: dict, result: dict, now: dt.datetime) -> dict:
    """The answer of one attempt at an automatic action. result: {state:
    applied | failed | unknown | blocked, receipt, why}. "applied" means the
    request was accepted (a re-read started), not that the problem is gone:
    the loop stays acting until a read shows it (clear). A failure is tried
    again after RETRY_HOURS, up to MAX_ATTEMPTS, then the loop is blocked."""
    out = copy.deepcopy(rec)
    a = dict(out.get("action") or {})
    if not a:
        return out
    attempts = int(a.get("attempts") or 0) + 1
    state = result.get("state") or "failed"
    a.update(attempts=attempts, last_at=_iso(now), why=str(result.get("why") or "")[:400])
    if result.get("receipt"):
        rs = list(a.get("receipts") or [])
        rs.append({"at": _iso(now), "receipt": result["receipt"]})
        a["receipts"] = rs[-10:]
        a["receipt"] = result["receipt"]
    if state == "blocked":
        a.update(state="blocked", next_at=None)
        out["action"] = a
        _state(out, "blocked", now, a["why"] or "the fix cannot run")
        _hist(out, now, "blocked: " + (a["why"] or "the fix cannot run"))
    elif state in ("applied", "unknown"):
        # Accepted (or sent without an answer): the next read decides. A
        # re-read is safe to ask for again, so another try comes after
        # RETRY_HOURS while the problem stays; after the last try, the same
        # wait gives the last re-read time to land before the loop is blocked.
        a.update(state="applied" if state == "applied" else "unknown",
                 next_at=_iso(now + dt.timedelta(hours=RETRY_HOURS)))
        out["action"] = a
        _hist(out, now, ("fix requested" if state == "applied" else "fix sent, no answer yet")
              + (f": {a['why']}" if a["why"] else ""))
    else:
        if attempts >= MAX_ATTEMPTS:
            a.update(state="blocked", next_at=None)
            out["action"] = a
            _state(out, "blocked", now, f"the fix failed {attempts} times: {a['why']}")
            _hist(out, now, f"blocked after {attempts} tries: {a['why']}")
        else:
            a.update(state="failed", next_at=_iso(now + dt.timedelta(hours=RETRY_HOURS)))
            out["action"] = a
            _hist(out, now, f"fix failed (try {attempts} of {MAX_ATTEMPTS}): {a['why']}")
    out["updated_at"] = _iso(now)
    return out


def due(rec: dict, now: dt.datetime) -> str:
    """What is due on this loop now: "act" (an automatic action's next
    try), "review" (a watch, keep or defer whose day has come), "exhausted"
    (an automatic action that has used its tries while the problem stayed)
    or ""."""
    state = rec.get("state")
    a = rec.get("action") or {}
    if state == "acting" and a.get("state") in ("queued", "failed", "applied", "unknown"):
        at = _when(a.get("next_at"))
        if at is not None and at <= now:
            if a.get("state") in ("applied", "unknown") and int(a.get("attempts") or 0) >= MAX_ATTEMPTS:
                return "exhausted"
            return "act"
    review_at = _when((rec.get("decision") or {}).get("review_at"))
    if review_at is not None and review_at <= now and (
            state in ("watching", "deferred") or (state == "acting" and a.get("state") == "assigned")):
        return "review"
    return ""


def review(rec: dict, now: dt.datetime) -> dict:
    """A watch, keep or defer whose day came while the problem is still
    there: back for a decision, with its evidence, and it says so."""
    out = copy.deepcopy(rec)
    d = out.get("decision") or {}
    out["decision"] = None
    _state(out, "open", now, f"back from {DECISION_LABEL.get(d.get('kind'), 'a decision').lower()} on "
                             f"{str(d.get('at') or '')[:10]}: the problem is still there")
    _hist(out, now, "review day: back for a decision")
    out["updated_at"] = _iso(now)
    out["next"] = {"at": None, "what": KINDS[out["kind"]]["watch"]}
    return out


def exhausted(rec: dict, now: dt.datetime) -> dict:
    out = copy.deepcopy(rec)
    a = dict(out.get("action") or {})
    a.update(state="blocked")
    out["action"] = a
    _state(out, "blocked", now, f"asked {a.get('attempts')} times and the problem is still there")
    _hist(out, now, "blocked: the fix was asked for and did not take")
    out["updated_at"] = _iso(now)
    return out


def unblock(rec: dict, *, by: str, now: dt.datetime) -> dict:
    """A person asks for another round of tries (after fixing what blocked
    it, say a reconnect)."""
    out = copy.deepcopy(rec)
    if out.get("state") != "blocked":
        raise LoopError("Only a blocked follow up can be tried again.")
    a = dict(out.get("action") or {})
    if not a:
        raise LoopError("There is nothing to try again; choose a decision instead.")
    a.update(state="queued", attempts=0, next_at=_iso(now), why="")
    out["action"] = a
    _state(out, "acting", now, "tried again by " + str(by)[:120])
    _hist(out, now, "try again", by)
    out["updated_at"] = _iso(now)
    return out


# ------------------------------------------------------------------ round 132: changes, readback, measurement

def _tz(name):
    """The account timezone a scope carries, or UTC when it carries none."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(str(name)) if name else dt.timezone.utc
    except Exception:  # noqa: BLE001 - an unknown zone name is not a reason to fail
        return dt.timezone.utc


def _day(value) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _midnight(day, tz) -> str:
    """The start of an account day, as a UTC stamp."""
    d = _day(day)
    if d is None:
        return ""
    return _iso(dt.datetime(d.year, d.month, d.day, tzinfo=tz))


def _small(value, limit: int = 4000):
    """A value kept on the record only while it stays small; a large one is
    cut and says so (the loop is not a second database)."""
    if value is None:
        return None
    try:
        text = json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = json.dumps(str(value))
    if len(text) <= limit:
        return json.loads(text)
    return {"cut": True, "head": text[:limit]}


def _num(value):
    """A number, or None. A missing value stays missing: unavailable is never
    zero."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def normalize_spec(spec) -> dict | None:
    """A measurement spec: {metric, better (lower | higher), window_days,
    lag_days, min_volume, band, and optionally label, volume (the name of the
    count min_volume is compared with), unit, secondary, confound_kinds}.
    None when there is nothing to measure; a spec that names a metric but is
    malformed is refused, in words."""
    if not isinstance(spec, dict) or not str(spec.get("metric") or "").strip():
        return None
    better = spec.get("better")
    if better not in ("lower", "higher"):
        raise LoopError("A measurement says whether lower or higher is better.")

    def num(key, default, low, high, cast):
        value = spec.get(key, default)
        if value is None:
            value = default
        try:
            value = cast(value)
        except (TypeError, ValueError):
            raise LoopError(f"The measurement's {key.replace('_', ' ')} is a number.") from None
        if isinstance(value, float) and not math.isfinite(value) or not low <= value <= high:
            raise LoopError(f"The measurement's {key.replace('_', ' ')} is between {low} and {high}.")
        return value
    out = {"metric": str(spec["metric"]).strip()[:60], "better": better,
           "window_days": num("window_days", 14, 1, 90, int), "lag_days": num("lag_days", 7, 0, 60, int),
           "min_volume": num("min_volume", 0, 0, 1e12, float), "band": num("band", 0.10, 0, 1, float)}
    for key in ("label", "volume", "unit", "currency"):
        if spec.get(key):
            out[key] = str(spec[key])[:80]
    if spec.get("secondary"):
        out["secondary"] = [str(x)[:60] for x in (spec.get("secondary") or [])][:6]
    if spec.get("confound_kinds") is not None:
        out["confound_kinds"] = [str(x)[:20] for x in (spec.get("confound_kinds") or [])][:6]
    return out


def windows(spec: dict, applied_day) -> dict:
    """The two windows of a change, in the account's days: the baseline is
    the window_days before the applied day; the follow up starts the day
    after it, for window_days. The first read is two days into the follow
    up; the result is mature lag_days after the follow up ends."""
    d = _day(applied_day)
    if d is None:
        raise LoopError("A change needs the day it was applied.")
    n, lag = int(spec.get("window_days") or 14), int(spec.get("lag_days") or 0)
    f_start, f_end = d + dt.timedelta(days=1), d + dt.timedelta(days=n)
    return {"baseline": {"start": (d - dt.timedelta(days=n)).isoformat(), "end": (d - dt.timedelta(days=1)).isoformat()},
            "followup": {"start": f_start.isoformat(), "end": f_end.isoformat()},
            "first_read": (f_start + dt.timedelta(days=2)).isoformat(),
            "mature_on": (f_end + dt.timedelta(days=lag)).isoformat()}


def _fmt(v: float) -> str:
    return f"{v:,.2f}" if abs(v) < 1e6 else f"{v:,.0f}"


def _count(v: float) -> str:
    """A volume (results, conversions, clicks) as people count it: whole
    numbers without decimals."""
    return f"{v:,.0f}" if float(v).is_integer() else _fmt(v)


_MONEY_WORDS = ("cost", "cpa", "cpc", "cpm", "spend", "budget", "revenue", "value")


def _is_money(spec: dict) -> bool:
    spec = spec or {}
    if "money" in spec:
        return bool(spec.get("money"))
    words = f"{spec.get('metric') or ''} {spec.get('label') or ''}".lower()
    return any(w in words for w in _MONEY_WORDS) and "rate" not in words and "share" not in words


def _currency_of(*sources) -> str:
    """Round 132 (Jefe: money follows the ad account's currency): the one
    ISO code the sources agree on, else "" (then the number is shown bare,
    never with a guessed symbol)."""
    seen = {str((x or {}).get("currency") or "").strip().upper() for x in sources if isinstance(x, dict)}
    seen.discard("")
    return next(iter(seen)) if len(seen) == 1 and len(next(iter(seen))) == 3 else ""


def _amount(v: float, spec: dict, currency: str) -> str:
    return f"{currency} {_fmt(v)}" if currency and _is_money(spec) else _fmt(v)


def _span(w) -> str:
    w = w if isinstance(w, dict) else {}
    a, b = _day(w.get("start")), _day(w.get("end"))
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    if a and b:
        return f"{months[a.month - 1]} {a.day} to {months[b.month - 1]} {b.day}"
    return ""


def noise_band(vb, vf):
    """Round 1013 (O5): the relative move a count of this size makes by
    chance, about 2/sqrt(n) for the smaller window's volume n. None when a
    volume is unknown, not a finite number or not above zero (the band alone
    then applies). Read through _num, exactly as verdict reads the volumes."""
    vb, vf = _num(vb), _num(vf)
    if vb is None or vf is None:
        return None
    n = min(vb, vf)
    if not n > 0:
        return None
    return 2.0 / (n ** 0.5)


def verdict(spec: dict, baseline, followup) -> dict:
    """Improved, unchanged, worse or inconclusive, with its sentence.

    Inconclusive when either window is under min_volume or a value is
    missing (never read as zero); unchanged when the relative change is
    inside the band (default 10 percent); inconclusive, too early to tell,
    when it is inside the noise of the smaller window (round 1013, the
    "noise" key holds that band when it is wider than 10 percent); otherwise
    improved or worse by `better`. Every before and after sentence ends
    "observed before and after, not proven lift": a before and after is an
    observation, not an experiment. Round 1016: with spec "comparison" "side_by_side" (a new
    paused ad read beside the serving ad over the same days) the baseline is
    the serving ad and the follow up the new ad, and the words say so."""
    spec = spec or {}
    w = _words(spec)
    metric = str(spec.get("metric") or "")
    label = str(spec.get("label") or metric.replace("_", " ")) or "The metric"
    label = label[:1].upper() + label[1:]
    baseline, followup = baseline if isinstance(baseline, dict) else {}, followup if isinstance(followup, dict) else {}
    b, f = _num(baseline.get(metric)), _num(followup.get(metric))
    out = {"result": "inconclusive", "relative": None, "metric": metric, "before": b, "after": f}
    cur = str(spec.get("currency") or "") or _currency_of(baseline, followup)
    min_v = float(spec.get("min_volume") or 0)
    vname = str(spec.get("volume") or "results")
    vb, vf = _num(baseline.get("volume")), _num(followup.get("volume"))
    if min_v and ((vb is not None and vb < min_v) or (vf is not None and vf < min_v)):
        # Round 132 (integration): thin volume is said first, so zero
        # conversions after (a cost per conversion that cannot be computed)
        # reads as too few results, never as a read that failed.
        seen = (f"{_count(vb) if vb is not None else 'unknown'} {vname} {w['before']} and "
                f"{_count(vf) if vf is not None else 'unknown'} {w['after']}")
        out["why"] = f"Inconclusive: {seen}, under the {_count(min_v)} needed {w['each']}; {w['observed']}."
        return out
    if b is None or f is None:
        missing = w["both"] if b is None and f is None else (w["before"] if b is None else w["after"])
        out["why"] = f"Inconclusive: {label.lower()} could not be read {missing}; {w['observed']}."
        return out
    if min_v and (vb is None or vf is None or vb < min_v or vf < min_v):
        seen = (f"{_count(vb) if vb is not None else 'unknown'} {vname} {w['before']} and "
                f"{_count(vf) if vf is not None else 'unknown'} {w['after']}")
        out["why"] = f"Inconclusive: {seen}, under the {_count(min_v)} needed {w['each']}; {w['observed']}."
        return out
    if b == 0:
        if f != 0:
            out["why"] = (f"Inconclusive: {label.lower()} was zero {w['before']}, so a relative change cannot be "
                          f"stated; {w['observed']}.")
            return out
        rel = 0.0
    else:
        rel = (f - b) / abs(b)
    band = float(spec.get("band") if spec.get("band") is not None else 0.10)
    head = f"{label} {_amount(b, spec, cur)} {w['before']}" + (f" ({_span(baseline)})" if _span(baseline) else "") + \
        f" and {_amount(f, spec, cur)} {w['after']}" + (f" ({_span(followup)})" if _span(followup) else "")
    out["relative"] = round(rel, 4)
    if abs(rel) <= band:
        out["result"] = "unchanged"
        within = "before" if w is _WORDS[""] else "the serving ad"
        out["why"] = f"{head}: within {band:.0%} of {within}, unchanged; {w['observed']}."
        return out
    # Round 1013 (connectors review O5, Jefe Nov 30): a move must clear the
    # noise of the smaller window before it reads better or worse, about
    # 2/sqrt(volume) (two standard errors of a count). Inside it: too early.
    noise = noise_band(vb, vf)
    if noise is not None and noise > band:
        out["noise"] = round(noise, 4)
        if abs(rel) <= noise:
            out["why"] = (f"{head}: {abs(rel):.0%} {'lower' if rel < 0 else 'higher'}, inside the "
                          f"{noise:.0%} noise of {_count(min(vb, vf))} {vname}, too early to tell; {w['observed']}.")
            return out
    better = spec.get("better") or "lower"
    out["result"] = "improved" if (rel < 0) == (better == "lower") else "worse"
    out["why"] = f"{head}: {abs(rel):.0%} {'lower' if rel < 0 else 'higher'}, {out['result']}; {w['observed']}."
    return out


_CAMPAIGN_RES = re.compile(r"(?:campaigns|campaignCriteria|campaignSharedSets|campaignAssets)/(\d+)")
_GROUP_RES = re.compile(r"(?:adGroups|adGroupCriteria|adGroupAds|adGroupAssets)/(\d+)")


def _entity_ids(entity: str) -> tuple:
    """(campaign ids, ad group ids, bare ids) a mark's entity names."""
    camps = set(_CAMPAIGN_RES.findall(entity))
    groups = set(_GROUP_RES.findall(entity))
    bare = {entity} if re.fullmatch(r"(act_)?\d+", entity) else set()
    return camps, groups, {b.removeprefix("act_") for b in bare}


def confounders(marks, scope: dict, window: dict, own_run_ids=()) -> list | None:
    """The other changes on the timeline between the baseline's first day and
    the follow up's last, never hidden. A mark whose plan_id is one of this
    loop's own run ids is the change itself and is left out. same_scope when
    its entity shares a campaign or an ad group id (or the budget resource)
    with the scope; a pixel mark or a mark with no entity is account level.
    None when the timeline could not be read (unknown, never "none")."""
    if marks is None:
        return None
    window = window or {}
    if "baseline" in window:
        start, end = (window.get("baseline") or {}).get("start"), (window.get("followup") or {}).get("end")
    else:
        start, end = window.get("start"), window.get("end")
    start, end = str(start or "")[:10], str(end or "")[:10]
    scope = scope or {}
    camps = {str(x) for x in (scope.get("campaign_ids") or [])} | ({str(scope["campaign_id"])} if scope.get("campaign_id")
                                                                   else set())
    groups = {str(x) for x in (scope.get("ad_group_ids") or [])} | ({str(scope["ad_group_id"])}
                                                                    if scope.get("ad_group_id") else set())
    resource = str(scope.get("resource") or "")
    own = {str(r) for r in (own_run_ids or ()) if r}
    out = []
    for m in marks or []:
        at = str((m or {}).get("at") or "")[:10]
        if not at or (start and at < start) or (end and at > end):
            continue
        if str(m.get("plan_id") or "") in own:
            continue
        entity = str(m.get("entity_id") or "")
        kind = str(m.get("kind") or "other")
        account_level = kind == "pixel" or not entity
        same = False
        if not account_level:
            c, g, bare = _entity_ids(entity)
            same = bool((c & camps) or (g & groups) or (bare & (camps | groups)) or (resource and entity == resource))
        out.append({"id": str(m.get("id") or "")[:64], "at": at, "title": str(m.get("title") or "")[:160],
                    "kind": kind, "same_scope": same, "account_level": account_level,
                    "source": str(m.get("source") or "")[:30], "entity": entity[:160]})
    out.sort(key=lambda x: x["at"])
    return out[:30]


def side_measured_windows(got: dict, wins: dict) -> dict:
    """Round 1022 (Codex C1016-1): the days a side by side read actually
    measured (from the new ad's first day with impressions to the last day
    read), as its baseline and follow up return them, so a change before the
    new ad first served is not counted as inside the window. A date the read
    did not return keeps the scheduled one."""
    got = got if isinstance(got, dict) else {}
    b = got.get("baseline") if isinstance(got.get("baseline"), dict) else {}
    f = got.get("followup") if isinstance(got.get("followup"), dict) else {}
    start = str(b.get("start") or f.get("start") or "")[:10]
    end = str(f.get("end") or b.get("end") or "")[:10]
    out = {k: dict(v) if isinstance(v, dict) else v for k, v in (wins or {}).items()}
    # Round 1022 review: only inside the scheduled days, and never backwards;
    # anything else keeps the scheduled window.
    s0 = str((out.get("baseline") or {}).get("start") or "")[:10] if isinstance(out.get("baseline"), dict) else ""
    e0 = str((out.get("followup") or {}).get("end") or "")[:10] if isinstance(out.get("followup"), dict) else ""
    if (start and s0 and start < s0) or (end and e0 and end > e0) or (start and end and start > end):
        return out
    if start:
        out["baseline"] = dict(out.get("baseline") or {}, start=start)
    if end:
        out["followup"] = dict(out.get("followup") or {}, end=end)
    return out


def _same_kind(conf: dict, change: dict, spec: dict | None) -> bool:
    ckind = change.get("kind")
    kinds = (spec or {}).get("confound_kinds")
    if kinds is not None:
        return conf.get("kind") in kinds
    if conf.get("kind") not in CONFOUND_KINDS.get(ckind, ()):
        return False
    word = CONFOUND_WORDS.get(ckind)
    return not word or word in str(conf.get("title") or "").lower()


def find_change(rec: dict | None, change_id: str) -> dict | None:
    for c in (rec or {}).get("changes") or []:
        if c.get("id") == change_id:
            return c
    return None


def change_id_for(kind: str, run_id: str, names) -> str:
    """The id a change gets when its caller names none: the same write
    (kind, run id, receipts) is the same change, so a replay never doubles it."""
    raw = f"{kind}|{run_id}|{','.join(sorted(str(n) for n in (names or [])))}"
    return "ch_" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def has_change(rec: dict | None, change: dict) -> bool:
    """Whether this change (by its id, or its run id with the same receipts
    and kind) is already on the loop."""
    names = sorted(str(n) for n in ((change.get("receipt") or {}).get("resource_names") or []))
    cid = change.get("id") or change_id_for(change.get("kind") or "", str(change.get("run_id") or ""), names)
    for c in (rec or {}).get("changes") or []:
        if c.get("id") == cid:
            return True
        if change.get("run_id") and c.get("run_id") == change.get("run_id") and c.get("kind") == change.get("kind") \
                and sorted((c.get("receipt") or {}).get("resource_names") or []) == names:
            return True
    return False


def scope_conflict(loop_scope: dict, change_scope: dict) -> str:
    """Why a change cannot be recorded on this loop ("" when it can): another
    platform, account, lens or event, or campaigns or ad groups that share
    nothing with the loop's (L11: a change under another Meta lens is another
    loop)."""
    a_scope, b_scope = loop_scope or {}, change_scope or {}
    for key, word in (("platform", "platform"), ("account", "account"), ("lens", "result lens"), ("event", "event")):
        a, b = a_scope.get(key), b_scope.get(key)
        if a in (None, "", []) or b in (None, "", []):
            continue
        a, b = str(a), str(b)
        if key == "account":
            a, b = re.sub(r"\D", "", a) or a, re.sub(r"\D", "", b) or b
        if a != b:
            return f"This change is for another {word} ({b}) than this follow up ({a}), so it is not recorded here."
    for key, word in (("campaign_ids", "campaigns"), ("ad_group_ids", "ad groups")):
        a = {str(x) for x in (a_scope.get(key) or [])}
        b = {str(x) for x in (b_scope.get(key) or [])}
        if a and b and not (a & b):
            return f"This change is for other {word} than this follow up, so it is not recorded here."
    return ""


def _change(rec: dict, change: dict, now: dt.datetime, by: str) -> dict:
    """A change in its full shape (see PASS3-ENGINE.md), or a refusal."""
    if not isinstance(change, dict):
        raise LoopError("A change is a record, not a value.")
    kind, path = change.get("kind"), change.get("path")
    if kind not in CHANGE_KINDS:
        raise LoopError(f"Unknown change kind {kind}.")
    if path not in CHANGE_PATHS:
        raise LoopError(f"Unknown approval path {path}.")
    receipt = dict(change.get("receipt") or {})
    names = [str(n)[:300] for n in (receipt.get("resource_names") or []) if n][:50]
    run_id = str(change.get("run_id") or "")[:120]
    by = str(by or change.get("by") or "")[:160]
    if kind == "attested":
        if not by or by in ("system", "policy"):
            raise LoopError("An attested change needs the person who attests it.")
    elif not run_id and not names:
        raise LoopError("A change needs its receipt: the run id, or the resource names the platform returned.")
    scope = dict(change.get("scope") or (rec or {}).get("scope") or {})
    tz = _tz(scope.get("timezone"))
    applied_at = _when(change.get("applied_at")) or now
    applied_day = str(change.get("applied_day") or applied_at.astimezone(tz).date().isoformat())[:10]
    if _day(applied_day) is None:
        raise LoopError("A change needs the day it was applied.")
    # Round 132 (integration): a change that says measure None is only read
    # back (a list too big to measure whole); without the key, the loop's own
    # spec applies.
    if "measure" in change:
        spec = normalize_spec(change.get("measure")) if change.get("measure") else None
    else:
        spec = (rec or {}).get("measure_spec")
    cid = str(change.get("id") or "")[:64] or change_id_for(kind, run_id, names)
    c = {"id": cid, "kind": kind, "path": path, "run_id": run_id,
         "receipt": {"approval_id": str(receipt.get("approval_id") or "")[:120], "resource_names": names,
                     "platform_answer": _small(receipt.get("platform_answer"), 1000)},
         "applied_at": _iso(applied_at), "applied_day": applied_day, "by": by,
         "insight_version": int((rec or {}).get("insight_version") or 1),
         "scope": _small(scope, 4000) or {}, "before": _small(change.get("before") or {}, 4000),
         "after": _small(change.get("after") or {}, 4000),
         "cites": [str(x)[:64] for x in (change.get("cites") or []) if x][:20],
         "readback": {"state": "pending", "attempts": 0, "next_at": _iso(now), "observed": None, "at": None,
                      "why": ""},
         "measurement": {"state": "waiting_readback", "spec": spec, "windows": None, "baseline": None,
                         "followup": None, "first_read": None, "mature_on": None, "next_at": None, "attempts": 0,
                         "result": None, "relative": None, "why": "", "confounders": [], "confounded": False,
                         "snapshots": []},
         "finding_id": None,
         # Round 142b (Codex, remaining 5): the changes of one negative review
         # batch on the same scope share one measured population; it is
         # counted once, never once per term.
         "outcome_group": str(change.get("outcome_group") or "")[:64]}
    if kind == "attested":
        # No write, nothing to read back: the person's attestation is the
        # delivery, and the observation starts from it (L35 watch).
        c["readback"].update(state="verified", next_at=None, at=_iso(now), observed={"attested_by": by})
        c["measurement"] = _schedule(c["measurement"], applied_day, tz)
    after = c["after"] if isinstance(c["after"], dict) else {}
    if after.get("delivery") == "unknown":
        # Round 149 corrections: a lost answer keeps the closing rows it owes
        # (written by lost_answers.flush, marked here and in the settling
        # compare and set) and a person's answer once given.
        c["closings"] = _small(change.get("closings") or {}, 2000) or {}
        if isinstance(change.get("person_check"), dict):
            c["person_check"] = _small(change["person_check"], 500)
        if after.get("person_check") and not c.get("person_check"):
            # A lost change that cannot be read back at all (a create, an
            # edited ad, a conversion action's counting) goes straight to a
            # person's check instead of reads that cannot settle it.
            c["readback"].update(state="unverified", next_at=None, at=_iso(now),
                                 why=str(after["person_check"])[:400])
            marks = dict(c["closings"])
            marks.setdefault("UNVERIFIED", {"basis": "read back", "by": "", "at": _iso(now),
                                            "why": str(after["person_check"])[:300], "written": False})
            c["closings"] = marks
    return c


def _schedule(m: dict, applied_day: str, tz) -> dict:
    m = dict(m)
    if not m.get("spec"):
        m.update(state="cancelled", next_at=None,
                 why="Nothing is measured for this kind of change; a later read decides the follow up.")
        return m
    w = windows(m["spec"], applied_day)
    m.update(state="scheduled", windows=w, first_read=w["first_read"], mature_on=w["mature_on"],
             next_at=_midnight(w["first_read"], tz), attempts=0, why="")
    return m


def record_change(rec: dict, change: dict, now: dt.datetime, *, by: str) -> dict:
    """A change an approval path applied, on this loop. Requires its receipt
    (a run id or resource names; an attested change needs the person). The
    change is kept (the last CHANGES_KEPT) with its readback pending and due
    now. A loop with no decision records "fix it" by the person who used the
    approval path ("Applied through ..."); the action becomes applied; an
    open or watched loop becomes acting. Nothing resolves here: the account
    has to show the change, and the loop's own read or measurement decides.
    A change whose scope conflicts with the loop's is refused (LoopError).
    The same change twice is recorded once."""
    if not rec:
        raise LoopError("There is no follow up to record the change on.")
    out = _pass3_fields(copy.deepcopy(rec))
    c = _change(out, change, now, by)
    if has_change(out, dict(change, id=c["id"])):
        return out
    why = scope_conflict(out.get("scope") or {}, c["scope"])
    if why:
        raise LoopError(why)
    label = PATH_LABEL.get(c["path"], c["path"])
    state = out.get("state")
    reopened = False
    if state in ("resolved", "closed"):
        out["reopened"] = int(out.get("reopened") or 0) + 1
        out["decision"], out["action"], out["observation"], out["resolved_at"] = None, None, None, None
        _state(out, "open", now, f"a new change was applied after it was {state}")
        _hist(out, now, "a new change: reopened")
        reopened, state = True, "open"
    if not out.get("decision"):
        d = {"kind": "apply", "by": c["by"] or "system", "reason": f"Applied through {label}", "at": _iso(now),
             "review_at": None, "premise": (out.get("evidence") or {}).get("premise")}
        out["decision"] = d
        ds = list(out.get("decisions") or [])
        ds.append(d)
        out["decisions"] = ds[-HISTORY_KEPT:]
        _hist(out, now, f"decided fix it: applied through {label}", c["by"] or "system")
    a = dict(out.get("action") or {})
    if not a:
        a = {"kind": c["kind"], "label": f"Applied through {label}", "params": {}, "at": _iso(now), "attempts": 0,
             "receipt": None, "why": "", "href": "", "by": c["by"]}
    a.update(state="applied", next_at=None, change_id=c["id"],
             receipt={"run_id": c["run_id"], "number": (c["receipt"]["resource_names"] or [""])[0][:120]})
    out["action"] = a
    changes = list(out.get("changes") or [])
    changes.append(c)
    out["changes"] = changes[-CHANGES_KEPT:]
    if state == "watching" and c["kind"] == "attested" and not reopened:
        # Round 132 (integration): a watch recorded so its result is measured
        # stays a watch; nothing was changed in the account.
        _hist(out, now, "watching, and its result is measured")
    elif state in ("open", "watching") or reopened:
        _state(out, "acting", now, f"applied through {label}; " + (
            "measuring it" if c["readback"]["state"] == "verified" else "reading it back from the account"))
    _hist(out, now, f"change applied through {label}" + (f": run {c['run_id']}" if c["run_id"] else ""),
          c["by"] or "system")
    if c["readback"]["state"] == "verified" and c["measurement"].get("state") == "scheduled":
        m = c["measurement"]
        out["next"] = {"at": m["next_at"], "what": f"First read of the result on {m['first_read']}, mature on "
                                                   f"{m['mature_on']}"}
    elif c["readback"]["state"] == "unverified":
        # Round 149 corrections: no read can settle it; a person checks.
        out["next"] = {"at": None, "what": "A person checks the account: the change got no answer and cannot be "
                                           "read back"}
    else:
        out["next"] = {"at": c["readback"]["next_at"], "what": "Read the change back from the account"}
    out["updated_at"] = _iso(now)
    return out


def _back_for_a_person(out: dict, now: dt.datetime, why: str) -> None:
    out["decision"] = None
    if out.get("state") not in ("resolved", "closed"):
        _state(out, "open", now, why)
    out["next"] = {"at": None, "what": KINDS.get(out.get("kind"), {}).get("watch") or "The next read"}


def readback_result(rec: dict, change_id: str, result: dict, now: dt.datetime) -> dict:
    """The live read of one change. result: {state: verified | mismatch |
    unreadable | uncertain, observed, why}.

    verified    the account shows it: the windows are set and the
                measurement scheduled (only verified delivery starts one)
    mismatch    the account does not show it: nothing is measured, the loop
                is back for a decision and the action is unverified
    unreadable  tried again after RETRY_HOURS up to MAX_ATTEMPTS, then
                unverified, nothing measured, back for a decision
    uncertain   not reconciled yet (a write whose answer was lost): read
                again, up to UNCERTAIN_ATTEMPTS"""
    out = copy.deepcopy(rec)
    c = find_change(out, change_id)
    if not c or (c.get("readback") or {}).get("state") not in ("pending", "uncertain"):
        return out
    rb, m = dict(c.get("readback") or {}), dict(c.get("measurement") or {})
    state = (result or {}).get("state")
    if state not in ("verified", "mismatch", "unreadable", "uncertain"):
        state = "unreadable"
    tz = _tz((c.get("scope") or {}).get("timezone"))
    attempts = int(rb.get("attempts") or 0) + 1
    if (result or {}).get("observed") is None and rb.get("observed") is not None and "observed_at" not in rb:
        # Review R470-1: a read stored before round 470 keeps the time of its
        # observation (its last attempt so far) before this attempt moves on.
        # Round 476 (Codex C470-1): the same fallback the freshness reader
        # uses, last_at then at; with neither, the time is stored as unknown
        # (None), so this attempt's time never stands in for it.
        rb["observed_at"] = rb.get("last_at") or rb.get("at") or None
    rb.update(attempts=attempts, last_at=_iso(now), why=str((result or {}).get("why") or "")[:400])
    if (result or {}).get("observed") is not None:
        rb["observed"] = _small(result.get("observed"), 2000)
        # Review R469-2 (round 470): when this observation was taken, apart
        # from last_at, which every attempt moves (an unreadable one too).
        rb["observed_at"] = _iso(now)
    a = dict(out.get("action") or {})
    mine = not a.get("change_id") or a.get("change_id") == change_id
    if state == "verified":
        rb.update(state="verified", at=_iso(now), next_at=None)
        m = _schedule(m, c["applied_day"], tz)
        if mine and a:
            a["state"] = "delivered"
        if m.get("state") == "scheduled":
            _hist(out, now, f"read back: the account shows the change; measured from {m['first_read']}, "
                            f"mature on {m['mature_on']}")
            out["next"] = {"at": m["next_at"], "what": f"First read of the result on {m['first_read']}, mature on "
                                                       f"{m['mature_on']}"}
        else:
            _hist(out, now, "read back: the account shows the change")
            out["next"] = {"at": None, "what": KINDS.get(out.get("kind"), {}).get("watch") or "The next read"}
            if KINDS.get(out.get("kind"), {}).get("resolve") == "measured" and out.get("state") not in (
                    "resolved", "closed"):
                # Nothing is measured for this change, so the readback is the
                # last read there is: it resolves a kind that resolves by
                # measurement. Still a read, never a click.
                c["readback"], c["measurement"] = rb, m
                if a:
                    out["action"] = a
                return clear(out, now, "Read back: the account shows the change. Nothing is measured for this kind "
                                       "of change.", receipt={"change_id": change_id, "run_id": c.get("run_id")})
    elif state == "mismatch":
        rb.update(state="mismatch", at=_iso(now), next_at=None)
        m.update(state="cancelled", next_at=None, why="The account does not show the change, so nothing is measured.")
        if mine and a:
            a["state"] = "unverified"
        _hist(out, now, "read back: the account does not show the change")
        _back_for_a_person(out, now, "the account does not show the change")
    else:
        cap = UNCERTAIN_ATTEMPTS if state == "uncertain" else MAX_ATTEMPTS
        if attempts >= cap:
            rb.update(state="unverified", next_at=None)
            m.update(state="cancelled", next_at=None,
                     why=f"The change could not be read back after {attempts} tries, so nothing is measured.")
            if mine and a:
                a["state"] = "unverified"
            _hist(out, now, f"read back failed {attempts} times: the change is unverified")
            _back_for_a_person(out, now, f"the change could not be read back after {attempts} tries")
        else:
            rb.update(state="uncertain" if state == "uncertain" else "pending",
                      next_at=_iso(now + dt.timedelta(hours=RETRY_HOURS)))
            _hist(out, now, ("read back: not reconciled yet" if state == "uncertain" else
                             f"read back could not run (try {attempts} of {cap})")
                  + (f": {rb['why']}" if rb["why"] else ""))
    c["readback"], c["measurement"] = rb, m
    if a:
        out["action"] = a
    out["updated_at"] = _iso(now)
    return out


def measurement_result(rec: dict, change_id: str, got: dict, now: dt.datetime) -> dict:
    """One measurement read of a change. got: {state: provisional | mature |
    unavailable, baseline, followup, why, and from the engine confounders,
    confounders_state, premises}.

    provisional  a snapshot is kept (the last SNAPSHOTS_KEPT) with a preview
                 of the verdict, labelled provisional; read again weekly
                 until the mature day. A "mature" read before the mature day
                 is taken as provisional: never early.
    mature       the verdict, the confounders (a same scope change of the
                 same kind, or a timeline that could not be read, sets
                 confounded) and the observation sentence; the loop resolves
                 only when its kind resolves by measurement
    unavailable  tried again after RETRY_HOURS up to MAX_ATTEMPTS, then
                 inconclusive ("the scope could not be read"), never
                 unchanged"""
    out = copy.deepcopy(rec)
    c = find_change(out, change_id)
    if not c or (c.get("measurement") or {}).get("state") not in ("scheduled", "provisional"):
        return out
    m = dict(c["measurement"])
    got = got if isinstance(got, dict) else {}
    state = got.get("state")
    if state not in ("provisional", "mature", "unavailable", "inconclusive"):
        state = "unavailable"
    tz = _tz((c.get("scope") or {}).get("timezone"))
    mature_at = _when(_midnight(m.get("mature_on"), tz))
    if state == "mature" and (mature_at is None or now < mature_at):
        state = "provisional"
    # Round 1016 (O6 slice C): a measure that read two ads over the same days
    # says so; its verdict then names the serving ad and the new ad instead of
    # before and after. Only the exact word counts, and only for this read.
    side = got.get("comparison") == SIDE_BY_SIDE
    if side:
        m["spec"] = dict(m.get("spec") or {}, comparison=SIDE_BY_SIDE)
        pair = got.get("comparison_ads") if isinstance(got.get("comparison_ads"), dict) else {}
        m["comparison"] = {"kind": SIDE_BY_SIDE, "serving_ad_id": str(pair.get("serving_ad_id") or "")[:30],
                           "new_ad_id": str(pair.get("new_ad_id") or "")[:30],
                           # False when the serving ad's text at the read back is
                           # not known, so a change to it cannot be ruled out.
                           "serving_checked": pair.get("serving_checked") is True}
    elif (m.get("spec") or {}).get("comparison") is not None:
        m["spec"] = {k: v for k, v in (m.get("spec") or {}).items() if k != "comparison"}
        m.pop("comparison", None)
    observed_words = SIDE_OBSERVED if side else OBSERVED
    measured = False
    if state == "provisional":
        preview = verdict(m.get("spec") or {}, got.get("baseline"), got.get("followup"))
        snaps = list(m.get("snapshots") or [])
        snaps.append({"at": _iso(now), "baseline": _small(got.get("baseline"), 1500),
                      "followup": _small(got.get("followup"), 1500), "result": preview["result"],
                      "relative": preview["relative"], "why": str(got.get("why") or "")[:300]})
        nxt = now + dt.timedelta(days=PROVISIONAL_EVERY_DAYS)
        if mature_at is not None and mature_at < nxt:
            nxt = max(mature_at, now + dt.timedelta(hours=1))
        m.update(state="provisional", snapshots=snaps[-SNAPSHOTS_KEPT:], attempts=0, next_at=_iso(nxt),
                 preview={"result": preview["result"], "relative": preview["relative"],
                          "why": "So far, provisional: " + preview["why"]})
        _hist(out, now, "provisional read of the result: " + preview["result"])
    elif state == "inconclusive":
        # Round 132 (integration): the measure itself refuses to conclude (a
        # changed definition, page or ad inside the windows; a budget that did
        # not bind) and says why, in its own words, at once.
        why = " ".join(str(got.get("why") or "the measure could not conclude").split())[:300].rstrip(".")
        if not why.lower().startswith("inconclusive"):
            why = "Inconclusive: " + why[:1].lower() + why[1:]
        m.update(state="inconclusive", result="inconclusive", relative=None, why=f"{why}; {observed_words}.",
                 baseline=_small(got.get("baseline"), 2000), followup=_small(got.get("followup"), 2000),
                 measured_at=_iso(now), next_at=None, attempts=0, preview=None)
        measured = True
    elif state == "mature":
        cur = _currency_of(got.get("baseline"), got.get("followup")) or _currency_of(c.get("scope"), {}) \
            or str(got.get("currency") or "")[:3].upper()
        if cur:
            m["currency"] = cur
        v = verdict(dict(m.get("spec") or {}, **({"currency": cur} if cur else {})), got.get("baseline"),
                    got.get("followup"))
        conf = got.get("confounders")
        unread = conf is None or got.get("confounders_state") == "unread"
        conf = list(conf or [])
        if unread:
            conf.insert(0, {"id": "unread", "at": "", "title": "The change log could not be read for these windows, "
                                                               "so other changes in them are unknown.",
                            "kind": "other", "same_scope": None, "account_level": True, "source": "", "entity": ""})
        confounded = bool(got.get("confounded")) or unread or any(
            x.get("same_scope") and _same_kind(x, c, m.get("spec")) for x in conf)
        sentence = v["why"]
        if confounded:
            sentence += (" Another change of the same kind in the same scope, or an unread change log, sits inside "
                         "these windows; see the confounders.")
        m.update(state="inconclusive" if v["result"] == "inconclusive" else "mature", result=v["result"],
                 relative=v["relative"], why=sentence, baseline=_small(got.get("baseline"), 2000),
                 followup=_small(got.get("followup"), 2000), confounders=conf[:30], confounded=confounded,
                 measured_at=_iso(now), next_at=None, attempts=0, preview=None,
                 premises=_small(got.get("premises"), 500))
        measured = True
    else:
        attempts = int(m.get("attempts") or 0) + 1
        if attempts >= MAX_ATTEMPTS:
            m.update(state="inconclusive", result="inconclusive", relative=None, attempts=attempts, next_at=None,
                     why="Inconclusive: the scope could not be read, so nothing was observed.",
                     measured_at=_iso(now))
            _hist(out, now, "the result could not be measured: the scope could not be read")
            if KINDS.get(out.get("kind"), {}).get("resolve") == "measured":
                _back_for_a_person(out, now, "the result could not be measured: the scope could not be read")
        else:
            m.update(attempts=attempts, next_at=_iso(now + dt.timedelta(hours=RETRY_HOURS)),
                     why=str(got.get("why") or "the scope could not be read")[:300])
            _hist(out, now, f"measurement could not run (try {attempts} of {MAX_ATTEMPTS})")
    c["measurement"] = m
    out["updated_at"] = _iso(now)
    if measured:
        out["observation"] = {"state": "measured", "result": m["why"][:600], "at": _iso(now), "change_id": change_id,
                              "receipt": {"change_id": change_id, "run_id": c.get("run_id")}}
        _hist(out, now, "measured: " + m["why"][:300])
        if KINDS.get(out.get("kind"), {}).get("resolve") == "measured" and out.get("state") not in ("resolved", "closed"):
            out = clear(out, now, m["why"], receipt={"change_id": change_id, "run_id": c.get("run_id")})
        else:
            out["next"] = ({"at": None, "what": KINDS.get(out.get("kind"), {}).get("watch") or "The next read"}
                           if out.get("state") not in ("resolved", "closed") else None)
    return out


def due_changes(rec: dict, now: dt.datetime) -> list:
    """What is due on this loop's changes now: [(change_id, "readback" |
    "measure")]. The round 124 due() is unchanged."""
    out = []
    for c in (rec or {}).get("changes") or []:
        rb, m = c.get("readback") or {}, c.get("measurement") or {}
        if rb.get("state") in ("pending", "uncertain"):
            at = _when(rb.get("next_at"))
            if at is not None and at <= now:
                out.append((c.get("id"), "readback"))
        elif m.get("state") in ("scheduled", "provisional"):
            at = _when(m.get("next_at"))
            if at is not None and at <= now:
                out.append((c.get("id"), "measure"))
    return out


def postpone(rec: dict, change_id: str, what: str, now: dt.datetime, why: str, hours: int = WAIT_HOURS) -> dict:
    """A readback or a measure that cannot be asked yet (none is registered
    for this kind of change): it waits and is asked again, and nothing is
    concluded from not asking."""
    out = copy.deepcopy(rec)
    c = find_change(out, change_id)
    if not c:
        return out
    key = "readback" if what == "readback" else "measurement"
    part = dict(c.get(key) or {})
    part.update(next_at=_iso(now + dt.timedelta(hours=hours)), why=str(why)[:300])
    c[key] = part
    out["updated_at"] = _iso(now)
    return out


def link_finding(rec: dict, change_id: str, finding_id: str, now: dt.datetime) -> dict:
    """The candidate finding a mature result produced, on its change."""
    out = copy.deepcopy(rec)
    c = find_change(out, change_id)
    if not c or c.get("finding_id") == finding_id:
        return out
    c["finding_id"] = str(finding_id)[:64]
    _hist(out, now, "a candidate finding was recorded from the result; a person reviews it")
    out["updated_at"] = _iso(now)
    return out


def latest_change(rec: dict | None) -> dict | None:
    changes = (rec or {}).get("changes") or []
    return changes[-1] if changes else None


# ------------------------------------------------------------------ round 132: the read only context

class ReadOnlyError(PermissionError):
    """A write asked of the read only context a readback or a measure runs
    with. Nothing reached the account or the store."""


# What a readback may ask of the host (a module's HOST_READS adds names; see
# loop_registry.host_reads). Anything else is refused.
HOST_READS = ("_client_row", "_client_doc", "_account_id", "_read_error", "_link_key", "BASE_URL")
_STORE_READS = frozenset(("collection", "document", "get", "stream", "where", "limit", "order_by", "select",
                          "offset", "start_after", "start_at", "end_before", "end_at", "list_documents", "get_all",
                          "id", "path", "parent", "count", "exists", "to_dict", "update_time", "create_time"))
_DASH_WRITES = ("insert", "delete", "update", "write", "save", "set_", "record", "publish", "mark", "create",
                "ensure", "bq_job", "snap_", "replace", "upsert", "claim", "merge", "drop", "truncate")
_SQL_WRITES = re.compile(r"\b(INSERT|UPDATE|DELETE|MERGE|CREATE|DROP|ALTER|TRUNCATE|GRANT|CALL|EXECUTE)\b")


def _refuse(what: str):
    raise ReadOnlyError(f"A readback or a measurement reads only; {what} was refused.")


def _ro_wrap(value):
    if isinstance(value, (list, tuple)):
        return [_ro_wrap(v) for v in value]
    if hasattr(value, "__next__") and not isinstance(value, (str, bytes, dict)):
        return [_ro_wrap(v) for v in value]
    if hasattr(value, "to_dict") and not hasattr(value, "set"):
        return _ROSnap(value)
    if any(hasattr(value, k) for k in ("set", "stream", "document", "collection")) and not isinstance(value, dict):
        return _ROStore(value)
    return value


class _ROStore:
    """A store reference that reads and refuses every write."""

    def __init__(self, target):
        object.__setattr__(self, "_t", target)

    def __getattr__(self, name):
        if name not in _STORE_READS:
            _refuse(f"the store's {name}")
        value = getattr(object.__getattribute__(self, "_t"), name)
        if callable(value):
            return lambda *a, **k: _ro_wrap(value(*a, **k))
        return _ro_wrap(value)

    def __setattr__(self, name, value):
        _refuse("changing the store")


class _ROSnap:
    def __init__(self, target):
        object.__setattr__(self, "_t", target)

    def __getattr__(self, name):
        value = getattr(object.__getattribute__(self, "_t"), name)
        return _ROStore(value) if name == "reference" else value

    def __setattr__(self, name, value):
        _refuse("changing a stored record")


class _RODash:
    """The warehouse module, reads only: its writers are refused by name and
    a statement sent through _rows must be a SELECT."""

    def __init__(self, target):
        object.__setattr__(self, "_t", target)

    def __getattr__(self, name):
        low = name.lstrip("_").lower()
        if any(low.startswith(p) for p in _DASH_WRITES):
            _refuse(f"the warehouse's {name}")
        value = getattr(object.__getattribute__(self, "_t"), name)
        if name == "_rows" and callable(value):
            def rows(sql, *a, **k):
                text = re.sub(r"--[^\n]*|/\*.*?\*/", " ", str(sql or ""), flags=re.S).strip().upper()
                if not (text.startswith("SELECT") or text.startswith("WITH")) or _SQL_WRITES.search(text):
                    _refuse("a warehouse statement that is not a SELECT")
                return value(sql, *a, **k)
            return rows
        return value

    def __setattr__(self, name, value):
        _refuse("changing the warehouse module")


class _ROHost:
    def __init__(self, target, allowed):
        object.__setattr__(self, "_t", target)
        object.__setattr__(self, "_ok", frozenset(allowed))

    def __getattr__(self, name):
        if name not in object.__getattribute__(self, "_ok"):
            _refuse(f"the portal's {name}")
        value = getattr(object.__getattribute__(self, "_t"), name)
        if name == "_pacing_services" and isinstance(value, dict):
            return {k: v for k, v in value.items() if k in ("read", "platforms")}
        return value

    def __setattr__(self, name, value):
        _refuse("changing the portal")


class _ROModule:
    def __init__(self, target, allowed):
        object.__setattr__(self, "_t", target)
        object.__setattr__(self, "_ok", frozenset(allowed))

    def __getattr__(self, name):
        if name not in object.__getattribute__(self, "_ok"):
            _refuse(name)
        return getattr(object.__getattribute__(self, "_t"), name)


def readonly(ctx: dict, *, host_reads=()) -> dict:
    """The context a readback or a measure runs with. Google Ads: a search
    that is a SELECT, nothing else. Graph: GET only. The store and the
    warehouse: reads only. The host: only the names in HOST_READS (and a
    module's HOST_READS). No writer, no model, no pipeline: nothing a
    readback does can change an account, spend money or send a message."""
    ctx = ctx or {}
    out = {"readonly": True, "token": ctx.get("token"), "cfg": copy.deepcopy(ctx.get("cfg") or {}),
           "gtm_versions": list(ctx.get("gtm_versions") or [])}
    if ctx.get("db") is not None:
        out["db"] = _ROStore(ctx["db"])
    if ctx.get("dash") is not None:
        out["dash"] = _RODash(ctx["dash"])
    search = ctx.get("search")
    if search:
        def ro_search(client, query, *a, **k):
            text = re.sub(r"\s+", " ", str(query or "")).strip().upper()
            if not text.startswith("SELECT "):
                _refuse("a Google Ads request that is not a search")
            return search(client, query, *a, **k)
        out["search"] = ro_search
    graph = ctx.get("graph")
    if graph:
        def ro_graph(client):
            inner = graph(client)

            def call(method, path, params=None):
                if str(method or "").upper() != "GET":
                    _refuse(f"a Graph {method}")
                return inner("GET", path, params or {})
            return call
        out["graph"] = ro_graph
    if ctx.get("host") is not None:
        out["host"] = _ROHost(ctx["host"], tuple(HOST_READS) + tuple(host_reads or ()))
    if ctx.get("capture") is not None:
        out["capture"] = _ROModule(ctx["capture"], ("fetch", "CaptureRefused"))
    return out


# ------------------------------------------------------------------ store

def _col(db, slug):
    return db.collection("clients").document(slug).collection(COLLECTION)


def get(db, slug: str, lid: str) -> dict | None:
    snap = _col(db, slug).document(lid).get()
    return (snap.to_dict() or None) if getattr(snap, "exists", False) else None


def list_loops(db, slug: str) -> list[dict]:
    out = []
    for snap in _col(db, slug).stream():
        d = snap.to_dict() or {}
        d.setdefault("id", snap.id)
        out.append(d)
    order = {s: i for i, s in enumerate(("blocked", "open", "acting", "deferred", "watching", "rejected",
                                         "resolved", "closed"))}
    sev = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
    out.sort(key=lambda r: (order.get(r.get("state"), 9), sev.get(r.get("severity"), 5),
                            str(r.get("opened_at") or "")))
    return out


class Conflict(Exception):
    """Another writer changed the loop between this read and this write."""


def _conflict(exc) -> bool:
    name = type(exc).__name__
    return name in ("FailedPrecondition", "Conflict", "AlreadyExists", "Aborted") or \
        getattr(exc, "code", None) in (409, 412, 6, 9, 10) or "already exists" in str(exc).lower()


def mutate(db, slug: str, lid: str, fn, *, tries: int = 4) -> dict | None:
    """Read, change, write with compare and set on the loop's own document:
    Firestore's last update time where the store has one (the real one), an
    atomic create for a new loop. fn(held or None) returns the new record,
    or None to leave it. A write that lost a race is read again and fn runs
    on the newer record, so a person's decision and the sweep's evidence
    never overwrite each other. Returns what was written (or held)."""
    ref = _col(db, slug).document(lid)
    for _ in range(max(1, tries)):
        snap = ref.get()
        held = (snap.to_dict() or None) if getattr(snap, "exists", False) else None
        new_rec = fn(copy.deepcopy(held) if held else None)
        if new_rec is None:
            return held
        new_rec["revision"] = int((held or {}).get("revision") or 0) + 1
        new_rec["id"] = lid
        try:
            if held is None:
                ref.create(new_rec)
            elif getattr(snap, "update_time", None) is not None and hasattr(db, "write_option"):
                ref.update(new_rec, option=db.write_option(last_update_time=snap.update_time))
            else:
                again = ref.get()
                if int(((again.to_dict() or {}) if getattr(again, "exists", False) else {}).get("revision") or 0) \
                        != int(held.get("revision") or 0):
                    raise Conflict("changed")
                ref.set(new_rec)
            return new_rec
        except Exception as exc:  # noqa: BLE001
            if not (isinstance(exc, Conflict) or _conflict(exc)):
                raise
    raise Conflict("The follow up kept changing under this write; the next pass tries again.")


# ------------------------------------------------------------------ the sweep

def _registry(errors: dict):
    try:
        try:
            import loop_registry as LR
        except ImportError:  # pragma: no cover - package layout
            from portal import loop_registry as LR
        got = LR.load(errors)
        return got, tuple(LR.host_reads())
    except Exception as exc:  # noqa: BLE001 - the sweep never raises
        errors["registry"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        return ((), {}, {}, {}), ()


def sweep(ctx: dict, slug: str, client: dict, parts: dict, now: dt.datetime, producers=None,
          actions=None, readbacks=None, measures=None) -> dict:
    """The Brain's scheduled pass, one client, inside its run lease.

    0. Changes a write route could not record (its outbox) are recorded now
       (loop_hooks.replay), keyed by run id so nothing is doubled.
    1. Each producer reads (a complete read, or it says it could not).
    2. What it saw opens or refreshes a loop (sight). What it evaluated and
       did not see resolves the loop (clear); what it no longer evaluates
       (a platform disconnected) closes it (retire). A producer that could
       not read touches nothing it did not see. A change it found in
       write_log for an existing loop (adopt) is recorded.
    3. Due work: an automatic action's next try (actions[kind]), a review
       day that has come.
    4. Due changes (round 132): a readback or a measurement, at most
       READBACKS_PER_PASS and MEASURES_PER_PASS per client, each asked of
       READBACKS[kind] or MEASURES[kind] with readonly(ctx); the engine
       writes the answer, computes the verdict and the confounders.
    5. Round 732: a change whose run id a write_log mark names gets the
       mark's before and after (mark_read, from parts["signal"]), at most
       MARK_READS_PER_PASS loops a pass. Round 835: before step 6, so a read
       completed in this pass is cited by its candidate.
    6. Each change that became mature with a verdict other than
       inconclusive is a candidate finding (idempotent by its id); a later
       result on the same scope observes or contests a reviewed finding.
    7. Round 835: a finding its own change made before the change's read was
       final gets the read as corroboration (_corroborate), at most
       CORROBORATIONS_PER_PASS changes a pass.
    Producers, actions, readbacks and measures come from loop_registry.load()
    unless given. Never raises; each producer and each loop fails alone and
    says so. Returns {opened, updated, resolved, closed, acted, reviewed,
    blocked, replayed, adopted, verified, measured, candidates, deferred,
    mark_reads, corroborated, errors, producers: {name: read}}, and when they happen
    settled, shared and waiting (set here) and closed_rows
    (lost_answers.sweep_closings)."""
    db = ctx["db"]
    out = {"opened": 0, "updated": 0, "resolved": 0, "closed": 0, "acted": 0, "reviewed": 0, "blocked": 0,
           "replayed": 0, "adopted": 0, "verified": 0, "measured": 0, "candidates": 0, "deferred": 0,
           "mark_reads": 0, "corroborated": 0, "errors": {}, "producers": {}}
    host_reads = ()
    if producers is None or readbacks is None or measures is None:
        (r_producers, r_actions, r_readbacks, r_measures), host_reads = _registry(out["errors"])
        if producers is None:
            producers, actions = r_producers, (actions if actions is not None else r_actions)
        readbacks = r_readbacks if readbacks is None else readbacks
        measures = r_measures if measures is None else measures
    actions = actions or {}
    readbacks, measures = readbacks or {}, measures or {}
    try:
        try:
            import loop_hooks as LH
        except ImportError:  # pragma: no cover - package layout
            from portal import loop_hooks as LH
        replayed = LH.replay(db, slug, now=now)
        out["replayed"] = int(replayed.get("sent") or 0)
    except Exception as exc:  # noqa: BLE001 - replayed on the next pass
        out["errors"]["replay"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    try:
        held = {r["id"]: r for r in list_loops(db, slug)}
    except Exception as exc:  # noqa: BLE001 - nothing is decided on an unread store
        out["errors"]["store"] = type(exc).__name__
        return out
    for name, produce in producers:
        try:
            got = produce(ctx, slug, client, parts, now) or {}
        except Exception as exc:  # noqa: BLE001
            out["errors"][name] = f"{type(exc).__name__}: {str(exc)[:160]}"
            continue
        out["producers"][name] = got.get("read") or "unavailable"
        for a in got.get("adopt") or []:
            # Round 132: a write that happened without an origin, found in
            # write_log by the producer, is recorded on its existing loop.
            try:
                lid = loop_id(slug, a["kind"], a["key"])
                if lid not in held:
                    continue
                if has_change(held[lid], a["change"]):
                    continue
                held[lid] = mutate(db, slug, lid, lambda h, a=a: record_change(
                    h, a["change"], now, by=a["change"].get("by") or "write_log")
                    if h and not has_change(h, a["change"]) else None)
                out["adopted"] += 1
            except Exception as exc:  # noqa: BLE001
                out["errors"][f"{name}:adopt:{a.get('key')}"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        seen = set()
        for s in got.get("sightings") or []:
            lid = loop_id(slug, s["kind"], s["key"])
            seen.add(lid)
            try:
                was = held.get(lid)
                rec = mutate(db, slug, lid, lambda h, s=s: standing(sight(h, slug, s, now), now))
                held[lid] = rec
                if was is None:
                    out["opened"] += 1
                else:
                    out["updated"] += 1
            except Exception as exc:  # noqa: BLE001
                out["errors"][f"{name}:{s.get('key')}"] = type(exc).__name__
        if got.get("read") != "complete":
            continue
        # A complete read decides the rest of this producer's loops: what it
        # checked and found fine is resolved by that read (cleared: {key:
        # what the read showed}); what no longer applies at all (a platform
        # disconnected) is closed, when the producer lists what still
        # applies. Anything else is left exactly as it was.
        kinds = set(got.get("kinds") or [])
        cleared = got.get("cleared") or {}
        retired = got.get("retired") or {}
        applicable = got.get("applicable")
        for lid, rec in list(held.items()):
            if rec.get("kind") not in kinds or lid in seen or rec.get("state") in ("resolved", "closed"):
                continue
            key = str(rec.get("key") or "")
            try:
                if key in retired:
                    held[lid] = mutate(db, slug, lid, lambda h, w=retired[key]: retire(h, now, w) if h else None)
                    out["closed"] += 1
                elif key in cleared:
                    held[lid] = mutate(db, slug, lid, lambda h, n=cleared[key]: clear(h, now, n) if h else None)
                    out["resolved"] += 1
                elif applicable is not None and key not in set(applicable):
                    held[lid] = mutate(db, slug, lid, lambda h: retire(
                        h, now, got.get("retire_why") or "No longer applies to this client.") if h else None)
                    out["closed"] += 1
            except Exception as exc:  # noqa: BLE001
                out["errors"][f"{name}:clear:{key}"] = type(exc).__name__
    for lid, rec in list(held.items()):
        try:
            what = due(rec, now)
            if what == "review":
                held[lid] = mutate(db, slug, lid, lambda h: review(h, now) if h and due(h, now) == "review" else None)
                out["reviewed"] += 1
            elif what == "exhausted":
                held[lid] = mutate(db, slug, lid, lambda h: exhausted(h, now)
                                   if h and due(h, now) == "exhausted" else None)
                out["blocked"] += 1
            elif what == "act":
                run = actions.get((rec.get("action") or {}).get("kind"))
                if not run:
                    result = {"state": "blocked", "why": "This fix is not supported here; do it where it lives."}
                else:
                    try:
                        result = run(ctx, slug, client, rec, now) or {"state": "unknown"}
                    except Exception as exc:  # noqa: BLE001
                        result = {"state": "failed", "why": f"{type(exc).__name__}: {str(exc)[:160]}"}
                held[lid] = mutate(db, slug, lid, lambda h, r=result: act_result(h, r, now)
                                   if h and due(h, now) == "act" else None)
                out["acted"] += 1
                if (held[lid] or {}).get("state") == "blocked":
                    out["blocked"] += 1
        except Exception as exc:  # noqa: BLE001
            out["errors"][f"due:{lid}"] = type(exc).__name__
    matured = _changes_due(ctx, slug, client, parts, now, held, readbacks, measures, host_reads, out)
    try:
        # Round 732: each follow up change named by a write_log mark carries
        # the mark's before and after (mark_read). Round 835 (Codex C826-1):
        # before the candidates, so a read completed in this pass is cited.
        _mark_reads(ctx, slug, parts, now, held, out)
    except Exception as exc:  # noqa: BLE001 - the sweep never raises
        out["errors"]["mark_reads"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    _candidates(db, slug, parts, now, held, matured, out)
    try:
        # Round 835: a finding recorded before its read was final gets it now.
        _corroborate(db, slug, now, held, out)
    except Exception as exc:  # noqa: BLE001 - the sweep never raises
        out["errors"]["corroborate"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    try:
        # Round 149 corrections (tech N2): a closing row marked on a settled
        # lost change and not written yet (the process stopped in between)
        # is written now, under its idempotent row id.
        try:
            import lost_answers as LA
        except ImportError:  # pragma: no cover - package layout
            from portal import lost_answers as LA
        LA.sweep_closings(db, slug, held, out)
    except Exception as exc:  # noqa: BLE001
        out["errors"]["closings"] = type(exc).__name__
    return out


def _changes_due(ctx, slug, client, parts, now, held, readbacks, measures, host_reads, out) -> list:
    """Step 4: the due readbacks and measurements, oldest first, capped per
    pass, each asked with the read only context. Returns [(loop id, change
    id)] for the changes that became mature with a verdict."""
    db = ctx["db"]
    todo = []
    for lid, rec in held.items():
        try:
            for cid, what in due_changes(rec or {}, now):
                c = find_change(rec, cid) or {}
                at = (c.get("readback") if what == "readback" else c.get("measurement")) or {}
                todo.append((str(at.get("next_at") or ""), lid, cid, what))
        except Exception as exc:  # noqa: BLE001
            out["errors"][f"changes:{lid}"] = type(exc).__name__
    if not todo:
        return []
    todo.sort()
    ro = readonly(ctx, host_reads=host_reads)
    marks = parts.get("marks_all") if isinstance(parts, dict) and "marks_all" in parts else None
    done = {"readback": 0, "measure": 0}
    cap = {"readback": READBACKS_PER_PASS, "measure": MEASURES_PER_PASS}
    matured = []
    for _at, lid, cid, what in todo:
        rec = held.get(lid) or {}
        c = find_change(rec, cid)
        if not c:
            continue
        if done[what] >= cap[what]:
            out["deferred"] += 1
            continue
        table = readbacks if what == "readback" else measures
        # Round 132 (integration): a loop kind may own the readback or the
        # measure of a change kind ("message:manage", "ga4_leak:page"); the
        # plain change kind is the fallback.
        fn = table.get(f"{rec.get('kind')}:{c.get('kind')}") or table.get(c.get("kind"))
        try:
            if not fn:
                why = ("No readback is written for this kind of change yet, so it waits and nothing is concluded."
                       if what == "readback" else
                       "No measurement is written for this kind of change yet, so it waits and nothing is concluded.")
                held[lid] = mutate(db, slug, lid, lambda h, w=what: postpone(h, cid, w, now, why)
                                   if h and (cid, w) in due_changes(h, now) else None)
                out["deferred"] += 1
                continue
            done[what] += 1
            try:
                got = fn(ro, slug, client, copy.deepcopy(rec), copy.deepcopy(c), now) or {}
            except ReadOnlyError as exc:
                got = {"state": "unreadable" if what == "readback" else "unavailable", "why": str(exc)[:300]}
            except Exception as exc:  # noqa: BLE001 - one read failing is its own
                got = {"state": "unreadable" if what == "readback" else "unavailable",
                       "why": f"{type(exc).__name__}: {str(exc)[:200]}"}
            if not isinstance(got, dict):
                got = {"state": "unreadable" if what == "readback" else "unavailable", "why": "no answer"}
            if what == "readback":
                lost = (c.get("after") or {}).get("delivery") == "unknown"
                if lost and got.get("state") == "unreadable":
                    # Round 149: a change whose answer was lost stays
                    # uncertain while it cannot be read (UNCERTAIN_ATTEMPTS),
                    # as Meta's node read does: it is never given up early.
                    got = dict(got, state="uncertain")
                moved = {}

                def apply_read(h, g=got, moved=moved):
                    # Whether THIS write moved the change from unsettled to
                    # settled (a retried write runs this again on the newer
                    # record), so a closing row is written once.
                    moved.clear()
                    if not h or (cid, "readback") not in due_changes(h, now):
                        return None
                    before = ((find_change(h, cid) or {}).get("readback") or {}).get("state") or "pending"
                    new = readback_result(h, cid, g, now)
                    moved["from"] = before
                    nc = find_change(new, cid) or {}
                    moved["to"] = (nc.get("readback") or {}).get("state")
                    if lost and not g.get("closed_elsewhere") and before in ("pending", "uncertain") and moved[
                            "to"] in ("verified", "mismatch", "unverified"):
                        # Round 149 corrections (tech N2): the closing row is
                        # marked in the same compare and set that settles the
                        # change, then written (lost_answers.flush, idempotent
                        # row id) and marked written; a crash in between is
                        # written by the next sweep, never left at UNKNOWN.
                        # UNVERIFIED (the read limit) keeps the block and
                        # hands the change to a person's check.
                        status = {"verified": "APPLIED", "mismatch": "ABSENT"}.get(moved["to"], "UNVERIFIED")
                        marks = dict(nc.get("closings") or {})
                        marks.setdefault(status, {"basis": "read back", "by": "", "at": _iso(now),
                                                  "why": str(g.get("why") or "")[:200], "written": False})
                        nc["closings"] = marks
                    return new
                held[lid] = mutate(db, slug, lid, apply_read)
                settled = find_change(held[lid], cid) or {}
                now_state = (settled.get("readback") or {}).get("state")
                if now_state == "verified":
                    out["verified"] += 1
                if lost and moved.get("from") in ("pending", "uncertain") and moved.get("to") in (
                        "verified", "mismatch", "unverified"):
                    try:
                        try:
                            import lost_answers as LA
                        except ImportError:  # pragma: no cover - package layout
                            from portal import lost_answers as LA
                        held[lid], written = LA.flush(db, slug, lid, held[lid])
                        if any(w[0] == cid and w[1] in ("APPLIED", "ABSENT") for w in written):
                            out["settled"] = int(out.get("settled") or 0) + 1
                    except Exception as exc:  # noqa: BLE001
                        out["errors"][f"settle:{lid}:{cid}"] = type(exc).__name__
                continue
            got = dict(got)
            if not got.get("currency"):
                plat = str((c.get("scope") or {}).get("platform") or "")
                got["currency"] = str((client or {}).get({"google": "gads_currency", "gads": "gads_currency",
                                                          "meta": "meta_currency"}.get(plat, "")) or "")
            got.pop("confounders", None)  # the engine's to compute, never the measure's to supply
            got.pop("confounded", None)
            if got.get("state") == "mature":
                m = c.get("measurement") or {}
                own = [x.get("run_id") for x in rec.get("changes") or [] if x.get("run_id")]
                wins = m.get("windows") or {}
                if got.get("comparison") == SIDE_BY_SIDE and isinstance(wins.get("followup"), dict):
                    # Round 1016 (review): a side by side read never uses the
                    # before window, so only changes in its own days count.
                    wins = side_measured_windows(got, dict(wins, baseline=dict(wins["followup"])))
                conf = confounders(marks, c.get("scope") or {}, wins, own)
                got["confounders"] = conf
                got["confounders_state"] = "unread" if conf is None else "read"
            before = (c.get("measurement") or {}).get("state")
            held[lid] = mutate(db, slug, lid, lambda h, g=got: measurement_result(h, cid, g, now)
                               if h and (cid, "measure") in due_changes(h, now) else None)
            after = (find_change(held[lid], cid) or {}).get("measurement") or {}
            if after.get("state") in ("mature", "inconclusive") and before not in ("mature", "inconclusive"):
                out["measured"] += 1
                if (held[lid] or {}).get("state") == "resolved":
                    out["resolved"] += 1
                if after.get("state") == "mature" and after.get("result") in ("improved", "unchanged", "worse"):
                    matured.append((lid, cid))
        except Exception as exc:  # noqa: BLE001
            out["errors"][f"{what}:{lid}:{cid}"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    return matured


_KNOWLEDGE_KEYS = ("platform", "account", "campaign_ids", "ad_group_ids", "keyword_ref", "list_id", "lens", "event",
                   "geo", "segment_def", "campaign_id", "resource")


def applies_to(rec: dict, change: dict) -> dict:
    """What a finding from this change is about: the loop's kind and the
    typed scope fixed at apply."""
    scope = change.get("scope") or {}
    out = {"kind": rec.get("kind"), "change_kind": change.get("kind")}
    for k in _KNOWLEDGE_KEYS:
        v = scope.get(k)
        if v not in (None, "", []):
            out[k] = sorted(str(x) for x in v) if isinstance(v, (list, tuple)) else str(v)
    if out.get("campaign_id") and not out.get("campaign_ids"):
        out["campaign_ids"] = [out["campaign_id"]]
    return out


def claim_for(rec: dict, change: dict) -> str:
    """The candidate's claim, from the measured numbers only."""
    m = change.get("measurement") or {}
    spec = m.get("spec") or {}
    label = str(spec.get("label") or str(spec.get("metric") or "the metric").replace("_", " "))
    b = _num((m.get("baseline") or {}).get(spec.get("metric")))
    f = _num((m.get("followup") or {}).get(spec.get("metric")))
    what = CHANGE_LABEL.get(change.get("kind"), "a change")
    subject = str(rec.get("title") or "").strip()
    rel = m.get("relative")
    if m.get("result") == "unchanged" or rel is None:
        move = f"stayed within {float(spec.get('band') or 0.10):.0%}"
    else:
        move = f"was {abs(float(rel)):.0%} {'lower' if rel < 0 else 'higher'}"
    cur = str(m.get("currency") or "")
    if _words(spec) is _WORDS[SIDE_BY_SIDE]:
        # Round 1016 (O6 slice C, review B1): a side by side result is the
        # serving ad and the new ad over the same days, never a before and after.
        if m.get("result") == "unchanged" or rel is None:
            move = f"stayed within {float(spec.get('band') or 0.10):.0%} of the serving ad"
        else:
            move = f"was {abs(float(rel)):.0%} {'lower' if rel < 0 else 'higher'} on the new ad than on the serving ad"
        nums = (f" ({_amount(b, spec, cur)} on the serving ad, {_amount(f, spec, cur)} on the new ad)"
                if b is not None and f is not None else "")
        base = f"{label[:1].upper() + label[1:]} {move} over the same days after {what} on " \
               f"{change.get('applied_day')}{nums}"
        tail = f", {SIDE_OBSERVED}."
        full = base + (f" for {subject}" if subject else "") + tail
        if len(full) > 300:
            full = base + tail
        return full[:300]
    nums = (f" ({_amount(b, spec, cur)} before, {_amount(f, spec, cur)} after)"
            if b is not None and f is not None else "")
    base = f"{label[:1].upper() + label[1:]} {move} in the {spec.get('window_days') or 14} days after {what} on " \
           f"{change.get('applied_day')}{nums}"
    tail = f", {OBSERVED}."
    full = base + (f" for {subject}" if subject else "") + tail
    if len(full) > 300:
        full = base + tail
    return full[:300]


# Round 826: measured metrics that are themselves a count of goals, where the goal count
# read can agree or disagree with the result. Every other metric (cost per conversion,
# cost per goal, a rate, a ratio) has the goal count inside it or beside it, so a fall in
# goals can come with a better result (a budget cut that lowers CPA): the read is cited
# as context only, never as agreeing or disagreeing (review B826-1).
COUNT_METRICS = frozenset(("conversions", "goal_count", "goals", "results", "leads", "purchases"))


def corroboration_for(change: dict) -> dict | None:
    """Round 826 (circles audit Nov 14, rank 16): what a complete, final mark read
    says about a measured change, for its candidate finding, or None. When the
    measured metric is a goal count (COUNT_METRICS, better higher), the read's move
    against the measurement's own band agrees (improved and up, worse and down,
    unchanged and flat), disagrees (improved and down, worse and up) or neither.
    For any other metric the read is cited as context: its move only, with flat
    under half a percent as the loop's own sentence says (_mark_sentence). A
    provisional or not enough read is never cited."""
    r = change.get("mark_read") if isinstance(change, dict) else None
    m = change.get("measurement") if isinstance(change, dict) else None
    if not isinstance(r, dict) or not isinstance(m, dict) or r.get("state") != "complete" or not r.get("final"):
        return None
    result, pct = m.get("result"), r.get("pct")
    if result not in ("improved", "unchanged", "worse") or pct is None or isinstance(pct, bool):
        return None
    spec = m.get("spec") if isinstance(m.get("spec"), dict) else {}
    try:
        pct = float(pct)
        band = float(spec.get("band") if spec.get("band") is not None else 0.10) * 100
    except (TypeError, ValueError):
        return None
    counts = str(spec.get("metric") or "").lower() in COUNT_METRICS and (spec.get("better") or "higher") == "higher"
    if counts:
        move = "up" if pct > band else "down" if pct < -band else "flat"
        want = {"improved": "up", "worse": "down", "unchanged": "flat"}[result]
        opposite = {"improved": "down", "worse": "up"}.get(result)
        verdict = "agrees" if move == want else "disagrees" if move == opposite else "neither"
    else:
        move = "flat" if abs(pct) < 0.5 else "up" if pct > 0 else "down"
        verdict = "context"
    return {"source": "mark_read", "metric": str(r.get("metric") or "goal count"), "verdict": verdict, "move": move,
            "pct": round(pct, 2), "at": r.get("at"), "mark_id": r.get("mark_id"), "nb": r.get("nb"), "na": r.get("na"),
            "measured": str(spec.get("label") or spec.get("metric") or "")[:60]}


def evidence_for(rec: dict, change: dict) -> str:
    m = change.get("measurement") or {}
    body = {"loop": rec.get("id"), "change": change.get("id"), "run_id": change.get("run_id"),
            "path": change.get("path"), "resource_names": (change.get("receipt") or {}).get("resource_names") or [],
            "applied_day": change.get("applied_day"), "insight_version": change.get("insight_version"),
            "windows": m.get("windows"), "baseline": m.get("baseline"), "followup": m.get("followup"),
            "result": m.get("result"), "relative": m.get("relative"), "sentence": m.get("why"),
            "confounders": [{k: x.get(k) for k in ("at", "title", "same_scope", "account_level")}
                            for x in (m.get("confounders") or [])][:10]}
    corr = corroboration_for(change)
    if corr:   # round 826: the complete mark read, cited beside the measurement
        body["mark_read"] = corr
    text = json.dumps(body, sort_keys=True, default=str)
    return text if len(text) <= 3900 else text[:3900]


def _outcome_population(change: dict) -> str:
    """Share only the same measured population, not every use of an editor batch.

    A batch can be applied on different days or after reconnecting an account.
    Different windows, currencies or scopes are separate evidence.
    """
    group = str(change.get("outcome_group") or "")
    m = change.get("measurement") or {}
    if not group or not m.get("windows"):
        return ""
    body = {"batch_scope": group, "scope": change.get("scope"), "windows": m["windows"],
            "spec": m.get("spec"), "currency": m.get("currency"), "premises": m.get("premises")}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:40]


def _candidates(db, slug, parts, now, held, matured, out) -> None:
    """Step 5: mature results into candidate findings; a person reviews each.
    A later result on the same scope observes a reviewed finding with the
    same verdict, or contests one with another verdict (it leaves the prompt
    at once, and a knowledge loop asks a person to retire it)."""
    # Persisted measurements are the retry queue. _changes_due reports only
    # newly mature changes, so using it alone loses failures on the next pass.
    queued = list(dict.fromkeys(matured))
    seen_pairs = set(queued)
    for lid, rec in held.items():
        for c in rec.get("changes") or []:
            m = c.get("measurement") or {}
            if m.get("state") == "mature" and m.get("result") in ("improved", "unchanged", "worse"):
                pair = (lid, c.get("id"))
                # Round 147: a linked change of a group is retried until its
                # group is known finished (group_done), then never again, so
                # the history of linked changes is not read on every pass.
                if pair not in seen_pairs and int(c.get("candidate_attempts") or 0) < CANDIDATE_TRIES \
                        and (not c.get("finding_id") or (_outcome_population(c) and not c.get("group_done"))):
                    queued.append(pair)
                    seen_pairs.add(pair)
    if not queued:
        return
    try:
        try:
            import findings as F
        except ImportError:  # pragma: no cover - package layout
            from portal import findings as F
    except Exception as exc:  # noqa: BLE001
        out["errors"]["candidates"] = type(exc).__name__
        return
    premises = {}
    try:
        cur = F.premises_of((parts or {}).get("context_doc"))
        if cur.get("goal_event"):
            premises["goal_event"] = cur["goal_event"]
    except Exception:  # noqa: BLE001 - a candidate without premises holds on none
        premises = {}
    for lid, cid in queued:
        gref = None
        try:
            rec = held.get(lid) or {}
            c = find_change(rec, cid)
            if not c:
                continue
            group = _outcome_population(c)
            gref = (db.collection("clients").document(slug).collection("loop_outcome_groups").document(group)
                    if group else None)
            if c.get("finding_id"):
                # A prior pass may have linked the owner, then failed before
                # completing the shared group. Recover that final handoff.
                if gref is not None and not c.get("group_done"):
                    _group_finish(gref, cid, c["finding_id"], now)
                    held[lid] = mutate(db, slug, lid, lambda h: _group_done(h, cid) if h else None)
                continue
            if gref is not None:
                # Round 142c (Codex, round 142b remaining 4): the group is
                # claimed by one change before any finding is written, so two
                # sweeps (or a replay after a crash) never write two findings
                # for one population. The claiming change finishes it; another
                # change links once it is finished, and waits a pass otherwise.
                owner = _group_owner(gref, lid, cid, now, db=db)
                if owner.get("change_id") != cid:
                    if owner.get("finding_id"):
                        held[lid] = mutate(db, slug, lid, lambda h, f=owner["finding_id"]: link_finding(h, cid, f, now)
                                           if h else None)
                        out["shared"] = int(out.get("shared") or 0) + 1
                    else:
                        out["waiting"] = int(out.get("waiting") or 0) + 1
                    continue
            m = c.get("measurement") or {}
            tz = _tz((c.get("scope") or {}).get("timezone"))
            day = now.astimezone(tz).date().isoformat()
            cand = F.candidate(slug, claim=claim_for(rec, c), evidence=evidence_for(rec, c),
                               applies_to=applies_to(rec, c), source_ref={"loop_id": lid, "change_id": cid},
                               result=m.get("result"), premises=dict(premises, **(m.get("premises") or {})),
                               observed_on=day, confounded=bool(m.get("confounded")),
                               insight_version=c.get("insight_version"), corroboration=corroboration_for(c))
            if F.get(db, slug, cand["id"]):
                held[lid] = mutate(db, slug, lid, lambda h, f=cand["id"]: link_finding(h, cid, f, now) if h else None)
                _group_finish(gref, cid, cand["id"], now)
                continue
            absorbed = None
            source = f"{lid}:{cid}"
            for f in F.list_findings(db, slug):
                if f.get("id") == cand["id"] or not F.same_applies(f.get("applies_to"), cand["applies_to"]):
                    continue
                # Round 147 review TR-4: a result already counted on this
                # finding (a pass that observed it, then failed to link the
                # change) is never counted again; it is only linked.
                if source in (f.get("observed_sources") or []):
                    if f.get("result") == cand["result"]:
                        absorbed = f["id"]
                    continue
                what, changed = F.later_result(f, result=cand["result"], on_date=day,
                                               note=f"a later measured result: {cand['claim']}")
                if not what:
                    continue
                changed = dict(changed, observed_sources=(list(f.get("observed_sources") or []) + [source])[-200:])
                F.put(db, slug, changed)
                if what == "observed":
                    absorbed = changed["id"]
                elif what == "contested":
                    _knowledge_loop(db, slug, changed, cand, now)
            if absorbed:
                held[lid] = mutate(db, slug, lid, lambda h, f=absorbed: link_finding(h, cid, f, now) if h else None)
                _group_finish(gref, cid, absorbed, now)
                continue
            F.put(db, slug, cand)
            held[lid] = mutate(db, slug, lid, lambda h, f=cand["id"]: link_finding(h, cid, f, now) if h else None)
            _group_finish(gref, cid, cand["id"], now)
            out["candidates"] += 1
        except Exception as exc:  # noqa: BLE001
            out["errors"][f"candidate:{lid}:{cid}"] = f"{type(exc).__name__}: {str(exc)[:120]}"
            try:
                held[lid] = mutate(db, slug, lid, lambda h, w=f"{type(exc).__name__}: {str(exc)[:160]}":
                                   _candidate_failed(h, cid, w, now) if h else None)
                mine = find_change(held[lid] or {}, cid) or {}
                gave_up = int(mine.get("candidate_attempts") or 0) >= CANDIDATE_TRIES
                # Round 147 review TR-23: an owner that already wrote its
                # finding never frees the group, so no second finding is made.
                if gave_up and gref is not None and not mine.get("finding_id"):
                    _group_release(gref, cid, now)
            except Exception:  # noqa: BLE001 - the store itself is down; the next pass tries again
                pass


# Round 147 review TR-12: a change whose candidate keeps failing is retried on
# this many passes, then left with its error on the loop for a person.
CANDIDATE_TRIES = 5


def _candidate_failed(rec: dict, cid: str, why: str, now: dt.datetime) -> dict | None:
    out = copy.deepcopy(rec)
    c = find_change(out, cid)
    if not c:
        return None
    c["candidate_attempts"] = int(c.get("candidate_attempts") or 0) + 1
    c["candidate_error"] = why[:200]
    if c["candidate_attempts"] == CANDIDATE_TRIES:
        _hist(out, now, f"the result's candidate finding could not be written after {CANDIDATE_TRIES} tries "
                        f"({why[:120]}); a person reads it")
    out["updated_at"] = _iso(now)
    return out


def _group_owner(gref, lid: str, cid: str, now: dt.datetime, db=None) -> dict:
    """Claim an outcome group for this change, or return its owner. A create
    is atomic: of two sweeps, one claims and the other reads the claim.
    Round 147 review TR-20: a group its owner gave up on (released, no
    finding) is taken over by the next change of the population, under the
    store's version check, so its results are not lost with the owner."""
    try:
        gref.create({"change_id": cid, "loop_id": lid, "finding_id": None, "at": _iso(now)})
        return {"change_id": cid, "finding_id": None}
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ not in ("AlreadyExists", "Conflict", "Exists", "FailedPrecondition", "Aborted"):
            raise
    snap = gref.get()
    held = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    if held and not held.get("change_id") and not held.get("finding_id") and held.get("released_by") != cid \
            and db is not None and getattr(snap, "update_time", None) is not None:
        try:
            gref.update(dict(held, change_id=cid, loop_id=lid, taken_over_at=_iso(now)),
                        option=db.write_option(last_update_time=snap.update_time))
            return {"change_id": cid, "finding_id": None}
        except Exception as exc:  # noqa: BLE001 - another change took it first
            if not (isinstance(exc, Conflict) or _conflict(exc)):
                raise
            snap = gref.get()
            held = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    return held


def _group_release(gref, cid: str, now: dt.datetime) -> None:
    """The owner gave up (CANDIDATE_TRIES): the group is left free for the
    population's next change, and says who released it and when."""
    snap = gref.get()
    held = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    if held.get("change_id") == cid and not held.get("finding_id"):
        gref.set(dict(held, change_id=None, released_by=cid, released_at=_iso(now)))


def _group_done(rec: dict, cid: str) -> dict | None:
    """Round 147: this change's part in its outcome group is finished (it
    named the group's finding, or another change owns the group)."""
    out = copy.deepcopy(rec)
    c = find_change(out, cid)
    if not c or c.get("group_done"):
        return None
    c["group_done"] = True
    return out


def _group_finish(gref, cid: str, finding_id: str, now: dt.datetime) -> None:
    """The owning change names the group's finding (the candidate, or the
    reviewed finding it was absorbed into)."""
    if gref is None:
        return
    snap = gref.get()
    held = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    if held.get("change_id") != cid or held.get("finding_id") == finding_id:
        return
    gref.set(dict(held, finding_id=str(finding_id), finished_at=_iso(now)))


def _knowledge_loop(db, slug, finding: dict, cand: dict, now: dt.datetime) -> None:
    fid = str(finding.get("id") or "")
    s = {"kind": "knowledge", "key": fid, "read": "measured", "severity": "medium",
         "title": "A reviewed finding was contradicted by a later result",
         "sentence": f"\"{str(finding.get('claim') or '')[:240]}\" disagrees with a later measured result: "
                     f"{str(cand.get('claim') or '')[:240]}",
         "lines": ["The finding left every prompt at once; a person decides whether to retire it."],
         "facts": {"finding": fid, "status": finding.get("status"), "result": cand.get("result")},
         "premise": {"finding": fid, "contested_on": finding.get("contested_on")},
         "scope": {k: v for k, v in (finding.get("applies_to") or {}).items() if k != "kind"},
         "cites": [fid],
         "recommend": {"kind": "approved_path", "automatic": False, "path": "brain",
                       "label": "Review the finding on the Brain and retire it if the new result holds",
                       "href": f"/admin/{slug}/brain"}}
    mutate(db, slug, loop_id(slug, "knowledge", fid), lambda h: sight(h, slug, s, now))


# ------------------------------------------------------------------ mark reads (round 732)
# Circles audit Nov 7 rank 24: dashboard._before_after had no reader beyond
# the page. Its only caller is render_decisions on the Meta report page
# (dashboard.py, the decisions card under the trend), which reads that
# page's trend at the metric the viewer picked. A write_log mark carries its
# write's run id as plan_id (round 132), and a follow up's change carries
# the same run id, so the two join. The scheduled sweep writes a before and
# after for the mark onto that change with the same function and rules (the
# day of the change counts as after, up to seven days each side, fewer than
# three on a side is not enough data), but on another series: the goal
# count from Signal Watch (parts["signal"], the Brain pass's own read, no
# new query), on the change's own platform. It is its own read and will not
# match the numbers the page prints. Only days the platform was read count;
# a day that was not read is left out, never a zero. Never on a page view.
#
# A read becomes final once its after side is full and its last after day
# is at least MARK_SETTLE_DAYS old (Google and Meta keep adding conversions
# to recent days); a final read is never rewritten, whatever its before
# side holds, so it cannot slide as old days leave the 60 day series.

MARK_READS_PER_PASS = 20
MARK_SPAN, MARK_MIN = 7, 3   # dashboard._BA_SPAN and _BA_MIN; a test holds them equal
MARK_SETTLE_DAYS = 3         # the last after day is this many days old before a read is final
MARK_READ_STATES = ("not_enough", "provisional", "complete")
MARK_READ_SOURCE = "the Brain's daily goal count, days the platform was read"
_MARK_WITNESS = {"google": "google", "meta": "meta"}


def _mark_by_run(marks) -> dict:
    """{run id: the oldest write_log mark that names it}."""
    out = {}
    for m in marks or []:
        run = str((m or {}).get("plan_id") or "")
        if run and str(m.get("source") or "") == "write_log" and run not in out:
            out[run] = m
    return out


def _mark_series(signal: dict | None, witness: str) -> list | None:
    """[(day, goal count)] over the days this platform was read, or None
    when it was not read at all (nothing is measured, nothing is written)."""
    data = signal if isinstance(signal, dict) else {}
    counts = (data.get("counts") or {}).get(witness)
    read = (data.get("coverage") or {}).get(witness)
    if not isinstance(counts, dict) or not read:
        return None
    read = {str(d) for d in read}
    return [(str(d), float(counts.get(d) or 0.0)) for d in (data.get("days") or []) if str(d) in read]


def _mark_sentence(r: dict) -> str:
    if r["state"] == "not_enough":
        why = (f"{r['na']} day{'' if r['na'] == 1 else 's'} of data since" if not r["after_ok"] else
               f"only {r['nb']} day{'' if r['nb'] == 1 else 's'} of history before it")
        return f"Before and after on its timeline mark: not enough data{'' if r.get('final') else ' yet'} ({why})."
    pct = r.get("pct")
    move = ("no baseline before the mark" if pct is None else "flat" if abs(pct) < 0.5 else
            f"{abs(pct):.0f}% {'up' if pct > 0 else 'down'}")
    note = ""
    if r["state"] == "provisional":
        note = " (still filling)" if r["na"] < MARK_SPAN else " (recent days still settling)"
    return (f"Before and after on its timeline mark{note}: "
            f"the goal count averaged {r['avg_before']:,.2f} a day over the {r['nb']} days before and "
            f"{r['avg_after']:,.2f} a day over the {r['na']} since, {move}; {OBSERVED}.")


def mark_read(rec: dict, marks, signal: dict | None, now: dt.datetime, before_after) -> dict | None:
    """The loop with each change's mark read (change["mark_read"]) brought up
    to date, or None when nothing changed. Pure: the caller writes it.

    A change gets a read when a write_log mark names its run id and its
    platform (google or meta) was read in the series. The read is final once
    the after side is full and its last day is MARK_SETTLE_DAYS old: complete
    when the before side has enough days, not enough data when it has not.
    A final read is never rewritten, so an old change does not slide as its
    days leave the 60 day series. Until then it is provisional (or not
    enough data yet). A history line is added only when the state changes.
    Resolved and closed loops are written too, on purpose: a change on a
    fixed follow up still has its result to show."""
    if not rec or not callable(before_after):
        return None
    by_run = _mark_by_run(marks)
    if not by_run:
        return None
    days = [str(d) for d in ((signal or {}).get("days") or [])] if isinstance(signal, dict) else []
    if not days:
        return None
    out, touched = copy.deepcopy(rec), False
    for c in out.get("changes") or []:
        if not isinstance(c, dict):
            continue
        m = by_run.get(str(c.get("run_id") or ""))
        held = c.get("mark_read") if isinstance(c.get("mark_read"), dict) else None
        if not m or (held or {}).get("final") or (held or {}).get("state") == "complete":
            continue
        at = str(m.get("at") or "")[:10]
        if _day(at) is None or at < days[0] or at > days[-1]:
            continue
        platform = str((c.get("scope") or {}).get("platform") or (out.get("scope") or {}).get("platform") or "")
        witness = _MARK_WITNESS.get(platform)
        series = _mark_series(signal, witness) if witness else None
        if series is None:
            continue
        ba = before_after(series, "goal", at, MARK_SPAN)
        nb, na = int(ba.get("nb") or 0), int(ba.get("na") or 0)
        enough = bool(ba.get("enough"))
        after_days = [d for d, _ in sorted(series) if d >= at][:MARK_SPAN]
        last = _day(after_days[-1]) if after_days else None
        final = bool(na >= MARK_SPAN and last and (now.date() - last).days >= MARK_SETTLE_DAYS)
        state = ("complete" if final else "provisional") if enough else "not_enough"
        pct = ba.get("pct")
        r = {"mark_id": str(m.get("id") or "")[:64], "at": at, "metric": "goal count", "platform": witness,
             "source": MARK_READ_SOURCE, "basis": OBSERVED, "state": state, "final": final, "nb": nb, "na": na,
             "after_ok": na >= MARK_MIN,
             "avg_before": round(float(ba.get("avg_before") or 0.0), 4) if enough else None,
             "avg_after": round(float(ba.get("avg_after") or 0.0), 4) if enough else None,
             "pct": (round(float(pct), 2) if (enough and pct is not None) else None)}
        if held and {k: v for k, v in held.items() if k != "read_at"} == r:
            continue
        r["read_at"] = _iso(now)
        c["mark_read"] = r
        touched = True
        if (held or {}).get("state") != state or bool((held or {}).get("final")) != final:
            _hist(out, now, _mark_sentence(r))
    if not touched:
        return None
    out["updated_at"] = _iso(now)
    return out


def _mark_reads(ctx, slug, parts, now, held, out) -> None:
    """Sweep step 6: mark reads onto follow up changes, at most
    MARK_READS_PER_PASS loops written a pass, each loop failing alone."""
    parts = parts if isinstance(parts, dict) else {}
    marks = parts.get("marks_all")
    signal = (parts.get("signal") or {}).get("data") if isinstance(parts.get("signal"), dict) else None
    dash = (ctx or {}).get("dash")
    before_after = getattr(dash, "_before_after", None)
    if not marks or not signal or not callable(before_after):
        return
    written = 0
    for lid, rec in list(held.items()):
        if written >= MARK_READS_PER_PASS:
            break
        try:
            if mark_read(rec, marks, signal, now, before_after) is None:
                continue
            wrote = []

            def change(h):
                new_rec = mark_read(h, marks, signal, now, before_after)
                wrote.append(new_rec is not None)
                return new_rec
            got = mutate(ctx["db"], slug, lid, change)
            if got is not None:
                held[lid] = got
            if wrote and wrote[-1]:
                written += 1
        except Exception as exc:  # noqa: BLE001 - the next pass tries again
            out["errors"][f"mark_read:{lid}"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    out["mark_reads"] = written


# Round 835 (Codex C826-1): a candidate made before its change's mark read was final
# had no corroboration, and later passes skip a linked change. Each such change is
# looked at once its read is complete and final: its own finding gets the read
# (findings.attach_corroboration: the corroboration and the evidence only, never the
# result, the claim, the status, the id or the history, never over one it has).
# Review R835-2: the change is marked checked (the mark id it was checked for) only
# when a later pass reads the finding back with a corroboration, so a decision route
# that wrote the whole finding over the attach is attached again. Then a rerun reads
# and writes nothing. Review R835-3: a change that fails CORROBORATION_TRIES passes is
# left alone, and changes with fewer failures go first, so failures never block the rest.
CORROBORATIONS_PER_PASS = 20
CORROBORATION_TRIES = 5


def _corroboration_checked(rec: dict, cid: str, mark_id: str) -> dict | None:
    out = copy.deepcopy(rec)
    c = find_change(out, cid)
    if not c or c.get("corroboration_checked") == mark_id:
        return None
    c["corroboration_checked"] = mark_id
    return out


def _corroboration_failed(rec: dict, cid: str, why: str) -> dict | None:
    out = copy.deepcopy(rec)
    c = find_change(out, cid)
    if not c:
        return None
    c["corroboration_attempts"] = int(c.get("corroboration_attempts") or 0) + 1
    c["corroboration_error"] = why[:200]
    return out


def _corroborate(db, slug, now, held, out) -> None:
    """Sweep step 7: at most CORROBORATIONS_PER_PASS changes a pass, each failing alone."""
    todo = []
    for lid, rec in held.items():
        for c in (rec or {}).get("changes") or []:
            if not isinstance(c, dict) or not c.get("finding_id"):
                continue
            tries = int(c.get("corroboration_attempts") or 0)
            corr = corroboration_for(c)
            mid = str((c.get("mark_read") or {}).get("mark_id") or "") if corr else ""
            if corr and c.get("corroboration_checked") != mid and tries < CORROBORATION_TRIES:
                todo.append((tries, lid, c, corr, mid))
    if not todo:
        return
    try:
        import findings as F
    except ImportError:  # pragma: no cover - package layout
        from portal import findings as F
    todo.sort(key=lambda t: t[0])   # stable: fewer failures first
    for _, lid, c, corr, mid in todo[:CORROBORATIONS_PER_PASS]:
        cid = c.get("id")
        try:
            got = F.attach_corroboration(db, slug, c["finding_id"], corr, {"loop_id": lid, "change_id": cid})
            if got == "attached":
                out["corroborated"] += 1
                continue   # checked on a later pass, once it reads back (R835-2)
            rec = mutate(db, slug, lid, lambda h, cid=cid, mid=mid: _corroboration_checked(h, cid, mid) if h else None)
            if rec is not None:
                held[lid] = rec
        except Exception as exc:  # noqa: BLE001 - the next pass tries again
            why = f"{type(exc).__name__}: {str(exc)[:120]}"
            out["errors"][f"corroborate:{lid}:{cid}"] = why
            try:
                rec = mutate(db, slug, lid, lambda h, cid=cid, w=why: _corroboration_failed(h, cid, w) if h else None)
                if rec is not None:
                    held[lid] = rec
            except Exception:  # noqa: BLE001 - the store itself is down; the next pass tries again
                pass


POLICY_REASON = ("Reading again an account the client already connected changes nothing in the account, so "
                 "it is asked for automatically.")


def standing(rec: dict, now: dt.datetime) -> dict:
    """An automatic kind's standing decision: a newly opened loop whose
    recommended fix is automatic is applied by policy, said as policy. Any
    other loop is left for a person."""
    if (rec or {}).get("state") == "open" and KINDS.get(rec.get("kind"), {}).get("policy") == "automatic" \
            and (rec.get("recommend") or {}).get("automatic"):
        return decide(rec, "apply", by="policy", reason=POLICY_REASON, now=now)
    return rec


def open_count(loops: list[dict]) -> dict:
    """How many loops need a person, are being fixed, are watched."""
    c = {"need": 0, "acting": 0, "watching": 0, "blocked": 0}
    for r in loops:
        s = r.get("state")
        if s == "open":
            c["need"] += 1
        elif s == "acting":
            c["acting"] += 1
        elif s in ("watching", "deferred"):
            c["watching"] += 1
        elif s == "blocked":
            c["blocked"] += 1
    return c
