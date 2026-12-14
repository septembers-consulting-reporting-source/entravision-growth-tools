"""Where an account audit is kept, and the run that makes one (round 139).

  clients/<slug>/ads_audit/<platform>           the latest run: every check's
                                                result, the two scores, the
                                                pages' views, what changed
                                                since the run before, and the
                                                score history (last 90 runs)
  clients/<slug>/ads_audit/<platform>~lock      one run at a time
  clients/<slug>/ads_audit_settings/<platform>  muted checks (who, when, why)
                                                and a person's thresholds,
                                                conversion delay and protected
                                                words (round 142)
  clients/<slug>/ads_audit/<platform>~delay     round 142: the learned
                                                conversion delay (delay_learning)
  clients/<slug>/ads_audit/<platform>~terms     round 142: every paid search
  clients/<slug>/ads_audit/<platform>~terms~<n> term's decision record over the
                                                mature window (search_policy),
                                                in shards

A run reads the account (ads_reads), evaluates the catalog (ads_audit) and
keeps the result. A run whose campaign read fails keeps the last good run on
screen, dated, and records the failed attempt beside it: an unread account
is never shown as a clean one. The Brain's scheduled pass runs it once a day
(autopilot.live_pass); a person can run it now from the Audit page. Neither
writes anything to an ad account.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import re
import uuid

try:
    import ads_audit as AA
    import ads_insights as AI
    import ads_reads as AR
    import atomic_store as AS
    import delay_learning as DL
    import search_policy as SP
except ImportError:  # pragma: no cover - package layout
    from portal import (ads_audit as AA, ads_insights as AI, ads_reads as AR, atomic_store as AS,
                        delay_learning as DL, search_policy as SP)
try:
    import read_together as _read_together
except ImportError:  # pragma: no cover - package layout
    from portal import read_together as _read_together

COLLECTION = "ads_audit"
SETTINGS = "ads_audit_settings"
HISTORY_KEPT = 90
LOCK_MINUTES = 10
MAX_BYTES = 800_000
REASON_MAX = 300
TERMS_PER_SHARD = 1500
TERM_SHARDS = 6


class Busy(RuntimeError):
    """Another run holds this account's lock."""


def _col(db, slug):
    return db.collection("clients").document(slug).collection(COLLECTION)


def _read(ref):
    snap = ref.get()
    return (snap.to_dict() or None) if getattr(snap, "exists", False) else None


def load(db, slug: str, platform: str = "gads") -> dict | None:
    return _read(_col(db, slug).document(platform))


def load_settings(db, slug: str, platform: str = "gads") -> dict:
    return _read(db.collection("clients").document(slug).collection(SETTINGS).document(platform)) or {}


def save_settings(db, slug: str, platform: str, *, check_id: str, action: str, actor: str, now: dt.datetime,
                  reason: str = "", params: dict | None = None) -> dict:
    """mute, unmute or thresholds for one check. A mute needs a reason; a
    threshold outside its range is refused, never clamped silently."""
    if platform == "meta":
        # Round 357 (Meta 4d): Meta's own checks, and only mute, unmute and
        # thresholds (no conversion delay or protected words on Meta).
        try:
            import meta_audit as MA
        except ImportError:  # repo layout
            from portal import meta_audit as MA
        check = {c["id"]: c for c in MA.META_CATALOG}.get(check_id)
        if check is not None and action not in ("mute", "unmute", "params"):
            raise ValueError("Unknown change.")
    else:
        check = AA.BY_ID.get(check_id)
    if check is None:
        raise ValueError("That check does not exist.")
    ref = db.collection("clients").document(slug).collection(SETTINGS).document(platform)

    def update(held):
        held = held or {}
        doc = copy.deepcopy(held)
        doc.setdefault("muted", {})
        doc.setdefault("params", {})
        at = now.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
        if action == "mute":
            why = " ".join(str(reason or "").split())[:REASON_MAX]
            if not why:
                raise ValueError("Say why this check is muted; the next person to read the audit needs it.")
            doc["muted"][check_id] = {"by": actor, "at": at, "why": why}
        elif action == "unmute":
            doc["muted"].pop(check_id, None)
        elif action == "delay":
            # Round 142: the conversion delay a person sets. It wins over the
            # learned one; empty clears it.
            raw = str((params or {}).get("days") if params else "").strip()
            if raw in ("", "None"):
                doc.pop("delay", None)
            else:
                try:
                    days = float(raw)
                except ValueError:
                    raise ValueError("Conversion delay: enter a number of days.") from None
                if not 0 <= days <= SP.MAX_DELAY or days != int(days):
                    raise ValueError(f"Conversion delay: whole days between 0 and {SP.MAX_DELAY}.")
                why = " ".join(str(reason or "").split())[:REASON_MAX]
                doc["delay"] = {"days": int(days), "by": actor, "at": at, "why": why}
        elif action == "protected":
            doc["protected_words"] = SP.words((params or {}).get("words") or "")
            doc["protected_by"] = {"by": actor, "at": at}
        elif action == "params":
            clean = {}
            for name, spec in check["params"].items():
                raw = (params or {}).get(name)
                if raw in (None, ""):
                    continue
                try:
                    v = float(raw)
                except (TypeError, ValueError):
                    raise ValueError(f"{spec['label']}: enter a number.") from None
                if not spec["min"] <= v <= spec["max"]:
                    raise ValueError(f"{spec['label']}: between {spec['min']:g} and {spec['max']:g}.")
                clean[name] = v
            if check_id == "K02":
                review = clean.get("mult", (doc["params"].get("K02") or {}).get("mult", check["params"]["mult"]["default"]))
                watch = clean.get("watch", (doc["params"].get("K02") or {}).get("watch", check["params"]["watch"]["default"]))
                if watch > review:
                    raise ValueError("Watch from: at most the review multiple.")
            if clean:
                doc["params"][check_id] = clean
            else:
                doc["params"].pop(check_id, None)
        else:
            raise ValueError("Unknown change.")
        doc["version"] = int(held.get("version") or 0) + 1
        doc["updated_at"], doc["updated_by"] = at, actor
        return doc, doc

    # Reapply only this user's edit to the latest document after a conflict.
    # Unconditional replacement loses independent mutes and threshold edits.
    return AS.change(ref, update)


