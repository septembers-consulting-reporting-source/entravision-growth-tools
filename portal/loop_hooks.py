"""The one line a write route adds after a platform write (round 132).

A write happens through its own approval path (the Manage approval, the
budget approval, the Meta Manage approval, a Performance Max publish). After
the platform answered, the route tells the follow up engine what it changed:

  record_change(db, slug, kind=, key=, change=, actor=)

which records the change on the loop (clients/<slug>/loops/<id>), opening it
when none exists. The platform write already happened, so this never raises
into the route: when the store cannot take it, the change is kept in
clients/<slug>/loop_change_outbox/<run id> and the Brain's next pass records
it (replay), keyed by run id so it is never recorded twice.

  origin(value)     the follow up a browser says a write came from, checked
                    (a pointer only; the server derives the scope again)
  from_manage(...)  the Manage approval's hook: the plan's action says which
                    kind of change it was, and a write with no origin opens a
                    manage_change loop keyed by the resources it changed

Nothing here writes to an account, and nothing here resolves a loop.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys

try:
    import loops as LO
except ImportError:  # pragma: no cover - package layout
    from portal import loops as LO

OUTBOX = "loop_change_outbox"
REPLAY_LIMIT = 50
MAX_TRIES = 20
KEY_MAX = 200
NEGATIVE_ACTIONS = ("add-negative", "exclude-campaign-term", "exclude-term")
# How a change is measured when neither the change nor its loop says: the
# workstream's own spec (a sighting's measure, a change's measure) wins.
DEFAULT_SPECS = {
    "negative": {"metric": "cpa", "label": "cost per conversion", "better": "lower", "window_days": 14,
                 "lag_days": 7, "min_volume": 10, "volume": "conversions"},
    "budget": {"metric": "cost_per_goal", "label": "cost per goal", "better": "lower", "window_days": 14,
               "lag_days": 7, "min_volume": 10, "volume": "conversions"},
    "manage": {"metric": "cpa", "label": "cost per conversion", "better": "lower", "window_days": 14,
               "lag_days": 7, "min_volume": 10, "volume": "conversions"},
}
LIST_CAMPAIGNS_MAX = 50


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _col(db, slug):
    return db.collection("clients").document(slug).collection(OUTBOX)


def _outbox_id(kind: str, key: str, change: dict) -> str:
    run_id = str((change or {}).get("run_id") or "")
    if re.fullmatch(r"[A-Za-z0-9_.:~-]{1,120}", run_id):
        return run_id
    names = ((change or {}).get("receipt") or {}).get("resource_names") or []
    return LO.change_id_for(str((change or {}).get("kind") or ""), run_id + "|" + kind + "|" + key, names)


def origin(value) -> dict | None:
    """The follow up a write says it came from: {"kind", "key"} (and the
    finding ids it cites), or None when absent or not valid. Only a pointer:
    the server derives the scope again at apply, and a bad pointer never
    blocks a write (the write_log backstop can still link it)."""
    if value in (None, "", {}, []):
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    kind = str(value.get("kind") or "")
    key = value.get("key")
    if kind not in LO.KINDS or LO.KINDS[kind].get("policy") != "person":
        return None
    if isinstance(key, bool) or not isinstance(key, (str, int)):
        return None
    key = str(key).strip()
    if not key or len(key) > KEY_MAX:
        return None
    out = {"kind": kind, "key": key}
    cites = [str(c) for c in (value.get("cites") or []) if isinstance(c, str) and re.fullmatch(r"[0-9A-Za-z_-]{1,64}", c)]
    if cites:
        out["cites"] = cites[:20]
    return out


def readable_key(key: str) -> str:
    """A loop key as a person reads it (round 134, seen live): a search term
    or keyword keyed "<ad group id>:<text>" shows the text, never the id."""
    text = str(key or "")
    m = re.fullmatch(r"\d{3,}:(.+)", text, flags=re.S)
    return f"\u201c{m.group(1)}\u201d" if m else text


def _minimal(kind: str, key: str, change: dict) -> dict:
    label = LO.KINDS.get(kind, {}).get("label") or kind
    return {"kind": kind, "key": key, "read": "change", "title": f"{label}: {readable_key(key)}"[:200],
            "sentence": "Opened by a change applied through its approval path; followed until the account shows it "
                        "and its result is read.",
            "lines": [], "facts": {}, "premise": {}, "scope": dict((change or {}).get("scope") or {})}


def _record(db, slug, kind, key, change, actor, sighting, now):
    if kind not in LO.KINDS:
        raise LO.LoopError(f"Unknown follow up kind {kind}.")
    key = str(key)
    lid = LO.loop_id(slug, kind, key)

    def fn(h):
        ch = dict(change)
        default = ch.pop("measure_default", None)
        if h is None:
            s = dict(sighting or {}) or _minimal(kind, key, ch)
            s.update(kind=kind, key=key)
            s.setdefault("read", "change")
            s.setdefault("scope", dict(ch.get("scope") or {}))
            h = LO.sight(None, slug, s, now)
        if LO.has_change(h, ch):
            return None
        if "measure" not in ch and not h.get("measure_spec") and default:
            ch["measure"] = default
        return LO.record_change(h, ch, now, by=actor)
    return LO.mutate(db, slug, lid, fn)


# Round 774 (audit portal30-4): a kept change is trimmed field by field,
# never cut whole. Cut whole to {"cut", "head"} it had no kind, so the replay
# refused it and a write that reached the platform was never followed (and
# the lost answer checks that read the outbox could not see it). A change or
# sighting under its budget is kept exactly as before. Over it, the large
# fields are shrunk one at a time, largest first; a record keeps its small
# values and its marker keys (a lost answer's "delivery" stays readable); the
# fields that say what the change is (kind, path, run id, receipt, ids,
# times) always stay. The engine caps the receipt names at 50 when it records
# (loops._change), so a capped list records exactly what the whole one would.
# The budgets are counted the way the store counts a document: the stored
# bytes (a number or a flag is 8, text its UTF-8 length plus one, every name
# its length plus one) and the index entries (one per value). Every change
# small enough for the old 20,000 character cut fits them, and the two
# budgets together stay well under the store's limits (one megabyte and
# 40,000 index entries a document).
CHANGE_KEEP_BYTES, CHANGE_KEEP_ENTRIES = 400_000, 15_000
SIGHTING_KEEP_BYTES, SIGHTING_KEEP_ENTRIES = 200_000, 8_000
NAMES_KEPT = 50            # what the engine records
NAMES_KEPT_FIRST = 1000    # what the outbox keeps first, for the lost answer checks
RECEIPT_KEYS = ("approval_id", "resource_names", "platform_answer")
MARKER_KEYS = ("delivery", "person_check", "id", "fields", "plan_digest", "status", "run_id", "kind",
               "negative", "match")
_CHANGE_FIELDS = ("id", "kind", "path", "run_id", "receipt", "applied_at", "applied_day", "by", "measure",
                  "outcome_group", "cites", "measure_default", "scope", "before", "after", "closings",
                  "person_check")
_CHANGE_WHOLE = ("id", "kind", "path", "run_id", "receipt", "applied_at", "applied_day", "by", "measure",
                 "outcome_group", "cites", "measure_default")
_SIGHTING_FIELDS = ("kind", "key", "read", "scope", "measure", "cites", "premise", "title", "sentence",
                    "severity", "recommend", "links", "facts", "lines")
_SIGHTING_WHOLE = ("kind", "key", "read", "scope", "measure", "cites", "premise", "title", "sentence",
                   "severity", "recommend", "links")
_IDENTITY = ("kind", "key", "path", "run_id", "id", "receipt")


def _cost(value, depth: int = 0) -> tuple:
    """(stored bytes, index entries) of a JSON value, counted the way the
    store counts a document, on the safe side."""
    if depth > 40:
        return (10 ** 9, 10 ** 9)
    if isinstance(value, dict):
        size, entries = 1, 1
        for k, v in value.items():
            b, e = _cost(v, depth + 1)
            size, entries = size + len(str(k).encode("utf-8", "replace")) + 1 + b, entries + e
        return (size, entries)
    if isinstance(value, (list, tuple)):
        size, entries = 1, 1
        for v in value:
            b, e = _cost(v, depth + 1)
            size, entries = size + b, entries + e
        return (size, entries)
    if isinstance(value, str):
        return (len(value.encode("utf-8", "replace")) + 1, 1)
    return (8, 1)


def _fits(value, limit: tuple) -> bool:
    b, e = _cost(value)
    return b <= limit[0] and e <= limit[1]


def _weight(value) -> int:
    b, e = _cost(value)
    return b + 8 * e


def _plain(value):
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _shrink(value, budget: int = 4000):
    """A large value made small: a record keeps its small values (and its
    marker keys first) and has its large ones cut on their own; when it is
    still too large it keeps only its small marker values and says it was
    cut. Anything else is cut as before."""
    value = _plain(value)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            out[k] = v if _cost(v)[0] <= 300 else LO._small(v, 1000)
        if _cost(out)[0] <= budget:
            return out
        small = {k: v for k, v in value.items() if k in MARKER_KEYS and _cost(v)[0] <= 300}
        rest = {k: v for k, v in value.items() if k not in small}
        head = json.dumps(rest, sort_keys=True, default=str)[:min(1000, budget // 2)]
        return dict(small, cut=True, head=head)
    return LO._small(value, budget)


def _fit(out: dict, limit: tuple, keep: tuple, known: tuple) -> dict:
    """Shrink the largest fields not in `keep` until `out` fits; then drop
    the fields the engine never reads; then shrink what is left, never the
    fields that say what it is."""
    for k in sorted((k for k in out if k not in keep), key=lambda k: -_weight(out[k])):
        if _fits(out, limit):
            return out
        out[k] = _shrink(out[k])
    if not _fits(out, limit):
        for k in [k for k in out if k not in known]:
            out.pop(k)
    for k in sorted(out, key=lambda k: -_weight(out[k])):
        if _fits(out, limit):
            break
        if k not in _IDENTITY:
            out[k] = _shrink(out[k], 2000)
    return out


def _fit_change(change, limit: tuple = (CHANGE_KEEP_BYTES, CHANGE_KEEP_ENTRIES)):
    """The change as the outbox keeps it: exactly as before when it fits;
    otherwise trimmed field by field (see above). Never cut whole."""
    if not isinstance(change, dict):
        return LO._small(change, 2000)
    whole = _plain(change)
    if _fits(whole, limit):
        return whole
    out = dict(whole)
    for k in ("id", "kind", "path", "run_id", "applied_at", "applied_day", "by", "outcome_group"):
        if out.get(k) is not None:
            out[k] = (out[k] if isinstance(out[k], str) else json.dumps(out[k], default=str))[:300]
    held = out.get("receipt") if isinstance(out.get("receipt"), dict) else {}
    names = [str(n)[:300] for n in (held.get("resource_names") or []) if n] \
        if isinstance(held.get("resource_names"), list) else []
    receipt = {"approval_id": str(held.get("approval_id") or "")[:300], "resource_names": names[:NAMES_KEPT_FIRST]}
    if held.get("platform_answer") is not None:
        receipt["platform_answer"] = LO._small(held.get("platform_answer"), 1000)
    for k in [k for k in held if k not in RECEIPT_KEYS][:10]:
        receipt[k] = held[k] if _cost(held[k])[0] <= 300 else LO._small(held[k], 300)
    out["receipt"] = receipt
    if isinstance(out.get("cites"), list):
        out["cites"] = [str(x)[:64] for x in out["cites"] if x][:20]
    if not _fits(out, limit):
        _fit(out, limit, _CHANGE_WHOLE, _CHANGE_FIELDS)
    if not _fits(out, limit):
        receipt["resource_names"] = names[:NAMES_KEPT]
        receipt = {k: receipt[k] for k in receipt if k in RECEIPT_KEYS}
        out["receipt"] = receipt
        _fit(out, limit, _IDENTITY, _CHANGE_FIELDS)
    return _plain(out)


def _fit_sighting(sighting, limit: tuple = (SIGHTING_KEEP_BYTES, SIGHTING_KEEP_ENTRIES)):
    """The sighting as the outbox keeps it: exactly as before when it fits;
    otherwise its lines trimmed as the engine trims them (12, each up to 300
    characters), its premise kept whole before its facts are cut (the engine
    fingerprints the premise, which defaults to the facts), then any other
    large field shrunk on its own."""
    if sighting is None:
        return None
    if not isinstance(sighting, dict):
        return LO._small(sighting, 8000)
    whole = _plain(sighting)
    if _fits(whole, limit):
        return whole
    out = dict(whole)
    if "premise" not in out and "facts" in out:
        out["premise"] = out.get("facts")
    if isinstance(out.get("lines"), list):
        out["lines"] = [str(x)[:300] for x in out["lines"]][:12]
    if not _fits(out, limit):
        _fit(out, limit, _SIGHTING_WHOLE, _SIGHTING_FIELDS)
    return _plain(out)


def _keep(db, slug, kind, key, change, actor, sighting, now, why, state="waiting") -> bool:
    """The change the store did not take, kept to be recorded again. When
    even that fails, it goes to the service's log, the last place it can be
    found. Returns whether the outbox holds it. Never raises."""
    body = {"kind": str(kind)[:40], "key": str(key)[:KEY_MAX * 4], "change": _fit_change(change),
            "actor": str(actor or "")[:160], "sighting": _fit_sighting(sighting), "why": str(why)[:500],
            "tries": 1, "state": state, "kept_at": LO._iso(now)}
    try:
        _col(db, slug).document(_outbox_id(kind, str(key), change)).set(body)
        return True
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"loop_change_unkept": dict(body, change=str(body["change"])[:2000]), "slug": slug,
                          "store": type(exc).__name__}, default=str), file=sys.stderr)
        return False


def record_change(db, slug: str, *, kind: str, key: str, change: dict, actor: str, sighting: dict | None = None,
                  now: dt.datetime | None = None, outcome: dict | None = None) -> dict | None:
    """Record a change an approval path applied, on the loop (kind, key),
    opening it from `sighting` (or a minimal one) when none exists. Returns
    the loop as written, or None when it was kept in the outbox instead (the
    store failed: replayed on the next pass) or refused (a change the engine
    cannot take, such as one whose scope conflicts with the loop's: kept,
    never replayed, for a person to read). Never raises.

    Round 147 (Codex's round 142c review C02): a caller that must know which
    of those happened passes `outcome`, a dict this fills with "state":
    "saved" (the loop holds the change), "kept" (in the outbox, replayed on
    the next pass), "refused" (kept for a person, never replayed) or "lost"
    (the store and the outbox both failed: only the service's log has it)."""
    now = now or _now()
    change = dict(change or {})
    change.setdefault("applied_at", LO._iso(now))
    out = outcome if isinstance(outcome, dict) else {}
    try:
        rec = _record(db, slug, kind, key, change, actor, sighting, now)
        out["state"] = "saved"
        return rec
    except LO.LoopError as exc:
        kept = _keep(db, slug, kind, key, change, actor, sighting, now, str(exc), state="refused")
        out["state"] = "refused" if kept else "lost"
    except Exception as exc:  # noqa: BLE001 - the platform write already happened
        kept = _keep(db, slug, kind, key, change, actor, sighting, now, f"{type(exc).__name__}: {str(exc)[:300]}")
        out["state"] = "kept" if kept else "lost"
    return None


def replay(db, slug: str, *, now: dt.datetime | None = None, limit: int = REPLAY_LIMIT) -> dict:
    """Record the kept changes again, oldest first. A change the loop takes
    (or already has, by its run id) leaves the outbox; one that fails again
    keeps its reason and its count, and after MAX_TRIES it is left as stuck,
    still kept. A refused one is never replayed. Returns {sent, waiting,
    stuck, refused}. Never raises."""
    out = {"sent": 0, "waiting": 0, "stuck": 0, "refused": 0}
    now = now or _now()
    try:
        held = [(s.id, s.to_dict() or {}) for s in _col(db, slug).stream()]
    except Exception as exc:  # noqa: BLE001
        return dict(out, error=type(exc).__name__)
    held.sort(key=lambda x: str(x[1].get("kept_at") or ""))
    for rid, doc in held:
        state = doc.get("state")
        if state in ("refused", "stuck"):
            out[state] += 1
            continue
        if state == "answered":
            # Round 149 corrections: a lost change a person settled by
            # checking the account (lost_answers.answer); kept as history.
            continue
        if out["sent"] + out["waiting"] >= limit:
            out["waiting"] += 1
            continue
        ref = _col(db, slug).document(rid)
        try:
            _record(db, slug, doc.get("kind"), doc.get("key"), dict(doc.get("change") or {}), doc.get("actor") or "",
                    doc.get("sighting"), now)
        except LO.LoopError as exc:
            try:
                ref.set(dict(doc, state="refused", why=str(exc)[:500]))
            except Exception:  # noqa: BLE001 - read again next pass
                pass
            out["refused"] += 1
            continue
        except Exception as exc:  # noqa: BLE001
            tries = int(doc.get("tries") or 1) + 1
            stuck = tries >= MAX_TRIES
            try:
                ref.set(dict(doc, tries=tries, state="stuck" if stuck else "waiting",
                             why=f"{type(exc).__name__}: {str(exc)[:300]}"))
            except Exception:  # noqa: BLE001
                pass
            out["stuck" if stuck else "waiting"] += 1
            continue
        out["sent"] += 1
        try:
            ref.delete()
        except Exception:  # noqa: BLE001 - recorded again next pass, and never doubled
            pass
    return out


# ------------------------------------------------------------------ the Manage approval

_CAMPAIGN = re.compile(r"(?:campaigns|campaignCriteria|campaignSharedSets|campaignAssets)/(\d+)")
_GROUP = re.compile(r"(?:adGroups|adGroupCriteria|adGroupAds|adGroupAssets)/(\d+)")


def _db():
    try:
        import studio_host as sh
    except ImportError:  # pragma: no cover - package layout
        from portal import studio_host as sh
    return sh._db()


def _search():
    try:
        import studio_host as sh
    except ImportError:  # pragma: no cover - package layout
        from portal import studio_host as sh
    return sh._gads_search


def manage_scope(plan: dict, names: list, customer: str, tz: str, *, client=None, search=None) -> dict:
    """The scope of a Manage change, derived on the server from the approved
    plan and the resources Google returned. A negative added to a shared
    list is scoped to the campaigns the list is attached to at apply (read
    here, after the write; more than LIST_CAMPAIGNS_MAX, or a failed read,
    is said on the scope and measured by nobody)."""
    plan = plan or {}
    action = str(plan.get("action") or "")
    camps, groups = set(), set()
    for n in names or []:
        camps.update(_CAMPAIGN.findall(str(n)))
        groups.update(_GROUP.findall(str(n)))
    if re.fullmatch(r"\d+", str(plan.get("campaignId") or "")):
        camps.add(str(plan["campaignId"]))
    if re.fullmatch(r"\d+", str(plan.get("adGroupId") or "")):
        groups.add(str(plan["adGroupId"]))
    if action == "set-status" and re.fullmatch(r"\d+", str(plan.get("id") or "")):
        if plan.get("entity") == "campaigns":
            camps.add(str(plan["id"]))
        elif plan.get("entity") == "adgroups":
            groups.add(str(plan["id"]))
    if action in ("link-asset", "unlink-asset") and re.fullmatch(r"\d+", str(plan.get("id") or "")):
        (camps if plan.get("level") == "campaign" else groups if plan.get("level") == "adgroup" else set()).add(
            str(plan["id"]))
    scope = {"platform": "google", "account": re.sub(r"\D", "", str(customer or "")), "timezone": str(tz or ""),
             "action": action}
    if action == "set-budget" and plan.get("resource"):
        scope["resource"] = str(plan["resource"])[:200]
    if re.fullmatch(r"\d+", str(plan.get("listId") or "")):
        scope["list_id"] = str(plan["listId"])
        if action == "add-negative" and search and client is not None:
            try:
                rows = search(client, "SELECT campaign.id FROM campaign_shared_set WHERE shared_set.id = "
                                      f"{scope['list_id']} AND campaign_shared_set.status != 'REMOVED'",
                              timeout=(4, 20))
                attached = sorted({str((r.get("campaign") or {}).get("id") or "") for r in rows or []} - {""})
                if len(attached) > LIST_CAMPAIGNS_MAX:
                    scope["scope_note"] = (f"The list is attached to {len(attached)} campaigns, more than "
                                           f"{LIST_CAMPAIGNS_MAX}; the change is not measured.")
                else:
                    camps.update(attached)
                    scope["attached_at_apply"] = attached
            except Exception as exc:  # noqa: BLE001 - said on the scope, never guessed
                scope["scope_note"] = f"The campaigns the list is attached to could not be read at apply " \
                                      f"({type(exc).__name__})."
    if camps:
        scope["campaign_ids"] = sorted(camps)
    if groups:
        scope["ad_group_ids"] = sorted(groups)
    if plan.get("text") and plan.get("matchType"):
        scope["keyword"] = {"text": str(plan["text"])[:80], "match": str(plan["matchType"])[:10]}
    return scope


def _key_for(names: list, run_id: str) -> str:
    key = ",".join(sorted(str(n) for n in names or [])) or run_id
    return key if len(key) <= KEY_MAX else "sha:" + hashlib.sha256(key.encode()).hexdigest()[:32]


def from_manage(host, slug: str, actor: str, held: dict, result: dict, approval_id: str, *, db=None,
                now: dt.datetime | None = None, outcome: dict | None = None, lost: bool = False,
                person: str = "") -> dict | None:
    """The Manage approval's hook, after its status is APPLIED. add-negative,
    exclude-campaign-term and exclude-term are negative changes; set-budget
    is a budget change; any other supported action is a manage change. A
    write with an origin is recorded on that follow up; one without opens a
    manage_change loop keyed by the sorted resource names. The run id is
    "ap_" + the approval document id's first 20 characters, the same run id
    its write_log rows carry. `outcome` as record_change fills it; a failure
    before the record is "lost". Never raises.

    Round 149: `lost` when Google's answer to the real send was lost and the
    immediate read did not settle it. The change carries delivery unknown
    (lost_answers.mark), the resources the plan targets as its receipt (so
    read_manage can read them), and its plan digest (the resend block);
    the Brain's readback settles it and write_log closes then."""
    try:
        now = now or _now()
        held = held or {}
        plan = held.get("plan") or {}
        action = str(plan.get("action") or "")
        ckind = "negative" if action in NEGATIVE_ACTIONS else "budget" if action == "set-budget" else "manage"
        names = [str(n) for n in ((result or {}).get("resourceNames") or []) if n]
        run_id = "ap_" + str(approval_id or "")[:20]
        try:
            client = host._client_row(slug) or {}
        except Exception:  # noqa: BLE001 - a scope without its timezone says so (UTC)
            client = {}
        try:
            search = _search()
        except Exception:  # noqa: BLE001
            search = None
        scope = manage_scope(plan, names, held.get("customer") or "", client.get("tz") or "", client=client,
                             search=search)
        where = origin(held.get("origin"))
        batch = held.get("negative_batch") if isinstance(held.get("negative_batch"), dict) else None
        group = ""
        if batch and ckind == "negative":
            ids = sorted(str(x) for x in (scope.get("ad_group_ids") or scope.get("campaign_ids") or []))
            level = "ad_group" if scope.get("ad_group_ids") else "campaign"
            group = hashlib.sha256(f"{batch.get('batch')}|{level}|{','.join(ids)}".encode()).hexdigest()[:24]
        change = {"kind": ckind, "path": "manage_approval", "run_id": run_id, "outcome_group": group,
                  "receipt": {"approval_id": str(approval_id or "")[:64], "resource_names": names,
                              "platform_answer": str((result or {}).get("status") or "")[:40]},
                  "applied_at": LO._iso(now), "by": actor, "scope": scope,
                  "before": dict(held.get("before") or {}),
                  "after": {"plan": LO._small(plan, 3000), "operations": len(held.get("operations") or [])},
                  "cites": list((where or {}).get("cites") or []), "measure_default": DEFAULT_SPECS.get(ckind)}
        if lost:
            try:
                import lost_answers as LA
            except ImportError:  # pragma: no cover
                from portal import lost_answers as LA
            change["after"]["plan_digest"] = LA.plan_digest(plan)
            LA.mark(change, action="manage_campaign", customer_id=str(held.get("customer") or ""), person=person)
        measurable = bool(scope.get("campaign_ids") or scope.get("ad_group_ids") or scope.get("resource")) \
            and not scope.get("scope_note")
        if not measurable:
            # Nothing in the account to measure (a new list, an asset created
            # but not linked, a list on more than 50 campaigns): read back,
            # never measured, whatever spec the loop carries.
            change["measure_default"] = None
            change["measure"] = None
        if where:
            kind, key, sighting = where["kind"], where["key"], None
        else:
            kind, key = "manage_change", _key_for(names, run_id)
            title = {"negative": "A negative keyword applied through Manage",
                     "budget": "A budget applied through Manage"}.get(ckind, "A change applied through Manage")
            sighting = {"kind": kind, "key": key, "read": "change", "severity": "low", "title": title,
                        "sentence": f"{title} ({action.replace('-', ' ')}), followed until the account shows it and "
                                    "its result is measured.",
                        "lines": [f"Resources: {', '.join(names[:3])}" + (" and more" if len(names) > 3 else "")]
                        if names else [],
                        "facts": {"action": action, "resources": names[:10]}, "premise": {"action": action},
                        "scope": scope, "measure": DEFAULT_SPECS.get(ckind) if measurable else None}
        return record_change(db if db is not None else _db(), slug, kind=kind, key=key, change=change, actor=actor,
                             sighting=sighting, now=now, outcome=outcome)
    except Exception as exc:  # noqa: BLE001 - never into the route
        if isinstance(outcome, dict):
            outcome["state"] = "lost"
        print(json.dumps({"loop_hook_failed": type(exc).__name__, "slug": slug, "why": str(exc)[:300]}),
              file=sys.stderr)
        return None
