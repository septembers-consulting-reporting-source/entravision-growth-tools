"""The findings ledger: what the agency has LEARNED about an account, as
opposed to what changed in it (round 111).

This is Jefe's own HIT Findings doc turned into product, rule for rule:

  Rule 1. Every finding carries five things: the date it was first recorded,
          the claim in one sentence, the evidence behind it, its status, and
          its scope.
  Rule 2. Status is provisional (observed once, never used to justify a
          move), confirmed (held up across three or more weeks of data) or
          retired (contradicted later; never deleted, keeps its text plus a
          dated line saying what disproved it).
  Rule 3. Scope is account (true about this client) or portable (likely true
          for other clients with similar offers; the ones worth carrying).
  Rule 4. A finding graduates to confirmed only on evidence from separate
          weeks, never the same week read twice.
  Rule 5. Never retire by deleting.
  Rule 6. When a finding and a fresh number disagree, the number wins and the
          finding is retired or downgraded that week.

And the rule above all of them: a finding is not a rule. It can never change
a gate, a threshold or a status tag. It only informs what the product SAYS
about the numbers. A wrong finding costs a weak sentence, never a killed ad.
AFFECTS_GATES below is that promise in code, and the tests hold it.

Storage is Firestore, clients/{slug}/findings/{id}, one document per finding
with its full history. Everything here is pure except the storage helpers at
the bottom, which take the database handle.

Round 132 (pass 3, L21, L23, L24): a measured result becomes a finding only
through a person.

  candidate   a mature measured result that was not inconclusive (the loop
              engine writes it, loops.sweep step 5); never cited, never in a
              prompt, until a person accepts it
  accept      candidate to provisional, by a person (the follow up drawer
              for an agency decider, or the Brain); a result with other
              changes in its windows needs that acknowledged
  decline     kept as history, never cited, never touches the business
              context
  contest     a later result in the same scope disagrees: the finding leaves
              every prompt at once (rule 6), a confirmed one is downgraded,
              and a person records the retirement (retire)
  usable      what may reach a prompt: this tenant, provisional or
              confirmed, not expired, not contested, and its premises (the
              confirmed goal event, the context version) still hold
  context_for the adapter every recommendation calls: the usable findings in
              scope, and a fingerprint of their ids and revisions that goes
              into the analysis input hash

Round 132, WS-C (L21, L23): offer_of and premises_of name the offer a
person confirmed beside the goal; moved_premises says which premises of a
finding no longer hold (the knowledge follow up, loop_knowledge.py); keep
is a person keeping a contested or stale finding with a reason, rebasing
the premises it names; cited_lines is where recommendations cited it, in
words for the Brain.

A finding is still never a rule: it is context a model reads and may cite.
It never changes a gate, a threshold, an amount or an exclusion (the
negatives grounding needs a business context quote, which a finding is not).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re

STATUSES = ("candidate", "provisional", "confirmed", "retired", "declined")
SCOPES = ("account", "portable")
CONFIRM_WEEKS = 3
AFFECTS_GATES = False
CLAIM_MAX = 300
EVIDENCE_MAX = 4000
CITED_KEPT = 50
PROMPT_LIMIT = 20
RESULTS = ("improved", "unchanged", "worse")


class FindingError(ValueError):
    """A finding that does not meet the ledger's rules; the message says which."""


def iso_week(day) -> str:
    d = day if isinstance(day, dt.date) else dt.date.fromisoformat(str(day)[:10])
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def _date(value, field: str) -> str:
    try:
        return dt.date.fromisoformat(str(value or "").strip()[:10]).isoformat()
    except ValueError:
        raise FindingError(f"{field} must be a real date (YYYY-MM-DD).") from None


def finding_id(slug: str, first_recorded: str, claim: str) -> str:
    return hashlib.sha256(f"{slug}|{first_recorded}|{claim.strip().lower()}".encode()).hexdigest()[:20]