# ------------------------------------------------------------------ views

def _compact_boost(b: dict) -> dict:
    out = {k: b.get(k) for k in ("state", "start", "end", "days", "current", "base", "goal", "won", "sentence", "why",
                                 "suggested")}
    out["steps"] = [{k: s.get(k) for k in ("budget", "extra_daily", "extra_cost_30", "extra_conv_30", "extra_clicks_30",
                                           "extra_impr_30", "marginal", "step_marginal", "within", "per_won")}
                    for s in b.get("steps") or []][:12]
    out["recommended"] = b.get("recommended")
    return out


def views(snapshot: dict, run: dict, profile: dict | None = None, won: dict | None = None) -> dict:
    """What the pages draw, kept with the run so a page never reads the
    account to render: campaigns with their lever and budget simulation,
    the account's reach, quality score, and the audit's own facts."""
    camps = snapshot.get("campaigns") or {}
    sims = snapshot.get("simulations") or {}
    prof = profile or {}
    out_c = []
    for c in sorted(camps.values(), key=lambda c: -(c.get("cost") or 0)):
        goal = AI.goal_for(c, prof.get("target_cpa"), run.get("account_cpa"))
        row = {k: c.get(k) for k in ("id", "name", "channel", "bidding", "budget_daily", "budget_shared", "cost",
                                     "conversions", "value", "clicks", "impressions", "all_conversions", "is_share",
                                     "lost_budget", "lost_rank", "top_is", "abs_top_is", "top_pct", "abs_top_pct",
                                     "target_cpa", "target_roas", "primary_status", "reasons")}
        row["bidding_label"] = AI.bidding_label(c)
        row["cpa"] = AI.cpa(c)
        row["goal"] = goal
        row["lever"] = AI.lever(c)
        row["missed"] = AI.missed(c)
        row["won"] = (won or {}).get(c.get("id"))
        row["boost"] = _compact_boost(AI.boost(c, sims.get(c.get("id")), goal, won=row["won"],
                                               currency=str(run.get("currency") or "")))
        out_c.append(row)
    q = AI.quality(snapshot.get("keywords"), snapshot.get("qs_history"), snapshot.get("ad_groups"))
    names = {c["id"]: c["name"] for c in out_c}
    for r in q.get("campaigns") or []:
        r["campaign"] = names.get(r.get("campaign_id"), r.get("campaign_id"))
    return {"campaigns": out_c, "reach": AI.reach(list(camps.values())), "quality": q,
            "simulations": {"read": snapshot.get("simulations") is not None, "campaigns": len(sims)},
            "ga4_links": ga4_links(snapshot)}


GA4_LINKS_KEPT = 200
GA4_PROPERTIES_KEPT = 20


def ga4_links(snapshot: dict) -> dict:
    """Round 253 (GA4 Key events page, slice 2): what the GA4 Key events page
    reads from this run, so the page never reads Google to render. `read`:
    whether the conversion actions were read at all. `imports`: each action
    imported from GA4 (its property, key event, and whether it is primary).
    `counting`: {property: {event: counting method}} as GA4 said it this run
    (ga4_counting reads every key event of each property an action imports
    from); a property it could not read is absent, never a guess."""
    acts = snapshot.get("actions")
    imports = []
    for a in acts or []:
        if not isinstance(a, dict) or not str(a.get("type") or "").startswith("GOOGLE_ANALYTICS_4"):
            continue
        event = str(a.get("ga4_event") or "")[:120]
        if event:
            imports.append({"property": re.sub(r"[^0-9]", "", str(a.get("ga4_property") or "")), "event": event,
                            "primary": bool(a.get("primary")), "name": str(a.get("name") or "")[:120]})
    counting, capped = {}, len(imports) > GA4_LINKS_KEPT
    for prop, events in sorted((snapshot.get("ga4_counting") or {}).items()):
        if not isinstance(events, dict):
            continue
        if len(counting) >= GA4_PROPERTIES_KEPT or len(events) > GA4_LINKS_KEPT:
            capped = True
        if len(counting) < GA4_PROPERTIES_KEPT:
            counting[re.sub(r"[^0-9]", "", str(prop))] = {
                str(e)[:120]: str(m or "") for e, m in list(events.items())[:GA4_LINKS_KEPT]}
    # Review R253-2: a cut list never reads as "not imported" or "not a key
    # event"; the page says "Not read yet" for anything a cut could hide.
    return {"read": isinstance(acts, list), "imports": imports[:GA4_LINKS_KEPT], "counting": counting,
            "capped": capped}