def new_finding(slug: str, *, claim: str, evidence: str, scope: str,
                first_recorded, actor: str, status: str = "provisional",
                weeks: list | None = None, source: str = "manual") -> dict:
    """Rule 1 and 3 enforced at the door. A new finding is provisional unless
    it arrives (from an import) already stating three separate weeks."""
    claim = " ".join(str(claim or "").split())
    evidence = str(evidence or "").strip()
    if not claim:
        raise FindingError("A finding needs its claim in one sentence.")
    if len(claim) > CLAIM_MAX:
        raise FindingError(f"The claim is one sentence, at most {CLAIM_MAX} characters.")
    if not evidence:
        raise FindingError("A finding needs the evidence behind it.")
    if len(evidence) > EVIDENCE_MAX:
        raise FindingError(f"Evidence is at most {EVIDENCE_MAX} characters; link the rest.")
    if scope not in SCOPES:
        raise FindingError("Scope is account or portable.")
    first = _date(first_recorded, "The first recorded date")
    weeks = sorted({w for w in (weeks or []) if re.fullmatch(r"\d{4}-W\d{2}", str(w))})
    if not weeks:
        weeks = [iso_week(first)]
    if status not in ("provisional", "confirmed"):
        raise FindingError("A new finding is provisional or, when imported with its history, confirmed.")
    if status == "confirmed" and source == "manual" and len(weeks) < CONFIRM_WEEKS:
        raise FindingError("Confirmed needs evidence from three separate weeks; record it provisional.")
    return {
        "id": finding_id(slug, first, claim), "slug": slug, "claim": claim,
        "evidence": evidence, "scope": scope, "status": status,
        "first_recorded": first, "weeks_observed": weeks, "source": source,
        "history": [{"at": first, "what": f"recorded {status}", "by": actor}],
        "retired_on": None, "retired_reason": None, "affects_gates": AFFECTS_GATES,
        # Round 132: a finding typed by hand applies to the whole account, has
        # no premises and no expiry, until a person says otherwise.
        "applies_to": None, "source_ref": None, "premises": {}, "result": None, "confounded": False,
        "expires_on": None, "contested_on": None, "cited_by": [], "revision": 1,
    }


def _bump(f: dict) -> dict:
    f["revision"] = int(f.get("revision") or 1) + 1
    return f


def observe(f: dict, on_date, note: str, actor: str) -> dict:
    """Rule 4: a new week of evidence. Three distinct weeks graduate a
    provisional finding to confirmed; the same week twice counts once."""
    if f.get("status") == "retired":
        raise FindingError("A retired finding is history; record a new finding instead.")
    if f.get("status") in ("candidate", "declined"):
        raise FindingError("A candidate is accepted by a person before it gathers weeks; a declined one never does.")
    day = _date(on_date, "The observation date")
    note = " ".join(str(note or "").split())[:500]
    if not note:
        raise FindingError("Say what was observed this week.")
    out = dict(f)
    weeks = set(out.get("weeks_observed") or [])
    wk = iso_week(day)
    repeat = wk in weeks
    weeks.add(wk)
    out["weeks_observed"] = sorted(weeks)
    hist = list(out.get("history") or [])
    hist.append({"at": day, "what": ("observed again in the same week (counts once): " if repeat
                                     else "observed: ") + note, "by": actor})
    if out.get("status") == "provisional" and len(weeks) >= CONFIRM_WEEKS:
        out["status"] = "confirmed"
        hist.append({"at": day, "what": "confirmed: held across weeks "
                     + ", ".join(sorted(weeks)), "by": actor})
    out["history"] = hist
    return _bump(out)


def retire(f: dict, on_date, reason: str, actor: str) -> dict:
    """Rule 2 and 5: kept with its original text plus a dated line saying
    what disproved it."""
    day = _date(on_date, "The retirement date")
    reason = " ".join(str(reason or "").split())[:500]
    if not reason:
        raise FindingError("Say what disproved it; that line is the useful history.")
    if f.get("status") == "retired":
        raise FindingError("Already retired.")
    out = dict(f)
    out["status"] = "retired"
    out["retired_on"] = day
    out["retired_reason"] = reason
    out["history"] = list(out.get("history") or []) + [
        {"at": day, "what": "retired: " + reason, "by": actor}]
    return _bump(out)