# ------------------------------------------------------------------ the run

def _summary(doc: dict) -> dict:
    sc = doc.get("scores") or {}
    return {"at": doc.get("checked_at"), "check": (sc.get("check") or {}).get("pct"),
            "money": (sc.get("money") or {}).get("pct"), "spend": doc.get("spend"),
            "critical": (doc.get("counts") or {}).get("critical", 0), "error": (doc.get("counts") or {}).get("error", 0),
            "recommendation": (doc.get("counts") or {}).get("recommendation", 0), "state": doc.get("state")}


def _fit(doc: dict) -> dict:
    """Under Firestore's document limit: long entity lists are cut first
    (their totals stay), then the quality ad group list."""
    for keep in (AA.ENTITIES_KEPT, 12, 6, 3):
        for r in doc.get("results") or []:
            if len(r.get("entities") or []) > keep:
                r["entities"] = r["entities"][:keep]
                r["truncated"] = True
        if len(json.dumps(doc, default=str)) <= MAX_BYTES:
            return doc
    q = ((doc.get("views") or {}).get("quality") or {})
    q["ad_groups"] = (q.get("ad_groups") or [])[:8]
    # Review R253-4: the Key events page's links go before the run would not
    # fit; the page then says "Not read yet", never a guess.
    if len(json.dumps(doc, default=str)) > MAX_BYTES and isinstance(doc.get("views"), dict) \
            and "ga4_links" in doc["views"]:
        doc["views"]["ga4_links"] = {"read": False, "imports": [], "counting": {}, "capped": True}
    return doc


def _when(value) -> dt.datetime | None:
    """A lock's start as an aware time, or None when it cannot be read."""
    if isinstance(value, dt.datetime):
        t = value
    else:
        try:
            t = dt.datetime.fromisoformat(str(value))
        except ValueError:
            return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _lock(db, slug, platform, now, actor):
    """Take the account's lock; returns (ref, owner) for _release.

    Round 140 (Codex's R139-C03). The first lock is an atomic create. A lock
    that exists is taken over only when it was released or is older than
    LOCK_MINUTES, and only by an update conditioned on the version just read,
    so of two workers reading the same released lock exactly one wins. Every
    acquisition carries its own owner token and only that owner releases it.
    The version check goes through atomic_store, which never imports the
    Google client at load and has the test stores' fallback (rounds 116, 117,
    127). A lock whose start cannot be read is judged by the store's own
    write time; with neither, it stays held: two runs are worse than a wait."""
    ref = _col(db, slug).document(platform + "~lock")
    owner = uuid.uuid4().hex
    body = {"at": now.isoformat(), "by": actor, "released": False, "owner": owner}
    try:
        ref.create(body)
        return ref, owner
    except Exception as exc:  # noqa: BLE001
        if not AS.conflict(exc):
            raise
    snap = ref.get()
    if not getattr(snap, "exists", False):
        raise Busy("The audit lock changed while it was being taken. Run it again.")
    held = snap.to_dict() or {}
    at = _when(held.get("at")) or _when(getattr(snap, "update_time", None))
    if not held.get("released") and (at is None or now - at < dt.timedelta(minutes=LOCK_MINUTES)):
        raise Busy(f"An audit of this account started at {held.get('at')} by {held.get('by')} is still running.")
    try:
        AS.write(ref, snap, body)
    except Exception as exc:  # noqa: BLE001
        if AS.conflict(exc) or type(exc).__name__ == "NotFound":
            raise Busy("Another audit of this account took the lock first and is still running.") from exc
        raise
    return ref, owner


def _release(lock) -> None:
    """Release only the acquisition this run made: a run that outlived its
    lock never frees the one that took over from it."""
    ref, owner = lock
    snap = ref.get()
    held = snap.to_dict() if getattr(snap, "exists", False) else None
    if held and held.get("owner") == owner and not held.get("released"):
        AS.write(ref, snap, {"released": True})


# ------------------------------------------------------------------ round 142: delay and terms

def _delay_to_store(rec: dict | None) -> dict | None:
    """Round 142c: Firestore refuses an array directly inside an array, and
    delay_learning keeps each day as [age, value] pairs. Every save of the
    learned delay failed on the live portal for that reason. Stored, each
    pair is a map {"a": age, "v": value}; the module's own shape is
    unchanged."""
    if not rec:
        return rec
    out = dict(rec)
    acts = {}
    for aid, slot in (rec.get("actions") or {}).items():
        slot = dict(slot or {})
        slot["days"] = {d: [{"a": p[0], "v": p[1]} if isinstance(p, (list, tuple)) else p for p in (seen or [])]
                        for d, seen in (slot.get("days") or {}).items()}
        acts[str(aid)] = slot
    if "actions" in rec:
        out["actions"] = acts
    return out