def downgrade(f: dict, on_date, reason: str, actor: str) -> dict:
    """Rule 6: a fresh number disagreed with a confirmed finding."""
    if f.get("status") != "confirmed":
        raise FindingError("Only a confirmed finding can be downgraded.")
    day = _date(on_date, "The date")
    reason = " ".join(str(reason or "").split())[:500]
    if not reason:
        raise FindingError("Say which number disagreed.")
    out = dict(f)
    out["status"] = "provisional"
    out["weeks_observed"] = [iso_week(day)]
    out["history"] = list(out.get("history") or []) + [
        {"at": day, "what": "downgraded to provisional: " + reason, "by": actor}]
    return _bump(out)


_HEAD = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})\s*\|\s*(.+?)\s*$")
_STATUS = re.compile(r"Status:\s*(provisional|confirmed|retired)\.?\s*Scope:\s*(account|portable)",
                     re.I)


def parse_doc(text: str) -> list[dict]:
    """Jefe's findings doc format, as pasted:

        2026-08-19 | A seven day window is not enough evidence ...
        Evidence: on last 7 days, Cousin v3 ...
        Status: confirmed. Scope: portable.

    Returns [{first_recorded, claim, evidence, status, scope}] in the order
    found. A block without a Status/Scope line is skipped, not guessed."""
    blocks, cur = [], None
    for raw in str(text or "").replace("\r", "").split("\n"):
        line = raw.replace("\\-", "-").strip()
        head = _HEAD.match(line)
        if head:
            if cur:
                blocks.append(cur)
            cur = {"first_recorded": head.group(1), "claim": head.group(2).strip(),
                   "evidence": [], "status": None, "scope": None}
            continue
        if cur is None or not line:
            continue
        st = _STATUS.search(line)
        if st:
            cur["status"], cur["scope"] = st.group(1).lower(), st.group(2).lower()
            before = line[:st.start()].strip()
            if before:
                cur["evidence"].append(before)
            continue
        if line.lower().startswith("evidence:"):
            line = line[9:].strip()
        if cur["status"] is None:
            cur["evidence"].append(line)
        elif not cur["claim"].endswith("."):
            cur["claim"] += " " + line
    if cur:
        blocks.append(cur)
    out = []
    for b in blocks:
        if not b["status"] or not b["scope"]:
            continue
        # A claim that wrapped onto a second line in the doc rejoins here.
        out.append({"first_recorded": b["first_recorded"], "claim": b["claim"],
                    "evidence": " ".join(b["evidence"]).strip(),
                    "status": b["status"], "scope": b["scope"]})
    return out


def import_doc(slug: str, text: str, actor: str) -> list[dict]:
    """Findings from the doc, kept at the status the doc gave them, marked
    as imported so nobody mistakes the import for three observed weeks."""
    out = []
    for p in parse_doc(text):
        status = p["status"] if p["status"] in ("provisional", "confirmed") else "provisional"
        f = new_finding(slug, claim=p["claim"], evidence=p["evidence"] or "Imported without evidence text.",
                        scope=p["scope"], first_recorded=p["first_recorded"], actor=actor,
                        status=status, source="import")
        if p["status"] == "retired":
            f = retire(f, p["first_recorded"], "retired in the source document", actor)
        out.append(f)
    return out


# ------------------------------------------------------------------ round 132: measured results, reviewed