def _delay_from_store(rec: dict | None) -> dict | None:
    """The stored maps back to [age, value] pairs (a pair already in that
    shape is kept, so an older test record still reads)."""
    if not rec:
        return rec
    out = dict(rec)
    acts = {}
    for aid, slot in (rec.get("actions") or {}).items():
        slot = dict(slot or {})
        slot["days"] = {d: [[p.get("a"), p.get("v")] if isinstance(p, dict) else list(p) for p in (seen or [])]
                        for d, seen in (slot.get("days") or {}).items()}
        acts[str(aid)] = slot
    if "actions" in rec:
        out["actions"] = acts
    return out


def load_delay(db, slug: str, platform: str = "gads") -> dict:
    return _delay_from_store(_read(_col(db, slug).document(platform + "~delay"))) or {}


def _counted(snapshot: dict) -> list:
    return [str(a.get("id")) for a in snapshot.get("actions") or []
            if a.get("primary") and a.get("include") and a.get("id")]


DELAY_BYTES = 600_000


def delay_fingerprint(client: dict, snapshot: dict) -> str:
    """Round 142b (Codex, remaining 2): what a learned delay belongs to, the
    account and the counted actions. "" when the actions were not read."""
    if snapshot.get("actions") is None:
        return ""
    acct = re.sub(r"\D", "", str((snapshot.get("account") or {}).get("id") or (client or {}).get("gads_customer_id") or ""))
    if not acct or not _counted(snapshot):
        return ""
    # Version the definition, not just IDs: an action can change in place.
    import hashlib
    actions = sorted(({k: a.get(k) for k in ("id", "category", "origin", "type", "counting_type", "lookback")}
                      for a in snapshot["actions"] if a.get("primary") and a.get("include") and a.get("id")),
                     key=lambda a: str(a["id"]))
    definition = json.dumps(actions, sort_keys=True, separators=(",", ":"), default=str)
    return "v2:" + acct + ":" + hashlib.sha256(definition.encode()).hexdigest()


def _trim(rec: dict) -> dict:
    """Keep the record under its byte budget: the oldest interaction days go
    first (the horizon alone is not a size bound)."""
    trimmed = False
    # Measured as stored (round 142c: pairs are maps there, about twice the size).
    size = lambda r: len(json.dumps(_delay_to_store(r), default=str).encode("utf-8"))  # noqa: E731
    while size(rec) > DELAY_BYTES:
        days = sorted({d for slot in rec.get("actions", {}).values() for d in (slot.get("days") or {})})
        if not days:
            raise ValueError("Delay metadata exceeds its storage budget; previous record kept.")
        trimmed = True
        for slot in rec["actions"].values():
            (slot.get("days") or {}).pop(days[0], None)
            (slot.get("last_seen") or {}).pop(days[0], None)
    if trimmed:
        today = dt.date.fromisoformat(rec.get("updated_at") or dt.date.today().isoformat())
        rec["summary"] = DL.estimate(rec, today)
        if size(rec) > DELAY_BYTES:
            return _trim(rec)
    return rec


def learn_delay(db, slug: str, platform: str, search, client: dict, snapshot: dict, today: dt.date) -> dict:
    """One read folded into the learned delay. A failed signal read is kept
    as an error on the record and changes no day (a gap, never a zero). A
    record learned on another account or another set of counted actions is
    dropped, promotion included, and the reset is said."""
    ref = _col(db, slug).document(platform + "~delay")
    if not delay_fingerprint(client, snapshot):
        # Preserve the last good record, but never mix unread definitions into it.
        return {}
    signals = AR.read_delay_signals(search, client, today)
    counted = _counted(snapshot) if snapshot.get("actions") is not None else None
    fp = delay_fingerprint(client, snapshot)

    def update(held):
        held = _delay_from_store(held)
        reset = None
        if held and fp and held.get("fingerprint") != fp:
            reset = {"on": today.isoformat(), "was": held.get("fingerprint"), "now": fp,
                     "why": "The account or its counted conversion actions changed, so the delay history and any "
                            "promotion were dropped. This also applies to an unversioned legacy definition."}
            held = None
        rec = DL.observe(held, signals, today, counted)
        rec["fingerprint"] = fp or (held or {}).get("fingerprint") or ""
        if reset:
            rec["reset"] = reset
        elif (held or {}).get("reset"):
            rec["reset"] = held["reset"]
        rec = _trim(rec)
        return _delay_to_store(rec), rec
    return AS.change(ref, update)


def usable_delay(learned: dict, client: dict, snapshot: dict) -> dict:
    """The learned record only when it belongs to this account and these
    counted actions."""
    fp = delay_fingerprint(client, snapshot)
    if not fp or (learned or {}).get("fingerprint") != fp:
        return {}
    return learned or {}


def promote_delay(db, slug: str, platform: str, *, actor: str, now: dt.datetime) -> dict:
    """A person uses the learned delay after reading its backtest."""
    ref = _col(db, slug).document(platform + "~delay")

    def update(held):
        rec = DL.promote(_delay_from_store(held) or {}, actor, now)
        return _delay_to_store(rec), rec
    return AS.change(ref, update)


def _compact(r: dict) -> dict:
    return {"t": r["term"], "g": r["ad_group_id"], "c": r["campaign_id"], "gn": r.get("ad_group") or "",
            "cost": r["cost"], "clk": r["clicks"], "conv": r["conversions"], "v": r["verdict"], "m": r["multiple"],
            "fit": r["fit"], "st": r.get("status") or "",
            # Round 142b (Codex): the decision's reason travels with it.
            "y": (r.get("why") or "")[:240], "x": bool(r.get("incompatible")),
            # Round 142c: the keyword that matched it, and how many did.
            "k": (r.get("keyword") or "")[:80], "km": r.get("keyword_match") or "", "kn": int(r.get("keywords") or 0)}


SHARD_BYTES = 600_000     # well under Firestore's 1 MiB document limit, measured as stored


def _shards(rows: list) -> list:
    """Rows in shards bounded by their encoded size, not by a count, so long
    multibyte terms never push a document past the limit."""
    out, cur, size = [], [], 2
    for r in rows:
        n = len(json.dumps(r, ensure_ascii=False, default=str).encode("utf-8")) + 2
        if n + 2 > SHARD_BYTES:
            raise ValueError("A term exceeds the storage budget; previous snapshot kept.")
        if cur and size + n > SHARD_BYTES:
            out.append(cur)
            cur, size = [], 2
        cur.append(r)
        size += n
    if cur:
        out.append(cur)
    return out


def save_terms(db, slug: str, platform: str, terms: dict, *, at: str, today: dt.date) -> dict:
    """Every term's record over the mature window, in size bounded shards.
    Each run writes under its own generation id; the header, written last,
    names it, so a run that stops half way is never read as complete (its
    shards carry a generation no header names). The header carries the
    window, the delay, the policy, the account's outcome definition, each
    campaign's goal and any goal that does not fit, once."""
    records = list(terms.get("records") or [])
    goals = {}
    for r in records:
        if r.get("goal") and r["campaign_id"] not in goals:
            goals[r["campaign_id"]] = r["goal"]
    rows = [_compact(r) for r in sorted(records, key=lambda r: -(r.get("cost") or 0))]
    shards = _shards(rows)
    capped = len(shards) > TERM_SHARDS
    shards = shards[:TERM_SHARDS]
    kept = sum(len(x) for x in shards)
    gen = uuid.uuid4().hex
    col = _col(db, slug)
    previous = col.document(platform + "~terms").get()
    head = {**{k: terms[k] for k in ("unknown", "dropped", "first_day") if terms.get(k) is not None},
            "at": at, "gen": gen, "day": today.isoformat(), "state": terms.get("state"), "window": terms.get("window"),
            "delay": terms.get("delay"), "policy": dict(terms.get("policy") or {}, version=SP.VERSION),
            "context": terms.get("context") or {}, "compat": terms.get("compat") or {},
            "groups": terms.get("groups") or {}, "matched": terms.get("matched") or "not_read",
            "goals": goals, "count": len(rows), "kept": kept, "shards": len(shards), "capped": capped,
            "verdicts": {v: sum(1 for r in rows if r["v"] == v) for v in ("review", "watch", "data", "none")}}
    head["layout"] = "generation-v1"
    prior = (previous.to_dict() or {}) if previous.exists else {}
    head["previous_gen"] = prior.get("gen")
    head["previous_layout"] = prior.get("layout") if previous.exists else "none"
    docs = [{"records": chunk, "at": at, "gen": gen} for chunk in shards]
    if any(len(json.dumps(d, ensure_ascii=False, default=str).encode()) > SHARD_BYTES + 1024
           for d in docs + [head]):
        raise ValueError("Term snapshot metadata exceeds its storage budget; previous snapshot kept.")
    for i, doc in enumerate(docs):
        col.document(f"{platform}~terms~{gen}~{i}").create(doc)
    # Immutable shards first. A failed or concurrent publication cannot damage
    # the visible generation. Unpublished shards are safe cleanup candidates.
    AS.write(col.document(platform + "~terms"), previous, head)
    try:
        prune_terms(col, platform, keep={gen, ((previous.to_dict() or {}) if previous.exists else {}).get("gen")},
                    at=at, legacy_current=bool(previous.exists and not (previous.to_dict() or {}).get("layout")))
    except Exception:  # noqa: BLE001 - an old shard left behind is harmless and tried again next run
        pass
    return head


PRUNE_AFTER = dt.timedelta(hours=1)
_SHARD_ID = re.compile(r"(?P<plat>[a-z]+)~terms~(?:(?P<gen>[0-9a-f]{32})~)?(?P<i>[0-9]+)")


def prune_terms(col, platform: str, *, keep: set, at: str, legacy_current: bool = False) -> int:
    """Prune old immutable shards behind a conditional header fence.

    Scan candidates BEFORE reading/fencing the header. Each publisher reads
    that header before it creates shards, then publishes with its version.
    Advancing the header version fences any publisher of these candidates:
    an unfinished writer can no longer publish shards we are deleting. A
    conflicting publisher aborts cleanup, which can be retried next audit.
    """
    now = _when(at)
    if now is None:
        return 0
    candidates = []
    for snap in col.stream():
        m = _SHARD_ID.fullmatch(str(snap.id))
        if not m or m.group("plat") != platform:
            continue
        written = _when((snap.to_dict() or {}).get("at"))
        if written is not None and now - written >= PRUNE_AFTER:
            candidates.append((snap, m.group("gen")))
    href = col.document(platform + "~terms")
    current = href.get()
    if not current.exists:
        return 0  # Cannot establish the published snapshot.
    head = current.to_dict() or {}
    protected = set(keep) | {head.get("gen"), head.get("previous_gen")}
    legacy = legacy_current or not head.get("layout") or head.get("previous_layout") is None
    doomed = [snap for snap, gen in candidates
              if (gen is None and not legacy) or (gen is not None and gen not in protected)]
    if not doomed:
        return 0
    # CAS is deliberate even though no report values change. Do not replace
    # this with a read followed by deletes: that leaves pending writers live.
    AS.write(href, current, dict(head, cleanup_epoch=uuid.uuid4().hex))
    gone = 0
    for snap in doomed:
        stamp = getattr(snap, "update_time", None)
        if stamp is None:
            continue
        col.document(snap.id).delete(option=AS._precondition(stamp))
        gone += 1
    return gone