def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _clean_scope(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    out = {}
    for k, v in value.items():
        if v in (None, "", []):
            continue
        out[str(k)[:40]] = sorted(str(x)[:200] for x in v)[:50] if isinstance(v, (list, tuple, set)) else str(v)[:300]
    return out or None


# Round 826 (circles audit Nov 14, rank 16): a candidate cites a complete mark read
# (loops.mark_read: the goal count before and after the change's timeline mark) as
# corroboration. It is a second, independent read of the same change, shown to the
# person who reviews the candidate; it never changes the result, the claim or a gate.
CORROBORATION_VERDICTS = ("agrees", "disagrees", "neither", "context")


def _corroboration(value) -> dict | None:
    """A mark read's corroboration rebuilt from its known fields, or None."""
    if not isinstance(value, dict) or value.get("source") != "mark_read" \
            or value.get("verdict") not in CORROBORATION_VERDICTS:
        return None
    pct = value.get("pct")
    try:
        pct = None if pct is None or isinstance(pct, bool) else round(float(pct), 2)
    except (TypeError, ValueError):
        return None
    if pct is not None and not (-1e6 < pct < 1e6):
        return None
    move = value.get("move") if value.get("move") in ("up", "down", "flat") else None
    out = {"source": "mark_read", "metric": str(value.get("metric") or "goal count")[:40], "verdict": value["verdict"],
           "move": move, "pct": pct, "at": str(value.get("at") or "")[:10],
           "mark_id": str(value.get("mark_id") or "")[:64], "measured": str(value.get("measured") or "")[:60]}
    for k in ("nb", "na"):
        v = value.get(k)
        out[k] = v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 400 else None
    return out


def corroboration_fields(f: dict, corroboration) -> dict | None:
    """Round 835 (Codex C826-1): the fields that attach a complete mark read to a
    finding recorded before the read was final, or None. Only the corroboration and
    the evidence's mark_read; the result, the claim, the status, the id, the revision
    and the history stay as they are. A finding that has a corroboration keeps it."""
    if not isinstance(f, dict) or f.get("corroboration") is not None:
        return None
    corr = _corroboration(corroboration)
    if not corr:
        return None
    out = {"corroboration": corr}
    try:
        body = json.loads(str(f.get("evidence") or ""))
    except ValueError:
        body = None
    if isinstance(body, dict) and "mark_read" not in body:
        text = json.dumps(dict(body, mark_read=corr), sort_keys=True, default=str)
        if len(text) <= min(EVIDENCE_MAX, 3900):   # never cut: cut JSON is no evidence
            out["evidence"] = text
    return out


def candidate(slug: str, *, claim: str, evidence: str, applies_to: dict, source_ref: dict, result: str,
              premises: dict | None, observed_on, confounded: bool, expires_days: int = 90,
              insight_version: int | None = None, corroboration: dict | None = None) -> dict:
    """A measured result, waiting for a person. Always status candidate;
    the id is the same for the same loop and change (sha of slug, loop and
    change), so writing it twice is one candidate. The claim is built from
    the measured numbers by the caller (loops.claim_for); never a score."""
    claim = " ".join(str(claim or "").split())
    evidence = str(evidence or "").strip()
    if not claim or len(claim) > CLAIM_MAX:
        raise FindingError(f"A candidate's claim is one sentence of at most {CLAIM_MAX} characters.")
    if not evidence or len(evidence) > EVIDENCE_MAX:
        raise FindingError(f"A candidate carries its evidence, at most {EVIDENCE_MAX} characters.")
    if result not in RESULTS:
        raise FindingError("Only an improved, unchanged or worse result becomes a candidate; inconclusive does not.")
    ref = dict(source_ref or {})
    loop = str(ref.get("loop_id") or "")
    source = str(ref.get("change_id") or ref.get("mm_measurement_id") or "")
    if not loop and not source:
        raise FindingError("A candidate names the result it came from.")
    first = _date(observed_on, "The observation date")
    try:
        days = max(1, min(int(expires_days), 730))
    except (TypeError, ValueError):
        raise FindingError("Expiry is a number of days.") from None
    expires = (dt.date.fromisoformat(first) + dt.timedelta(days=days)).isoformat()
    corr = _corroboration(corroboration)
    what = "recorded candidate from a measured result"
    if corr:
        what += {"agrees": ", and the goal count read on its timeline mark agrees",
                 "disagrees": ", but the goal count read on its timeline mark points the other way",
                 "neither": ", and the goal count read on its timeline mark neither agrees nor disagrees",
                 "context": ", with the goal count read on its timeline mark beside it as context"}[corr["verdict"]]
    return {
        "id": _sha(f"{slug}|{loop}|{source}")[:20], "slug": slug, "claim": claim, "evidence": evidence,
        "scope": "account", "status": "candidate", "first_recorded": first, "weeks_observed": [iso_week(first)],
        "source": "measured", "history": [{"at": first, "what": what, "by": "system"}],
        "corroboration": corr,
        "retired_on": None, "retired_reason": None, "affects_gates": AFFECTS_GATES,
        "applies_to": _clean_scope(applies_to), "source_ref": {k: str(v)[:64] for k, v in ref.items() if v},
        "premises": {str(k)[:40]: v for k, v in (premises or {}).items() if v not in (None, "")},
        "result": result, "confounded": bool(confounded), "expires_on": expires, "contested_on": None,
        "cited_by": [], "revision": 1, "insight_version": insight_version,
        "accepted_by": None, "accepted_on": None, "declined_on": None,
    }


def _person(actor) -> str:
    actor = str(actor or "").strip()
    if not actor or actor in ("system", "policy", "write_log"):
        raise FindingError("Only a person reviews a candidate.")
    return actor[:160]


def accept(f: dict, actor: str, on_date, reason: str, ack_confounders: bool = False) -> dict:
    """A person takes a candidate as a provisional finding. A result with
    other changes in its windows (confounded) needs them acknowledged."""
    actor = _person(actor)
    if f.get("status") != "candidate":
        raise FindingError("Only a candidate is accepted.")
    if f.get("confounded") and not ack_confounders:
        raise FindingError("Other changes sat in this result's windows; acknowledge them to accept it.")
    day = _date(on_date, "The date")
    reason = " ".join(str(reason or "").split())[:500]
    out = dict(f)
    out.update(status="provisional", accepted_by=actor, accepted_on=day)
    out["history"] = list(out.get("history") or []) + [
        {"at": day, "what": "accepted as provisional" + (f": {reason}" if reason else "")
         + (" (other changes in its windows acknowledged)" if f.get("confounded") else ""), "by": actor}]
    return _bump(out)


def decline(f: dict, actor: str, on_date, reason: str) -> dict:
    """A person declines a candidate. Kept as history; never cited; never
    touches the business context."""
    actor = _person(actor)
    if f.get("status") != "candidate":
        raise FindingError("Only a candidate is declined.")
    reason = " ".join(str(reason or "").split())[:500]
    if not reason:
        raise FindingError("Say why, in a line: the next person reads it.")
    day = _date(on_date, "The date")
    out = dict(f)
    out.update(status="declined", declined_on=day)
    out["history"] = list(out.get("history") or []) + [{"at": day, "what": "declined: " + reason, "by": actor}]
    return _bump(out)


def contest(f: dict, on_date, reason: str, actor: str = "system") -> dict:
    """Rule 6: a later result in the same scope disagrees. The finding
    leaves every prompt at once (contested_on); a confirmed one is also
    downgraded; a person records the retirement with retire()."""
    if f.get("status") not in ("provisional", "confirmed"):
        raise FindingError("Only a reviewed finding is contested.")
    day = _date(on_date, "The date")
    reason = " ".join(str(reason or "").split())[:500] or "a later result disagreed"
    out = dict(f)
    if out.get("status") == "confirmed":
        out = downgrade(out, day, reason, actor)
    out["contested_on"] = day
    out["history"] = list(out.get("history") or []) + [{"at": day, "what": "contested: " + reason, "by": actor}]
    return _bump(out)


def same_applies(a, b) -> bool:
    """Whether two findings are about the same thing (kind and typed scope)."""
    a, b = _clean_scope(a), _clean_scope(b)
    return bool(a) and a == b


def later_result(f: dict, *, result: str, on_date, note: str) -> tuple:
    """A later measured result on the same applies_to. The same verdict is a
    new observation (three separate weeks confirm it, rule 4); another
    verdict contests it. Returns (what, the finding): what is "observed",
    "contested" or "" (nothing to do)."""
    if f.get("status") not in ("provisional", "confirmed") or f.get("contested_on") or result not in RESULTS:
        return "", f
    if not f.get("result"):
        return "", f
    if f.get("result") == result:
        return "observed", observe(f, on_date, note, "system")
    return "contested", contest(f, on_date, note)


def premises_of(held) -> dict:
    """The premises in force now, from the business context document: the
    goal event a person confirmed and the context version.

    Round 132 (WS-C, L21): also the offer a person confirmed ("offer", a
    short fingerprint of the offer fields, see offer_of). A finding names
    only the premises it was measured under, so a finding without an offer
    premise is never held against it."""
    held = held or {}
    value = held.get("context") or {}
    prov = held.get("provenance") or {}
    goal = value.get("goal_event")
    confirmed = goal not in (None, "") and (prov.get("goal_event") or {}).get("by") != "autopilot"
    return {"goal_event": str(goal).strip() if confirmed else "", "context_version": held.get("version"),
            "offer": offer_of(held)}


def _day_of(value):
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def usable(f: dict, *, slug: str, today, premises: dict | None) -> tuple:
    """(bool, why): whether this finding may reach a prompt now."""
    if not isinstance(f, dict):
        return False, "not a finding"
    if slug is not None and str(f.get("slug") or "") != str(slug):
        return False, "another client's finding"
    if f.get("status") not in ("provisional", "confirmed"):
        return False, f"status {f.get('status') or 'unknown'}"
    day = today if isinstance(today, dt.date) else (_day_of(today) or dt.date.today())
    exp = _day_of(f.get("expires_on"))
    if f.get("expires_on") and (exp is None or exp < day):
        return False, "expired"
    if f.get("contested_on"):
        return False, "contested by a later result"
    if premises is not None:
        for k, v in (f.get("premises") or {}).items():
            if v in (None, ""):
                continue
            now_v = premises.get(k)
            if now_v in (None, "") or str(now_v) != str(v):
                return False, f"its premise changed ({k})"
    return True, ""


def _applies(f: dict, applies: dict | None) -> bool:
    """Scoped to this request: a finding about other campaigns (or other ad
    groups) is left out; an account wide finding always passes."""
    if not applies:
        return True
    mine = f.get("applies_to") or {}
    kinds = applies.get("kinds") or ([applies["kind"]] if applies.get("kind") else [])
    if kinds and mine.get("kind") and mine.get("kind") not in kinds:
        return False
    for key in ("ad_group_ids", "campaign_ids"):
        a = {str(x) for x in (mine.get(key) or [])}
        b = {str(x) for x in (applies.get(key) or [])}
        if a and b:
            return bool(a & b)
    return True


def for_prompt(findings: list[dict], limit: int = PROMPT_LIMIT, *, slug=None, today=None, premises=None,
               applies=None) -> list[dict]:
    """What an AI read may see: confirmed first, then provisional marked as
    context only, never retired ones as current truth. Round 132: never a
    candidate, a declined, a contested or an expired finding; with a slug,
    only that client's; with premises, only findings whose premises hold;
    with applies, only findings in that scope (account wide ones always)."""
    live = []
    for f in findings or []:
        ok, _why = usable(f, slug=slug, today=today, premises=premises)
        if ok and _applies(f, applies):
            live.append(f)
    live.sort(key=lambda f: (f.get("status") != "confirmed", f.get("first_recorded") or ""))
    return [{"id": f.get("id"), "claim": str(f.get("claim") or "")[:CLAIM_MAX], "status": f["status"],
             "scope": f.get("scope"), "revision": int(f.get("revision") or 1), "applies_to": f.get("applies_to"),
             "expires_on": f.get("expires_on"),
             "use": ("may be stated plainly" if f["status"] == "confirmed"
                     else "context only, never a reason to act")}
            for f in live[:limit]]


def fingerprint(items: list[dict]) -> str:
    """What changes when the knowledge a recommendation read changes: the
    ids and revisions supplied, in order of id."""
    pairs = sorted(f"{i.get('id')}:{int(i.get('revision') or 1)}" for i in items or [])
    return _sha("|".join(pairs))[:24]


def context_for(db, slug: str, *, tool: str, scope: dict | None, today, premises: dict | None) -> dict:
    """The adapter every recommendation calls (L24): {"items", "fingerprint",
    "state", "tool"}. Items are the usable findings for this client in this
    scope, at most PROMPT_LIMIT. A store that cannot be read gives no items
    and says so (state unavailable); it never invents knowledge."""
    try:
        held = list_findings(db, slug)
        state = "complete"
    except Exception:  # noqa: BLE001 - knowledge is context; the analysis runs without it and says so
        held, state = [], "unavailable"
    items = for_prompt(held, PROMPT_LIMIT, slug=slug, today=today, premises=premises, applies=scope or None)
    return {"items": items, "fingerprint": fingerprint(items) if state == "complete" else "unavailable",
            "state": state, "tool": str(tool or "")[:40]}


def record_citation(db, slug: str, fid: str, *, where: str, rec_id: str, at) -> bool:
    """A recommendation cited this finding: the finding keeps the last
    CITED_KEPT citations. Its revision does not move (a citation is not new
    knowledge). Never raises: a citation that cannot be kept is not a reason
    to lose the recommendation."""
    try:
        f = get(db, slug, fid)
        if not f or str(f.get("slug") or "") != str(slug):
            return False
        cited = list(f.get("cited_by") or [])
        entry = {"where": str(where)[:80], "rec_id": str(rec_id)[:200], "at": str(at)[:32]}
        if entry in cited:
            return True
        cited.append(entry)
        f["cited_by"] = cited[-CITED_KEPT:]
        put(db, slug, f)
        return True
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------------ round 132, WS-C: premises, review, citations

# The fields that say what the business sells and to whom (L21: "change the
# goal or offer and stale knowledge is invalidated"). Only the values a
# person confirmed count; a value the autopilot filled is not an offer
# anybody stated.
OFFER_FIELDS = ("customer", "exclusions", "approved_claims", "conversion_goal", "business_model")
# Where a citation came from, in words for the Brain page.
CITED_WHERE = {"optimization_analysis:search_terms": "a search term analysis",
               "optimization_analysis:keywords": "a keyword analysis",
               "message_review": "a Message Match review",
               "optimization_analysis:message_review": "a Message Match review",
               # Round 542 (review R542-N2): copy drafts cite findings too.
               "optimization_analysis:copy": "an ad copy draft"}


def offer_of(held) -> str:
    """A short fingerprint of the offer a person confirmed in the business
    context, or "" when no offer field is confirmed (then no finding is
    held against it)."""
    held = held or {}
    value = held.get("context") or {}
    prov = held.get("provenance") or {}
    parts = {k: " ".join(str(value.get(k)).split()) for k in OFFER_FIELDS
             if value.get(k) not in (None, "") and (prov.get(k) or {}).get("by") != "autopilot"}
    return _sha(json.dumps(parts, sort_keys=True))[:12] if parts else ""


def moved_premises(f: dict, premises: dict | None) -> list:
    """The premises this finding names that no longer hold (the same test
    usable() applies), in order of name. [] when premises is None: nothing
    is concluded from a context that was not read."""
    if premises is None:
        return []
    out = []
    for k, v in sorted((f.get("premises") or {}).items()):
        if v in (None, ""):
            continue
        now_v = premises.get(k)
        if now_v in (None, "") or str(now_v) != str(v):
            out.append(k)
    return out


def keep(f: dict, actor: str, on_date, reason: str, premises: dict | None = None) -> dict:
    """A person keeps a reviewed finding after its follow up asked (a later
    result contested it, or its premises moved). With premises, the ones it
    names are rebased onto the values in force now (a premise with no value
    now is dropped and the line says so). The contest is lifted. It stays
    provisional or confirmed as it was; the history keeps a dated line."""
    actor = _person(actor)
    if f.get("status") not in ("provisional", "confirmed"):
        raise FindingError("Only a reviewed finding is kept after a review.")
    reason = " ".join(str(reason or "").split())[:500]
    if not reason:
        raise FindingError("Say why it still holds, in a line: the next person reads it.")
    day = _date(on_date, "The date")
    out = dict(f)
    notes = []
    if premises is not None:
        held = dict(out.get("premises") or {})
        for k in moved_premises(out, premises):
            now_v = premises.get(k)
            if now_v in (None, ""):
                held.pop(k, None)
                notes.append(f"{k} dropped (no value now)")
            else:
                held[k] = now_v
                notes.append(f"{k} rebased")
        out["premises"] = held
    was_contested = bool(out.get("contested_on"))
    out["contested_on"] = None
    what = "kept after review: " + reason + (f" ({', '.join(notes)})" if notes else "") + \
        (" (the contest is lifted)" if was_contested else "")
    out["history"] = list(out.get("history") or []) + [{"at": day, "what": what, "by": actor}]
    return _bump(out)


def cited_lines(f: dict, limit: int = 3) -> list:
    """Where recommendations cited this finding, newest first, in words:
    [{"where", "at", "rec_id"}]."""
    out = []
    for c in reversed(list(f.get("cited_by") or [])):
        if not isinstance(c, dict):
            continue
        out.append({"where": CITED_WHERE.get(str(c.get("where") or ""), "a recommendation"),
                    "at": str(c.get("at") or "")[:10], "rec_id": str(c.get("rec_id") or "")[:120]})
        if len(out) >= limit:
            break
    return out


# ------------------------------------------------------------------ storage

def _col(db, slug):
    return db.collection("clients").document(slug).collection("findings")


def list_findings(db, slug: str) -> list[dict]:
    out = []
    for snap in _col(db, slug).stream():
        d = snap.to_dict() or {}
        d.setdefault("id", snap.id)
        out.append(d)
    order = {"confirmed": 0, "provisional": 1, "candidate": 2, "retired": 3, "declined": 4}
    out.sort(key=lambda f: (order.get(f.get("status"), 5), f.get("first_recorded") or ""), reverse=False)
    return out


def get(db, slug: str, fid: str) -> dict | None:
    snap = _col(db, slug).document(fid).get()
    return snap.to_dict() if snap.exists else None


def attach_corroboration(db, slug: str, fid: str, corroboration, source_ref: dict) -> str:
    """Round 835: write corroboration_fields onto the stored finding whose own
    source is source_ref (never a finding another change made), with compare and
    set, so a decision written in between makes this write fail and be tried again;
    only those fields are written. Returns "attached" (written now), "held" (the
    finding already has a corroboration) or "none" (gone, another change's, or
    nothing to cite). A conflict raises."""
    ref = _col(db, slug).document(fid)
    snap = ref.get()
    held = (snap.to_dict() or None) if getattr(snap, "exists", False) else None
    mine = (held or {}).get("source_ref") or {}
    if held is None or any(str(mine.get(k) or "") != str(v or "")[:64] for k, v in source_ref.items()):
        return "none"
    if held.get("corroboration") is not None:
        return "held"
    fields = corroboration_fields(held, corroboration)
    if not fields:
        return "none"
    stamp = getattr(snap, "update_time", None)
    if stamp is not None and hasattr(db, "write_option"):
        ref.update(fields, option=db.write_option(last_update_time=stamp))
    else:
        ref.update(fields)
    return "attached"


def put(db, slug: str, f: dict) -> dict:
    """Write one finding. Deleting is not offered anywhere (rule 5)."""
    _col(db, slug).document(f["id"]).set(f)
    return f