def attach_keywords(terms: dict, matched: dict) -> None:
    """The keyword that matched each record (the one that spent most when
    several did), and how many keywords matched it."""
    terms["matched"] = matched.get("state") or "unavailable"
    if terms["matched"] != "complete":
        return
    for r in terms.get("records") or []:
        hits = (matched.get("map") or {}).get((r.get("ad_group_id"), r.get("term"))) or []
        if hits:
            top = max(hits, key=lambda h: h.get("cost") or 0)
            r["keyword"], r["keyword_match"], r["keywords"] = top["keyword"], top["match"], len(hits)


def load_terms(db, slug: str, platform: str = "gads", *, records: bool = True) -> dict | None:
    """The header and (with `records`) every kept record, expanded. A shard
    from another generation than the header's is left out and said."""
    col = _col(db, slug)
    head = _read(col.document(platform + "~terms"))
    if not head:
        return None
    if not records:
        return head
    out, stale = [], 0
    goals = head.get("goals") or {}
    keys = [(f"{platform}~terms~{head['gen']}~{i}" if head.get("layout") == "generation-v1"
             else f"{platform}~terms~{i}") for i in range(int(head.get("shards") or 0))]
    # Round 966 (loading speed): the shards (up to TERM_SHARDS, each up to
    # SHARD_BYTES) are read at once instead of one after another. They come
    # back in order, and the first shard whose read fails, in that order, is
    # raised, as the loop raised it. Review R966-1: every shard is read before
    # any record is expanded, so a later read failure is raised ahead of a
    # malformed record in an earlier shard (the page says "not read" either way).
    shards = _read_together.together(*[(lambda k=k: _read(col.document(k))) for k in keys])
    for shard in shards:
        shard = shard or {}
        if (shard.get("gen") or shard.get("at")) != (head.get("gen") or head.get("at")):
            stale += 1
            continue
        for c in shard.get("records") or []:
            out.append({"term": c["t"], "ad_group_id": c["g"], "campaign_id": c["c"], "ad_group": c.get("gn") or "",
                        "cost": c.get("cost"), "clicks": c.get("clk"), "conversions": c.get("conv"),
                        "verdict": c.get("v"), "multiple": c.get("m"), "fit": c.get("fit") or [],
                        "status": c.get("st") or "", "goal": goals.get(c["c"]), "why": c.get("y") or "",
                        "incompatible": bool(c.get("x")), "keyword": c.get("k") or "",
                        "keyword_match": c.get("km") or "", "keywords": int(c.get("kn") or 0),
                        "follow_key": f"{c['g']}:{c['t']}"})
    return dict(head, records=out, stale_shards=stale)


def ga4_counting(snapshot: dict, ga4) -> dict:
    """Round 142: each imported action's key event counting method, read
    from its GA4 property. {property: {event: method}}; an unread property
    is left out, so its state reads "unread", never a guess. Round 142b: the
    key events' resource names go to snapshot["ga4_resources"] for
    reconciling a pending approval on the exact resource."""
    if ga4 is None:
        return {}
    out, names, scopes = {}, {}, {}
    for prop in sorted({str(a.get("ga4_property") or "") for a in snapshot.get("actions") or []} - {""}):
        try:
            got = ga4(prop)
        except Exception:  # noqa: BLE001 - unread, and said
            got = None
        if isinstance(got, dict):
            out[prop] = {e: (v.get("method") if isinstance(v, dict) else v) for e, v in got.items()}
            names[prop] = {e: v.get("name") for e, v in got.items() if isinstance(v, dict) and v.get("name")}
            # Round 142c: which channels the property shares with Google Ads
            # decides where an imported action's count is managed.
            sc = getattr(ga4, "scope", None)
            if callable(sc):
                try:
                    val = sc(prop)
                except Exception:  # noqa: BLE001 - unread, and said
                    val = None
                if val:
                    scopes[prop] = val
    snapshot["ga4_resources"] = names
    snapshot["ga4_scope"] = scopes
    return out


def reconcile_ga4(db, slug: str, snapshot: dict) -> int:
    """Round 142b (Codex, remaining 4): each GA4 counting change still
    pending (sent, answer lost or unconfirmed) is confirmed by this run's own
    read when the exact resource now holds the approved method. Nothing is
    ever sent again. Returns how many were confirmed."""
    try:
        import ga4_approval as GAA
    except ImportError:  # pragma: no cover
        from portal import ga4_approval as GAA
    counting, names = snapshot.get("ga4_counting") or {}, snapshot.get("ga4_resources") or {}
    done = 0
    for snap in db.collection("clients").document(slug).collection("ga4_counting_approvals").stream():
        held = snap.to_dict() or {}
        if held.get("state") not in GAA.PENDING:
            continue
        plan = held.get("plan") or {}
        prop, event = str(plan.get("property") or ""), str(plan.get("event") or "")
        observed = {"name": (names.get(prop) or {}).get(event), "method": (counting.get(prop) or {}).get(event)}
        try:
            if GAA.reconcile(db, slug, str(plan.get("resource") or ""), observed):
                done += 1
        except Exception:  # noqa: BLE001 - it stays pending, and is tried on the next run
            continue
    return done


def ga4_timeline_due(db, slug: str) -> list:
    """Round 142c (Codex, round 142b remaining 3): GA4 counting changes a
    later audit read confirmed (they were pending when the change was sent)
    whose confirmation is not on the client's timeline yet."""
    out = []
    for snap in db.collection("clients").document(slug).collection("ga4_counting_approvals").stream():
        held = snap.to_dict() or {}
        if held.get("state") == "APPLIED" and (held.get("result") or {}).get("basis") == "later resource read" \
                and not held.get("timeline_confirmed"):
            out.append({"id": str(snap.id), "plan": held.get("plan") or {}, "settled_at": held.get("settled_at")})
    return out


def mark_ga4_timeline(db, slug: str, approval_id: str, at: str) -> None:
    ref = db.collection("clients").document(slug).collection("ga4_counting_approvals").document(approval_id)

    def update(held):
        if not held or held.get("timeline_confirmed"):
            return None, None
        return dict(held, timeline_confirmed=at), None
    AS.change(ref, update)


def run(db, slug: str, client: dict, *, search, today: dt.date, now: dt.datetime, platform: str = "gads",
        profile: dict | None = None, plan: dict | None = None, won: dict | None = None, actor: str = "system",
        reader=None, ga4=None) -> dict:
    """Read, evaluate and keep one audit. Returns the kept document.
    Round 142: the Google Ads run also folds the delay signals into the
    learned delay, reads every paid search term over the mature window, and
    keeps each term's decision record beside the audit."""
    lock = _lock(db, slug, platform, now, actor)
    try:
        prev = load(db, slug, platform)
        try:
            settings = load_settings(db, slug, platform)
            settings_read = True
        except Exception:  # noqa: BLE001 - checks run unmuted, and the page says so
            settings, settings_read = {}, False
        snapshot = (reader or AR.read)(platform, search, client, today)
        if platform == "gads" and snapshot.get("state") not in ("unavailable", "not_connected"):
            kept_error = ""
            try:
                learned = learn_delay(db, slug, platform, search, client, snapshot, today)
            except Exception as exc:  # noqa: BLE001 - the verdicts then say the delay is not established
                # Round 142c: said on the page, never silent (a refused save
                # read as "no reads kept yet" for days on the live portal).
                kept_error = (type(exc).__name__ + ": " + str(exc))[:200]
                try:
                    learned = load_delay(db, slug, platform)
                except Exception:  # noqa: BLE001
                    learned = {}
            learned = usable_delay(learned, client, snapshot)
            snapshot["delay"] = SP.delay(settings, learned)
            if kept_error:
                snapshot["delay"]["save_error"] = kept_error
            snapshot["delay"]["learned"] = (learned or {}).get("summary") or {}
            win = SP.window(today, snapshot["delay"]["days"])
            snapshot["mature_terms"] = AR.read_mature_terms(search, client, win) if win else \
                {"state": "no_window", "terms": None, "window": None}
            snapshot["goal_levels"] = AR.read_goal_levels(search, client)
            snapshot["customer_goals"] = AR.read_customer_goals(search, client)
            snapshot["ga4_counting"] = ga4_counting(snapshot, ga4)
        private = snapshot.pop("_ms_mature", None)
        if platform == "msads" and snapshot.get("state") not in ("unavailable", "not_connected"):
            # Round 224 (Microsoft terms page, slice 2a): the delay is a
            # person's or Microsoft's 7 day default (never Google's learned
            # one), then the mature read. None of Google's reads run here.
            snapshot["delay"] = SP.delay_ms(settings)
            win = SP.window(today, snapshot["delay"]["days"])
            try:
                if not win:
                    snapshot["mature_terms"] = {"state": "no_window", "terms": None, "window": None}
                elif not private or private.get("fetch") is None or snapshot.get("campaigns") is None:
                    # Review R224-8: no campaigns, no further query.
                    snapshot["mature_terms"] = {"state": "unavailable", "terms": None, "window": win,
                                                "error": "NoReader" if not private else "CampaignsUnread"}
                else:
                    first, first_error = AR.read_ms_first_day(private["fetch"], today)
                    snapshot["mature_terms"] = {"state": "unavailable", "terms": None, "window": win,
                                                "error": first_error} if first_error else AR.read_ms_mature_terms(
                        private["fetch"], private.get("campaigns"), win, first_day=first,
                        keywords=private.get("keywords"), groups=private.get("groups"), texts=private.get("texts"),
                        paused=private.get("paused"), texts_error=private.get("texts_error"))
                snapshot["goal_levels"], snapshot["customer_goals"] = AR.ms_customer_goals(snapshot)
            except Exception as exc:  # noqa: BLE001 - review R224-2: the 30 day audit still runs
                snapshot["mature_terms"] = {"state": "unavailable", "terms": None, "window": win,
                                            "error": type(exc).__name__}
                snapshot["goal_levels"], snapshot["customer_goals"] = None, None
        result = AA.evaluate(snapshot, today=today, settings=settings, profile=profile, client=client, plan=plan,
                             won=won)
        at = now.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
        terms = result.pop("terms", None)
        if result["state"] in ("unavailable", "not_connected"):
            attempt = {"at": at, "state": result["state"], "by": actor,
                       "reason": result.get("reason") or "", "errors": result.get("errors") or {}}
            doc = copy.deepcopy(prev) if prev and prev.get("results") else {"platform": platform, "results": [],
                                                                           "history": (prev or {}).get("history") or []}
            doc["last_attempt"] = attempt
            if not prev or not prev.get("results"):
                doc.update(state=result["state"], checked_at=None, reason=attempt["reason"])
            _col(db, slug).document(platform).set(doc)
            return doc
        doc = {"platform": platform, "checked_at": at, "by": actor, "version": result["version"],
               "state": result["state"], "window": result.get("window"), "account": {
                   k: (snapshot.get("account") or {}).get(k) for k in ("id", "name", "currency", "timezone")},
               "results": result["results"], "scores": result["scores"], "counts": result["counts"],
               "spend": result["spend"], "conversions": result["conversions"], "account_cpa": result["account_cpa"],
               "currency": result["currency"], "errors": result["errors"], "capped": result["capped"],
               "settings_read": settings_read, "views": views(snapshot, result, profile, won),
               "last_attempt": None}
        if platform in ("gads", "msads") and terms is not None:
            win = (terms.get("window") or None)
            if platform == "gads" and terms.get("state") == "complete" and win:
                terms["groups"] = AR.read_group_keywords(search, client, win)
                attach_keywords(terms, AR.read_term_keywords(search, client, win))
            try:
                head = save_terms(db, slug, platform, terms, at=at, today=today)
                doc["terms"] = {k: head.get(k) for k in ("state", "window", "count", "kept", "capped", "verdicts")}
            except Exception as exc:  # noqa: BLE001 - the audit is kept; the last published terms stay readable
                doc["terms"] = {"state": "not_saved", "why": f"{type(exc).__name__}: {str(exc)[:200]}"}
            doc["delay"] = snapshot.get("delay")
        if platform == "gads" and snapshot.get("ga4_counting"):
            try:
                doc["ga4_reconciled"] = reconcile_ga4(db, slug, snapshot)
            except Exception:  # noqa: BLE001 - pending stays pending; the next run tries again
                doc["ga4_reconciled"] = 0
        doc["changes"] = AA.changes(prev, doc)
        doc["history"] = (list((prev or {}).get("history") or []) + [_summary(doc)])[-HISTORY_KEPT:]
        doc = _fit(doc)
        _col(db, slug).document(platform).set(doc)
        return doc
    finally:
        try:
            _release(lock)
        except Exception:  # noqa: BLE001 - a lock left behind expires on its own
            pass


def crm_won(host, dash, token, slug: str, today: dt.date, actor: str = "autopilot@september.internal") -> dict | None:
    """Each Google Ads campaign's won rate among people acquired 30 to 120
    days ago (mature), by the client's own stage definition, when the CRM
    can say. None when there is no pipeline or the read fails."""
    call = getattr(host, "_crm_call", None) if host is not None else None
    doc_of = getattr(host, "_client_doc", None) if host is not None else None
    if call is None or doc_of is None or dash is None:
        return None
    try:
        try:
            import crm_join as CJ
            import loop_pass4 as L4
        except ImportError:  # pragma: no cover
            from portal import crm_join as CJ, loop_pass4 as L4
        pipeline = ((doc_of(slug) or {}).get("report_config") or {}).get("pipeline") or {}
        if not pipeline.get("stages"):
            return None
        end = today - dt.timedelta(days=L4.MATURE_DAYS)
        start = end - dt.timedelta(days=L4.COHORT_DAYS)
        code, cohorts = call("GET", f"/crm/{slug}/campaign-cohorts", actor,
                             {"from": f"{start.isoformat()}T00:00:00+00:00", "to": f"{end.isoformat()}T00:00:00+00:00",
                              "platform": "gads", "mature": str(L4.MATURE_DAYS)})
        if code != 200:
            return None
        rows = [{"id": str(r.get("id")), "name": r.get("name"), "cost": r.get("cost"), "conversions": r.get("conversions")}
                for r in (L4._gads_rows(dash, token, slug, start, end - dt.timedelta(days=1)) or [])]
        q = CJ.campaign_quality(cohorts, pipeline, [{"id": r["id"], "name": r["name"]} for r in rows], rows)
        return {cid: {"rate": r.get("won_rate"), "decided": r.get("decided"), "won": r.get("won"),
                      "start": start.isoformat(), "end": end.isoformat()} for cid, r in (q.get("rows") or {}).items()}
    except Exception:  # noqa: BLE001 - the boost shows without it, and says so
        return None
