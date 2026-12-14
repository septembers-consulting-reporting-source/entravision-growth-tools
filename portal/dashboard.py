"""The client-facing dashboard: BigQuery in, rendered HTML out.

Why this is rendered here rather than embedded from Looker Studio
-----------------------------------------------------------------
The connect flow takes a client from nothing to connected in three clicks with
no work from the agency. Embedding a third party report would put a manual step
back at the very end -- duplicate a template, rewire its data source, set
sharing, paste a URL into a spreadsheet -- and that step is what stops you
onboarding the sixth client on a Friday. The bottleneck would not disappear, it
would move to the last mile.

It also puts a cost meter in the client's hands. A Looker report on BigQuery
re-queries on view and on refresh; a dashboard somebody leaves open in a tab
bills the agency for the privilege. Here the query is bounded, cached, and
capped (see MAX_BYTES).

Design rules this file follows
------------------------------
  * Form before color. The four headline numbers are stat tiles, not a chart,
    because a single value per metric has no shape to plot.
  * One series per plot, so no legend is needed and nothing is identified by
    colour alone. The heading names the series.
  * Deltas carry a glyph and a word, never just red or green. Status colour is
    reinforcement, never the message.
  * Recessive grid, 2px line, 4px rounded bar ends, a 2px surface gap between
    bars. Ink goes on data.
"""

from __future__ import annotations

import csv
import datetime as dt
try:
    import fatigue as _fatigue
except ImportError:
    from portal import fatigue as _fatigue
try:
    import channelmap as _chan
except ImportError:
    from portal import channelmap as _chan
try:
    import channel_rules as _crules  # round 164: how we group GA4 traffic, and why
except ImportError:
    from portal import channel_rules as _crules
try:
    import date_control as _dc  # round 146: the one date control
except ImportError:
    from portal import date_control as _dc
try:
    import ga4_overview as _gov  # queue H4: the prior range named beside a change
except ImportError:
    from portal import ga4_overview as _gov
import html
import gzip as _gzip
import io as _io
import json
import urllib.parse
import uuid
import math
import re
import os

import requests
import concurrent.futures as _futures
import contextvars
import hashlib
import threading
import time
from collections import OrderedDict

GCP_PROJECT = os.environ.get("GCP_PROJECT", "")
BQ_DATASET = os.environ.get("BQ_DATASET", "sept_reporting")

# Hard ceiling per query. These tables are small; anything approaching this is a
# bug, and a bug should fail rather than bill. ~2 GB.
MAX_BYTES = "2000000000"

WINDOW = 28  # days in the reporting period, and in the comparison period


# ------------------------------------------------------------------- querying

QUERY_BUDGET_S = 90     # the most a page waits on one warehouse read
QUERY_MAX_PAGES = 200   # rows arrive in pages; every page is read or the read fails


# Round 4y (Jefe, 2026-09-08, page speed): a tab ran its warehouse reads one
# after another, one to two seconds each, on every request: Overview 6 s,
# Meta 9 s, Settings 7 s warm. The warehouse changes four times a day (the
# sync hours) and the CRM every fifteen minutes, so a read that answered is
# kept for five minutes per query and parameters, in this process, bounded.
# A failed read raises and is never kept. The freshness pill and the health
# verdict keep their own, shorter memory and say when they were read.
#
# Round 4z (Codex's review of 4y, agreed): `_rows` also runs the writes (the
# CRM import's DELETE and INSERT, the decision log's INSERT, CREATE TABLE),
# and 4y remembered those too, so a repeated statement inside five minutes
# would have been skipped and a read after an import served stale. Now only
# a statement that reads (SELECT, WITH) is ever remembered; any other
# statement runs every time and clears the memory once it succeeds; and two
# requests for the same read at the same moment share one flight. Each
# request records the age of the oldest remembered read it used, and the
# page says it (READ_AGES, `read_age_note`).
READ_CACHE_S = int(os.environ.get("SEPT_READ_CACHE_S", "300"))
READ_CACHE_MAX = 512
_reads: "OrderedDict[str, tuple[float, list[dict]]]" = OrderedDict()
_reads_lock = threading.Lock()
_inflight: dict = {}
# The ages of the remembered reads a request used live in a context variable
# holding one dict per request; a thread started through submit() carries a
# copy of the context, so the dict is the same object and the count is whole
# (round 5a: thread local storage lost the reads made in worker threads).
_read_ages: "contextvars.ContextVar[dict]" = contextvars.ContextVar("september_read_ages")
# Round 956: since rounds 952 to 954 a request can run up to thirteen reads at once, and each
# copy of its context holds the same dict. Every count and list on it changes under this lock,
# so the staff footer's "served from memory" and the timeline never lose an update. It is held
# only for the change itself, never while reading or waiting.
_ages_lock = threading.Lock()


def submit(pool, fn, *args, **kwargs):
    """Submit to an executor with this request's context (its read ages)."""
    ctx = contextvars.copy_context()
    return pool.submit(ctx.run, fn, *args, **kwargs)


# Round 953: independent reads at once. Round 956: the one helper in read_together.py.
try:
    from read_together import together as together
    from read_together import begin as _begin   # round 975
except ImportError:  # pragma: no cover - repo layout
    from portal.read_together import together as together
    from portal.read_together import begin as _begin


def _read_key(sql: str, params: list[dict]) -> str:
    return hashlib.sha256(json.dumps([sql, params], sort_keys=True, default=str).encode()).hexdigest()


def _reads_statement(sql: str) -> bool:
    """Only a SELECT or a WITH ... SELECT is a read. Everything else (DML,
    DDL, scripts) is a write and is never remembered."""
    head = sql.lstrip().lstrip("(").split(None, 1)[0].upper() if sql.strip() else ""
    return head in ("SELECT", "WITH")


_write_gen = 0


def read_cache_clear() -> None:
    global _write_gen
    with _reads_lock:
        _write_gen += 1
        _reads.clear()


# --- the shared snapshot (round 5b) -----------------------------------------
# The memory above belongs to one worker. Cloud Run runs several, and a new
# one starts cold, so a client who was here a minute ago can still wait the
# full uncached time. A read that answered is therefore also written to the
# control plane, where every worker can find it.
#
# Correctness before speed. A snapshot is only ever read when it carries the
# current write generation, and a warehouse write raises that generation, so
# a read that began before a write writes its snapshot under the old
# generation and no worker can reach it again. The generation is read once
# per request. Snapshots are best effort: any failure turns them off for this
# process and the page reads the warehouse as it always did.
SNAPSHOT_S = int(os.environ.get("SEPT_SNAPSHOT_S", "300"))
SNAPSHOT_MAX_BYTES = 400_000
SNAPSHOT_COLLECTION = "read_snapshots"
SNAPSHOT_META = "read_snapshot_meta"
_SNAP_DB = None            # set by the portal, or resolved on first use
_snap_off = False          # a failure here is permanent for this process
_snap_gen: "contextvars.ContextVar[int]" = contextvars.ContextVar("september_snap_gen")


def snapshot_db():
    """The control plane client, or None when snapshots are unavailable."""
    global _SNAP_DB, _snap_off
    if _snap_off or SNAPSHOT_S <= 0:
        return None
    if _SNAP_DB is None:
        try:
            try:
                import store as _store
            except ImportError:
                from src import store as _store
            _SNAP_DB = _store.db()
        except Exception:  # noqa: BLE001 - no control plane here, no snapshots
            _snap_off = True
            return None
    return _SNAP_DB


def _snap_fail() -> None:
    global _snap_off
    _snap_off = True


MULTI = "multi:"  # round 555: a read over several clients (a client group's card)


def _scope_of(params: list[dict]) -> str:
    """Which client a statement belongs to, from its own `slug` parameter.
    A statement without one is global (the run log, the catalogs).

    Round 555 (R554-N2): a read over a client group names its clients in a
    `slugs` array; its scope is every one of them, so a write for any one
    of them puts the group's kept rows out of reach, as it does the
    client's own."""
    try:
        for prm in params or []:
            if prm.get("name") == "slug":
                v = (prm.get("parameterValue") or {}).get("value")
                if v:
                    return str(v)[:64]
        # Only a group card's own array (report_engine's `group_slugs`): the
        # Clients list and coverage reads over many clients keep the global
        # scope they read logs under (review R555-B).
        for prm in params or []:
            if prm.get("name") == "group_slugs":
                vals = (prm.get("parameterValue") or {}).get("arrayValues") or []
                slugs = sorted({str(x.get("value") or "")[:64] for x in vals if isinstance(x, dict)} - {""})
                if slugs:
                    return MULTI + ",".join(slugs)
    except Exception:  # noqa: BLE001
        pass
    return "global"


def _gens():
    """Every scope's write generation, in one document, read once per request.

    Round 5c: 5b kept a single counter, so a write for one client put every
    other client's snapshots out of reach. Each client now has its own field
    and the global field covers statements that name no client; a generation
    is the pair, so a global write still invalidates everyone and a client's
    write invalidates only that client."""
    try:
        held = _snap_gen.get()
    except LookupError:
        held = None
    if held is False:
        return None
    if held is not None:
        return held
    db = snapshot_db()
    if db is None:
        return None
    gens = {}
    try:
        t0 = time.monotonic()
        doc = db.collection(SNAPSHOT_META).document("gens").get(timeout=2, retry=None)
        record_op("generations", (time.monotonic() - t0) * 1000, OP_CONTROL, t0)
        if getattr(doc, "exists", False):
            gens = {k: str(v) for k, v in (doc.to_dict() or {}).items()
                    if isinstance(v, (str, int, float))}
    except Exception:  # noqa: BLE001
        _snap_fail()
        _snap_gen.set(False)  # one failed generation lookup per request
        return None
    _snap_gen.set(gens)
    return gens


def snapshot_generation(scope: str = "global"):
    """The generation for one scope: its own counter and the global one.
    None when the control plane did not answer."""
    gens = _gens()
    if gens is None:
        return None
    if scope.startswith(MULTI):
        # Round 555: every client's own counter, folded into one token.
        parts = "|".join(f"{s}={gens.get('g_' + s) or '0'}" for s in scope[len(MULTI):].split(","))
        return f"{gens.get('g_global') or '0'}/m{hashlib.sha256(parts.encode()).hexdigest()[:24]}"
    return f"{gens.get('g_global') or '0'}/{gens.get('g_' + scope) or '0'}"


def snapshot_generation_reset() -> None:
    """Called at the start of a request; also after a write, so the rest of
    the request reads the generation the write created."""
    _snap_gen.set(None)


# --- the request bundle (round 5c) ------------------------------------------
# Round 5b looked the shared store up once per read. On a cold Meta document
# that is a dozen control plane round trips in front of a dozen warehouse
# reads, laid end to end, which taxed the very request the store exists to
# make faster. The review's own suggestion is better and is what runs now:
# one lookup for the whole request.
#
# A page reads the same set of statements every time it is built for the same
# client, window and filters, so all of that page's rows are kept in ONE
# document. A request declares its shape once (`bundle_open`), fetches that
# document once, answers every read from it, and writes back one document at
# the end holding every read it actually performed.
_bundle: "contextvars.ContextVar[dict]" = contextvars.ContextVar("september_bundle")
BUNDLE_COLLECTION = "read_bundles"
BUNDLE_MAX_BYTES = 700_000


def _bundle_rec():
    try:
        return _bundle.get()
    except LookupError:
        return None


def bundle_open(shape: str, scope: str = "global") -> None:
    """Name this request's page shape and fetch its bundle, once. Anything
    that changes which statements the page runs belongs in `shape`; `scope`
    is the client whose generation governs it."""
    _bundle.set(None)
    if SNAPSHOT_S <= 0 or not shape:
        return
    key = hashlib.sha256(f"{scope}|{shape}".encode()).hexdigest()
    # Round 975 (loading speed): the bundle document's key needs only the page
    # shape and scope, not the generation, so when the generations document
    # is still to be read this request, the bundle read starts now on its own
    # thread, beside it, instead of after it. The generation still decides
    # whether the bundle is used, exactly as before; when the generations read
    # fails, the bundle read is dropped unread. Its time is noted where it is
    # taken, so a dropped read leaves no timing.
    begun = None
    try:
        _held = _snap_gen.get()
    except LookupError:
        _held = None
    if _held is None:
        _db0 = snapshot_db()
        if _db0 is not None:
            def _read_bundle():
                _t = time.monotonic()
                return _db0.collection(BUNDLE_COLLECTION).document(key).get(timeout=2, retry=None), _t, \
                    (time.monotonic() - _t) * 1000
            try:
                begun = _begin(_read_bundle)
            except Exception:  # noqa: BLE001 - read after the generations, as before
                begun = None
    gen = snapshot_generation(scope)
    if gen is None:
        return
    db = snapshot_db()
    if db is None:
        return
    rec = {"key": key, "gen": gen, "scope": scope, "rows": {}, "wrote": {}, "loaded": False}
    try:
        if begun is not None:
            doc, t0, _ms = begun.result()
            record_op("bundle-read", _ms, OP_CONTROL, t0)
        else:
            t0 = time.monotonic()
            doc = db.collection(BUNDLE_COLLECTION).document(key).get(timeout=2, retry=None)
            record_op("bundle-read", (time.monotonic() - t0) * 1000, OP_CONTROL, t0)
        if getattr(doc, "exists", False):
            d = doc.to_dict() or {}
            if str(d.get("gen", "")) == str(gen):
                raw = d.get("rows")
                if isinstance(raw, (bytes, bytearray)):
                    raw = _gzip.decompress(bytes(raw)).decode()
                body = json.loads(raw)
                # Each entry carries the moment its own read answered.
                # Merging a new read into a bundle must not renew the age of
                # the ones already in it, or a page nobody stops asking for
                # would keep rows past the five minutes it promises.
                if isinstance(body, dict):
                    rec["rows"] = {k: v for k, v in body.items()
                                   if isinstance(v, dict) and "at" in v}
                    rec["loaded"] = bool(rec["rows"])
                    _snap_note("hit" if rec["rows"] else "empty")
            else:
                _snap_note("stale")
        else:
            _snap_note("empty")
    except Exception:  # noqa: BLE001 - a bundle never fails a page
        _snap_fail()
        return
    _bundle.set(rec)


def bundle_reset() -> None:
    """Start of a request: no bundle until one is opened. A context variable
    set in a worker thread never reaches the request thread, so the request
    thread clears it itself or it would inherit the last request's bundle."""
    _bundle.set(None)


def bundle_close(rec=None) -> None:
    """Write back one document holding every read this request performed.
    Skipped when the request read nothing new, or when the generation moved
    while it ran: a read that began before a write is never shared."""
    rec = rec if rec is not None else _bundle_rec()
    if not rec or not rec["wrote"]:
        return
    if snapshot_generation(rec.get("scope") or "global") != rec["gen"]:
        return
    db = snapshot_db()
    if db is None:
        return
    now = time.time()
    merged = {k: v for k, v in rec["rows"].items()
              if now - float(v.get("at") or 0) <= SNAPSHOT_S}
    for k, rows in list(rec["wrote"].items()):   # review R964 N2: a read still running may add one
        merged[k] = {"at": now, "r": rows}
    try:
        body = _gzip.compress(json.dumps(merged, default=str).encode())
        if len(body) > BUNDLE_MAX_BYTES:
            return
        db.collection(BUNDLE_COLLECTION).document(rec["key"]).set(
            {"gen": str(rec["gen"]), "at": now, "rows": body}, timeout=2, retry=None)
    except Exception:  # noqa: BLE001
        _snap_fail()


def _snap_note(outcome: str) -> None:
    """Round 5c: `shared;desc="0 snapshots"` could not tell an empty store
    from a disabled one from a stale one. Each lookup now says which."""
    rec = _ages()
    with _ages_lock:
        rec["looks"] = rec.get("looks", 0) + 1
        rec[f"snap_{outcome}"] = rec.get(f"snap_{outcome}", 0) + 1


def snapshot_state() -> str:
    """One phrase for the header: what the shared store did on this request."""
    rec = _ages()
    if SNAPSHOT_S <= 0:
        return "store off by setting"
    if _snap_off:
        return "store unavailable"
    looks = rec.get("looks", 0)
    if not looks:
        return "store not consulted"
    parts = [f"{rec.get('snap_' + k, 0)} {k}" for k in ("hit", "empty", "stale")
             if rec.get("snap_" + k)]
    return f"{looks} looked up, " + ", ".join(parts) if parts else f"{looks} looked up"


def _snap_read(key: str, gen: int):
    """Rows from the shared snapshot, or None. Refused unless the snapshot
    carries the current generation and is younger than SNAPSHOT_S."""
    db = snapshot_db()
    if db is None:
        return None
    try:
        t0 = time.monotonic()
        doc = db.collection(SNAPSHOT_COLLECTION).document(key).get(timeout=2, retry=None)
        record_op("snapshot-read", (time.monotonic() - t0) * 1000, OP_CONTROL, t0)
        if not getattr(doc, "exists", False):
            _snap_note("empty")
            return None
        d = doc.to_dict() or {}
        if str(d.get("gen", "")) != str(gen):
            _snap_note("stale")
            return None
        age = time.time() - float(d.get("at") or 0)
        if age < 0 or age > SNAPSHOT_S:
            _snap_note("stale")
            return None
        raw = d.get("rows")
        if isinstance(raw, (bytes, bytearray)):
            raw = _gzip.decompress(bytes(raw)).decode()
        rows = json.loads(raw)
        if not isinstance(rows, list):
            return None
        rec = _ages()
        with _ages_lock:
            rec["shared"] = rec.get("shared", 0) + 1
        _snap_note("hit")
        _note_read_age(age)
        return rows
    except Exception:  # noqa: BLE001 - a snapshot never fails a page
        _snap_fail()
        return None


def _snap_write(key: str, gen: int, label: str, rows: list[dict]) -> None:
    """Keep this read where every worker can find it. Bounded: a result too
    large for one document is simply not shared."""
    db = snapshot_db()
    if db is None:
        return
    try:
        body = _gzip.compress(json.dumps(rows, default=str).encode())
        if len(body) > SNAPSHOT_MAX_BYTES:
            return
        db.collection(SNAPSHOT_COLLECTION).document(key).set(
            {"gen": str(gen), "at": time.time(), "op": label[:48], "rows": body}, timeout=2, retry=None)
    except Exception:  # noqa: BLE001
        _snap_fail()


def _snap_bump(scope: str = "global") -> None:
    """A warehouse write raises the generation of the scope it wrote, for
    every worker. A write that names no client raises the global one, which
    puts every scope's snapshots out of reach."""
    if scope.startswith(MULTI):
        # A write never names a group; if one ever did, it raises the global
        # generation rather than a field no read looks at (round 555).
        scope = "global"
    db = snapshot_db()
    if db is None:
        return
    field = "g_" + scope
    try:
        # A fresh token, not a clock reading and not a counter. A stamp
        # collided when two writes landed in the same second and could move
        # backwards when two instances disagreed about the time; a counter
        # needs an atomic increment the store may not offer. A token only
        # has to differ from the last one, and equality is the whole test.
        db.collection(SNAPSHOT_META).document("gens").set(
            {field: uuid.uuid4().hex}, merge=True, timeout=2, retry=None)
    except Exception:  # noqa: BLE001
        _snap_fail()
    snapshot_generation_reset()


def read_ages_reset() -> None:
    """Called at the start of a request: a fresh record for this request."""
    _read_ages.set({"oldest": 0.0, "served": 0, "ops": [], "shared": 0,
                    "t0": time.monotonic(), "trace": _new_trace(),
                    "store": "unused", "looks": 0})
    snapshot_generation_reset()


def read_ages_fork() -> dict:
    """Round 964: a separate record for reads a page may drop (the Google Ads report built beside
    its row count). Set in the calling context only (a read thread's own copy), with this request's
    clock and trace, so its reads and timings reach the page only through read_ages_merge."""
    main = _ages()
    side = {"oldest": 0.0, "served": 0, "ops": [], "shared": 0, "t0": main["t0"],
            "trace": main["trace"], "store": "unused", "looks": 0}
    _read_ages.set(side)
    return side


def read_ages_merge(side: dict) -> None:
    """Round 964: add a forked record back into this request's, as if its reads had been noted here."""
    main = _ages()
    with _ages_lock:
        main["oldest"] = max(main["oldest"], side.get("oldest", 0.0))
        for k, v in side.items():
            if k in ("served", "shared", "looks") or k.startswith("snap_"):
                main[k] = main.get(k, 0) + v
        room = max(0, 96 - len(main["ops"]))
        main["ops"].extend(side.get("ops", [])[:room])
        if main.get("store", "unused") == "unused" and side.get("store", "unused") != "unused":
            main["store"] = side["store"]


def _new_trace() -> str:
    """A short id for this request, printed in the header and in the log line
    that carries the whole timeline."""
    return hashlib.sha256(f"{time.time()}:{threading.get_ident()}".encode()).hexdigest()[:12]


def _ages() -> dict:
    try:
        rec = _read_ages.get()
    except LookupError:
        rec = {"oldest": 0.0, "served": 0, "ops": [], "shared": 0,
               "t0": time.monotonic(), "trace": _new_trace(),
               "store": "unused", "looks": 0}
        _read_ages.set(rec)
    rec.setdefault("ops", [])
    rec.setdefault("t0", time.monotonic())
    rec.setdefault("store", "unused")
    rec.setdefault("looks", 0)
    return rec


# What an operation is, for the header's own arithmetic. Round 5c: `wh` used
# to sum the control plane lookups and the health probe as well, under a label
# that said warehouse statements. Each operation now says what kind it is and
# the header adds up each kind separately.
OP_WAREHOUSE = "wh"      # a BigQuery statement
OP_CONTROL = "cp"        # the control plane (client document, generation, snapshot)
OP_HEALTH = "health"     # the ten checks
OP_MARK = "mark"         # a composition milestone, no duration


def record_op(name: str, ms: float, kind: str = OP_WAREHOUSE,
              started: float | None = None) -> None:
    """One timed server operation on this request. `started` is the monotonic
    clock when it began, so the timeline can show overlap: a maximum alone
    cannot tell a slow operation from one on the critical path (round 5c,
    the review's own correction)."""
    rec = _ages()
    ms = float(ms)
    end = (started + ms / 1000.0) if started is not None else time.monotonic()
    begin = started if started is not None else (end - ms / 1000.0)
    with _ages_lock:
        ops = rec["ops"]
        if len(ops) >= 96:
            return
        ops.append({"n": str(name)[:48], "ms": ms, "k": kind,
                    "at": max(0.0, (begin - rec["t0"]) * 1000.0)})


def mark(name: str) -> None:
    """A composition milestone: body complete, health joined, response emitted.
    Operations alone cannot show a gap between them or a thread waiting to be
    scheduled; the milestones can."""
    rec = _ages()
    with _ages_lock:
        if len(rec["ops"]) < 96:
            rec["ops"].append({"n": str(name)[:48], "ms": 0.0, "k": OP_MARK,
                               "at": (time.monotonic() - rec["t0"]) * 1000.0})


def op_timeline() -> list:
    """This request's operations and milestones, in the order they began."""
    return sorted(_ages()["ops"], key=lambda o: o["at"])


def op_totals() -> dict:
    """Summed duration per kind, plus the busiest stretch of wall clock.

    `span` is the union of the operation intervals: how much of the request
    had at least one operation running. Compare it to the request's own time
    and the difference is work that is not an operation, which is where a
    critical path hides when everything else runs concurrently."""
    ops = [o for o in _ages()["ops"] if o["k"] != OP_MARK]
    out = {k: 0.0 for k in (OP_WAREHOUSE, OP_CONTROL, OP_HEALTH)}
    for o in ops:
        out[o["k"]] = out.get(o["k"], 0.0) + o["ms"]
    spans = sorted(((o["at"], o["at"] + o["ms"]) for o in ops))
    union, cur_a, cur_b = 0.0, None, None
    for a, b in spans:
        if cur_b is None or a > cur_b:
            if cur_b is not None:
                union += cur_b - cur_a
            cur_a, cur_b = a, b
        else:
            cur_b = max(cur_b, b)
    if cur_b is not None:
        union += cur_b - cur_a
    out["span"] = union
    out["n"] = len(ops)
    return out


def _op_label(sql: str) -> str:
    """A short name for a statement: its first table, else its first word."""
    m = re.search(r"FROM\s+`[^`]*\.([A-Za-z0-9_]+)`", sql) or re.search(r"FROM\s+([A-Za-z0-9_.]+)", sql)
    if m:
        return m.group(1).rsplit(".", 1)[-1][:32]
    return (sql.lstrip().split(None, 1) or ["?"])[0][:16].lower()


def op_summary() -> dict:
    """{total_ms, n, slowest, slowest_ms} over this request's timed operations.

    The slowest operation names a cost, never the critical path: concurrent
    work makes a maximum and a delay two different facts. Read `op_timeline`
    for the path itself."""
    ops = [o for o in _ages()["ops"] if o["k"] != OP_MARK]
    if not ops:
        return {"total_ms": 0.0, "n": 0, "slowest": "", "slowest_ms": 0.0}
    worst = max(ops, key=lambda o: o["ms"])
    return {"total_ms": sum(o["ms"] for o in ops), "n": len(ops),
            "slowest": worst["n"], "slowest_ms": worst["ms"]}


def _note_read_age(age: float) -> None:
    rec = _ages()
    with _ages_lock:
        rec["oldest"] = max(rec["oldest"], age)
        rec["served"] += 1


def read_age_note() -> str:
    """The honest line for the page foot: how many reads on this page came
    from memory and how old the oldest of them is; empty when none did."""
    rec = _ages()
    served = rec["served"]
    if not served:
        return ""
    oldest = rec["oldest"]
    shared = int(rec.get("shared") or 0)
    note = (f"{served} warehouse read{'s' if served != 1 else ''} on this page came from memory, "
            f"the oldest {int(oldest)} second{'s' if int(oldest) != 1 else ''} old "
            f"(kept up to {READ_CACHE_S // 60} minutes; a write clears it)")
    if shared:
        note += (f", {shared} of them from the shared snapshot every server reads"
                 if shared != served else ", from the shared snapshot every server reads")
    return note + "."


def _rows(sql: str, params: list[dict], token: str) -> list[dict]:
    """One warehouse read, complete or refused. A read (SELECT, WITH) that
    answered is kept READ_CACHE_S seconds keyed by the statement and its
    parameters; a write runs every time and clears the memory; identical
    reads in flight at once share one call (round 4y, 4z)."""
    if READ_CACHE_S <= 0 or not _reads_statement(sql):
        t0 = time.monotonic()
        out = _rows_uncached(sql, params, token)
        record_op(_op_label(sql), (time.monotonic() - t0) * 1000, OP_WAREHOUSE, t0)
        if not _reads_statement(sql):
            read_cache_clear()
            _snap_bump(_scope_of(params))
        return out
    key = _read_key(sql, params)
    scope = _scope_of(params)
    brec = _bundle_rec()
    if brec is not None and brec.get("scope") != scope:
        brec = None
    snap_gen = brec["gen"] if brec else snapshot_generation(scope)
    flight_key = (key, snap_gen)
    now = time.monotonic()
    with _reads_lock:
        hit = _reads.get(key)
        if hit and len(hit) >= 3 and hit[2] == snap_gen and now - hit[0] < READ_CACHE_S:
            _reads.move_to_end(key)
            _note_read_age(now - hit[0])
            return [dict(r) for r in hit[1]]
        flight = _inflight.get(flight_key)
        if flight is None:
            flight = _inflight[flight_key] = {"event": threading.Event(), "owner": True}
            owner = True
        else:
            owner = False
    if not owner:
        flight["event"].wait(QUERY_BUDGET_S + 5)
        if "rows" in flight:
            _note_read_age(time.monotonic() - flight["at"])
            return [dict(r) for r in flight["rows"]]
        if "error" in flight:
            raise RuntimeError(str(flight["error"]))
        return _rows_uncached(sql, params, token)  # the owner never finished; read for ourselves
    gen_at_start = _write_gen
    if True:
        shared = None
        if brec is not None:
            held = brec["rows"].get(key)
            if isinstance(held, dict):
                age = time.time() - float(held.get("at") or 0)
                if 0 <= age <= SNAPSHOT_S and isinstance(held.get("r"), list):
                    shared = held["r"]
                    rec = _ages()
                    with _ages_lock:
                        rec["shared"] = rec.get("shared", 0) + 1
                    _note_read_age(age)
        elif snap_gen is not None:
            shared = _snap_read(key, snap_gen)
        if shared is not None:
            kept = [dict(r) for r in shared]
            with _reads_lock:
                if _write_gen == gen_at_start:
                    source_age = age if brec is not None else _ages().get('oldest',0)
                    cached_at = time.monotonic() - source_age
                    _reads[key] = (cached_at, kept, snap_gen)
                    _reads.move_to_end(key)
                    while len(_reads) > READ_CACHE_MAX:
                        _reads.popitem(last=False)
                    flight["rows"] = kept
                    flight["at"] = cached_at
                _inflight.pop(flight_key, None)
            flight["event"].set()
            return [dict(r) for r in kept]
    t0 = time.monotonic()
    try:
        out = _rows_uncached(sql, params, token)
    except Exception as exc:  # noqa: BLE001 - a failed read is never kept; the waiters see the failure
        with _reads_lock:
            flight["error"] = exc
            _inflight.pop(flight_key, None)
        flight["event"].set()
        raise
    record_op(_op_label(sql), (time.monotonic() - t0) * 1000, OP_WAREHOUSE, t0)
    kept = [dict(r) for r in out]
    with _reads_lock:
        if _write_gen == gen_at_start:
            # Round 5b (the review's invalidation race): a read that began
            # before a write finished must not repopulate the memory with
            # rows from before that write. The caller still gets its rows
            # (it asked before the write); the memory does not keep them,
            # and the waiters read fresh for themselves.
            _reads[key] = (time.monotonic(), kept, snap_gen)
            _reads.move_to_end(key)
            while len(_reads) > READ_CACHE_MAX:
                _reads.popitem(last=False)
            flight["rows"] = kept
            flight["at"] = time.monotonic()
            share = snap_gen
        else:
            share = None
        _inflight.pop(flight_key, None)
    flight["event"].set()
    if share is not None:
        brec2 = _bundle_rec()
        if brec2 is not None:
            # Held for this request's one write back, not sent one by one.
            if len(brec2["wrote"]) < 64:
                brec2["wrote"][key] = kept
        else:
            _snap_write(key, share, _op_label(sql), kept)
    return out


def _rows_uncached(sql: str, params: list[dict], token: str) -> list[dict]:
    """One warehouse read, complete or refused. BigQuery's query call may
    answer before the job finishes (`jobComplete: false`) and may hand a
    large result back in pages (`pageToken`); both are ordinary. The old
    reader took the first answer as the whole answer, so a slow query
    became an empty dashboard and a large one a silently shortened
    report. Now an unfinished job is polled until it finishes or the
    budget runs out, every page is followed, and either failure raises,
    which the callers render as unavailable, never as zero."""
    headers = {"Authorization": f"Bearer {token}"}
    base = f"https://bigquery.googleapis.com/bigquery/v2/projects/{GCP_PROJECT}"
    body = {
        "query": sql,
        "useLegacySql": False,
        "queryParameters": params,
        "maximumBytesBilled": MAX_BYTES,
        "timeoutMs": 55000,
    }
    r = requests.post(f"{base}/queries", headers=headers, json=body, timeout=60).json()
    if "error" in r:
        raise RuntimeError(r["error"].get("message", "BigQuery error")[:300])
    ref = r.get("jobReference") or {}
    job_id, location = ref.get("jobId"), ref.get("location")
    import time as _t
    deadline = _t.monotonic() + QUERY_BUDGET_S
    while not r.get("jobComplete", True):
        if not job_id or _t.monotonic() > deadline:
            raise RuntimeError("BigQuery query did not finish within the page's budget")
        r = requests.get(f"{base}/queries/{job_id}",
                         params={"location": location, "timeoutMs": 30000},
                         headers=headers, timeout=60).json()
        if "error" in r:
            raise RuntimeError(r["error"].get("message", "BigQuery error")[:300])
    fields = [f["name"] for f in r.get("schema", {}).get("fields", [])]
    out = [dict(zip(fields, [c.get("v") for c in row["f"]])) for row in r.get("rows", [])]
    pages = 0
    while r.get("pageToken"):
        pages += 1
        if not job_id or pages > QUERY_MAX_PAGES or _t.monotonic() > deadline:
            raise RuntimeError("BigQuery result was cut off before every page was read")
        r = requests.get(f"{base}/queries/{job_id}",
                         params={"location": location, "pageToken": r["pageToken"], "timeoutMs": 30000},
                         headers=headers, timeout=60).json()
        if "error" in r:
            raise RuntimeError(r["error"].get("message", "BigQuery error")[:300])
        fields = fields or [f["name"] for f in r.get("schema", {}).get("fields", [])]
        out.extend(dict(zip(fields, [c.get("v") for c in row["f"]])) for row in r.get("rows", []))
    total = r.get("totalRows")
    if total is not None and int(total) != len(out):
        raise RuntimeError(f"BigQuery returned {len(out)} of {total} rows")
    return out


def _p(name: str, value, kind: str = "STRING") -> dict:
    return {"name": name, "parameterType": {"type": kind},
            "parameterValue": {"value": str(value)}}


def _parr(name: str, values: list, kind: str = "STRING") -> dict:
    """An ARRAY parameter. Exists so a list of dates can be passed to
    BigQuery as data rather than pasted into the SQL text -- the same reason
    every other value here is a parameter."""
    return {"name": name,
            "parameterType": {"type": "ARRAY", "arrayType": {"type": kind}},
            "parameterValue": {"arrayValues": [{"value": str(v)}
                                               for v in values]}}


# The three geography grains fetch() and fetch_geo_money() read. Region uses
# GA4's own universal naming (California, England, Veracruz); labels carry
# their parent so Xalapa reads as "Xalapa, Veracruz" and England as
# "England \u00b7 United Kingdom". Only these keys can reach the SQL.
GEO_EXPRS = {
    "country": "country",
    "region": "CONCAT(region, ' \u00b7 ', country)",
    "city": ("CONCAT(city, IF(IFNULL(region,'') IN ('','(not set)'), '', "
             "CONCAT(', ', region)))"),
}


# Round 506 (review R506-5): a failed money read is remembered for this many
# seconds per client, so the hours between a ship and the first pull (the
# round 491 columns not there yet) cost one failed call per client, not one
# per page view. A success is cached by _rows like every read.
GEO_MONEY_RETRY_S = 600
_geo_money_failed: dict = {}


def fetch_geo_money(slug: str, token: str, start, end, level: str, labels: list) -> dict:
    """Round 506 (H6.2, Jefe Oct 22): purchases, revenue and the prior
    period for the areas the Audience table already shows.

    A separate read, run only on the Audience area, and separately fallible:
    ga4_geo gains ecommercePurchases and purchaseRevenue on the first daily
    pull after round 491 ships, so until then this read fails and the table
    keeps its visits columns. Never folded into fetch(): one missing column
    must not cost the whole GA4 page.

    One row per (area, period) for the given labels, plus one total row per
    period over every row of the property (not set included), which is what
    tells "GA4 recorded no purchases" (the property may not send any:
    review TR491-3, a property without ecommerce answers 0, not empty) from
    "not recorded for these days" (rows written before the backfill hold
    null). Raises on a failed read; the caller shows it was not read.
    """
    level = level if level in GEO_EXPRS else "country"
    label = GEO_EXPRS[level]
    _w, prior_start, _pe = _gov.prior_window(start, end)
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    labels = [str(x) for x in (labels or []) if x not in (None, "")][:12]
    sql = f"""
    WITH g AS (
      SELECT * FROM `{p}.ga4_geo`
      WHERE client_slug=@slug AND date BETWEEN @prior_start AND @end
    )
    SELECT {label} AS label, IF(date >= @start, 'cur', 'pri') AS per,
           SUM(sessions) AS s, SUM(ecommercePurchases) AS n, SUM(purchaseRevenue) AS r,
           COUNTIF(ecommercePurchases IS NULL OR purchaseRevenue IS NULL) AS nulls,
           COUNT(*) AS cnt, CAST(NULL AS DATE) AS first_day
    FROM g WHERE {level} NOT IN ('', '(not set)') AND {label} IN UNNEST(@labels)
    GROUP BY label, per
    UNION ALL
    SELECT CAST(NULL AS STRING) AS label, IF(date >= @start, 'cur', 'pri') AS per,
           SUM(sessions) AS s, SUM(ecommercePurchases) AS n, SUM(purchaseRevenue) AS r,
           COUNTIF(ecommercePurchases IS NULL OR purchaseRevenue IS NULL) AS nulls,
           COUNT(*) AS cnt,
           MIN(IF(ecommercePurchases IS NOT NULL AND purchaseRevenue IS NOT NULL, date, NULL)) AS first_day
    FROM g GROUP BY per
    UNION ALL
    -- Round 508: the first day with any area recorded, from a week before
    -- the prior dates. Later than the prior start means the client's
    -- history begins inside the prior dates, so a change would compare
    -- with a partial period.
    SELECT CAST(NULL AS STRING) AS label, 'seen' AS per,
           CAST(NULL AS FLOAT64) AS s, CAST(NULL AS FLOAT64) AS n, CAST(NULL AS FLOAT64) AS r,
           0 AS nulls, COUNT(*) AS cnt, MIN(date) AS first_day
    FROM `{p}.ga4_geo`
    WHERE client_slug=@slug AND date BETWEEN DATE_SUB(@prior_start, INTERVAL 7 DAY) AND @end
    """
    failed_at = _geo_money_failed.get(slug)
    if failed_at is not None and time.monotonic() - failed_at < GEO_MONEY_RETRY_S:
        raise RuntimeError("geo money read failed recently; not retried yet")
    try:
        rows = _rows(sql, [_p("slug", slug), _p("start", start, "DATE"), _p("end", end, "DATE"),
                           _p("prior_start", prior_start, "DATE"), _parr("labels", labels)], token)
    except Exception:
        _geo_money_failed[slug] = time.monotonic()
        raise
    _geo_money_failed.pop(slug, None)
    return shape_geo_money(rows, start, prior_start)


def shape_geo_money(rows: list, start, prior_start=None) -> dict:
    """The rows of fetch_geo_money() as the Audience table reads them.

    state: "ok" (every current row has money), "no_purchases" (complete and
    GA4 recorded none in either period), "not_recorded" (some current rows
    were written before the columns existed; first is the first day that
    has them, or None). prior_ok: every prior row has money, so a revenue
    change can be stated. A sum GA4 left empty stays None, never zero."""
    num = lambda v: float(v) if v not in (None, "") else None  # noqa: E731
    cnt = lambda v: int(float(v)) if v not in (None, "") else 0  # noqa: E731
    areas, total = {}, {}
    first = None
    seen = "unread"
    for r in rows or []:
        if r.get("per") == "seen":
            seen = str(r.get("first_day"))[:10] if r.get("first_day") else None
            continue
        per = "cur" if r.get("per") == "cur" else "pri"
        rec = {"s": num(r.get("s")) or 0.0, "n": num(r.get("n")), "r": num(r.get("r")),
               "nulls": cnt(r.get("nulls")), "cnt": cnt(r.get("cnt"))}
        if r.get("label") in (None, ""):
            total[per] = rec
            fd = r.get("first_day")
            if fd and (first is None or str(fd) < first):
                first = str(fd)
        else:
            areas.setdefault(str(r["label"]), {})[per] = rec
    cur, pri = total.get("cur"), total.get("pri")
    prior_ok = bool(pri and pri["cnt"] and not pri["nulls"])
    if not cur or not cur["cnt"]:
        state = "not_recorded"
    elif cur["nulls"]:
        state = "not_recorded"
    elif not (cur["n"] or cur["r"]) and not (pri and (pri["n"] or pri["r"])):
        # Review R506-1: any recorded prior sale makes a zero now news.
        state = "no_purchases"
    else:
        state = "ok"
    if first is not None and str(start) > first:
        first = None   # the money starts before this window: nothing to name
    # Round 508: history that begins inside the prior dates makes every
    # change a comparison with a partial period, so none is stated.
    history_from = seen if seen not in ("unread", None) else None
    prior_full = not (prior_start is not None and history_from is not None
                      and history_from > str(prior_start))
    return {"state": state, "prior_ok": prior_ok and prior_full, "first": first, "areas": areas,
            "total": total, "history_from": history_from, "prior_full": prior_full}


def fetch(slug: str, token: str, start=None, end=None, geo: str = "country") -> dict | None:
    """One round trip for the whole page.

    Three shapes come back in one result set discriminated by `kind`. Three
    separate queries would mean three round trips and three bills for data that
    is scanned from the same partitions anyway.

    Returns None when the client has no GA4 rows at all, which is a different
    state from zero sessions and is rendered differently.
    """
    # Default window when the caller does not pick one. The comparison period
    # is always the SAME LENGTH immediately before -- an equal-length prior is
    # the only comparison where "up 12%" means what a client thinks it means.
    if end is None:
        end = dt.date.today() - dt.timedelta(days=1)      # GA4 lags a day
    if start is None:
        start = end - dt.timedelta(days=WINDOW - 1)
    window = (end - start).days + 1
    prior_end = start - dt.timedelta(days=1)
    prior_start = prior_end - dt.timedelta(days=window - 1)

    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    # Allowlist: only these three shapes can reach the SQL. Region uses
    # GA4's own universal naming (California, England, Veracruz), which is
    # what makes one control correct for every country -- "state" is a US
    # word; "region" is everyone's. Labels carry their parent so Xalapa
    # reads as "Xalapa, Veracruz" and England as "England · United Kingdom".
    exprs = GEO_EXPRS
    geo = geo if geo in exprs else "country"
    geo_dim = geo
    geo_label = exprs[geo]
    sql = f"""
    WITH traffic AS (
      SELECT * FROM `{p}.ga4_traffic`
      WHERE client_slug = @slug AND date BETWEEN @prior_start AND @end
    ),
    kpi AS (
      SELECT 'kpi' AS kind,
             IF(date >= @start, 'current', 'prior') AS label,
             CAST(NULL AS DATE) AS day,
             SUM(sessions) AS a, SUM(engagedSessions) AS b,
             SUM(keyEvents) AS c, SUM(totalUsers) AS d
      FROM traffic GROUP BY label
    ),
    trend AS (
      SELECT 'trend' AS kind, CAST(NULL AS STRING) AS label, date AS day,
             SUM(sessions) AS a, SUM(engagedSessions) AS b,
             SUM(keyEvents) AS c, SUM(newUsers) AS d
      FROM traffic WHERE date >= @start GROUP BY date
    ),
    pages AS (
      SELECT 'page' AS kind, landingPagePlusQueryString AS label,
             CAST(NULL AS DATE) AS day,
             SUM(sessions) AS a, SUM(engagedSessions) AS b,
             SUM(keyEvents) AS c, NULL AS d
      FROM `{p}.ga4_landing_pages`
      WHERE client_slug = @slug AND date BETWEEN @start AND @end
      GROUP BY label ORDER BY a DESC LIMIT 10
    ),
    -- Section 2. Engagement rate is RECOMPUTED as engaged/sessions, never
    -- averaged: GA4 returns a rate per row, and the mean of per-day rates is
    -- not the period rate. Averaging it understates busy days and overstates
    -- quiet ones, which is how a channel with one good Sunday looks healthy.
    chan AS (
      SELECT 'chan' AS kind,
             CONCAT(IFNULL(sessionDefaultChannelGroup, ''), '\t',
                    sessionSourceMedium) AS label,
             CAST(NULL AS DATE) AS day,
             SUM(sessions) AS a, SUM(engagedSessions) AS b,
             SUM(keyEvents) AS c, SUM(newUsers) AS d
      FROM traffic WHERE date >= @start
      GROUP BY label ORDER BY a DESC LIMIT 40
    ),
    -- Geography, at the grain the caller asked for. Aggregated here rather
    -- than in Python because city rows are the biggest thing this page touches.
    geo AS (
      SELECT 'geo' AS kind, {geo_label} AS label, CAST(NULL AS DATE) AS day,
             SUM(totalUsers) AS a, SUM(newUsers) AS b,
             SUM(sessions) AS c, SUM(keyEvents) AS d
      FROM `{p}.ga4_geo`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
        AND {geo_dim} NOT IN ('', '(not set)')
      GROUP BY label ORDER BY a DESC LIMIT 12
    ),
    demo AS (
      SELECT 'demo' AS kind, CONCAT(userAgeBracket, '\t', userGender) AS label,
             CAST(NULL AS DATE) AS day,
             SUM(totalUsers) AS a, SUM(sessions) AS b, SUM(keyEvents) AS c,
             NULL AS d
      FROM `{p}.ga4_demographics`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
      GROUP BY label
    ),
    hrs AS (
      SELECT 'hr' AS kind, CONCAT(dayOfWeek, '\t', hour) AS label,
             CAST(NULL AS DATE) AS day,
             SUM(sessions) AS a, SUM(keyEvents) AS b, NULL AS c, NULL AS d
      FROM `{p}.ga4_hourly`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
      GROUP BY label
    ),
    -- Channel -> landing page, for the Sankey. This is EXACT session data
    -- (both dimensions on one table), not the pageReferrer approximation the
    -- journey edges use -- which is why the flow diagram is built from here.
    flow AS (
      SELECT 'flow' AS kind,
             CONCAT(sessionSourceMedium, '\t', landingPagePlusQueryString) AS label,
             CAST(NULL AS DATE) AS day,
             SUM(sessions) AS a, SUM(keyEvents) AS b, NULL AS c, NULL AS d
      FROM `{p}.ga4_landing_pages`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
      GROUP BY label HAVING SUM(sessions) >= 20
      ORDER BY a DESC LIMIT 60
    ),
    dev AS (
      SELECT 'dev' AS kind, deviceCategory AS label, CAST(NULL AS DATE) AS day,
             SUM(sessions) AS a, SUM(engagedSessions) AS b,
             SUM(keyEvents) AS c, NULL AS d
      FROM `{p}.ga4_devices`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
      GROUP BY label
    ),
    -- Section 3, event steps. Session-scoped steps come from `traffic` above
    -- and are merged in Python: joining them here would multiply session
    -- counts across event rows.
    fev AS (
      SELECT 'fev' AS kind, eventName AS label, CAST(NULL AS DATE) AS day,
             SUM(eventCount) AS a, SUM(keyEvents) AS b, NULL AS c, SUM(eventValue) AS d
      FROM `{p}.ga4_key_events`
      WHERE client_slug = @slug AND date BETWEEN @start AND @end
      GROUP BY label
    ),
    -- Round 255 (Key events page, slice 3): the same events over the prior
    -- period, for the Key event value card's change. One small scan.
    fevp AS (
      SELECT 'fevp' AS kind, eventName AS label, CAST(NULL AS DATE) AS day,
             SUM(eventCount) AS a, SUM(keyEvents) AS b, NULL AS c, SUM(eventValue) AS d
      FROM `{p}.ga4_key_events`
      WHERE client_slug = @slug AND date >= @prior_start AND date < @start
      GROUP BY label
    )
    SELECT * FROM kpi
    UNION ALL SELECT * FROM trend
    UNION ALL SELECT * FROM pages
    UNION ALL SELECT * FROM chan
    UNION ALL SELECT * FROM geo
    UNION ALL SELECT * FROM hrs
    UNION ALL SELECT * FROM flow
    UNION ALL SELECT * FROM demo
    UNION ALL SELECT * FROM dev
    UNION ALL SELECT * FROM fev
    UNION ALL SELECT * FROM fevp
    """
    rows = _rows(sql, [
        _p("slug", slug),
        _p("start", start, "DATE"), _p("end", end, "DATE"),
        _p("prior_start", prior_start, "DATE"),
    ], token)
    if not rows:
        return None

    f = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731

    # Exact undimensioned totals for preset windows, pulled by the pipeline
    # because unique users cannot be summed from dimensioned rows (the Users
    # tile ran 35% hot against GA4 itself before this). Fresh row for the
    # matching window -> the tiles are GA4's own numbers to the digit.
    # A window totals row is the pull made on `date` for the window that
    # ENDED the day before, so it speaks for exactly one date range:
    # [date - window_days, date - 1]. It is used only when that range is
    # the one requested (the length AND the dates), never because a
    # recent row happened to have the same length: a historical seven day
    # range does not get last week's exact users. No match means the
    # summed figures with the approx chip.
    exact = {}
    if window in (7, 28, 90):
        try:
            er = _rows(
                f"SELECT range_name, totalUsers, newUsers, sessions, "
                f"engagedSessions, keyEvents "
                f"FROM `{p}.ga4_window_totals` "
                f"WHERE client_slug=@slug AND window_days=@w "
                f"AND date = @pulled_on "
                f"QUALIFY ROW_NUMBER() OVER (PARTITION BY range_name "
                f"ORDER BY date DESC) = 1",
                [_p("slug", slug), _p("w", window, "INT64"),
                 _p("pulled_on", end + dt.timedelta(days=1), "DATE")], token)
            for r in er:
                exact[r["range_name"]] = {
                    "users": f(r["totalUsers"]), "sessions": f(r["sessions"]),
                    "engaged": f(r["engagedSessions"]),
                    "key_events": f(r["keyEvents"]),
                    # Round 112 (Codex R07a): the query always read it; the
                    # tiles never received it, so the fallback printed 0.
                    "new_users": f(r["newUsers"])}
        except Exception:  # noqa: BLE001 - table may predate this feature
            pass
    out = {"start": start, "end": end, "window": window, "geo_level": geo,
           "current": {}, "prior": {}, "trend": [], "pages": [], "channels": [],
           "geo": [], "devices": [], "demo": [], "hours": [], "flows": [],
           "events": {}, "events_prior": {}}
    for r in rows:
        if r["kind"] == "kpi":
            out[r["label"]] = {"sessions": f(r["a"]), "engaged": f(r["b"]),
                               "key_events": f(r["c"]), "users": f(r["d"])}
        elif r["kind"] == "trend":
            out["trend"].append((r["day"], {"sessions": f(r["a"]),
                                            "engaged": f(r["b"]),
                                            "key_events": f(r["c"]),
                                            "new_users": f(r["d"])}))
        elif r["kind"] == "chan":
            grp, _, sm = (r["label"] or "\t").partition("\t")
            out["channels"].append({"label": sm or "(not set)", "group": grp,
                                    "sessions": f(r["a"]), "engaged": f(r["b"]),
                                    "key_events": f(r["c"]), "new_users": f(r["d"])})
        elif r["kind"] == "geo":
            out["geo"].append({"label": r["label"], "users": f(r["a"]),
                               "new_users": f(r["b"]), "sessions": f(r["c"]),
                               "key_events": f(r["d"])})
        elif r["kind"] == "hr":
            parts = (r["label"] or "\t").split("\t")
            out["hours"].append({"dow": parts[0], "hour": parts[1] if len(parts) > 1 else "",
                                 "sessions": f(r["a"]), "key_events": f(r["b"])})
        elif r["kind"] == "flow":
            parts = (r["label"] or "\t").split("\t")
            out["flows"].append({"channel": parts[0],
                                 "page": parts[1] if len(parts) > 1 else "",
                                 "sessions": f(r["a"]), "key_events": f(r["b"])})
        elif r["kind"] == "demo":
            # Measured in SESSIONS on purpose: summing totalUsers across
            # day/age/gender rows recounts returning users (verified 27% hot
            # against GA4's own dedup). Sessions are summable, so the split
            # is exact -- same cure as the headline tiles, applied here.
            parts = (r["label"] or "\t").split("\t")
            out["demo"].append({"age": parts[0], "gender": parts[1] if len(parts) > 1 else "",
                                "users": f(r["b"]), "sessions": f(r["b"]),
                                "key_events": f(r["c"])})
        elif r["kind"] == "dev":
            out["devices"].append({"label": r["label"] or "(not set)",
                                   "sessions": f(r["a"]), "engaged": f(r["b"]),
                                   "key_events": f(r["c"])})
        elif r["kind"] in ("fev", "fevp"):
            # Round 255: eventValue rides along; None (never 0) when the rows
            # carry no value at all.
            rec = {"count": f(r["a"]), "key_events": f(r["b"]),
                   "value": float(r["d"]) if r.get("d") not in (None, "") else None}
            out["events" if r["kind"] == "fev" else "events_prior"][r["label"]] = rec
        else:
            out["pages"].append({"label": r["label"] or "(not set)",
                                 "sessions": f(r["a"]), "engaged": f(r["b"]),
                                 "key_events": f(r["c"])})
    out["trend"].sort()
    if exact.get("current"):
        out["current"].update(exact["current"])
        out["exact_totals"] = True
    if exact.get("prior"):
        out["prior"].update(exact["prior"])
    return out if out["current"] else None


# ------------------------------------------------------------------ rendering

def _num(v: float) -> str:
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if v >= 10_000:
        return f"{v / 1_000:.0f}k"
    return f"{v:,.0f}"


def _delta(now: float, before: float, window: int = WINDOW,
           good: str | None = "up", vs: tuple | None = None) -> str:
    """A delta is a status, so it gets a glyph and a word as well as a colour.

    Colour alone fails for a colourblind reader and disappears entirely in
    forced-colours mode. No baseline means no percentage: 'up 100%' from zero is
    a number that tells nobody anything.

    The GLYPH always tells the direction; the COLOUR tells the impact.
    good='up' colours rises green (volume metrics); good='down' colours falls
    green (cost metrics -- cost per result dropping is a win, CPM rising is a
    loss); good=None stays neutral (spend moving is neither).

    Queue H4: vs is ga4_overview.prior_label (short, full). Given, the prior
    range is named by its dates with the full dates in a title; not given,
    the wording stays "vs prior N days".
    """
    if not before:
        return "<span class='d flat'>no prior period</span>"
    if vs:
        tip = f" title='{html.escape(vs[1], quote=True)}'"
        tail = html.escape(vs[0])
    else:
        tip, tail = "", f"vs prior {window} days"
    pct = (now - before) / before * 100
    if abs(pct) < 0.5:
        return f"<span class='d flat'{tip}>&#9644; flat {tail}</span>"
    up = pct > 0
    if good is None:
        cls = "flat"
    else:
        cls = "up" if (up == (good == "up")) else "down"
    return (f"<span class='d {cls}'{tip}>"
            f"{'&#9650;' if up else '&#9660;'} {abs(pct):.0f}% "
            f"{'up' if up else 'down'} {tail}</span>")


def _tiles(cur: dict, pri: dict, window: int = WINDOW,
           exact: bool = False, vs: tuple | None = None) -> str:
    """The KPI tile row, with a Google-Ads-style Metrics picker.

    Every metric the data can honestly support is rendered; which ones SHOW
    is the viewer's choice, remembered per device (like the theme). Derived
    rates compute from the same figures as their parents so a visible pair
    can never disagree. Users/new-users wear an 'approx' chip when the exact
    undimensioned totals are not available (custom date ranges) -- a summed
    unique-count is an approximation and says so.
    """
    def rate(n, d):
        return (n / d * 100) if d else 0

    eng_now, eng_pri = rate(cur.get("engaged", 0), cur.get("sessions", 0)), \
        rate(pri.get("engaged", 0), pri.get("sessions", 0))
    ke_now = (cur.get("key_events", 0) / cur.get("sessions", 1)) if cur.get("sessions") else 0
    ke_pri = (pri.get("key_events", 0) / pri.get("sessions", 1)) if pri.get("sessions") else 0

    approx = "" if exact else "<span class='chip'>approx</span>"

    # Receipts: source + formula + honesty note per metric, computed with
    # what the renderer already knows.
    # 2026-09-14 (Jefe): this panel proves a number is real, and it did that
    # by naming the warehouse table it came from. That hands a competitor the
    # architecture and invites a client to think they could run it themselves.
    # What earns trust is the source, the grain and the pull time. The storage
    # is ours. Same proof, none of the build.
    src_t = ("Google Analytics, daily by channel, synced 5:40 AM PT")
    src_x = ("Google Analytics undimensioned totals, one exact figure per "
             "preset window")
    uq_note = (("Exact: GA4's own range-unique count, pulled undimensioned. "
                "Unique users can NEVER be summed across rows.") if exact else
               ("Approximate: summed daily uniques for a custom range. A "
                "user active on two days counts twice; preset windows "
                "(7/28/90) use GA4's exact figure instead."))
    def rcx(formula, source, note=""):
        n = f"<div class='rc-note'>{note}</div>" if note else ""
        return (f"<div class='rc-f'>{formula}</div>"
                f"<div class='rc-s'>{source}</div>{n}")
    cat = [
        ("sessions", "Sessions", _num(cur.get("sessions", 0)),
         _delta(cur.get("sessions", 0), pri.get("sessions", 0), window, vs=vs), "", True,
         rcx("SUM(sessions)", src_x if exact else src_t,
             "Sessions are additive; summing is exact.")),
        ("users", "Users", _num(cur.get("users", 0)),
         _delta(cur.get("users", 0), pri.get("users", 0), window, vs=vs), approx, True,
         rcx("totalUsers", src_x if exact else src_t, uq_note)),
        ("eng_rate", "Engagement rate", f"{eng_now:.1f}%",
         _delta(eng_now, eng_pri, window, vs=vs), "", True,
         rcx("Engaged sessions &divide; sessions &times; 100",
             src_x if exact else src_t,
             "Recomputed from the same sums as the tiles beside it, so "
             "visible figures can never disagree.")),
        ("key_events", "Key events", _num(cur.get("key_events", 0)),
         _delta(cur.get("key_events", 0), pri.get("key_events", 0), window, vs=vs), "", True,
         rcx("SUM(keyEvents)", src_x if exact else src_t,
             "Counts the key events configured in GA4 settings.")),
        ("new_users", "New users", _num(cur.get("new_users", 0)),
         _delta(cur.get("new_users", 0), pri.get("new_users", 0), window, vs=vs),
         approx, False,
         rcx("newUsers", src_x if exact else src_t, uq_note)),
        ("engaged", "Engaged sessions", _num(cur.get("engaged", 0)),
         _delta(cur.get("engaged", 0), pri.get("engaged", 0), window, vs=vs), "", False,
         rcx("SUM(engagedSessions)", src_x if exact else src_t, "")),
        ("ke_rate", "Key events / session", f"{ke_now:.2f}",
         _delta(ke_now, ke_pri, window, vs=vs), "", False,
         rcx("Key events &divide; sessions", src_x if exact else src_t,
             "Not a conversion rate: one session can fire several key "
             "events, so this can exceed 1.")),
    ]
    # The mark is EARNED: it renders only when this tile actually carries a
    # receipt. A tile added later without one gets no mark, automatically.
    tiles = "".join(
        f"<div class='tile' data-m='{mid}'{'' if on else ' hidden'}>"
        f"<div class='t-label'>{label}{chip}"
        + ("<span class='vmark' title='Open the calculation and source for this number'>"
           "Evidence</span>" if receipt else "")
        + f"</div>"
        f"<div class='t-value'>{val}</div>{delta}"
        f"<details class='rcpt'><summary title='How this number is computed'>"
        f"<span class='ws-receipt-link'>Explain</span></summary><div class='rcpt-pop'>{receipt}</div></details></div>"
        for mid, label, val, delta, chip, on, receipt in cat)
    boxes = "".join(
        f"<label class='mp-row'><input type='checkbox' data-m='{mid}'"
        f"{' checked' if on else ''}> {label}</label>"
        for mid, label, _, _, _, on, _r in cat)
    picker = (
        "<details class='mpick'><summary>Metrics &#9662;</summary>"
        f"<div class='mp-pop'>{boxes}</div></details>")
    script = """<script>(function(){
  var KEY='sept-tiles', pick=document.querySelector('.mpick');
  if(!pick) return;
  var saved=null; try{saved=JSON.parse(localStorage.getItem(KEY));}catch(e){}
  function apply(sel){
    document.querySelectorAll('.tile[data-m]').forEach(function(t){
      t.hidden = sel.indexOf(t.dataset.m) < 0;});
    pick.querySelectorAll('input').forEach(function(c){
      c.checked = sel.indexOf(c.dataset.m) >= 0;});
  }
  if(Array.isArray(saved) && saved.length) apply(saved);
  pick.addEventListener('change', function(){
    var sel=[]; pick.querySelectorAll('input').forEach(function(c){
      if(c.checked) sel.push(c.dataset.m);});
    if(!sel.length) return;
    apply(sel);
    try{localStorage.setItem(KEY, JSON.stringify(sel));}catch(e){}
  });})();</script>"""
    return (f"<div class='tilebar'>{picker}</div>"
            f"<div class='tiles'>{tiles}</div>{script}")


TREND_METRICS = [("sessions", "Sessions"), ("engaged", "Engaged sessions"),
                 ("key_events", "Key events"), ("new_users", "New users")]
# Users is deliberately absent: daily unique-user counts cannot be summed or
# charted as a series without recounting the same person every day they
# return -- the exact inflation the headline tiles were just cured of.


def _trend_svg(series: list, metric: str = "sessions",
               label: str = "Sessions",
               marks: list | None = None, mark_href: str = "", mark_sep: str = " \u2014 ") -> str:
    """Sessions per day. One series, so the heading identifies it and no legend
    is drawn. Hover is native: each day owns a full-height hit target carrying a
    <title>, which works with no JavaScript and reaches screen readers."""
    if len(series) < 2:
        return ""
    series = [(d, v[metric] if isinstance(v, dict) else v) for d, v in series]
    # GATE 4. Decision marks get their OWN lane above the plot instead
    # of floating over the data. With no marks the geometry is byte for
    # byte what it was, so a client with nothing logged sees no change
    # and the GA4 caller is untouched.
    marks = [m for m in (marks or []) if m.get("at")]
    W, H, PAD_L, PAD_B = 980, 220, 44, 26
    PAD_T = 34 if marks else 14
    vals = [v for _, v in series]

    def _nice(v: float) -> float:
        """Round the axis ceiling up to 1/2/2.5/5 x 10^n, so gridlines land on
        numbers a person would say out loud instead of raw maxima like 1,559."""
        import math as _m
        if v <= 0:
            return 1
        mag = 10 ** _m.floor(_m.log10(v))
        for mult in (1, 2, 2.5, 5, 10):
            if v <= mag * mult:
                return mag * mult
        return mag * 10

    hi = _nice(max(vals) or 1)
    avg = sum(vals) / len(vals)
    step = (W - PAD_L - 8) / (len(series) - 1)
    plot_h = H - PAD_B - PAD_T

    def xy(i, v):
        return PAD_L + i * step, PAD_T + plot_h - (v / hi) * plot_h

    pts = [xy(i, v) for i, (_, v) in enumerate(series)]

    def _spline(p):
        """Catmull-Rom through the actual data points, emitted as cubic
        Beziers. The curve passes THROUGH every real value -- smoothing the
        eye's path between points, never inventing peaks the data does not
        have -- which is the line a smoothed daily chart must not cross."""
        if len(p) < 3:
            return " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}"
                            for i, (x, y) in enumerate(p))
        d = f"M{p[0][0]:.1f},{p[0][1]:.1f}"
        for i in range(len(p) - 1):
            p0 = p[i - 1] if i > 0 else p[i]
            p1, p2 = p[i], p[i + 1]
            p3 = p[i + 2] if i + 2 < len(p) else p2
            c1 = (p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6)
            c2 = (p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6)
            d += (f" C{c1[0]:.1f},{c1[1]:.1f} {c2[0]:.1f},{c2[1]:.1f} "
                  f"{p2[0]:.1f},{p2[1]:.1f}")
        return d

    line = _spline(pts)
    area = line + f" L{pts[-1][0]:.1f},{PAD_T + plot_h} L{pts[0][0]:.1f},{PAD_T + plot_h} Z"

    grid = ""
    for frac in (0, .5, 1):
        y = PAD_T + plot_h - frac * plot_h
        grid += (f"<line x1='{PAD_L}' y1='{y:.1f}' x2='{W - 8}' y2='{y:.1f}' class='grid'/>"
                 f"<text x='{PAD_L - 10}' y='{y + 4:.1f}' class='axis' "
                 f"text-anchor='end'>{_num(hi * frac)}</text>")

    # Average as a dotted reference: peak and slump days only mean something
    # against typical, and the eye should not have to compute typical.
    avg_y = PAD_T + plot_h - (avg / hi) * plot_h
    grid += (f"<line x1='{PAD_L}' y1='{avg_y:.1f}' x2='{W - 8}' y2='{avg_y:.1f}' "
             f"class='avgline'/>"
             f"<text x='{W - 10}' y='{avg_y - 5:.1f}' class='axis' "
             f"text-anchor='end'>avg {_num(avg)}</text>")

    hits = ""
    for i, ((d, v), (x, y)) in enumerate(zip(series, pts)):
        va = ((v - avg) / avg * 100) if avg else 0
        hits += (f"<g class='hit' data-d='{d}' data-s='{v:,.0f}' data-l='{label}' "
                 f"data-va='{va:+.1f}'>"
                 f"<rect x='{x - step / 2:.1f}' y='{PAD_T}' "
                 f"width='{step:.1f}' height='{plot_h}' fill='transparent'>"
                 f"<title>{d}: {v:,.0f} {label.lower()}</title></rect>"
                 f"<circle cx='{x:.1f}' cy='{y:.1f}' r='4' class='dot'/></g>")

    # The rail. A mark is an ANCHOR, not a verdict: it carries the neutral
    # chip and its number, and clicking it jumps to the entry below the chart
    # where the before/after actually lives. No impact colour touches the
    # mark itself -- a decision is not a win.
    rail = ""
    if marks:
        at_x = {str(d): PAD_L + i * step for i, (d, _) in enumerate(series)}
        rail_y = 15.0
        for m in marks:
            x = at_x.get(str(m.get("at")))
            if x is None:
                continue          # outside this window: no day to hang it on
            tip = (f"{m.get('at')}{mark_sep}{m.get('kind') or 'other'}: "
                   f"{m.get('title') or ''}")
            # Round 333: a page without the decisions list sends a pin to
            # where the list is (`mark_href`); the tab keeps its own anchor.
            _to = (html.escape(mark_href, quote=True) if mark_href
                   else f"#mk-{html.escape(str(m.get('id') or ''))}")
            rail += (
                f"<a href='{_to}'>"
                f"<title>{html.escape(tip)}</title>"
                f"<line x1='{x:.1f}' y1='{rail_y + 9:.1f}' x2='{x:.1f}' "
                f"y2='{PAD_T + plot_h}' class='markrule'/>"
                f"<circle cx='{x:.1f}' cy='{rail_y:.1f}' r='8.5' "
                f"class='markchip'/>"
                f"<text x='{x:.1f}' y='{rail_y + 3.6:.1f}' class='markn' "
                f"text-anchor='middle'>"
                f"{html.escape(str(m.get('n') or ''))}</text></a>")

    first, last = series[0][0], series[-1][0]
    return (
        f"<svg viewBox='0 0 {W} {H}' class='chart' role='img' "
        f"aria-label='Daily {label.lower()}, {len(series)} days'>"
        f"<defs><linearGradient id='fade' x1='0' y1='0' x2='0' y2='1'>"
        f"<stop offset='0%' stop-color='var(--accent)' stop-opacity='.28'/>"
        f"<stop offset='100%' stop-color='var(--accent)' stop-opacity='0'/>"
        f"</linearGradient></defs>{grid}"
        f"<path d='{area}' fill='url(#fade)'/>"
        f"<path d='{line}' class='spark'/>{hits}{rail}"
        f"<text x='{PAD_L}' y='{H - 6}' class='axis'>{first}</text>"
        f"<text x='{W - 8}' y='{H - 6}' class='axis' text-anchor='end'>{last}</text></svg>"
        """<div class='ttip' id='ttip' hidden></div>
<script>(function(){
  var tip=document.getElementById('ttip'); if(!tip) return;
  document.querySelectorAll('.chart .hit').forEach(function(g){
    var t=g.querySelector('title'); if(t) g.__t=t.textContent;
    g.addEventListener('mouseenter',function(){
      if(t) t.textContent='';
      var va=parseFloat(g.dataset.va), up=va>=0;
      tip.innerHTML='<b>'+g.dataset.d+'</b><br>'+''+g.dataset.l+': '+g.dataset.s+
        '<br>vs '+'period avg: <span class="'+(up?'ok':'err')+'">'+
        g.dataset.va+'%</span>';
      tip.hidden=false;});
    g.addEventListener('mousemove',function(e){
      tip.style.left=(e.clientX+14)+'px'; tip.style.top=(e.clientY-10)+'px';});
    g.addEventListener('mouseleave',function(){
      tip.hidden=true; if(t) t.textContent=g.__t;});
  });})();</script>"""
    )


def _pages(rows: list[dict], site_rate: float | None = None,
           host: str | None = None) -> str:
    if not rows:
        return ""
    hi = max(r["sessions"] for r in rows) or 1
    # The yardstick is the WHOLE SITE's engagement rate, passed in from the
    # headline numbers -- never the average of the rows shown. Averaging the
    # shown pages is self-referential: when every top page leaks, they all
    # match each other and nothing gets flagged, which is precisely the
    # situation the flag exists for.
    if site_rate is None:
        tot_s = sum(r["sessions"] for r in rows) or 1
        site_rate = sum(r["engaged"] for r in rows) / tot_s * 100
    site_eng = site_rate
    body = ""
    for r in rows:
        pct = r["sessions"] / hi * 100
        eng = (r["engaged"] / r["sessions"] * 100) if r["sessions"] else 0
        # The engagement column is the whole point of a post-click report:
        # 3,110 sessions and 61 signups look fine until the 3.1% beside them
        # says the page throws away 97 of every 100 paid clicks. Under half
        # the site rate gets the alarm styling; colour never travels alone.
        low = eng < site_eng * 0.5
        eng_cell = (f"<td class='p-num {'err' if low else ''}'>"
                    f"{'&#9660; ' if low else ''}{eng:.1f}%</td>")
        label = html.escape(r["label"][:70])
        # Click-out to the live page: in a client meeting, the flagged page is
        # one click from being LOOKED AT instead of argued about. Host comes
        # from the journey data's own modal-referrer inference; no host, no
        # links -- a guessed hostname would 404 in front of the client.
        if host:
            cell = (f"<a class='p-link' href='https://{host}{html.escape(r['label'])}' "
                    f"target='_blank' rel='noopener'>{label} "
                    f"<span class='ext'>&#8599;</span></a>")
        else:
            cell = label
        body += (
            f"<tr><td class='p-label' title='{html.escape(r['label'])}'>{cell}</td>"
            f"<td class='p-bar'><span style='width:{pct:.1f}%'></span></td>"
            f"<td class='p-num'>{r['sessions']:,.0f}</td>"
            f"{eng_cell}"
            f"<td class='p-num muted'>{r['key_events']:,.0f}</td></tr>"
        )
    return ("<h3>Top landing pages</h3>"
            f"<p class='foot'>Site-wide engagement rate: {site_eng:.1f}%. "
            "Flagged pages engage at under half that.</p>"
            "<div style='overflow-x:auto'><table class='pages'><thead><tr>"
            "<th>Page</th><th></th><th class='p-num'>Sessions</th>"
            "<th class='p-num'>Eng. rate</th><th class='p-num'>Key events</th>"
            f"</tr></thead><tbody>{body}</tbody></table></div>")


# GA4's own paid channel groups. Used when no manual scope is configured.
PAID_GROUPS = {"paid search", "paid social", "paid shopping", "paid video",
               "paid other", "display", "cross-network"}


def _is_paid(label: str, scope: list[str], group: str = "") -> bool:
    """Is this source/medium one the client pays for?

    Two modes, deliberately layered. With channels_in_scope CONFIGURED, it is
    the authority -- "paid" is partly a commercial fact (which channels are
    OURS to answer for), and a client running their own LinkedIn ads is not in
    our scope just because Google can tell it is paid. With scope BLANK, GA4's
    own channel-group classification decides -- automatic beats a red warning,
    even though GA4's grouping famously misroutes some paid traffic into
    Unassigned, which is exactly why the manual override exists.
    """
    if scope:
        norm = lambda v: v.replace(" ", "").lower()  # noqa: E731
        return norm(label) in {norm(c) for c in scope}
    return (group or "").strip().lower() in PAID_GROUPS


# Categorical hues for IDENTITY -- validated as a set (lightness band, CVD
# separation, contrast). Magnitude keeps the single blue (_heat); identity
# gets distinct hues. The assignment is stable by NAME, never by rank: a
# channel keeps its colour when a date change reorders the table, because a
# colour that follows rank repaints every entity every time the data moves.
CATEGORICAL = ("#3F83E8", "#0E9F6E", "#B87E0E", "#DC4867")


def _cat_color(name: str, universe: list[str]) -> str:
    """Colour for one entity, stable across sorts and date ranges within a
    page. Entities beyond the palette share muted grey rather than inventing
    hues -- a 9th colour nobody can tell apart is worse than an honest tail."""
    ordered = sorted(set(universe))
    try:
        i = ordered.index(name)
    except ValueError:
        return "#8CA0BD"
    return CATEGORICAL[i] if i < len(CATEGORICAL) else "#8CA0BD"


def _heat(v: float, hi: float) -> str:
    """Inline style for a magnitude-shaded cell: one hue, deeper = bigger.

    This is the sequential-colour rule applied to a table -- intensity carries
    magnitude, hue carries nothing. One hue only: the reference dashboards that
    shade each COLUMN a different colour (green spend, red impressions) teach
    the eye that colour means judgement, then use it for size. Spend being
    green-means-good in one column and red-means-big in the next is how a
    client misreads a table without knowing it.
    """
    if not hi or v <= 0:
        return ""
    # Ceiling ~0.32: at 0.50 the brightest cells cost white text its
    # contrast on mid-tone panels. Magnitude still reads at 0.32; legibility
    # outranks drama.
    a = 0.06 + 0.26 * (v / hi)
    return f" style='background:rgba(63,131,232,{a:.2f})'"


def _geo_table(rows: list[dict], level: str, links: dict | None = None,
               money: dict | None = None, currency: str = "", vs=None) -> str:
    """Where the users are. Country by default, city on toggle.

    A table, not a map. The reference dashboards' world maps colour whole
    countries for counts spanning three orders of magnitude -- the US swamps
    everything and fifty small markets read as identical. A shaded table
    ranks, compares and totals; the map only decorates.
    """
    if not rows:
        return ""
    links = links or {}
    toggle = ""
    if links:
        toggle = "<span class='toggle'>" + " ".join(
            f"<a href='{href}' class='{'on' if key == level else ''}'>{key.title()}</a>"
            for key, href in links.items()) + "</span>"
    hi = {k: max((r[k] for r in rows), default=0)
          for k in ("users", "new_users", "sessions", "key_events")}
    body = ""
    for r in rows:
        pct_new = (r["new_users"] / r["users"] * 100) if r["users"] else 0
        body += (f"<tr><td>{html.escape(r['label'])}</td>"
                 f"<td class='p-num'{_heat(r['users'], hi['users'])}>{r['users']:,.0f}</td>"
                 f"<td class='p-num'{_heat(r['new_users'], hi['new_users'])}>"
                 f"{r['new_users']:,.0f} <span class='muted'>({pct_new:.0f}%)</span></td>"
                 f"<td class='p-num'{_heat(r['sessions'], hi['sessions'])}>{r['sessions']:,.0f}</td>"
                 f"<td class='p-num'{_heat(r['key_events'], hi['key_events'])}>"
                 f"{r['key_events']:,.0f}</td></tr>")
    note = ("<p class='foot'>People appearing from more than one location are "
            "counted in each, so these columns can sum above the property "
            "total &mdash; a GA4 behaviour, not a double-count in this report.</p>")
    if money is not None:
        return _geo_money_table(rows, level, toggle, money, currency, vs) + note
    return (f"<h3>Users by {level} {toggle}</h3>"
            "<div style='overflow-x:auto'><table class='pages'><thead><tr>"
            f"<th>{level.title()}</th><th class='p-num'>Users</th>"
            "<th class='p-num'>New users</th><th class='p-num'>Sessions</th>"
            "<th class='p-num'>Key events</th></tr></thead>"
            f"<tbody>{body}</tbody></table></div>" + note)


def audience_money_card(data: dict, geo_links: dict | None, currency: str = "") -> str:
    """Round 528: the Audience table with its money columns (round 506) as
    one card, the markup render_ga4 built in place. The lazy frame
    (/c/<slug>/ga4/audience-money) renders it; "" when there are no areas."""
    vs = _gov.prior_label(data.get("start"), data.get("end"))
    geo = _geo_table(data.get("geo", []), data.get("geo_level", "country"), geo_links,
                     money=data.get("geo_money") or {"state": None}, currency=currency, vs=vs)
    return f"<div class='card'>{geo}</div>" if geo else ""


def _geo_day(value) -> str:
    """A recorded day as "Oct 4, 2026", or "" when it is not a date."""
    try:
        d = dt.date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return ""
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def _geo_change(now, before) -> str:
    """A change cell in the Audience table: the prior range is named once,
    in the column header. No prior value is a dash, a prior of zero is
    "new", never a percentage from nothing."""
    if now is None or before is None:
        return "&mdash;"
    if not before:
        return "<span class='d flat'>new</span>" if now else "&mdash;"
    pct = (now - before) / before * 100
    if abs(pct) < 0.5:
        return "<span class='d flat'>&#9644; 0%</span>"
    up = pct > 0
    return (f"<span class='d {'up' if up else 'down'}'>{'&#9650;' if up else '&#9660;'} "
            f"{abs(pct):.0f}%</span>")


def _geo_money_table(rows: list[dict], level: str, toggle: str, money: dict,
                     currency: str = "", vs=None) -> str:
    """Round 506 (H6.2): the Audience table with sessions change vs prior,
    purchases, revenue and revenue change vs prior per area.

    Money columns show only when GA4 recorded money for every current row
    (state ok). A failed read, days written before the columns existed, or
    a property with no purchases each say so in one line under the table
    and keep the visits columns: a column of zeros would read as "no sales"
    when the truth is "not sent" or "not read"."""
    state = money.get("state") if isinstance(money, dict) else None
    areas = (money or {}).get("areas") or {}
    # Review R506-6: a change is only shown with its prior dates named.
    # Round 508: and only when the client's history covers those dates.
    prior_full = (money or {}).get("prior_full", True) is not False
    changes = bool(vs) and prior_full
    show = state == "ok"
    prior_ok = bool((money or {}).get("prior_ok"))
    code = _norm_cur(currency)
    hi = {k: max((r[k] for r in rows), default=0)
          for k in ("users", "new_users", "sessions", "key_events")}
    # Queue H4: the prior dates are named once, above the table, and on
    # each change header's title; the headers stay short so the money
    # columns fit beside the visits on a laptop.
    vs_tip = f" title='{html.escape(vs[1], quote=True)}'" if vs else ""
    vs_line = (f"<p class='muted' style='margin:2px 0 8px'{vs_tip}>Changes compare with "
               f"{html.escape(vs[0][3:] if vs[0].startswith('vs ') else vs[0])}.</p>") if vs else ""
    body = ""
    for r in rows:
        a = areas.get(r["label"]) or {}
        cur, pri = a.get("cur") or {}, a.get("pri") or {}
        pct_new = (r["new_users"] / r["users"] * 100) if r["users"] else 0
        # Review R506-2: an area the money read did not return (the two
        # reads can see different moments) shows dashes, never zeros.
        s_prior = ((pri.get("s") or 0.0)
                   if (cur and ((money or {}).get("total") or {}).get("pri", {}).get("cnt")) else None)
        cells = (f"<tr><td>{html.escape(r['label'])}</td>"
                 f"<td class='p-num'{_heat(r['users'], hi['users'])}>{r['users']:,.0f}</td>"
                 f"<td class='p-num'{_heat(r['new_users'], hi['new_users'])}>"
                 f"{r['new_users']:,.0f} <span class='muted'>({pct_new:.0f}%)</span></td>"
                 f"<td class='p-num'{_heat(r['sessions'], hi['sessions'])}>{r['sessions']:,.0f}</td>"
                 + (f"<td class='p-num'>{_geo_change(r['sessions'], s_prior)}</td>" if state and changes else "") +
                 f"<td class='p-num'{_heat(r['key_events'], hi['key_events'])}>"
                 f"{r['key_events']:,.0f}</td>")
        if show:
            n_now = cur.get("n") if cur else None
            r_now = cur.get("r") if cur else None
            r_before = ((pri.get("r") if pri else 0.0) if (prior_ok and cur) else None)
            n_txt = "&mdash;" if n_now is None else f"{n_now:,.0f}"
            r_txt = "&mdash;" if r_now is None else money_in(r_now, code, ",.2f")
            cells += (f"<td class='p-num'>{n_txt}</td><td class='p-num'>{r_txt}</td>"
                      + (f"<td class='p-num'>{_geo_change(r_now, r_before)}</td>" if changes else ""))
        body += cells + "</tr>"
    head = (f"<th>{html.escape(level.title())}</th><th class='p-num'>Users</th>"
            "<th class='p-num'>New users</th><th class='p-num'>Sessions</th>"
            + (f"<th class='p-num'{vs_tip}>Sessions change</th>" if state and changes else "")
            + "<th class='p-num'>Key events</th>")
    if show:
        head += ("<th class='p-num'>Purchases</th><th class='p-num'>Revenue</th>"
                 + (f"<th class='p-num'{vs_tip}>Revenue change</th>" if changes else ""))
    if state is None:
        line = "Purchases and revenue by area could not be read just now."
    elif state == "no_purchases":
        line = ("GA4 recorded no purchases for this property in these dates, "
                "so purchases and revenue by area are not shown.")
    elif state == "not_recorded":
        first = (money or {}).get("first")
        if first:
            try:
                fd = dt.date.fromisoformat(str(first)[:10])
                line = (f"Purchases and revenue by area are first recorded on "
                        f"{fd.strftime('%b')} {fd.day}, {fd.year}; earlier days wait on the backfill.")
            except ValueError:
                line = "Purchases and revenue by area are not recorded for all of these dates yet."
        else:
            line = "Purchases and revenue by area are not recorded for these dates yet."
    else:
        line = ""
        if not prior_ok and changes:
            line = "Revenue for the prior dates is not recorded, so its change is not shown."
    if state and vs and not prior_full:
        hf = _geo_day((money or {}).get("history_from"))
        line = ((line + " ") if line else "") + (
            f"Visits by area are recorded from {hf}, after the prior dates begin, so changes are not shown."
            if hf else "Visits by area do not cover the prior dates, so changes are not shown.")
    if show and not code:
        line = (line + " " if line else "") + "Revenue is in the GA4 property's currency."
    foot = f"<p class='foot'>{line}</p>" if line else ""
    return (f"<h3>Users by {html.escape(level)} {toggle}</h3>"
            + (vs_line if state and changes else "") +
            "<div style='overflow-x:auto'><table class='pages'><thead><tr>"
            f"{head}</tr></thead><tbody>{body}</tbody></table></div>" + foot)


def _device_donut(rows: list[dict]) -> str:
    """Composition of sessions by device. A donut earns its place here and
    almost nowhere else: three or four parts of one whole, every slice
    direct-labelled with its name and share, so the ring is the shape and the
    text is the data. Past ~5 slices this form stops working -- the age
    breakdown that needs seven goes in a bar table when Meta lands, not here.
    """
    rows = [r for r in rows if r["sessions"] > 0]
    if len(rows) < 2:
        return ""
    rows.sort(key=lambda r: -r["sessions"])
    total = sum(r["sessions"] for r in rows)
    universe = [r["label"] for r in rows]
    R, C = 54, 2 * math.pi * 54
    off, arcs, legend = 0.0, "", ""
    GAP = 3.0   # px of ring circumference left as surface between segments.
    for i, r in enumerate(rows[:4]):
        frac = r["sessions"] / total
        dash = max(frac * C - GAP, 0.8)
        colour = _cat_color(r["label"], universe)
        arcs += (f"<circle r='{R}' cx='70' cy='70' fill='none' stroke='{colour}' "
                 f"stroke-width='22' stroke-dasharray='{dash:.1f} {C - dash:.1f}' "
                 f"stroke-dashoffset='{-(off + GAP / 2):.1f}' transform='rotate(-90 70 70)'>"
                 f"<title>{html.escape(r['label'])}: {r['sessions']:,.0f} sessions "
                 f"({frac * 100:.1f}%)</title></circle>")
        off += frac * C
        eng = (r["engaged"] / r["sessions"] * 100) if r["sessions"] else 0
        # Key events PER SESSION, shown as a ratio: a session can fire several
        # key events, so a percentage here regularly exceeds 100 and reads as
        # a bug. 1.3 key events/session is the same fact wearing honest units.
        ker = (r["key_events"] / r["sessions"]) if r["sessions"] else 0
        legend += (f"<div class='dl'><span class='dot' style='background:{colour}'></span>"
                   f"<b>{html.escape(r['label'])}</b> {frac * 100:.1f}%"
                   f"<span class='muted'> &middot; {r['sessions']:,.0f} sessions "
                   f"&middot; {eng:.1f}% engaged &middot; {ker:.2f} key events/session"
                   f"</span></div>")
    # The one device insight worth flagging: mobile converting at under 60%
    # of desktop's rate on a majority-mobile site is money leaking through a
    # UX gap, and it hides inside averages unless said out loud.
    by = {r["label"].lower(): r for r in rows}
    leak = ""
    m, d = by.get("mobile"), by.get("desktop")
    if m and d and m["sessions"] and d["sessions"] and d["key_events"]:
        m_cr = m["key_events"] / m["sessions"]
        d_cr = d["key_events"] / d["sessions"]
        if d_cr > 0 and m_cr < d_cr * 0.6:
            leak = (f"<p class='foot'><span class='err'>&#9888; Mobile fires "
                    f"{m_cr:.2f} key events/session vs desktop's {d_cr:.2f}</span> "
                    f"&mdash; on {m['sessions'] / (m['sessions'] + d['sessions']) * 100:.0f}% "
                    f"of this traffic, that gap is a landing-page UX leak, not an "
                    f"audience fact.</p>")
    return (leak + "<h3>Devices</h3><div class='donutrow'>"
            f"<svg viewBox='0 0 140 140' class='donut' role='img' "
            f"aria-label='Share of sessions by device'>{arcs}"
            f"<text x='70' y='63' text-anchor='middle' dominant-baseline='middle' "
            f"class='donut-n'>{_num(total)}</text>"
            f"<text x='70' y='82' text-anchor='middle' dominant-baseline='middle' "
            f"class='donut-l'>sessions</text></svg>"
            f"<div class='donut-legend'>{legend}</div></div>")


def _channels(rows: list[dict], scope: list[str], kpi_label: str, grouping: dict | None = None) -> str:
    """Section 2. Segment, never blend.

    One row per channel, the way the client pays for it: every Meta paid
    source and medium (facebook / paid_social, ig / paid, fb / cpc, and
    the rest) is one line, Meta ads, and the source and medium rows sit
    under it, folded, so the grouping never hides what the sources said.
    Organic channels are kept and greyed rather than dropped. A paid
    channel engaging at 3% only reads as broken next to organic at 27% on
    the same site; remove the comparison and the number looks like a fact
    about the industry instead of a fact about the landing page.
    """
    if not rows:
        return ""
    # Round 164: each source and medium is read through channel_rules (the
    # rule table with its reasons) and the client's own changes to it.
    grouping = grouping or {}
    ctx = grouping.get("ctx")
    if ctx is None:
        ctx = _crules.context([(*_crules.split_pair(r.get("label")), r.get("sessions")) for r in rows])
    overrides = grouping.get("overrides")
    groups: dict[str, dict] = {}
    changed = 0
    for r in rows:
        src, med = _crules.split_pair(r.get("label"))
        key, _ours, _ov = _crules.resolve(src, med, r.get("group", ""), ctx, overrides)
        changed += 1 if _ov else 0
        g = groups.setdefault(key, {"key": key, "sessions": 0.0, "engaged": 0.0, "key_events": 0.0,
                                     "new_users": 0.0, "nu_known": False, "paid": False, "rows": []})
        g["sessions"] += r["sessions"]; g["engaged"] += r["engaged"]; g["key_events"] += r["key_events"]
        if r.get("new_users") is not None:
            g["new_users"] += r["new_users"]; g["nu_known"] = True
        # SR-164-10: paid styling follows the group the row is counted in
        # (a person's change included); a configured scope still decides
        # for rows nobody changed.
        g["paid"] = g["paid"] or (_is_paid(r["label"], scope, r.get("group", "")) if scope and not _ov
                                  else key in _chan.PAID_KEYS)
        g["rows"].append(dict(r, _changed=bool(_ov)))
    order = {k: i for i, (k, _l) in enumerate(_chan.CHANNELS)}
    chans = sorted(groups.values(), key=lambda g: (order.get(g["key"], 99), -g["sessions"]))
    hi_s = max((g["sessions"] for g in chans), default=0)
    hi_n = max((g["new_users"] for g in chans if g["nu_known"]), default=0)
    hi_k = max((g["key_events"] for g in chans), default=0)

    def _cells(sessions, engaged, key_events, new_users, nu_known, hi_s_, hi_n_, hi_k_):
        rate = (engaged / sessions * 100) if sessions else 0
        return (f"<td class='p-num'{_heat(sessions, hi_s_)}>{sessions:,.0f}</td>"
                + (f"<td class='p-num'{_heat(new_users, hi_n_)}>{new_users:,.0f}</td>" if nu_known else
                   "<td class='p-num muted' title='not collected for this row yet'>&mdash;</td>")
                + f"<td class='p-num'>{rate:.1f}%</td>"
                f"<td class='p-num'{_heat(key_events, hi_k_)}>{key_events:,.0f}</td>")

    body = ""
    for i, g in enumerate(chans):
        tag = "" if g["paid"] else " <span class='tag'>organic</span>"
        n = len(g["rows"])
        if n > 1:
            extra = (f" <button type='button' class='ch-tog' aria-expanded='false' aria-controls='chsub{i}' "
                     f"title='Show the {n} source and medium rows inside this channel'>{n}</button>")
        else:
            one = g["rows"][0]["label"] or ""
            extra = f" <span class='ch-sm'>{html.escape(one)}</span>" if one and one.lower() != _chan.label(g["key"]).lower() else ""
            if g["rows"][0].get("_changed"):
                extra += " <span class='tag'>changed</span>"
        body += (f"<tr class='ch-row{'' if g['paid'] else ' organic'}' data-ch='{g['key']}'>"
                 f"<td><b>{html.escape(_chan.label(g['key']))}</b>{tag}{extra}</td>"
                 + _cells(g["sessions"], g["engaged"], g["key_events"], g["new_users"], g["nu_known"], hi_s, hi_n, hi_k) + "</tr>")
        if n > 1:
            sub_hi_s = max(r["sessions"] for r in g["rows"])
            sub_hi_n = max((r.get("new_users") or 0 for r in g["rows"]), default=0)
            sub_hi_k = max(r["key_events"] for r in g["rows"])
            for r in g["rows"]:
                body += (f"<tr class='ch-sub{'' if g['paid'] else ' organic'}' data-sub='chsub{i}' hidden>"
                         f"<td class='ch-sm'>{html.escape(r['label'])}{' <span class=tag>changed</span>' if r.get('_changed') else ''}</td>"
                         + _cells(r["sessions"], r["engaged"], r["key_events"], r.get("new_users") or 0,
                                  r.get("new_users") is not None, sub_hi_s, sub_hi_n, sub_hi_k) + "</tr>")
    notes = ["Each row is a channel: what the sources reported, grouped the way it is paid for. Meta ads is every Meta paid source and medium "
             "(facebook / paid_social, ig / paid and the rest); the number beside a channel opens its source and medium rows. "
             "Sessions are credited to the session's own source (last click). Google's data driven model lives in GA4's advertising reports; "
             "this page does not restate it."]
    if grouping.get("doc_error"):
        notes.append("This client's own changes to how traffic is grouped could not be read just now, so this table "
                     "uses our grouping.")
    if grouping.get("href"):
        notes.append(f"<a href='{html.escape(grouping['href'], quote=True)}' class='rg-link'>How we group your traffic</a>: "
                     "every source and medium, the group we put it in, the evidence, and GA4's own grouping beside it."
                     + (f" {changed} source and medium {'row was' if changed == 1 else 'rows were'} changed for this client." if changed else ""))
    if not scope:
        notes.append("Paid channels are being detected automatically from "
                     "GA4's channel groups. Set channels in scope in settings "
                     "to limit this to the channels September's manages.")
    if kpi_label and kpi_label != "Key events":
        # Do not label this column with the client's KPI. ga4_traffic is
        # pre-aggregated without eventName, so the figure is EVERY key event on
        # the property, not just theirs. Naming it after their KPI would be a
        # wrong number wearing the right label, which is worse than a coarse
        # number wearing an honest one.
        notes.append(f"This column counts all key events. Splitting out "
                     f"{html.escape(kpi_label)} per channel needs the event "
                     f"dimension added to the traffic extract.")
    note = "".join(f"<p class='foot'>{n}</p>" for n in notes)
    return (f"<h3>By channel</h3><div style='overflow-x:auto'>"
            f"<table class='pages ch-table'><thead><tr>"
            f"<th>Channel</th><th class='p-num'>Sessions</th>"
            f"<th class='p-num'>New users</th><th class='p-num'>Engagement</th>"
            f"<th class='p-num'>Key events</th></tr></thead>"
            f"<tbody>{body}</tbody></table></div>{note}")


# ---------------------------------------------------------------- funnel tree

def fetch_funnel(slug: str, token: str, start, end) -> dict | None:
    """Session and event counts at three scopes: all traffic, channel group,
    and source/medium.

    A SECOND round trip on purpose. The headline, trend and landing pages are
    the parts a client always needs; the tree is the analytical layer. Putting
    it in the same query means a cardinality problem or a missing table takes
    the whole page down, and an empty dashboard is worse than a dashboard
    without a tree. This returns None on any failure and the page carries on.
    """
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    sql = f"""
    WITH t AS (
      SELECT * FROM `{p}.ga4_traffic`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    ),
    e AS (
      SELECT * FROM `{p}.ga4_key_events_by_channel`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    )
    SELECT 'tg' AS kind, sessionDefaultChannelGroup AS label,
           SUM(sessions) AS a, SUM(engagedSessions) AS b FROM t
      GROUP BY label
    UNION ALL
    SELECT 'tc', CONCAT(sessionDefaultChannelGroup, '\t', sessionSourceMedium),
           SUM(sessions), SUM(engagedSessions) FROM t
      GROUP BY 2
    UNION ALL
    SELECT 'eg', CONCAT(sessionDefaultChannelGroup, '\t', eventName),
           SUM(eventCount), NULL FROM e
      GROUP BY 2
    UNION ALL
    SELECT 'ec', CONCAT(sessionDefaultChannelGroup, '\t', sessionSourceMedium,
                        '\t', eventName),
           SUM(eventCount), NULL FROM e
      GROUP BY 2
    UNION ALL
    SELECT * FROM (
      -- The cap belongs to the campaign list ALONE. Written as a bare
      -- ORDER BY ... LIMIT 120 after the last SELECT, it applied to the
      -- whole UNION, and the 120 largest rows were page_view and
      -- form_start rows per source: every paid channel's Qualified_Signup
      -- and purchase rows fell off the end and the tree printed "not
      -- collected yet" for events GA4 had recorded (round 4j, from the
      -- Sep 5 reconciliation). Direct survived only because its rows were
      -- big enough. The funnel rows (tg, tc, eg, ec) are never capped.
      SELECT 'cmp', CONCAT(sessionSource, ' / ', sessionMedium, '\t',
                           IFNULL(sessionCampaignName, '(not set)')),
             SUM(sessions), SUM(keyEvents)
        FROM `{p}.ga4_campaigns`
        WHERE client_slug=@slug AND date BETWEEN @start AND @end
        GROUP BY 2 ORDER BY 3 DESC LIMIT 120
    )
    """
    try:
        rows = _rows(sql, [_p("slug", slug), _p("start", start, "DATE"),
                           _p("end", end, "DATE")], token)
    except Exception:  # noqa: BLE001 - the tree is optional, the page is not
        return None

    f = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731
    out = {"groups": {}, "channels": {}, "ev_group": {}, "ev_chan": {},
           "campaigns": {}, "camp_pages": {}, "j_channel": {}, "j_campaign": {}}
    for r in rows:
        parts = (r["label"] or "").split("\t")
        if r["kind"] == "tg":
            out["groups"][parts[0] or "(not set)"] = {"sessions": f(r["a"]), "engaged": f(r["b"])}
        elif r["kind"] == "tc" and len(parts) == 2:
            out["channels"].setdefault(parts[0], {})[parts[1]] = {
                "sessions": f(r["a"]), "engaged": f(r["b"])}
        elif r["kind"] == "eg" and len(parts) == 2:
            out["ev_group"].setdefault(parts[0], {})[parts[1]] = f(r["a"])
        elif r["kind"] == "ec" and len(parts) == 3:
            out["ev_chan"].setdefault((parts[0], parts[1]), {})[parts[2]] = f(r["a"])
        elif r["kind"] == "cmp" and len(parts) == 2:
            out["campaigns"].setdefault(parts[0], []).append(
                {"name": parts[1], "sessions": f(r["a"]), "key_events": f(r["b"])})
    if not out["groups"]:
        return None

    # Campaign -> landing page needs the campaign column on ga4_landing_pages,
    # which exists only for rows pulled after the extract gained it. Queried
    # separately and guarded: on a table that predates the column this errors,
    # is caught, and the drill-down simply is not offered yet -- a missing
    # level, never a broken page.
    try:
        cp = _rows(f"""
          SELECT sessionCampaignName AS c, landingPagePlusQueryString AS lp,
                 SUM(sessions) AS s, SUM(keyEvents) AS k
          FROM `{p}.ga4_landing_pages`
          WHERE client_slug=@slug AND date BETWEEN @start AND @end
            AND sessionCampaignName IS NOT NULL AND sessionCampaignName != ''
          GROUP BY c, lp
          QUALIFY ROW_NUMBER() OVER (PARTITION BY c ORDER BY SUM(sessions) DESC) <= 5
        """, [_p("slug", slug), _p("start", start, "DATE"), _p("end", end, "DATE")],
            token)
        for r in cp:
            out["camp_pages"].setdefault(r["c"], []).append(
                {"page": r["lp"], "sessions": float(r["s"] or 0),
                 "key_events": float(r["k"] or 0)})
    except Exception:  # noqa: BLE001 - the level appears when its data exists
        pass

    # Journey edges, scoped. "Where do people go next" is only actionable
    # when you know WHOSE journey it is -- the site-wide blend answers nothing
    # anyone can change. Channel edges attach to each source/medium in the
    # tree; campaign edges attach to the campaign that paid for the click.
    try:
        je = _rows(f"""
          -- The client's own hostname is inferred as the MODAL referrer host:
          -- internal navigation outnumbers any single external referrer on any
          -- normal site. Nothing is hardcoded; works for every client.
          WITH raw AS (
            -- Query strings are stripped IN THE GROUPING, not just for
            -- display: /page, /page?_gl=abc and /page?utm_source=x are one
            -- page, and leaving the params in fragments that page into a
            -- dozen 1-view rows. Cleaning only at render time would tidy the
            -- text while the split stayed.
            SELECT NET.HOST(pageReferrer) AS host,
                   sessionSourceMedium AS ch,
                   IFNULL(sessionCampaignName, '') AS camp,
                   REGEXP_REPLACE(REGEXP_REPLACE(pageReferrer,
                       r'^https?://[^/]+', ''), r'[?#].*$', '') AS frm,
                   REGEXP_REPLACE(pagePathPlusQueryString,
                       r'[?#].*$', '') AS nxt,
                   SUM(screenPageViews) AS v
            FROM `{p}.ga4_journeys`
            WHERE client_slug=@slug AND date BETWEEN @start AND @end
              AND pageReferrer LIKE 'http%'
            GROUP BY host, ch, camp, frm, nxt
          ),
          own AS (
            SELECT host FROM raw GROUP BY host ORDER BY SUM(v) DESC LIMIT 1
          ),
          internal AS (
            SELECT * FROM raw
            WHERE host = (SELECT host FROM own) AND frm != '' AND frm != nxt
          ),
          chan_edges AS (
            SELECT 'ch' AS scope, ch AS key, frm, nxt, SUM(v) AS v
            FROM internal GROUP BY key, frm, nxt
            HAVING SUM(v) >= 5    -- a 1-view flow is noise wearing a row
          ),
          camp_edges AS (
            SELECT 'cp' AS scope, camp AS key, frm, nxt, SUM(v) AS v
            FROM internal WHERE camp NOT IN ('', '(not set)')
            GROUP BY key, frm, nxt
            HAVING SUM(v) >= 5
          ),
          both AS (
            SELECT * FROM chan_edges UNION ALL SELECT * FROM camp_edges
          ),
          frm_ranked AS (
            SELECT scope, key, frm, SUM(v) AS fv,
                   ROW_NUMBER() OVER (PARTITION BY scope, key
                                      ORDER BY SUM(v) DESC) AS fr
            FROM both GROUP BY scope, key, frm
          )
          SELECT 'host' AS scope, host AS key, '' AS frm, '' AS nxt, 0 AS v
          FROM own
          UNION ALL
          SELECT b.scope, b.key, b.frm, b.nxt, b.v
          FROM both b JOIN frm_ranked r
            ON r.scope = b.scope AND r.key = b.key AND r.frm = b.frm
          WHERE r.fr <= 10
          QUALIFY ROW_NUMBER() OVER (PARTITION BY b.scope, b.key, b.frm
                                     ORDER BY b.v DESC) <= 3
          ORDER BY b.scope, b.key, r.fv DESC, b.v DESC
        """, [_p("slug", slug), _p("start", start, "DATE"), _p("end", end, "DATE")],
            token)
        for r in je:
            if r["scope"] == "host":
                out["site_host"] = r["key"]
                continue
            bucket = "j_channel" if r["scope"] == "ch" else "j_campaign"
            out.setdefault(bucket, {}).setdefault(r["key"], {}).setdefault(
                r["frm"], []).append({"next": r["nxt"], "views": float(r["v"] or 0)})
    except Exception:  # noqa: BLE001
        pass
    return out


# Platform suffixes clients bolt onto otherwise identical event names.
# "qualified_signup_google" and "qualified_signup_meta" are ONE funnel stage
# measured twice, and a funnel that matches a single exact string calls the
# other one "not collected yet" -- a false statement about real data.
_PLATFORM_TOKENS = {"google", "meta", "fb", "facebook", "ig", "instagram",
                    "ga4", "ga", "web", "app", "ads", "paid", "organic",
                    "site", "v1", "v2", "new", "old", "test"}

# Cross-platform synonyms: the same human act named differently by whoever
# installed the tag. Meta's pixel calls a form submission CompleteRegistration.
_EV_FAMILIES = [
    {"formsubmit", "formsubmission", "completeregistration", "generatelead",
     "leadform", "contactform", "submitapplication", "leadsubmit", "lead"},
    {"signup", "qualifiedsignup", "createaccount", "accountcreated",
     "registrationcomplete", "register", "registration"},
    {"purchase", "ecommercepurchase", "transaction", "ordercomplete",
     "checkoutcomplete", "subscribe", "paymentcomplete"},
]


def _norm_ev(name: str) -> str:
    """An event name reduced to what it MEANS: lowercased, punctuation gone,
    platform tokens dropped. qualified_signup_google -> qualifiedsignup."""
    s = "".join(ch if ch.isalnum() else " " for ch in (name or "").lower())
    return "".join(p for p in s.split() if p not in _PLATFORM_TOKENS)


def _ev_overlap(refs: list, tree: dict | None) -> float:
    """Do these events co-occur, or split cleanly?

    Two events named per platform (qualified_signup_google /
    qualified_signup_meta) fire in DIFFERENT channels -- one session belongs
    to one platform -- so their counts add up. Two events that MIRROR the
    same act (a GA4 form_submit and a pixel CompleteRegistration on the same
    form, or purchase and ecommerce_purchase) fire together everywhere, and
    adding them invents conversions that never happened.

    Channel distribution separates the two cases with data we already hold:
    shared mass is the count present in EVERY event of the stage within the
    same channel. Near zero means disjoint; a large share of the smaller
    event means they travel together. This is evidence, not proof -- two
    events CAN legitimately occur in one channel from different sessions --
    so it picks the safe default and says so, rather than deciding
    silently."""
    if not tree or len(refs) < 2:
        return 0.0
    ev = tree.get("ev_group") or {}
    totals = {r: 0.0 for r in refs}
    shared = 0.0
    for _chan, evs in ev.items():
        vals = []
        for r in refs:
            v = evs.get(r)
            if isinstance(v, dict):
                v = v.get("count")
            v = float(v or 0)
            totals[r] += v
            vals.append(v)
        shared += min(vals)
    small = min(totals.values()) if totals else 0.0
    return (shared / small) if small else 0.0


def _resolve_funnel(cfg: dict, all_events: dict,
                    overrides: dict | None = None,
                    tree: dict | None = None,
                    modes: dict | None = None,
                    mmap: list[dict] | None = None) -> list[dict]:
    """Decide which GA4 event(s) each funnel stage counts.

    Resolution order, most explicit first:
      1. a choice made on the tab (overrides) -- always wins, never guessed at;
      2. the configured event name, plus any sibling that normalises to the
         same meaning (the _google / _meta twins);
      3. if nothing matched at all, the cross-platform synonym family.
    Anything beyond the configured name is FLAGGED as auto-matched, the same
    contract the Meta result-event lens already runs on: guess, then say so."""
    overrides, modes = overrides or {}, modes or {}
    names = list(all_events.keys())
    stems: dict[str, list] = {}
    for n in names:
        stems.setdefault(_norm_ev(n), []).append(n)
    plans = []
    for i, st in enumerate(cfg.get("funnel_steps", [])):
        base, src = st.get("ref"), st.get("source")
        label = st.get("label") or base
        if src == "metric":
            plans.append({"i": i, "label": label, "source": "metric",
                          "refs": [base], "auto": "", "base": base})
            continue
        if i in overrides:
            refs = [n for n in overrides[i] if n in all_events]
            plans.append({"i": i, "label": label, "source": "event",
                          "refs": refs, "auto": "", "base": base,
                          "picked": True})
            continue
        refs, auto = ([base] if base in all_events else []), ""
        stem = _norm_ev(base or "")
        sibs = [n for n in stems.get(stem, []) if n not in refs]
        if sibs:
            refs += sibs
            auto = "matched name variants"
        if not refs and stem:
            fam = next((f for f in _EV_FAMILIES if stem in f), None)
            if fam:
                cand = [n for n in names if _norm_ev(n) in fam]
                if cand:
                    refs, auto = cand, "matched by meaning"
        plans.append({"i": i, "label": label, "source": "event", "refs": refs,
                      "auto": auto, "base": base})
    # Decide how each multi-event stage COMBINES, and record why. The
    # measurement map answers first and supplies its confidence. Shared
    # triggers and aggregate channel patterns do not prove deduplication.
    # The channel-pattern heuristic is the inferred fallback.
    try:
        from src import measurement as _mm
    except ImportError:  # container layout
        import measurement as _mm  # type: ignore
    for pl in plans:
        pl["overlap"], pl["combine"], pl["why"], pl["confidence"] = 0.0, "sum", "", "inferred"
        if pl["source"] != "event":
            pl["confidence"] = "fact"
            continue
        # A single event the map knows still carries its provenance.
        if mmap and len(pl["refs"]) == 1:
            a = _mm.act_of(mmap, pl["refs"][0])
            if a and a["confidence"] == "fact" and not a["paused"]:
                pl["confidence"], pl["provenance"] = "fact", a["provenance"]
                pl["twins"] = [f"{t['source']}:{t['event_name']}" for t in a["twins"]]
        if len(pl["refs"]) < 2:
            continue
        ov = _ev_overlap(pl["refs"], tree)
        pl["overlap"] = ov
        chosen = modes.get(pl["i"])
        rule = _mm.funnel_rule(mmap, pl["refs"]) if mmap else None
        if chosen in ("sum", "max"):
            pl["combine"], pl["why"] = chosen, "you chose this"
            pl["confidence"] = "manual"
        elif rule:
            # Carry the map's certainty. A maximum is an estimate, never
            # event-level deduplication.
            pl["combine"], pl["why"], pl["confidence"] = rule["combine"], rule["why"], rule.get("confidence", "fact")
        elif ov >= 0.25:
            pl["combine"] = "max"
            pl["why"] = ("these events travel together in the same channels, "
                         "so they look like two names for one act &mdash; "
                         "showing the largest, not the sum")
        else:
            pl["why"] = ("low shared count across channels; the sum is an estimate "
                         "and can include repeated people or outcomes")
    return plans


def _steps(plans: list[dict], sessions: float, engaged: float,
           events: dict) -> list[dict]:
    """Resolve a funnel plan against one scope's numbers. A stage counting
    several events uses the plan's sum or maximum. These are event counts;
    aggregate counts alone do not identify unique people or outcomes."""
    metric = {"sessions": sessions, "engagedSessions": engaged}
    out = []
    for pl in plans:
        if pl["source"] == "metric":
            val = metric.get(pl["refs"][0] if pl["refs"] else "")
        else:
            found = []
            for ref in pl["refs"]:
                v = events.get(ref)
                # Two callers, two shapes: the blended query returns
                # {event: {count, key_events}}, the tree {event: count}.
                if isinstance(v, dict):
                    v = v.get("count")
                if v is not None:
                    found.append(float(v))
            # Follow the configured aggregation; neither arithmetic
            # operation establishes event-level deduplication.
            val = (None if not found else
                   (max(found) if pl.get("combine") == "max" else sum(found)))
        out.append({"label": pl["label"], "value": val, "missing": val is None,
                    "refs": pl.get("refs", []), "auto": pl.get("auto", ""),
                    "source": pl.get("source", "event")})
    return out


def _stage_picker(plans: list[dict], all_events: dict) -> str:
    """Every event stage becomes a dropdown of the events GA4 actually has,
    with counts. A stage that resolves to nothing stops being a dead end
    ("not collected yet") and becomes the place you fix it."""
    ranked = sorted(all_events.items(),
                    key=lambda kv: -( (kv[1] or {}).get("count", 0)
                                      if isinstance(kv[1], dict)
                                      else float(kv[1] or 0)))
    chips, multi = "", False
    for pl in plans:
        if pl["source"] != "event":
            continue
        refs = pl["refs"]
        if len(refs) > 1:
            multi = True
        seed = ",".join(refs)
        cur = (", ".join(html.escape(r) for r in refs)
               if refs else "<i>nothing matched</i>")
        opts = ""
        for name, val in ranked:
            n = ((val or {}).get("count", 0) if isinstance(val, dict)
                 else float(val or 0))
            on = name in refs
            opts += (f"<a class='fsopt{' on' if on else ''}' href='#' "
                     f"onclick=\"fsT('fs{pl['i']}','"
                     f"{html.escape(name, quote=True)}','"
                     f"{html.escape(seed, quote=True)}');return false\">"
                     f"<span>{'&#10003;' if on else '&#43;'}</span>"
                     f"{html.escape(name)}<em>{n:,.0f}</em></a>")
        flag = (f"<span class='fsauto' title='auto-matched, not configured'>"
                f"auto &middot; {pl['auto']}</span>" if pl["auto"] else "")
        if pl.get("source") == "event" and pl.get("refs"):
            conf = pl.get("confidence") or "inferred"
            flag += (f"<span class='fsconf fsconf-{conf}' title='"
                     + {"fact": "read from the live GTM container: this is how the event is built",
                        "inferred": "estimated from available evidence; event overlap is not verified",
                        "manual": "a person chose this"}[conf]
                     + f"'>{ {'fact': 'verified', 'inferred': 'inferred', 'manual': 'chosen'}[conf] }</span>")
        rule = ""
        if len(refs) > 1:
            other = "max" if pl.get("combine") == "sum" else "sum"
            word = ("added together" if pl.get("combine") == "sum"
                    else "largest count estimate")
            ovtxt = (" &middot; overlap %.0f%%" % (pl.get("overlap", 0) * 100)
                     if pl.get("overlap") else "")
            rule = (f"<div class='fsrule'><b>{word}</b> &mdash; "
                    f"{pl.get('why', '')}{ovtxt} "
                    f"<a href='#' onclick=\"qp('fm{pl['i']}','{other}');"
                    f"return false\">use {other}</a></div>")
        chips += (
            f"<details class='mpick fspick'><summary>"
            f"<b>{html.escape(pl['label'])}</b>"
            f"<span class='fscur'>{cur}</span>{flag}</summary>"
            f"<div class='fsmenu'>"
            f"<div class='fsmenu-h'>Count this stage from</div>{opts}"
            f"{rule}"
            f"<p class='fsnote'>Pick one reference event for a direct count. "
            f"Adding events can include repeat outcomes. The largest count "
            f"is an estimate, not deduplication. Trigger configuration and "
            f"channel patterns inform the default; you can switch it.</p></div></details>")
    if not chips:
        return ""
    warn = ("<p class='fsnote'>A stage summing more than one event is "
            "marked in its dropdown.</p>" if multi else "")
    return (f"{_QP_JS}{_FS_JS}<div class='fsbar'><span class='fsbar-l'>stages</span>"
            f"{chips}</div>{warn}")


_FS_JS = (
    "<script>if(!window.fsT){window.fsT=function(k,ev,seed){"
    "var u=new URL(location);"
    "var cur=(u.searchParams.get(k)||seed||'').split(',').filter(Boolean);"
    "if(cur.length===1&&cur[0]==='-'){cur=[];}"
    "var i=cur.indexOf(ev);if(i>=0){cur.splice(i,1);}else{cur.push(ev);}"
    "u.searchParams.set(k,cur.length?cur.join(','):'-');if(window.September){September.visit(u,{preserveScroll:true})}else{location=u};};}"
    "</script>")


def _funnel_bars(steps: list[dict], benchmark: list[dict] | None = None) -> str:
    """One funnel.

    The bar encodes STEP TO STEP RETENTION, not absolute magnitude. Scaling
    every bar to the first step is what made the old version useless: at 348
    out of 31,585 the bar is 1.1% of the width, so the steps that actually
    matter are the ones you cannot see. Here every bar is full width and split
    into what continued and what was lost, so the last step is exactly as
    legible as the first.

    The loss is stated as a count, not only a rate. "12,318 people left" is a
    thing you can act on; "61%" is a statistic about it.
    """
    if sum(1 for s in steps if not s["missing"]) < 2:
        return "<p class='foot'>Not enough of this funnel is collected yet to show a drop.</p>"
    # Layout rules that make the flow read top-to-bottom without thought:
    #   * The label sits ABOVE its bar. With the label underneath, a scanning
    #     eye pairs each bar with the label above it -- one step off, every
    #     step, which is exactly the "which is top, which is bottom" confusion.
    #   * Steps are numbered in circles on a connecting rail, so order is
    #     stated, not inferred.
    #   * Each step says what it is measured AGAINST ("of Sessions"), because
    #     a percentage without its denominator is the other half of the same
    #     confusion.
    rows, prev, prev_label, i = "", None, None, -1
    prev_i = 0
    for st in steps:
        i += 1
        n = i + 1
        if st["missing"]:
            rows += (f"<div class='fstep'><span class='stepno'>{n}</span>"
                     f"<div class='fmeta'><b>{html.escape(st['label'])}</b>"
                     f"<span class='muted'>not collected yet</span></div>"
                     f"<div class='fbar missing'></div></div>")
            continue
        v = st["value"]
        if prev is None:
            rows += (f"<div class='fstep'><span class='stepno'>{n}</span>"
                     f"<div class='fmeta'><b>{html.escape(st['label'])}</b>"
                     f"<span>{v:,.0f}</span>"
                     f"<span class='muted'>everyone starts here</span></div>"
                     f"<div class='fbar'><span class='kept' style='width:100%'>"
                     f"</span></div></div>")
            prev, prev_label = v, st["label"]
            prev_i = i
            continue
        kept = (v / prev * 100) if prev else 0
        lost = max(prev - v, 0)
        # Two kinds of step, two vocabularies. A metric step (engaged
        # sessions out of sessions) is a subset of the step before: those
        # sessions continued, the rest were lost. An event step is a count
        # of events in the window, not the same people in order: 200 forms
        # and 10 purchases says how many of each happened, not that 190
        # people left. The words follow the evidence.
        subset = st.get("source") == "metric" and steps[i - 1].get("source") == "metric"
        kept_word = f"{v:,.0f} continued" if subset else f"{v:,.0f} recorded"
        lost_word = f"{lost:,.0f} lost" if subset else f"{lost:,.0f} fewer than {html.escape(prev_label or 'the step before')}"
        # The dropped share is painted, not left as empty track: the loss IS
        # the message, and blank space reads as "nothing here".
        dropped = f"<span class='dropped' style='width:{100 - kept:.1f}%'></span>"
        mark = ""
        if benchmark and i < len(benchmark) and not benchmark[i]["missing"]:
            bp = benchmark[prev_i]["value"] if not benchmark[prev_i]["missing"] else None
            if bp:
                site = benchmark[i]["value"] / bp * 100
                if abs(kept - site) >= 1:
                    cls = "up" if kept > site else "down"
                    mark = (f"<span class='bench {cls}'>vs {site:.1f}% site-wide</span>")
        rows += (f"<div class='fstep'><span class='stepno'>{n}</span>"
                 f"<div class='fmeta'><b>{html.escape(st['label'])}</b>"
                 f"<span>{kept_word}</span>"
                 f"<span class='muted'>{kept:.1f}% of "
                 f"{html.escape(prev_label or 'previous')}</span>"
                 f"<span class='lost'>{lost_word}</span>{mark}</div>"
                 f"<div class='fbar'>"
                 f"<span class='kept' style='width:{kept:.1f}%'></span>{dropped}</div>"
                 f"</div>")
        prev, prev_label = v, st["label"]
        prev_i = i
    note = ""
    if any(st.get("source") != "metric" for st in steps):
        note = ("<p class='foot'>Event steps count events in the window, not the same people in order: "
                "a person can submit twice, or buy weeks after applying. Sessions and engaged sessions are "
                "the same sessions, so only those steps read as a share that carried on.</p>")
    return f"<div class='funnel'>{rows}</div>{note}"


def _leaks(plans: list[dict], top: list[dict], tree: dict) -> list[dict]:
    """Rank channel-group leaks by EXCESS loss against the site baseline.

    Excess loss = how many more visitors this group lost at this step than it
    would have lost performing at the site-wide rate. Raw loss counts would
    just rank the biggest channels; raw rates would rank the tiniest ones. A
    97% loss on 9,100 sessions and a 97% loss on 40 sessions are not the same
    finding, and excess-vs-baseline is the number that says so.

    Groups under 100 sessions at the step are skipped: a rate on that little
    traffic is noise, and a "bottleneck" computed from noise is worse than
    silence. No cause is attributed anywhere -- the data knows WHERE the leak
    is, never WHY, and a fabricated why in front of a client is worse than
    none.
    """
    site = {}
    for i in range(1, len(top)):
        a, b = top[i - 1], top[i]
        if not (a["missing"] or b["missing"]) and a["value"]:
            site[i] = b["value"] / a["value"]

    out = []
    for gname, g in tree["groups"].items():
        steps = _steps(plans, g["sessions"], g["engaged"],
                       tree["ev_group"].get(gname, {}))
        for i in range(1, len(steps)):
            a, b = steps[i - 1], steps[i]
            if a["missing"] or b["missing"] or i not in site:
                continue
            prev = a["value"] or 0
            if prev < 100:
                continue
            kept = (b["value"] / prev) if prev else 0
            if site[i] > 1 or kept > 1:
                continue
            excess = prev * (site[i] - kept)
            if excess <= 0:
                continue
            out.append({"group": gname, "step": b["label"], "prev": prev,
                        "lost": prev - b["value"], "kept_pct": kept * 100,
                        "site_pct": site[i] * 100, "excess": excess})
    return sorted(out, key=lambda d: -d["excess"])


def _leak_banner(leaks: list[dict]) -> str:
    """Section 3's headline: the single worst leak, as a sentence.

    Clients scan before they read, and nobody scans a tree. The tree below is
    the evidence; this is the finding.
    """
    if not leaks:
        return ""
    w = leaks[0]
    return (
        "<div class='card leak'><div class='leak-k'>Primary bottleneck</div>"
        f"<p><b>{html.escape(w['group'])}</b> lost {w['lost']:,.0f} of "
        f"{w['prev']:,.0f} visitors at <b>{html.escape(w['step'])}</b> &mdash; "
        f"{100 - w['kept_pct']:.1f}% of its traffic, against "
        f"{100 - w['site_pct']:.1f}% lost site-wide. That is roughly "
        f"{w['excess']:,.0f} more visitors than the site baseline would have "
        f"lost.</p></div>")


def _heatmap(plans: list[dict], top: list[dict], tree: dict) -> str:
    """Channel group x funnel step, each cell the step's retention.

    The accordion answers "walk me through one channel"; this answers "show me
    every channel at once", and the second question is the one an operator
    asks first. Cells carry the number and a glyph -- colour is reinforcement,
    never the message (a colourblind reader and a printed page both survive).

    Badge rule: a cell more than 50% below the site-wide rate for that step is
    flagged; at or above baseline is good; between is left unbadged. The site
    row is printed first so the baseline is visible rather than implied.
    """
    site_steps = [st for st in top if not st["missing"]]
    if len(site_steps) < 2 or not tree["groups"]:
        return ""
    labels = [st["label"] for st in site_steps]

    def rates(steps):
        r = {}
        for i in range(1, len(steps)):
            a, b = steps[i - 1], steps[i]
            if not (a["missing"] or b["missing"]) and a["value"]:
                r[b["label"]] = b["value"] / a["value"] * 100
        return r

    site = rates(top)
    head = "<th>Channel group</th><th class='p-num'>Sessions</th>" + "".join(
        f"<th class='p-num'>&rarr; {html.escape(l)}</th>" for l in labels[1:])

    def row(name, sessions, r, is_site=False, small=False):
        cells = f"<td>{name}</td><td class='p-num'>{sessions:,.0f}</td>"
        weakest, weakest_ratio = None, 1e9
        for l in labels[1:]:
            v, sv = r.get(l), site.get(l)
            if v is None:
                cells += "<td class='p-num muted'>&mdash;</td>"
                continue
            badge = ""
            if not is_site and sv:
                ratio = v / sv
                if ratio < weakest_ratio:
                    weakest_ratio, weakest = ratio, l
                if small:
                    pass          # too little traffic to accuse or praise
                elif ratio < 0.5:
                    badge = " hm-bad"
                elif ratio >= 1:
                    badge = " hm-good"
            glyph = "&#9660; " if "hm-bad" in badge else ""
            cells += (f"<td class='p-num hm{badge}' title='site-wide: "
                      f"{sv:.1f}%'>{glyph}{v:.1f}%</td>")
        return cells, (weakest if not is_site and weakest_ratio < 0.5 else None)

    site_cells, _ = row("<b>All traffic</b>", top[0]["value"] or 0, site, is_site=True)
    body = f"<tr class='hm-site'>{site_cells}<td class='muted'>baseline</td></tr>"
    all_groups = list(tree["groups"])
    for gname, g in sorted(tree["groups"].items(), key=lambda kv: -kv[1]["sessions"]):
        if not g["sessions"]:
            continue
        small = g["sessions"] < 100
        steps = _steps(plans, g["sessions"], g["engaged"],
                       tree["ev_group"].get(gname, {}))
        dot = (f"<span class='dot' style='background:"
               f"{_cat_color(gname, all_groups)}'></span>")
        cells, weakest = row(dot + html.escape(gname), g["sessions"], rates(steps),
                             small=small)
        tail = ("<td class='muted'>low traffic</td>" if small else
                f"<td class='err'>&#9660; {html.escape(weakest)}</td>" if weakest
                else "<td class='muted'>no low ratio flagged</td>")
        body += f"<tr>{cells}{tail}</tr>"
    return ("<h3>Leak map</h3><p class='foot'>Sessions to Engaged sessions is a continuation rate. "
            "Later cells compare event counts in the same window, not the same people in sequence; ratios can exceed 100%. "
            "Flagged when under half the site-wide ratio.</p>"
            "<div style='overflow-x:auto'><table class='pages hm-table'><thead>"
            f"<tr>{head}<th>Weakest step</th></tr></thead>"
            f"<tbody>{body}</tbody></table></div>")


def _campaigns_block(cname: str, tree: dict, kpi_label: str) -> str:
    """The campaign level inside one source/medium, with each campaign's top
    landing pages when the data exists. This is the drill a channel table
    cannot give: THE channel is fine, THE campaign inside it is the problem.

    Key events per campaign are all key events -- ga4_campaigns has no
    eventName split -- so the column says Key events, not the client's KPI.
    Same honesty rule as the channel table: a coarse number wearing an honest
    label beats a wrong number wearing the right one.
    """
    camps = tree.get("campaigns", {}).get(cname, [])
    if not camps:
        return ""
    hi = max(c["sessions"] for c in camps) or 1
    rows = ""
    for c in camps[:8]:
        pages = ""
        for pg in tree.get("camp_pages", {}).get(c["name"], [])[:5]:
            pages += (f"<div class='cp'><span class='cp-page' title='{html.escape(pg['page'])}'>"
                      f"{html.escape(pg['page'][:60])}</span>"
                      f"<span class='muted'>{pg['sessions']:,.0f} sessions &middot; "
                      f"{pg['key_events']:,.0f} key events</span></div>")
        if pages:
            pages = f"<div class='cp-list'>{pages}</div>"
        rows += (f"<div class='camp'><div class='camp-bar'>"
                 f"<span style='width:{c['sessions'] / hi * 100:.1f}%'></span></div>"
                 f"<div class='camp-meta'><b title='{html.escape(c['name'])}'>"
                 f"{html.escape(c['name'][:70])}</b>"
                 f"<span>{c['sessions']:,.0f} sessions</span>"
                 f"<span class='muted'>{c['key_events']:,.0f} key events</span></div>"
                 f"{pages}</div>")
    return f"<div class='camps'><h5>Campaigns</h5>{rows}</div>"


def _journey_block(journeys: dict, heading: str = "", rows: int = 2) -> str:
    """One scope's journey: from its biggest pages, where the next view went.

    Rendered INSIDE the channel or campaign it belongs to, never as a
    site-wide blend -- "people go to the form" is useless until you know which
    traffic does it and which does not. Shares are of onward views from that
    page: the Data API exposes edges, not full ordered paths.
    """
    if not journeys:
        return ""
    blocks = ""
    for frm, nexts in list(journeys.items())[:max(rows, 1)]:
        total = sum(n["views"] for n in nexts) or 1
        steps = ""
        for n in nexts:
            steps += (f"<div class='jn'><span class='jn-arrow'>&rarr;</span>"
                      f"<span class='jn-page' title='{html.escape(n['next'])}'>"
                      f"{html.escape(n['next'][:56])}</span>"
                      f"<span class='jn-bar'><span style='width:"
                      f"{n['views'] / total * 100:.0f}%'></span></span>"
                      f"<span class='p-num'>{n['views'] / total * 100:.0f}%</span></div>")
        blocks += (f"<div class='jfrom'><b title='{html.escape(frm)}'>from "
                   f"{html.escape(frm[:60])}</b>{steps}</div>")
    head = f"<h5>{html.escape(heading)}</h5>" if heading else ""
    return f"<div class='jblock'>{head}{blocks}</div>"


def _exec_strip(data: dict, cfg: dict, window: int) -> str:
    """Three sentences before any chart: scale, bottleneck, timing.

    Every claim is computed from figures already on the page -- the strip is a
    SUMMARY, never a new source of numbers, so it can never disagree with the
    charts below it. No dollar figures: revenue-per-conversion is data nobody
    has provided, and an executive summary is the worst possible place for an
    invented number to live.
    """
    cur, pri = data.get("current", {}), data.get("prior", {})
    bullets = []

    # Scale: sessions delta + the largest channel, named as what it is.
    if cur.get("sessions"):
        chans = data.get("channels", [])
        top_ch = max(chans, key=lambda c: c["sessions"]) if chans else None
        if pri.get("sessions"):
            pct = (cur["sessions"] - pri["sessions"]) / pri["sessions"] * 100
            arrow = "&#9650;" if pct >= 0 else "&#9660;"
            scale = (f"<b>Scale</b> &middot; Sessions {arrow} {abs(pct):.0f}% vs the "
                     f"prior {window} days ({_num(cur['sessions'])} total)")
        else:
            scale = f"<b>Scale</b> &middot; {_num(cur['sessions'])} sessions this period"
        if top_ch:
            scale += (f"; largest channel: {html.escape(top_ch['label'])} "
                      f"({_num(top_ch['sessions'])})")
        bullets.append((scale, ""))

    # Bottleneck: the device gap when it fires, in people and rates.
    # Said only when the comparison has evidence behind it: each device
    # with at least 100 sessions and at least 20 key events between them,
    # the share stated as measured (a majority only when it is one), and
    # the reading offered as a hypothesis to check, never as the cause.
    # Aggregate device rates cannot see why mobile converted less.
    devs = {r["label"].lower(): r for r in data.get("devices", [])}
    m, d = devs.get("mobile"), devs.get("desktop")
    if (m and d and (m.get("sessions") or 0) >= 100 and (d.get("sessions") or 0) >= 100
            and d.get("key_events") and (m.get("key_events", 0) + d["key_events"]) >= 20):
        m_cr = m["key_events"] / m["sessions"]
        d_cr = d["key_events"] / d["sessions"]
        total = cur.get("sessions") or (m["sessions"] + d["sessions"])
        share = m["sessions"] / total if total else 0
        if d_cr > 0 and m_cr < d_cr * 0.6:
            share_words = ("the majority of traffic" if share > 0.5
                           else f"{share * 100:.0f}% of traffic")
            bullets.append((
                f"<b>Bottleneck</b> &middot; Mobile fires {m_cr:.2f} key events per "
                f"session vs desktop's {d_cr:.2f}, on {share_words} &mdash; worth checking "
                f"the mobile landing pages first; the rate gap is measured, the reason is not", "err"))

    # Timing: the peak conversion window, straight from the matrix.
    grid = {}
    for r in data.get("hours", []):
        try:
            key = (int(float(r["dow"])), int(float(r["hour"])))
        except (ValueError, TypeError):
            continue
        grid[key] = grid.get(key, 0) + r["key_events"]
    if grid:
        (pd, ph), pk = max(grid.items(), key=lambda kv: kv[1])
        if pk > 0:
            days = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday",
                    "Friday", "Saturday"]
            bullets.append((
                f"<b>Timing</b> &middot; {days[pd]} {ph:02d}:00 is the peak "
                f"conversion window ({pk:,.0f} key events in {window} days)", "pos"))

    if not bullets:
        return ""
    items = "".join(f"<li class='{cls}'>{txt}</li>" for txt, cls in bullets[:3])
    return (f"<div class='card exec'><div class='exec-k'>Executive summary</div>"
            f"<ul>{items}</ul></div>")


def _hour_heatmap(rows: list[dict]) -> str:
    """7x24 acquisition matrix: WHEN the traffic and the conversions happen.

    Shading carries ONE metric (sessions, single-hue intensity); conversions
    are marked, not shaded -- two metrics fighting over one colour channel is
    how heatmaps lie. The peak-conversion cells get an emerald ring and the
    caption names them, because "Tuesday 2pm" is the sentence a client repeats
    to justify day-parting. No CPA figures: no spend data exists yet, and an
    invented dollar number would poison the one insight this grid earns.
    """
    if not rows:
        return ""
    grid = {}
    for r in rows:
        try:
            d, h = int(float(r["dow"])), int(float(r["hour"]))
        except (ValueError, TypeError):
            continue
        cell = grid.setdefault((d, h), {"s": 0.0, "k": 0.0})
        cell["s"] += r["sessions"]
        cell["k"] += r["key_events"]
    if not grid:
        return ""
    hi = max(c["s"] for c in grid.values()) or 1
    top_k = sorted(grid.items(), key=lambda kv: -kv[1]["k"])[:3]
    peak_cells = {kv[0] for kv in top_k if kv[1]["k"] > 0}
    days = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]

    head = "<div class='hm-row hm-head'><span class='hm-day'></span>" + "".join(
        f"<span class='hm-h'>{h if h % 4 == 0 else ''}</span>" for h in range(24)
    ) + "</div>"
    body = ""
    for d in range(7):
        cells = ""
        for h in range(24):
            c = grid.get((d, h), {"s": 0, "k": 0})
            a = 0.05 + 0.75 * (c["s"] / hi)
            ring = " hm-peak" if (d, h) in peak_cells else ""
            cells += (f"<span class='hm-cell{ring}' style='background:"
                      f"rgba(63,131,232,{a:.2f})' title='{days[d]} {h:02d}:00 "
                      f"&middot; {c['s']:,.0f} sessions &middot; "
                      f"{c['k']:,.0f} key events'></span>")
        body += f"<div class='hm-row'><span class='hm-day'>{days[d]}</span>{cells}</div>"
    peaks = ", ".join(f"{days[d]} {h:02d}:00" for (d, h) in sorted(peak_cells))
    cap = (f"<p class='foot'>Emerald rings mark the top conversion windows: "
           f"{peaks}.</p>" if peak_cells else "")
    tz = ("<p class='foot'>Hours are in the GA4 property's reporting timezone "
          "&mdash; the same clock the client's Analytics uses, safe for "
          "ad-schedule day-parting.</p>")
    return (f"<h3>When people show up</h3><div class='hmx'>{head}{body}</div>{cap}{tz}")


def _sankey(flows: list[dict]) -> str:
    """Channel -> landing page as a ribbon stream. Built from EXACT session
    counts (both dimensions on one row), so ribbon widths are data, not vibes.

    Deliberate limits that keep it honest: top 5 channels and top 6 pages by
    volume, everything else pooled into a labelled "other flows" figure rather
    than silently dropped -- a flow diagram that hides half the traffic reads
    as the whole story. Colour follows the channel (identity), width follows
    sessions (magnitude).
    """
    if len(flows) < 3:
        return ""
    from collections import defaultdict
    ch_tot, pg_tot = defaultdict(float), defaultdict(float)
    for r in flows:
        ch_tot[r["channel"]] += r["sessions"]
        pg_tot[r["page"]] += r["sessions"]
    chans = [c for c, _ in sorted(ch_tot.items(), key=lambda kv: -kv[1])[:5]]
    pages = [p_ for p_, _ in sorted(pg_tot.items(), key=lambda kv: -kv[1])[:6]]
    kept = [r for r in flows if r["channel"] in chans and r["page"] in pages]
    if len(kept) < 3:
        return ""
    total = sum(r["sessions"] for r in flows)
    shown = sum(r["sessions"] for r in kept)

    W, PAD, NW = 980, 8, 200
    GAPY = 10
    scale_total = max(sum(ch_tot[c] for c in chans), sum(pg_tot[p_] for p_ in pages))
    H = 380
    usable = H - 2 * PAD - GAPY * (max(len(chans), len(pages)) - 1)
    px = usable / scale_total  # sessions -> pixels

    # node positions
    ly, l_pos = PAD, {}
    for c in chans:
        h = max(ch_tot[c] * px, 4)
        l_pos[c] = [ly, h, ly]     # top, height, running fill cursor
        ly += h + GAPY
    ry, r_pos = PAD, {}
    for p_ in pages:
        h = max(pg_tot[p_] * px, 4)
        r_pos[p_] = [ry, h, ry]
        ry += h + GAPY

    universe = sorted(chans)
    x0, x1 = NW, W - NW
    by_chan: dict = {}
    for r in sorted(kept, key=lambda r: -r["sessions"]):
        by_chan.setdefault(r["channel"], []).append(r)
    ribbons = ""
    for r in sorted(kept, key=lambda r: -r["sessions"]):
        h = max(r["sessions"] * px, 2)
        sy = l_pos[r["channel"]][2]; l_pos[r["channel"]][2] += h
        ty = r_pos[r["page"]][2]; r_pos[r["page"]][2] += h
        cx = (x0 + x1) / 2
        colour = _cat_color(r["channel"], universe)
        d = (f"M{x0},{sy:.1f} C{cx},{sy:.1f} {cx},{ty:.1f} {x1},{ty:.1f} "
             f"L{x1},{ty + h:.1f} C{cx},{ty + h:.1f} {cx},{sy + h:.1f} "
             f"{x0},{sy + h:.1f} Z")
        gi = sorted(by_chan).index(r["channel"])
        ribbons += (f"<path class='skr skr-{gi}' d='{d}' fill='{colour}' "
                    f"opacity='0.42'>"
                    f"<title>{html.escape(r['channel'])} &rarr; "
                    f"{html.escape(r['page'])} &middot; "
                    f"{r['sessions']:,.0f} sessions &middot; "
                    f"{r['key_events']:,.0f} key events</title></path>")

    nodes = ""
    for c in chans:
        top, h, _ = l_pos[c]
        colour = _cat_color(c, universe)
        gi = sorted(by_chan).index(c) if c in by_chan else -1
        nodes += (f"<rect class='skn skr-{gi}' x='{NW - 6}' y='{top:.1f}' "
                  f"width='6' height='{h:.1f}' rx='2' fill='{colour}'/>"
                  f"<text x='{NW - 14}' y='{top + h / 2 + 4:.1f}' class='sk-l' "
                  f"text-anchor='end'>{html.escape(c[:24])} &middot; "
                  f"{_num(ch_tot[c])}</text>")
    for p_ in pages:
        top, h, _ = r_pos[p_]
        nodes += (f"<rect x='{x1}' y='{top:.1f}' width='6' height='{h:.1f}' "
                  f"rx='2' style='fill:var(--sknode)'/>"
                  f"<text x='{x1 + 14}' y='{top + h / 2 + 4:.1f}' class='sk-l'>"
                  f"{html.escape(p_[:30])} &middot; {_num(pg_tot[p_])}</text>")

    other = ("" if shown >= total * 0.98 else
             f"<p class='foot'>{total - shown:,.0f} sessions flow through "
             f"smaller channel&ndash;page pairs not drawn here.</p>")
    # Hover focus with zero JS: hovering anywhere on the diagram dims all
    # ribbons; the hovered channel group (matched by class) comes back up.
    focus_css = "".join(
        f".sankey:has(.skr-{i}:hover) .skr:not(.skr-{i})" +
        "{opacity:.12;transition:opacity .15s}"
        for i in range(len(by_chan)))
    return (f"<style>{focus_css}</style>"
            "<h3>Traffic flow &middot; channel &rarr; landing page</h3>"
            f"<div style='overflow-x:auto'><svg viewBox='0 0 {W} {int(H)}' "
            f"style='min-width:680px' "
            f"class='sankey' role='img' aria-label='Sessions flowing from "
            f"channels to landing pages'>{ribbons}{nodes}</svg></div>{other}")


def _demographics(rows: list[dict]) -> str:
    """Age as ordered bars, gender as a donut -- the split the reference
    dashboards got backwards. Seven age brackets have an ORDER, and a pie
    destroys order; two or three genders are parts of a whole, which is the
    one job a donut does well. 'unknown' is shown, not hidden: with Signals
    thresholding it is often the biggest bucket, and hiding it would present
    the known slice as the whole audience.
    """
    rows = [r for r in rows if r.get("users")]
    if not rows:
        return ""
    ages: dict = {}
    genders: dict = {}
    for r in rows:
        a = r["age"] or "unknown"
        g = (r["gender"] or "unknown").lower()
        ages[a] = ages.get(a, 0) + r["users"]
        genders[g] = genders.get(g, 0) + r["users"]

    order = ["18-24", "25-34", "35-44", "45-54", "55-64", "65+", "unknown"]
    ordered = [(a, ages[a]) for a in order if a in ages] + \
              [(a, v) for a, v in ages.items() if a not in order]
    hi = max(v for _, v in ordered) or 1
    bars = ""
    for a, v in ordered:
        bars += (f"<div class='age'><span class='age-l'>{html.escape(a)}</span>"
                 f"<span class='age-bar'><span style='width:{v / hi * 100:.1f}%'>"
                 f"</span></span><span class='p-num'>{v:,.0f}</span></div>")

    gtotal = sum(genders.values()) or 1
    universe = sorted(genders)
    R, C = 40, 2 * math.pi * 40
    off, arcs, legend = 0.0, "", ""
    GAP = 2.4
    for g in sorted(genders, key=lambda k: -genders[k]):
        frac = genders[g] / gtotal
        dash = max(frac * C - GAP, 0.8)
        colour = _cat_color(g, universe)
        arcs += (f"<circle r='{R}' cx='52' cy='52' fill='none' stroke='{colour}' "
                 f"stroke-width='16' stroke-dasharray='{dash:.1f} {C - dash:.1f}' "
                 f"stroke-dashoffset='{-(off + GAP / 2):.1f}' transform='rotate(-90 52 52)'>"
                 f"<title>{html.escape(g)}: {genders[g]:,.0f} ({frac * 100:.1f}%)</title>"
                 f"</circle>")
        off += frac * C
        legend += (f"<div class='dl'><span class='dot' style='background:{colour}'>"
                   f"</span><b>{html.escape(g)}</b> {frac * 100:.1f}%</div>")
    return ("<h3>Demographics</h3>"
            "<p class='foot'>Measured in sessions. 'Unknown' is real and "
            "usually the largest group: GA4 only knows age and gender for "
            "people signed into Google with ad personalisation on.</p>"
            "<div class='demo-grid'>"
            f"<div><h5>Age</h5>{bars}</div>"
            f"<div><h5>Gender</h5><div class='donutrow'>"
            f"<svg viewBox='0 0 104 104' class='donut sm' role='img' "
            f"aria-label='Users by gender'>{arcs}</svg>"
            f"<div class='donut-legend'>{legend}</div></div></div></div>")


def _customer_journey(tree: dict, jopts: dict | None = None) -> str:
    """Channel -> campaign -> URL -> next steps, with the reader in control.

    The first live render produced 175 channel blocks, because every referral
    domain earns a source/medium and each one faithfully got a section --
    completeness that made the section unreadable. Now: top channels by onward
    movement by default (capped), a channel picker to isolate one, and a rows
    control for how many starting pages each shows. Server-rendered form, no
    JavaScript, same as the date pills.
    """
    j_chan = tree.get("j_channel", {})
    if not j_chan:
        return ""
    jopts = jopts or {}
    sel = jopts.get("chan") or ""
    rows = int(jopts.get("rows") or 2)
    j_camp = tree.get("j_campaign", {})
    campaigns = tree.get("campaigns", {})

    def _vol(d):
        return sum(n["views"] for nexts in d.values() for n in nexts)

    ordered = sorted(j_chan, key=lambda c: -_vol(j_chan[c]))
    show = [sel] if sel in j_chan else ordered[:6]

    controls = ""
    if jopts.get("action"):
        opts = "<option value=''>Top 6 channels</option>" + "".join(
            f"<option value='{html.escape(c)}'"
            f"{' selected' if c == sel else ''}>{html.escape(c)}</option>"
            for c in ordered[:40])
        ropts = "".join(f"<option value='{n}'{' selected' if n == rows else ''}>"
                        f"{n} page{'s' if n > 1 else ''} each</option>"
                        for n in (1, 2, 3, 5, 10))
        controls = (f"<form method='get' action='{jopts['action']}' class='jctl'>"
                    f"{jopts.get('hidden', '')}"
                    f"<select name='jchan'>{opts}</select>"
                    f"<select name='jrows'>{ropts}</select>"
                    f"<button class='rangego' type='submit'>Apply</button></form>")

    body = ""
    for cname in show:
        edges = j_chan.get(cname, {})
        if not edges:
            continue
        camp_bits = ""
        for camp in campaigns.get(cname, []):
            cj = j_camp.get(camp["name"], {})
            if not cj:
                continue
            camp_bits += (
                f"<details class='tnode sub'><summary>"
                f"{html.escape(camp['name'][:70])} &middot; "
                f"{camp['sessions']:,.0f} sessions</summary>"
                f"{_journey_block(cj, rows=rows)}</details>")
        body += (
            f"<details class='tnode'{' open' if sel else ''}>"
            f"<summary>{html.escape(cname)} &middot; "
            f"{_vol(edges):,.0f} onward views</summary>"
            f"{_journey_block(edges, rows=rows)}"
            + (f"<div class='jsub'><h5>By campaign</h5>{camp_bits}</div>"
               if camp_bits else "")
            + "</details>")
    if not body:
        return ""
    more = ("" if sel or len(ordered) <= 6 else
            f"<p class='foot'>{len(ordered) - 6} more channels in the picker "
            "above.</p>")
    return ("<div class='card'><h3 style='margin-top:0'>Customer journey</h3>"
            "<p class='foot'>Pick a channel, then a campaign inside it: from "
            "the pages that traffic lands on, where the next pageview went.</p>"
            f"{controls}{body}{more}</div>")


def _funnel(cfg: dict, cur: dict, events: dict, tree: dict | None = None,
            fsteps: dict | None = None, fmodes: dict | None = None,
            mmap: list[dict] | None = None, pills: str = "") -> str:
    """Section 3, as a tree.

    All traffic at the top, then channel groups, then the specific sources
    inside each. A blended funnel can tell you money is leaking; it cannot tell
    you which channel is leaking it, and that is the only version of the answer
    anybody can act on.

    Expansion is native <details>/<summary>: no JavaScript, works with the
    keyboard, and survives a browser with scripting disabled. Groups stay
    collapsed so the page opens on the summary rather than a wall.
    """
    plans = _resolve_funnel(cfg, events, fsteps, tree, fmodes, mmap)
    top = _steps(plans, cur.get("sessions"), cur.get("engaged"), events)
    head = (f"<div style='display:flex;align-items:center;flex-wrap:wrap;gap:10px'>"
            f"<h3 style='margin:0'>Funnel</h3>{pills}</div>" if pills else "<h3>Funnel</h3>")
    out = (f"{head}{_stage_picker(plans, events)}"
           f"{_funnel_bars(top)}")
    if not tree:
        return out + ("<p class='foot'>Channel breakdown appears after the next sync "
                      "collects events by channel.</p>")
    leaks = _leaks(plans, top, tree)
    out = _leak_banner(leaks) + out + _heatmap(plans, top, tree)

    kpi_ref = (cfg.get("primary_kpi") or {}).get("ga4_event") or ""
    groups = sorted(tree["groups"].items(), key=lambda kv: -kv[1]["sessions"])
    body = ""
    for gname, g in groups:
        if not g["sessions"]:
            continue
        gsteps = _steps(plans, g["sessions"], g["engaged"],
                        tree["ev_group"].get(gname, {}))
        kpi_n = tree["ev_group"].get(gname, {}).get(kpi_ref)
        head = (f"{html.escape(gname)} &middot; {g['sessions']:,.0f} sessions"
                + (f" &middot; {kpi_n:,.0f} {html.escape(kpi_ref)}" if kpi_n else ""))
        inner = _funnel_bars(gsteps, benchmark=top)

        subs = ""
        for cname, c in sorted(tree["channels"].get(gname, {}).items(),
                               key=lambda kv: -kv[1]["sessions"]):
            if not c["sessions"]:
                continue
            csteps = _steps(plans, c["sessions"], c["engaged"],
                            tree["ev_chan"].get((gname, cname), {}))
            subs += (f"<details class='tnode sub'><summary>{html.escape(cname)} "
                     f"&middot; {c['sessions']:,.0f} sessions</summary>"
                     f"{_funnel_bars(csteps, benchmark=gsteps)}"
                     f"{_campaigns_block(cname, tree, kpi_ref)}</details>")

        dot = (f"<span class='dot' style='background:"
               f"{_cat_color(gname, [g for g, _ in groups])}'></span>")
        body += (f"<details class='tnode'><summary>{dot}{head}</summary>"
                 f"{inner}{subs}</details>")
    return out + f"<div class='tree'><h4>By channel</h4>{body}</div>"


CSS = """
.fsbar { display:flex; align-items:center; gap:8px; flex-wrap:wrap;
  margin:2px 0 14px; }
.fsbar-l { color:var(--muted); font-size:.72rem; letter-spacing:.08em;
  text-transform:uppercase; }
.fspick > summary { display:flex; align-items:baseline; gap:7px; flex-wrap:wrap; max-width:100%; box-sizing:border-box;
  border:1px solid var(--border2); border-radius:999px; padding:5px 12px;
  background:var(--inset); font-size:.78rem; }
.fspick > summary b { font-size:.8rem; }
.fscur { color:var(--muted); max-width:230px; overflow:hidden;
  text-overflow:ellipsis; white-space:nowrap; }
.fsauto { color:var(--warn); font-size:.68rem; }
.fsconf { font-size:.62rem; letter-spacing:.06em; text-transform:uppercase; border-radius:5px; padding:1px 6px; margin-left:6px; border:1px solid var(--border2); color:var(--muted); }
.fsconf-fact { color:var(--pos); border-color:var(--pos); }
.fsconf-manual { color:var(--accent); border-color:var(--accent); }
/* the measurement map */
.mm-head { display:flex; gap:18px; justify-content:space-between; align-items:flex-start; flex-wrap:wrap; }
.mm-legend { font-size:.78rem; color:var(--muted); display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
.mm-confpill { font-size:.64rem; letter-spacing:.06em; text-transform:uppercase; border-radius:999px; padding:2px 8px; border:1px solid var(--border2); color:var(--muted); white-space:nowrap; }
.mm-confpill.mm-fact { color:var(--pos); border-color:var(--pos); background:color-mix(in srgb, var(--pos) 10%, transparent); }
.mm-confpill.mm-manual { color:var(--accent); border-color:var(--accent); }
.mm-stages { display:grid; gap:12px; margin-top:12px; }
.mm-stage { display:grid; grid-template-columns:minmax(0,220px) minmax(0,1fr); gap:0 18px; border:1px solid var(--border); border-radius:12px; padding:12px 14px; background:var(--inset); }
.mm-stage.mm-fact { border-left:3px solid var(--pos); }
.mm-stage.mm-inferred { border-left:3px solid var(--border2); }
.mm-act { display:flex; align-items:center; gap:10px; min-width:0; flex-wrap:wrap; }
.mm-n { display:inline-flex; width:22px; height:22px; border-radius:50%; align-items:center; justify-content:center; font-size:.72rem; background:var(--accent); color:#fff; flex:none; }
.mm-lanes { display:grid; gap:6px; min-width:0; }
.mm-lane, .mm-ledger { display:flex; gap:8px; align-items:baseline; flex-wrap:wrap; font-size:.86rem; padding:6px 10px; border-radius:8px; background:var(--surface); border:1px solid var(--border); min-width:0; }
.mm-lane.mm-fact { border-color:color-mix(in srgb, var(--pos) 45%, var(--border)); }
.mm-src { font-size:.64rem; letter-spacing:.06em; text-transform:uppercase; color:var(--muted); min-width:64px; }
.mm-conf { font-size:.68rem; color:var(--pos); text-transform:uppercase; letter-spacing:.05em; }
.mm-lane.mm-inferred .mm-conf { color:var(--muted); }
.mm-why { color:var(--muted); font-size:.78rem; flex-basis:100%; overflow-wrap:anywhere; }
.mm-twin { display:inline-flex; gap:6px; align-items:baseline; flex-wrap:wrap; min-width:0; font-size:.8rem; margin:2px 8px 2px 0; }
.mm-twin code { overflow-wrap:anywhere; }
.mm-sendto { color:var(--muted); font-size:.72rem; }
@media (max-width:640px) { .mm-twin { display:flex; width:100%; margin-right:0; } .mm-twin > .mm-src { flex-basis:100%; min-width:0; } }
.mm-paused { font-size:.64rem; color:var(--warn); text-transform:uppercase; letter-spacing:.05em; }
.mm-rule { font-size:.8rem; color:var(--muted); padding:4px 2px; }
.mm-rule.mm-fact b { color:var(--pos); }
.mm-tools { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin:6px 0 12px; }
.mm-tools input { flex:1; min-width:min(240px,100%); background:var(--inset); border:1px solid var(--border2); border-radius:8px; color:var(--text); padding:8px 10px; font:inherit; font-size:.86rem; }
.mm-tog { font-size:.72rem; text-transform:uppercase; letter-spacing:.05em; border:1px solid var(--border2); border-radius:999px; padding:4px 10px; color:var(--muted); text-decoration:none; }
.mm-tog.on { color:var(--text); border-color:var(--accent); }
.mm-groups { display:grid; grid-template-columns:repeat(auto-fill, minmax(min(320px,100%), 1fr)); gap:10px; }
.mm-group { border:1px solid var(--border); border-radius:10px; padding:10px 12px; background:var(--inset); min-width:0; }
.mm-gtrig { font-size:.82rem; margin-bottom:6px; overflow-wrap:anywhere; }
.mm-gnames { display:flex; flex-wrap:wrap; gap:2px 6px; }
.mm-audit { list-style:none; padding:0; margin:0; display:grid; gap:8px; }
.mm-f { display:flex; gap:8px; align-items:baseline; flex-wrap:wrap; border:1px solid var(--border); border-radius:8px; padding:8px 10px; background:var(--inset); }
.mm-f-fail { border-left:3px solid var(--neg); }
.mm-f-warn { border-left:3px solid var(--warn); }
.mm-fsev { font-size:.64rem; letter-spacing:.06em; text-transform:uppercase; color:var(--muted); min-width:44px; }
@media (max-width:700px) { .mm-stage { grid-template-columns:minmax(0,1fr); gap:8px; } .mm-src { min-width:0; } }
@media print { .mm-tools { display:none; } .mm-stage, .mm-group, .mm-f { break-inside:avoid; } }
.fsmenu { position:absolute; z-index:70; margin-top:6px; min-width:min(290px, calc(100vw - 40px));
  max-height:340px; overflow-y:auto; background:var(--surface);
  border:1px solid var(--border2); border-radius:12px; padding:8px;
  box-shadow:0 14px 40px rgba(0,0,0,.35); }
.fsmenu-h { color:var(--muted); font-size:.7rem; letter-spacing:.08em;
  text-transform:uppercase; padding:2px 8px 6px; }
.fsopt { display:flex; align-items:center; gap:8px; padding:6px 8px;
  border-radius:8px; color:var(--text); text-decoration:none;
  font-size:.82rem; }
.fsopt:hover { background:var(--inset); }
.fsopt.on { color:var(--accent); }
.fsopt span { width:12px; color:var(--muted); }
.fsopt.on span { color:var(--accent); }
.fsopt em { margin-left:auto; color:var(--muted); font-style:normal;
  font-size:.74rem; }
.fsrule { margin:6px 8px 0; padding:7px 9px; border-radius:8px;
  background:var(--inset); color:var(--muted); font-size:.72rem;
  line-height:1.45; }
.fsrule b { color:var(--text); }
.fsrule a { color:var(--accent); margin-left:4px; }
.fsnote { color:var(--muted); font-size:.72rem; line-height:1.45;
  margin:6px 8px 2px; max-width:44ch; }
.tilebar { display:flex; justify-content:flex-end; margin-top:14px; }
.mpick { position:relative; }
.mpick summary { list-style:none; cursor:pointer; color:var(--muted);
  font-size:.82rem; border:1px solid var(--border2); border-radius:8px;
  padding:6px 12px; }
.mpick summary::-webkit-details-marker { display:none; }
.mpick summary:hover { color:var(--text); border-color:var(--accent); }
.mp-pop { position:absolute; right:0; top:calc(100% + 6px); z-index:30;
  background:var(--surface); border:1px solid var(--border2); border-radius:12px;
  padding:12px 16px; box-shadow:var(--shadow); min-width:220px; }
.mp-row { display:block; font-size:.86rem; margin:7px 0; cursor:pointer;
  white-space:nowrap; }
.mp-row input { margin-right:8px; accent-color:var(--accent); }
.chip { font-size:.62rem; letter-spacing:.05em; text-transform:uppercase;
  border:1px solid var(--border2); border-radius:5px; padding:1px 5px;
  margin-left:7px; color:var(--muted); }
.tiles { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(190px,100%),1fr));
         gap:14px; margin-top:18px; }
.tile { background:var(--surface); border:1px solid var(--border); border-radius:14px;
        padding:18px 20px;
        box-shadow: inset 0 1px 0 rgba(255,255,255,.05),
                    0 8px 24px -12px rgba(0,0,0,.55);
        transition: transform .15s ease, border-color .15s ease; }
.tile:hover { transform:translateY(-2px); border-color:var(--bhover); }
.t-label { color:var(--muted); font-size:.78rem; letter-spacing:.03em;
           text-transform:uppercase; }
.t-value { font-size:2rem; font-weight:700; line-height:1.15; margin:6px 0 4px;
           letter-spacing:-0.02em; font-variant-numeric:tabular-nums; }
.d { font-size:.78rem; display:inline-block; padding:3px 9px; border-radius:6px;
     margin-top:2px; }
.d.up { color:var(--pos); background:rgba(52,211,153,.1); }
.d.down { color:var(--neg); background:rgba(247,110,139,.1); }
.d.flat { color:var(--muted); background:var(--inset); }
.chart { width:100%; height:auto; display:block; margin-top:8px; }
.chart .grid { stroke:var(--border); stroke-width:1; }
.chart .axis { fill:var(--muted); font-size:11px; }
.chart .avgline { stroke:var(--muted); stroke-width:1; stroke-dasharray:3 4;
                  opacity:.55; }
.chart .spark { fill:none; stroke:var(--accent); stroke-width:2;
                stroke-linejoin:round; stroke-linecap:round; }
.chart .dot { fill:var(--accent); stroke:var(--surface); stroke-width:2; opacity:0; }
.chart .hit:hover .dot { opacity:1; }

/* GATE 4: the decision rail. A decision is not a win, so NOTHING here is
   allowed a status colour -- the rail, the chip and the number are muted
   ink at every state. Impact is permitted exactly once, on the metric
   delta inside the entry below, where it is a claim about the number and
   not a verdict on the person who made the call. */
.chart .markrule { stroke:var(--muted); stroke-width:1; stroke-dasharray:2 5;
                   opacity:.45; }
.chart .markchip { fill:var(--surface); stroke:var(--muted); stroke-width:1.5; }
.chart a:hover .markchip { fill:var(--inset); stroke:var(--text); }
.chart .markn { fill:var(--muted); font-size:10px; font-weight:700;
                font-family:'JetBrains Mono',ui-monospace,monospace; }
.chart a:hover .markn { fill:var(--text); }
.mks { list-style:none; margin:8px 0 0; padding:0; }
.mk { display:flex; gap:12px; padding:12px 10px; border-radius:10px;
      border:1px solid transparent; scroll-margin-top:80px; }
.mk + .mk { border-top:1px solid var(--rule); }
.mk:target { border-color:var(--border2); background:var(--inset); }
.mkn { flex:0 0 24px; height:24px; border-radius:50%; display:grid;
       place-items:center; font-family:'JetBrains Mono',ui-monospace,monospace;
       font-size:.72rem; font-weight:700; color:var(--muted);
       border:1.5px solid var(--muted); }
.mkbody { min-width:0; }
.mkmeta { color:var(--muted); font-size:.75rem; margin:3px 0 0; }
.mkwhy { margin:6px 0 0; font-size:.86rem; }
.mkba { margin:8px 0 0; font-size:.82rem; color:var(--muted); }
.mkba .mono { font-family:'JetBrains Mono',ui-monospace,monospace;
              color:var(--text); font-variant-numeric:tabular-nums; }
.kindchip { font-size:.66rem; text-transform:uppercase; letter-spacing:.06em;
            color:var(--muted); border:1px solid var(--border2);
            border-radius:999px; padding:2px 8px; margin-left:6px;
            vertical-align:2px; white-space:nowrap; }
.mkoff { font-size:.7rem; color:var(--muted); margin-left:6px; }
.mkerr { font-size:.82rem; color:var(--neg); background:rgba(247,110,139,.08);
          border:1px solid var(--neg-bd); border-radius:8px;
          padding:9px 12px; margin:12px 0 0; }
.addmk { margin-top:12px; }
.addmk > summary { list-style:none; cursor:pointer; color:var(--muted);
                   font-size:.78rem; padding:8px 2px; }
.addmk > summary::-webkit-details-marker { display:none; }
.addmk > summary:before { content:'▸  '; }
.addmk[open] > summary:before { content:'▾  '; }
.addmk > summary:hover { color:var(--text); }
.mkgrid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr));
          gap:10px; margin:6px 0 12px; }
.mkgrid label { display:flex; flex-direction:column; gap:5px;
                font-size:.75rem; color:var(--muted); }
.mkgrid .wide { grid-column:1 / -1; }
.mkgrid input, .mkgrid select, .mkgrid textarea {
  background:var(--inset); color:var(--text); border:1px solid var(--border2);
  border-radius:8px; padding:8px 10px; font:inherit; font-size:.86rem; }
@media (max-width:640px) { .mkgrid { grid-template-columns:1fr; } }
table.pages { width:100%; border-collapse:collapse; margin-top:10px; font-size:.88rem; }
table.pages th { text-align:left; color:var(--muted); font-weight:500;
                 font-size:.75rem; text-transform:uppercase; letter-spacing:.03em;
                 padding:6px 10px; border-bottom:1px solid var(--border); }
table.pages td { padding:9px 10px; border-bottom:1px solid var(--rule); }
.p-label { max-width:340px; overflow:hidden; text-overflow:ellipsis;
           white-space:nowrap; }
.p-bar { width:34%; }
.p-bar span { display:block; height:9px; border-radius:0 4px 4px 0;
              background:var(--accent); }
.p-num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
tr.organic td { color:var(--muted); }
.tag { font-size:.68rem; text-transform:uppercase; letter-spacing:.04em;
       border:1px solid var(--border2); border-radius:5px; padding:1px 5px; margin-left:6px; }
.foot { color:var(--muted); font-size:.78rem; margin-top:10px; }
.f-bar { height:10px; border-radius:0 4px 4px 0; background:var(--accent);
         margin-bottom:6px; }
.f-bar.missing { background:repeating-linear-gradient(45deg,var(--hatch),var(--hatch) 5px,
                 transparent 5px,transparent 10px); width:100%; }
.f-meta { display:flex; gap:12px; align-items:baseline; font-size:.86rem;
          flex-wrap:wrap; }
.f-meta span { font-variant-numeric:tabular-nums; }
.f-drop { color:var(--muted); font-size:.78rem; }
.funnel { margin-top:10px; position:relative; padding-left:34px; }
.funnel::before { content:""; position:absolute; left:11px; top:14px; bottom:14px;
  width:2px; background:var(--border); }
.fstep { margin:18px 0; position:relative; }
.stepno { position:absolute; left:-34px; top:0; width:24px; height:24px;
  border-radius:50%; background:var(--inset); border:1px solid var(--border2);
  color:var(--muted); font-size:.72rem; font-weight:700; display:flex;
  align-items:center; justify-content:center; }
.fbar { height:10px; border-radius:5px; background:var(--inset); overflow:hidden; }
.fbar { display:flex; }
.fbar .kept { display:block; height:100%; background:var(--accent);
              border-radius:5px 0 0 5px; }
.fbar .dropped { display:block; height:100%;
  background:repeating-linear-gradient(45deg, rgba(247,110,139,.16),
    rgba(247,110,139,.16) 4px, rgba(247,110,139,.05) 4px, rgba(247,110,139,.05) 8px); }
.fbar.missing { background:repeating-linear-gradient(45deg,var(--hatch),var(--hatch) 5px,
                transparent 5px,transparent 10px); }
.fmeta { display:flex; gap:14px; align-items:baseline; flex-wrap:wrap;
         font-size:.86rem; margin-bottom:6px; }
.fmeta span { font-variant-numeric:tabular-nums; }
.fmeta .lost { color:var(--neg); background:rgba(247,110,139,.09);
  border-radius:6px; padding:2px 8px; font-size:.78rem; }
.bench { font-size:.76rem; border:1px solid var(--border2); border-radius:6px;
         padding:2px 8px; margin-left:auto; }
.bench.up { background:rgba(52,211,153,.08); }
.bench.down { background:rgba(247,110,139,.08); }
.bench.up { color:var(--pos); border-color:var(--pos-bd); }
.bench.down { color:var(--neg); border-color:var(--neg-bd); }
.tree { margin-top:22px; }
.tree h4 { font-size:.78rem; text-transform:uppercase; letter-spacing:.04em;
           color:var(--muted); font-weight:500; margin-bottom:10px; }
details.tnode { border:1px solid var(--border); border-radius:12px; padding:2px 16px;
                margin:8px 0; background:var(--node); }
details.tnode > summary { cursor:pointer; padding:12px 0; font-size:.9rem;
                          list-style:none; }
details.tnode > summary::-webkit-details-marker { display:none; }
details.tnode > summary::before { content:"▸"; display:inline-block;
    margin-right:9px; color:var(--muted); transition:transform .15s; }
details.tnode[open] > summary::before { transform:rotate(90deg); }
details.tnode > summary:hover { color:var(--accent); }
details.tnode.sub { margin-left:14px; background:var(--node);
  border-color:var(--bhover); }
.card.leak { border-color:var(--neg-bd); background:var(--leak-bg); }
.leak-k { color:var(--neg); font-size:.72rem; font-weight:700; letter-spacing:.08em;
          text-transform:uppercase; margin-bottom:8px; }
.card.leak p { font-size:.95rem; line-height:1.55; }
.hm { font-variant-numeric:tabular-nums; }
.hm-bad { color:var(--neg); font-weight:600; }
.hm-good { color:var(--pos); }
.hm-table td, .hm-table th { white-space:nowrap; }
tr.hm-site td { border-bottom:2px solid var(--border2); }
/* minmax(0,1fr), never bare 1fr: a bare 1fr track is minmax(auto,1fr) and
   grows to its content's minimum width, which is how a wide table inside
   a scroll wrapper still pushed the page sideways on a phone. */
.half { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:14px; }
.half > * { min-width:0; }
@media (max-width:900px) { .half { grid-template-columns:minmax(0,1fr); } }
.toggle { font-size:.78rem; font-weight:400; margin-left:10px; }
.toggle a { color:var(--muted); text-decoration:none; border:1px solid var(--border2);
            border-radius:999px; padding:3px 10px; margin-left:4px; }
.toggle a.on { color:#fff; background:var(--accent); border-color:var(--accent); }
.donutrow { display:flex; gap:20px; align-items:center; flex-wrap:wrap;
            margin-top:10px; }
.donut { width:150px; height:150px; flex:0 0 auto; }
.donut-n { fill:var(--text); font-size:20px; font-weight:700; }
.donut-l { fill:var(--muted); font-size:10px; }
.donut-legend { flex:1; min-width:220px; }
.dl { margin:7px 0; font-size:.86rem; }
.camps { margin:14px 0 4px; }
.camps h5, .jcard h5 { font-size:.72rem; text-transform:uppercase;
  letter-spacing:.05em; color:var(--muted); font-weight:600; margin:0 0 8px; }
.camp { margin:12px 0; }
.camp-bar { height:7px; border-radius:4px; background:var(--inset); overflow:hidden; }
.camp-bar span { display:block; height:100%; background:var(--accent);
  border-radius:4px 0 0 4px; }
.camp-meta { display:flex; gap:12px; align-items:baseline; flex-wrap:wrap;
  font-size:.83rem; margin-top:5px; }
.camp-meta b { max-width:420px; overflow:hidden; text-overflow:ellipsis;
  white-space:nowrap; }
.cp-list { margin:6px 0 0 14px; border-left:2px solid var(--border); padding-left:12px; }
.cp { display:flex; gap:10px; align-items:baseline; font-size:.8rem; margin:4px 0;
  flex-wrap:wrap; }
.cp-page { max-width:340px; overflow:hidden; text-overflow:ellipsis;
  white-space:nowrap; }
.jcard { background:var(--surface); border:1px solid var(--border); border-radius:14px;
  padding:20px 24px; margin-top:14px; }
.jfrom { margin:16px 0; }
.jfrom > b { font-size:.9rem; display:block; margin-bottom:6px; max-width:520px;
  overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.jn { display:flex; gap:10px; align-items:center; margin:5px 0 5px 10px;
  font-size:.83rem; }
.jn-arrow { color:var(--muted); }
.jn-page { flex:0 1 300px; overflow:hidden; text-overflow:ellipsis;
  white-space:nowrap; }
.jn-bar { flex:1 1 80px; max-width:180px; height:7px; background:var(--inset);
  border-radius:4px; overflow:hidden; }
.jn-bar span { display:block; height:100%; border-radius:999px;
  background:linear-gradient(90deg, var(--accent), #6EA8F5); }
.dot { display:inline-block; width:10px; height:10px; border-radius:3px;
  margin-right:8px; }
.demo-grid { display:grid; grid-template-columns:1.2fr 1fr; gap:24px;
  margin-top:10px; }
@media (max-width:800px) { .demo-grid { grid-template-columns:1fr; } }
.demo-grid h5 { font-size:.72rem; text-transform:uppercase; letter-spacing:.05em;
  color:var(--muted); font-weight:600; margin:0 0 10px; }
.age { display:flex; gap:10px; align-items:center; margin:6px 0; font-size:.83rem; }
.age-l { flex:0 0 64px; color:var(--muted); }
.age-bar { flex:1; height:9px; background:var(--inset); border-radius:4px;
  overflow:hidden; }
.age-bar span { display:block; height:100%; background:var(--accent);
  border-radius:4px 0 0 4px; }
.donut.sm { width:110px; height:110px; }
.jctl { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin:8px 0 14px; }
.jctl select { background:var(--inset); border:1px solid var(--border2); border-radius:8px;
  color:var(--text); padding:7px 10px; font:inherit; font-size:.83rem;
  max-width:320px; }
.jblock { margin:14px 0 6px; padding:12px 14px; background:var(--node2);
  border:1px solid var(--border); border-radius:10px; }
.jblock h5 { font-size:.72rem; text-transform:uppercase; letter-spacing:.05em;
  color:var(--muted); font-weight:600; margin:0 0 8px; }
.jblock .foot { margin-top:8px; }
.jsub { margin:6px 0 10px; }
.jsub h5 { font-size:.72rem; text-transform:uppercase; letter-spacing:.05em;
  color:var(--muted); font-weight:600; margin:10px 0 6px; }
.jblock { border:0; background:none; padding:6px 0 2px; }
.hmx { margin-top:10px; overflow-x:auto; }   /* the matrix scrolls inside its card, the page never does */
.hm-row { display:flex; gap:3px; align-items:center; margin:3px 0; }
.hm-day { flex:0 0 34px; color:var(--muted); font-size:.72rem; }
.hm-h { flex:1; text-align:center; color:var(--muted); font-size:.66rem; }
.hm-cell { flex:1; aspect-ratio:1.4; border-radius:3px; min-width:10px; }
@media (max-width:560px) { .hm-cell { min-width:7px; } .hm-row { gap:2px; } }
.hm-cell.hm-peak { outline:2px solid var(--pos); outline-offset:-1px; }
.hm-head { margin-bottom:5px; }
.sankey { width:100%; height:auto; display:block; margin-top:12px; }
.sk-l { fill:var(--muted); font-size:11px; }
.sankey path:hover { opacity:.75; }
.card.exec { border-color:var(--bhover);
  background:var(--exec-bg); }
.exec-k { color:var(--accent); font-size:.72rem; font-weight:700;
  letter-spacing:.08em; text-transform:uppercase; margin-bottom:10px; }
.card.exec ul { list-style:none; }
.card.exec li { margin:8px 0; font-size:.92rem; line-height:1.5;
  padding-left:16px; position:relative; }
.card.exec li::before { content:''; position:absolute; left:0; top:.55em;
  width:7px; height:7px; border-radius:2px; background:var(--accent); }
.card.exec li.err::before { background:var(--neg); }
.card.exec li.pos::before { background:var(--pos); }
.ttip { position:fixed; z-index:50; background:var(--ttip-bg);
  backdrop-filter:blur(8px); border:1px solid var(--border2); border-radius:10px;
  padding:10px 14px; font-size:.82rem; line-height:1.5; pointer-events:none;
  box-shadow:0 8px 24px -8px rgba(0,0,0,.6); }
table.pages thead th { position:sticky; top:0; background:var(--surface);
  z-index:2; }
table.pages td { font-variant-numeric:tabular-nums; }
table.pages tbody tr { transition:background .1s; }
table.pages tbody tr:hover { background:rgba(255,255,255,.03); }
.p-link { color:var(--text); text-decoration:none; }
.p-link:hover { color:var(--accent); }
.p-link .ext { color:var(--muted); font-size:.75em; }
h3 { font-size:1rem; margin-top:26px; }
.period { color:var(--muted); font-size:.82rem; margin-top:4px; }
"""


def render(data: dict | None, cfg: dict | None = None,
           geo_links: dict | None = None, jopts: dict | None = None) -> str:
    """The dashboard body, in the spec's section order.

    Headline first (is my money working), then channel, then funnel, then the
    landing-page diagnostic. The number wall is never the opening.

    Never raises: a client seeing a broken page is worse than a client seeing
    an honest 'not yet'.
    """
    if not data:
        return ("<div class='card'><p class='muted'>Your dashboard appears here "
                "once the first sync completes. Nothing is required from you.</p></div>")
    cfg = cfg or {}
    cur, pri = data["current"], data.get("prior", {})
    kpi_label = ((cfg.get("primary_kpi") or {}).get("label") or "Key events")
    scope = cfg.get("channels_in_scope") or []

    window = int(data.get("window") or WINDOW)
    jopts = jopts or {}
    metric = jopts.get("metric") or "sessions"
    mlabel = dict(TREND_METRICS).get(metric, "Sessions")
    mlinks = jopts.get("mlinks") or {}
    mpills = ("<span class='track' style='margin-left:auto'>" + "".join(
        f"<a class='rangepill{' active' if mid == metric else ''}' "
        f"href='{mlinks.get(mid, '#')}'>{lbl}</a>"
        for mid, lbl in TREND_METRICS) + "</span>") if mlinks else ""
    out = (f"<div class='period'>{data['start']} to {data['end']} &middot; "
           f"compared with the previous {window} days</div>"
           + _exec_strip(data, cfg, window)
           + _tiles(cur, pri, window, bool(data.get("exact_totals")),
                    _gov.prior_label(data.get("start"), data.get("end")))
           + "<div class='card'><div style='display:flex;align-items:center;"
           "flex-wrap:wrap;gap:10px'>"
           f"<h3 style='margin:0'>{mlabel} per day</h3>{mpills}</div>"
           + _trend_svg(data["trend"], metric, mlabel) + "</div>")

    chan = _channels(data.get("channels", []), scope, kpi_label, (jopts or {}).get("grouping"))
    if chan:
        out += f"<div class='card'>{chan}</div>"
    fun = _funnel(cfg, cur, data.get("events", {}), data.get("tree"),
                  (jopts or {}).get("fsteps"),
                  (jopts or {}).get("fmodes"),
                  ((jopts or {}).get("measurement") or {}).get("rows"),
                  (jopts or {}).get("funnel_pills") or "")
    if fun:
        out += f"<div class='card'>{fun}</div>"
    flow = _sankey(data.get("flows", []))
    if flow:
        out += f"<div class='card'>{flow}</div>"
    if data.get("tree"):
        out += _customer_journey(data["tree"], jopts)
    # Section order is the reading order: everything about WHERE THE MONEY
    # GOES (funnel, journey, landing pages) stays together, then everything
    # about WHO THE AUDIENCE IS (demographics, geography, devices) closes the
    # page. Landing pages between funnel and audience was splitting the
    # traffic diagnostic in half.
    if data["pages"]:
        site_rate = (cur["engaged"] / cur["sessions"] * 100) if cur.get("sessions") else None
        host = (data.get("tree") or {}).get("site_host")
        out += f"<div class='card'>{_pages(data['pages'], site_rate, host)}</div>"
    hm = _hour_heatmap(data.get("hours", []))
    if hm:
        out += f"<div class='card'>{hm}</div>"
    demo = _demographics(data.get("demo", []))
    if demo:
        out += f"<div class='card'>{demo}</div>"
    geo = _geo_table(data.get("geo", []), data.get("geo_level", "country"), geo_links)
    dev = _device_donut(data.get("devices", []))
    if geo or dev:
        out += ("<div class='half'>"
                + (f"<div class='card'>{geo}</div>" if geo else "")
                + (f"<div class='card'>{dev}</div>" if dev else "")
                + "</div>")
    return out

# ============================================================================
# GA4 v3 (round 20): the SAME recorded sections, arranged as the v3
# sub-tabs, with the key-event selector and four-metric small multiples.
# Every section body below is the shipped renderer -- this layer only
# arranges, selects and adds the multiples; it re-reads nothing.
# ============================================================================

# Round 111 (Jefe, 2026-09-24): Overview comes first, in the layout of the
# Looker Studio GA4 template he liked, and every earlier area stays behind it
# unchanged. See portal/ga4_overview.py.
# Round 252: Key events, the GA4 menu's second Read page (spec Oct 10).
GA4_AREAS = [("overview", "Overview"), ("keyevents", "Key events"), ("products", "Products"),
             ("acquisition", "Acquisition"),
             ("funnel", "Funnel & actions"),
             ("pages", "Landing pages"), ("timing", "Timing"),
             ("audience", "Audience & location")]
_SM_COLORS = {"sessions": "#3F83E8", "engaged": "#177056",
              "key_events": "#8a6bc5", "new_users": "#965B13"}
# Round 881: the small multiples draw with these through CSS variables, so the
# dark theme can lighten them (account.css). The hex stays as the fallback,
# for a page that does not load account.css.
_SM_VAR = {k: f"var(--sm-{k.replace('_', '-')},{v})" for k, v in _SM_COLORS.items()}


def fetch_event_daily(slug: str, token: str, event: str, start, end) -> dict | None:
    """Daily key-event counts for ONE selected event. None when nothing
    is recorded -- a day with no row is a real zero only inside a window
    that has rows at all."""
    if not event:
        return None
    try:
        rows = _rows(
            f"SELECT CAST(date AS STRING) AS d, SUM(keyEvents) AS a "
            f"FROM `{GCP_PROJECT}.{BQ_DATASET}.ga4_key_events` "
            f"WHERE client_slug=@slug AND eventName=@ev "
            f"AND date BETWEEN @s AND @e GROUP BY d ORDER BY d",
            [_p("slug", slug), _p("ev", event), _p("s", start, "DATE"),
             _p("e", end, "DATE")], token)
    except Exception:  # noqa: BLE001 - absence, never zero
        return None
    if not rows:
        return None
    return {r["d"]: float(r["a"] or 0) for r in rows}


KE_TREND_MAX = 8
KE_GRAINS = (("day", "Day"), ("week", "Week"), ("month", "Month"))
KE_TREND_COLORS = ("#2563eb", "#d97706", "#059669", "#db2777", "#7c3aed", "#0891b2", "#65a30d", "#dc2626")


def fetch_events_daily(slug: str, token: str, events: list, start, end) -> dict | None:
    """Round 257 (Key events page, slice 4): daily key event counts for the
    picked events, the window and the prior period of the same length, in
    one query (grouped by event and day). {"cur": {event: {day: n}}, "pri":
    {...}}; None when the read failed (absence, never zero). At most
    KE_TREND_MAX events."""
    events = [str(e) for e in (events or []) if str(e)][:KE_TREND_MAX]
    if not events:
        return {"cur": {}, "pri": {}}
    window = (end - start).days + 1
    prior_start = start - dt.timedelta(days=window)
    try:
        rows = _rows(
            f"SELECT eventName AS n, CAST(date AS STRING) AS d, SUM(keyEvents) AS a "
            f"FROM `{GCP_PROJECT}.{BQ_DATASET}.ga4_key_events` "
            f"WHERE client_slug=@slug AND eventName IN UNNEST(@evs) "
            f"AND date BETWEEN @ps AND @e GROUP BY n, d "
            # Review R257-7: the last day this client's table holds, in the
            # same read, so a day not loaded yet is never drawn as a zero.
            # Review R266-1: the later of the last day with any event row and
            # the last day a published pull covered, so a tag that stopped
            # sending still draws its drop to zero instead of "not loaded".
            # Review C266-1: each published pull's own interval, clipped to the
            # read, so a later pull never stretches coverage across days no
            # pull read (the walk below joins only touching intervals).
            f"UNION ALL SELECT '' AS n, CAST(MAX(date) AS STRING) AS d, 0.0 AS a "
            f"FROM `{GCP_PROJECT}.{BQ_DATASET}.ga4_key_events` "
            f"WHERE client_slug=@slug AND date BETWEEN @ps AND @e "
            f"UNION ALL SELECT '' AS n, CONCAT('c', CAST(GREATEST(IFNULL(start_date, end_date), @ps) AS STRING), "
            f"'/', CAST(LEAST(end_date, @e) AS STRING)) AS d, 0.0 AS a "
            f"FROM `{GCP_PROJECT}.{BQ_DATASET}.ingest_coverage` "
            f"WHERE client_slug=@slug AND report='ga4_key_events' AND IFNULL(quality, 'exact') != 'failed' "
            f"AND end_date >= @ps AND IFNULL(start_date, end_date) <= @e "
            f"ORDER BY d",
            [_p("slug", slug), _parr("evs", events), _p("ps", prior_start, "DATE"),
             _p("e", end, "DATE")], token)
    except Exception:  # noqa: BLE001 - absence, never zero
        return None
    out = {"cur": {}, "pri": {}}
    s0 = start.isoformat()
    last_row, spans = None, []
    for r in rows or []:
        raw = str(r.get("d") or "")
        d = raw[:10]
        if not str(r.get("n") or ""):
            if raw.startswith("c"):
                try:
                    a, b = (dt.date.fromisoformat(x[:10]) for x in raw[1:].split("/", 1))
                except ValueError:
                    continue
                if a <= b:
                    spans.append((a, b))
                continue
            try:
                last_row = max(last_row or dt.date.min, dt.date.fromisoformat(d)) if d else last_row
            except ValueError:
                pass
            continue
        if not d:
            continue
        side = "cur" if d >= s0 else "pri"
        out[side].setdefault(str(r.get("n") or ""), {})[d] = float(r.get("a") or 0)
    through = _ke_loaded_through(last_row, spans, start)
    if through:
        out["through"] = through
    return out


def _ke_loaded_through(last_row, spans, start) -> str:
    """Review C266-1: the last loaded day of the window (the chart cuts only
    the window's days). The run starts at the last day with any event row
    (the table holds every event every day) when that is inside the window,
    otherwise the day before the window, and runs on through published pulls
    only while they touch it or overlap it, so a pull of a later, separate
    stretch never turns the unread days between into zeros. Review R267-1: a
    gap in the prior period never hides a window a pull covers. "" when
    nothing is known (unknown, never a cutoff)."""
    if last_row is None and not spans:
        return ""
    before = start - dt.timedelta(days=1)
    spans = sorted((max(a, start), b) for a, b in spans if b >= start)
    if last_row is not None and last_row >= start:
        end = last_row
    elif last_row is not None and last_row < before and not (spans and spans[0][0] == start):
        end = last_row
    else:
        end = before
    for a, b in spans:
        if a <= end + dt.timedelta(days=1) and b > end:
            end = b
    return end.isoformat()


def _key_events_trend(days: list, daily: dict | None, picked: list, counts: dict, *, form: dict | None = None,
                      marks: list | None = None, incidents: list | None = None, window: int | None = None,
                      grain: str = "day", csv_href: str = "", prior_marks: list | None = None,
                      span: tuple | None = None) -> str:
    """Round 257 (Key events page, slice 4): key events per day for the
    picked events, one line and one color each, with a legend and end
    labels; when exactly one is picked, the prior period is the dashed line.
    Change log entries and Signal Watch incidents are marked on the days
    they fall. The picker is a plain form (checkboxes with counts, Select
    all and Clear), so it costs no script. Values on hover (chart_hover)."""
    form = form or {}
    names = sorted((str(n) for n, k in (counts or {}).items() if k), key=lambda n: (-counts[n], n.lower()))
    if not names:
        return ""
    picked = [n for n in picked if n in names][:KE_TREND_MAX]
    boxes = "".join(
        f"<label class='ke-pick-row'><input type='checkbox' name='kev' value='{html.escape(n, quote=True)}'"
        f"{' checked' if n in picked else ''}> <span>{html.escape(n)}</span>"
        f"<span class='ke-pick-n'>{counts[n]:,.0f}</span></label>" for n in names[:40])
    base = html.escape(str(form.get("base") or "") + str(form.get("tail") or ""), quote=True)
    every = "".join(f"&amp;kev={html.escape(urllib.parse.quote(n), quote=True)}" for n in names[:KE_TREND_MAX])
    picker = (f"<details class='ke-pick'><summary>Key events: {len(picked)} picked &#9662;</summary>"
              f"<form method='get' action='{html.escape(str(form.get('action') or ''), quote=True)}' class='ke-pick-pop'>"
              f"{form.get('hidden') or ''}<div class='ke-pick-list'>{boxes}</div>"
              f"<div class='ke-pick-acts'><a href='{base}{every}'>Select all</a>"
              f"<a href='{base}&amp;kev=-'>Clear</a><button type='submit'>Show</button></div>"
              + (f"<p class='foot'>Up to {KE_TREND_MAX} lines; the first {KE_TREND_MAX} picked are drawn.</p>"
                 if len(names) > KE_TREND_MAX else "")
              + "</form></details>")
    # Round 259: per day, week or month (?kgrain=), plain links keeping the picks.
    grain = grain if grain in dict(KE_GRAINS) else "day"
    # Review R259-1: the switch never carries the grain it replaces.
    gbase = (str(form.get("base") or "") + re.sub(r"&kgrain=[a-z]+", "", str(form.get("tail") or ""))
             + ("".join("&kev=" + urllib.parse.quote(n) for n in picked) if picked else "&kev=-"))
    grains = "".join(
        (f"<span class='on' aria-current='true'>{label}</span>" if g == grain else
         f"<a href='{html.escape(gbase + '&kgrain=' + g, quote=True)}'>{label}</a>") for g, label in KE_GRAINS)
    head = (f"<div class='card ke-trend'><h3>Key events per {grain}</h3>"
            f"<div class='ke-trend-bar'>{picker}<nav class='ke-by' aria-label='Count key events per'>{grains}</nav></div>")
    if not picked:
        return head + "<p class='muted'>Pick at least one key event to draw it.</p></div>"
    if daily is None:
        return head + "<p class='muted'>The daily counts could not be read just now.</p></div>"
    days = [str(d)[:10] for d in days]
    if len(days) < 2:
        return head + "<p class='muted'>Not enough days in this window to draw a line.</p></div>"
    # Round 486 (queue H2, review 1): the current line carries only changes
    # dated inside the selected window (`span`, the read's own dates), never
    # whatever the day list happens to reach; prior range changes go on the
    # dashed prior line, or are counted in the footnote when it is not drawn.
    def _mday(m):
        return str(m.get("date") or m.get("at") or "")[:10] if isinstance(m, dict) else ""
    if span and span[0] and span[1]:
        lo, hi = str(span[0])[:10], str(span[1])[:10]
        marks = [m for m in marks or [] if lo <= _mday(m) <= hi]
    prior_marks = [m for m in prior_marks or [] if _mday(m) and str(m.get("title") or "").strip()]
    # Review R257-7: days after the last one the table holds are not loaded
    # yet; they are left off the line and said, never drawn as zeros.
    through = str(daily.get("through") or "")[:10]
    unloaded = [d for d in days if through and d > through]
    hidden_marks = 0
    if unloaded:
        # Review R266-2: a logged change or incident on a day not loaded is
        # counted in the footnote, never dropped without a word.
        gone = set(unloaded)
        hidden_marks = (sum(1 for m in marks or [] if isinstance(m, dict)
                            and str(m.get("date") or m.get("at") or "")[:10] in gone)
                        + sum(1 for i in incidents or [] if isinstance(i, dict)
                              and str(i.get("start") or "")[:10] in gone))
        days = [d for d in days if d <= through]
        if len(days) < 2:
            return head + "<p class='muted'>The daily counts for this window have not loaded yet.</p></div>"
    cur, pri = daily.get("cur") or {}, daily.get("pri") or {}
    series = {n: [float((cur.get(n) or {}).get(d, 0.0)) for d in days] for n in picked}
    prior = None
    held = pri.get(picked[0]) or {} if picked else {}
    if len(picked) == 1 and held:
        # Review R257-1: the prior period is the window shifted by its own
        # length (the read's), never by the count of days drawn, and a prior
        # day before the first one recorded is unknown, not zero.
        try:
            shift = int(window or len(days))
            first = min(held)
            pdays = [(dt.date.fromisoformat(d) - dt.timedelta(days=shift)).isoformat() for d in days]
            prior = [float(held.get(d, 0.0)) if d >= first else None for d in pdays]
        except ValueError:
            prior = None
    # Round 259: sum the days into weeks (Monday first) or calendar months;
    # a prior day not recorded stays unknown unless its bucket holds a read day.
    hover_days = None
    if grain != "day":
        def key(d):
            x0 = dt.date.fromisoformat(d)
            return (x0 - dt.timedelta(days=x0.weekday())).isoformat() if grain == "week" else d[:7]
        order, members = [], {}
        for i, d in enumerate(days):
            k = key(d)
            if k not in members:
                order.append(k)
                members[k] = []
            members[k].append(i)
        if len(order) < 2:
            if unloaded:  # review R266-3: say why there is one bucket
                return head + "<p class='muted'>The daily counts for this window have not loaded yet.</p></div>"
            return head + f"<p class='muted'>This window holds one {grain}. Pick a longer range or count per day.</p></div>"
        series = {nm: [sum(vals[i] for i in members[k]) for k in order] for nm, vals in series.items()}
        if prior:
            # Review R259-2: a bucket with any unread prior day is unknown,
            # never a partial sum that reads as a drop.
            prior = [(sum(prior[i] for i in members[k])
                      if all(prior[i] is not None for i in members[k]) else None) for k in order]
        first_day = {d: days[members[key(d)][0]] for d in days}
        import workspace as _wsg
        # Review R259-3: a week is named by its Monday.
        hover_days = [("Week of " + _wsg.day_label(k)) if grain == "week" else
                      f"{dt.date.fromisoformat(k + '-01'):%b %Y}" for k in order]
        bucket_days = [days[members[k][0]] for k in order]
        remap = lambda d: first_day.get(d, "")  # noqa: E731
        days = bucket_days
    else:
        remap = lambda d: d  # noqa: E731
    W, H, L, R, T, B = 600, 220, 10, 44, 18, 190
    mx = max([1.0] + [v for vals in series.values() for v in vals] + [v for v in (prior or []) if v is not None])
    n = len(days)
    x = lambda i: L + i * (W - L - R) / (n - 1)  # noqa: E731
    y = lambda v: B - v / mx * (B - T)  # noqa: E731
    color = {nm: KE_TREND_COLORS[i % len(KE_TREND_COLORS)] for i, nm in enumerate(picked)}
    lines = ""
    if prior:
        lines += (f"<polyline class='ke-prior' points='{' '.join(f'{x(i):.1f},{y(v):.1f}' for i, v in enumerate(prior) if v is not None)}' "
                  f"fill='none' stroke='{color[picked[0]]}' stroke-width='1.5' stroke-dasharray='5 4' opacity='.55'/>")
    for nm in picked:
        pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(series[nm]))
        lines += f"<polyline points='{pts}' fill='none' stroke='{color[nm]}' stroke-width='2.2'/>"
    # End labels, nudged apart so two lines ending close stay readable.
    ends = sorted(((y(series[nm][-1]), nm) for nm in picked))
    placed, last_y = [], -99.0
    for yy, nm in ends:
        yy = max(yy, last_y + 11)
        placed.append((yy, nm))
        last_y = yy
    labels = "".join(f"<text class='ke-end' x='{W - R + 6}' y='{min(yy, H - 4) + 3:.1f}' style='fill:{color[nm]}'>"
                     f"{series[nm][-1]:,.0f}</text>" for yy, nm in placed)  # the last day's value; the legend names it
    # Markers: change log entries (grey) and Signal Watch incidents (red).
    idx = {d: i for i, d in enumerate(days)}
    notes = {}
    # Round 486: a prior range change sits where the prior line holds its
    # day, the window's length later on the current axis.
    pri_marks, pri_hidden = "", 0
    for m in prior_marks:
        at = _mday(m)
        try:
            d = remap((dt.date.fromisoformat(at) + dt.timedelta(days=int(window or len(days)))).isoformat())
        except ValueError:
            d = ""
        if not prior or d not in idx:
            pri_hidden += 1
            continue
        title = f"Prior period, {at}: {str(m.get('title')).strip()}"
        pri_marks += (f"<line class='ke-mark ke-mark-pri' data-prior-mark x1='{x(idx[d]):.1f}' x2='{x(idx[d]):.1f}' "
                      f"y1='{T}' y2='{B}'><title>{html.escape(title)}</title></line>")
        notes.setdefault(d, []).append(("prior", title))
    for m in marks or []:
        d = str((m or {}).get("date") or (m or {}).get("at") or "")[:10] if isinstance(m, dict) else ""
        d = remap(d)
        if d in idx and str(m.get("title") or "").strip():
            notes.setdefault(d, []).append(("mark", str(m.get("title"))))
    for inc in incidents or []:
        if not isinstance(inc, dict):
            continue
        d = remap(str(inc.get("start") or "")[:10])
        if d in idx:
            notes.setdefault(d, []).append(("incident", f"{inc.get('label') or 'A witness'} went quiet on the goal"))
    markers = "".join(
        f"<line class='ke-mark{' ke-mark-bad' if any(k == 'incident' for k, _t in items) else ''}' "
        f"x1='{x(idx[d]):.1f}' x2='{x(idx[d]):.1f}' y1='{T}' y2='{B}'/>" for d, items in sorted(notes.items())
        if any(k != "prior" for k, _t in items))   # round 486: a prior change has its own line
    import workspace as _ws
    first = picked[0]
    points = []
    for i, d in enumerate(days):
        # Review R257-4: chart_hover shows its text unescaped, so a name is
        # escaped once here and an "&amp;" in a name reads as written.
        vals = " · ".join(f"{html.escape(nm)} {series[nm][i]:,.0f}" for nm in picked) if len(picked) > 1 else \
            f"{series[first][i]:,.0f}"
        pt = {"x": x(i), "y": y(series[first][i]), "day": hover_days[i] if hover_days else _ws.day_label(d), "value": vals,
              "notes": [html.escape(t) for _k, t in notes.get(d, [])]}
        if prior and prior[i] is not None:
            pt.update(py=y(prior[i]), prior=f"{prior[i]:,.0f}")
        points.append(pt)
    hover = _ws.chart_hover(points, top=T, bottom=B, color=color[first],
                            label=html.escape(first) if len(picked) == 1 else "Key events", prior_label="Prior period")
    legend = "".join(f"<span class='ke-leg'><i style='background:{color[nm]}'></i>{html.escape(nm)} "
                     f"<b>{sum(series[nm]):,.0f}</b></span>" for nm in picked)
    if prior:
        legend += (f"<span class='ke-leg ke-leg-prior'><i></i>Prior period "
                   f"<b>{sum(v for v in prior if v is not None):,.0f}</b></span>")
    svg = (f"<svg class='ke-chart' viewBox='0 0 {W} {H}' role='img'{hover} aria-label='Key events per {grain}, "
           f"{len(picked)} line{'s' if len(picked) != 1 else ''}, maximum {mx:,.0f}'>"
           f"<path d='M{L} {T}H{W - R}M{L} {(T + B) / 2:.0f}H{W - R}M{L} {B}H{W - R}' stroke='var(--border)' fill='none'/>"
           f"{pri_marks}{markers}{lines}{labels}<text x='{L}' y='{T - 4}'>{mx:,.0f}</text>"
           f"<text x='{L}' y='{H - 6}'>{html.escape(days[0])}</text>"
           f"<text x='{W - R}' y='{H - 6}' text-anchor='end'>{html.escape(days[-1])}</text></svg>")
    # Review R257-3: say only the marker kinds drawn.
    kinds = {k for items in notes.values() for k, _t in items}
    foot = ("<p class='foot'>Counts are occurrences on one shared scale. "
            + ("The dashed line is the same event over the prior period. " if prior else "")
            + ("Dotted lines mark logged changes. " if "mark" in kinds else "")
            + ("Fainter dotted lines mark changes logged in the prior period, on the dashed line's days. "
               if "prior" in kinds else "")
            + ("Red lines mark the first day of a Signal Watch incident." if "incident" in kinds else "")
            + (" Weeks start on Monday; the first and last may be partial." if grain == "week" else
               " The first and last months may be partial." if grain == "month" else "")
            + (f" The last {len(unloaded)} day{'s' if len(unloaded) != 1 else ''} of this window "
               f"{'have' if len(unloaded) != 1 else 'has'} not loaded yet, so the line ends on "
               f"{html.escape(_ws.day_label(through))}." if unloaded else "")
            + (f" {hidden_marks} marker{'s' if hidden_marks != 1 else ''} on those days {'are' if hidden_marks != 1 else 'is'} "
               "not drawn." if hidden_marks else "")
            + (f" {pri_hidden} logged change{'s' if pri_hidden != 1 else ''} in the prior period "
               f"{'are' if pri_hidden != 1 else 'is'} not drawn"
               + (", because the prior line is drawn only for one key event." if not prior and len(picked) > 1
                  else "." if not prior else ", because those days are not on this chart.")
               if pri_hidden else "")
            + "</p>")
    # Round 485 (queue H5): the same numbers as a table, rendered in this
    # response and hidden; workspace.js swaps the two (no request).
    table = _key_events_trend_table(days, series, picked, prior, grain, hover_days,
                                    unloaded if grain == "day" else [])
    bar = ("<div class='ke-view-bar'><button type='button' class='ke-view-btn' data-ke-view "
           "aria-pressed='false' aria-controls='ke-trend-table'>Show as table</button>"
           + (f"<a class='ke-csv ke-trend-csv' href='{html.escape(csv_href, quote=True)}' download>Download CSV</a>"
              if csv_href else "") + "</div>")
    return (head + bar + f"<div class='ke-view-chart'><div class='ke-legend'>{legend}</div>{svg}</div>"
            + table + f"{foot}</div>")


def _key_events_trend_table(days: list, series: dict, picked: list, prior: list | None, grain: str,
                            labels: list | None, unloaded: list) -> str:
    """Round 485 (queue H5): the trend chart's own series as a table, one
    row per day (or week or month), one column per drawn line, the prior
    period only when the chart draws it. Same numbers and rounding as the
    chart; a prior day the chart leaves as a gap reads "No data", and days
    not loaded yet (cut from the line) read "Not loaded yet", never 0."""
    def label(i, d):
        if labels and i is not None:
            return labels[i]
        try:
            x0 = dt.date.fromisoformat(d)
            return f"{x0:%b} {x0.day}"
        except ValueError:
            return d
    cols = len(picked) + (1 if prior else 0)
    head = "".join(f"<th scope='col' class='p-num'>{html.escape(nm)}</th>" for nm in picked)
    if prior:
        head += "<th scope='col' class='p-num'>Prior period</th>"
    rows = ""
    for i, d in enumerate(days):
        cells = "".join(f"<td class='p-num'>{series[nm][i]:,.0f}</td>" for nm in picked)
        if prior:
            cells += (f"<td class='p-num'>{prior[i]:,.0f}</td>" if prior[i] is not None else
                      "<td class='p-num ke-gap'>No data</td>")
        rows += f"<tr><th scope='row'><time datetime='{html.escape(d, quote=True)}'>{html.escape(label(i, d))}</time></th>{cells}</tr>"
    for d in unloaded:
        rows += (f"<tr><th scope='row'><time datetime='{html.escape(d, quote=True)}'>{html.escape(label(None, d))}"
                 f"</time></th><td class='ke-gap' colspan='{cols}'>Not loaded yet</td></tr>")
    total = "".join(f"<td class='p-num'>{sum(series[nm]):,.0f}</td>" for nm in picked)
    if prior:
        total += f"<td class='p-num'>{sum(v for v in prior if v is not None):,.0f}</td>"
    first = {"day": "Day", "week": "Week", "month": "Month"}.get(grain, "Day")
    return (f"<div class='ke-view-table ke-table-wrap' id='ke-trend-table' hidden>"
            f"<table class='ke-trend-table'><caption class='sr-only'>Key events per {html.escape(grain)}, "
            f"the numbers the chart draws</caption>"
            f"<thead><tr><th scope='col'>{first}</th>{head}</tr></thead><tbody>{rows}</tbody>"
            f"<tfoot><tr><th scope='row'>Total</th>{total}</tr></tfoot></table></div>")


KE_SOURCES = (("channel", "Channel"), ("source", "Source / medium"), ("campaign", "Campaign"),
              ("landing", "Landing page"))
KE_SOURCES_SHOWN = 25
# Round 264: whose channel a key event is credited to on the channel view.
KE_VISITS = (("channel", "This visit"), ("first", "First visit"))


def fetch_key_event_sources(slug: str, token: str, events: list, start, end, by: str = "channel") -> dict | None:
    """Round 258 (Key events page, slice 5a): where the picked key events
    came from, for the window and the prior period of the same length, in
    one read of the table the pipeline already fills: by channel group or
    source / medium (ga4_key_events_by_channel), by campaign
    (ga4_key_events_by_campaign), by landing page (round 261) or by the
    user's first channel (round 264, ga4_key_events_by_first_channel, with
    "not_pulled" before its first pull and "prior_from" / "cur_from" when the
    table starts inside the prior period or the window). {"cur": {label: n}, "pri": {label: n},
    "group": {source/medium label: channel group}}; None when the read
    failed (absence, never zero). Key events, never event counts."""
    events = [str(e) for e in (events or []) if str(e)][:KE_TREND_MAX]
    if not events and by != "landing":
        return {"cur": {}, "pri": {}, "group": {}}
    window = (end - start).days + 1
    prior_start = start - dt.timedelta(days=window)
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    params = [_p("slug", slug), _parr("evs", events), _p("s", start, "DATE"),
              _p("ps", prior_start, "DATE"), _p("e", end, "DATE")]
    if by == "landing":
        # Round 261: GA4's landing page report counts every key event of a
        # session; it does not split them by event, so this view is all key
        # events (the card says so), from the table the pipeline fills.
        sql = (f"SELECT IF(date >= @s, 'cur', 'pri') AS per, "
               # Review R261-1: one page, whatever its query string (UTM tags would split it).
               f"IFNULL(NULLIF(REGEXP_EXTRACT(landingPagePlusQueryString, r'^[^?#]*'), ''), '(not set)') AS label, "
               f"'' AS grp, SUM(keyEvents) AS a "
               f"FROM `{p}.ga4_landing_pages` WHERE client_slug=@slug AND date BETWEEN @ps AND @e "
               f"GROUP BY per, label HAVING SUM(keyEvents) > 0 "
               # Review R261-2 (round 269): the latest landing page pull, in
               # the same read. One that reached GA4's row cap was not
               # published (the earlier rows stand), and the card says so.
               f"UNION ALL SELECT 'cap' AS per, "
               f"IFNULL(REGEXP_EXTRACT(quality_reasons, r'truncated at ([0-9]+) rows'), '') AS label, "
               # Review R269-1: a later failure of another kind never hides the
               # cap (only a saved pull clears it). R269-2: only when the capped
               # pull's dates reach the window being viewed.
               f"'' AS grp, 0.0 AS a FROM (SELECT quality, quality_reasons, start_date, end_date "
               f"FROM `{p}.ingest_coverage` WHERE client_slug=@slug AND report='ga4_landing_pages' "
               f"AND (IFNULL(quality, 'exact') != 'failed' OR IFNULL(quality_reasons, '') LIKE '%truncated at%') "
               f"ORDER BY published_at DESC LIMIT 1) "
               f"WHERE quality='failed' AND quality_reasons LIKE '%truncated at%' "
               f"AND IFNULL(end_date, @e) >= @s AND IFNULL(start_date, @s) <= @e")
        params = [x for x in params if x["name"] != "evs"]
    elif by == "campaign":
        sql = (f"SELECT IF(date >= @s, 'cur', 'pri') AS per, IFNULL(sessionCampaignName, '(not set)') AS label, "
               f"'' AS grp, SUM(keyEvents) AS a FROM `{p}.ga4_key_events_by_campaign` "
               f"WHERE client_slug=@slug AND eventName IN UNNEST(@evs) AND date BETWEEN @ps AND @e "
               f"GROUP BY per, label HAVING SUM(keyEvents) > 0")
    elif by == "first":
        # Round 264: the channel that first brought each user (GA4's first
        # user default channel group), from its own table.
        sql = (f"SELECT IF(date >= @s, 'cur', 'pri') AS per, "
               f"IFNULL(NULLIF(firstUserDefaultChannelGroup, ''), '(not set)') AS label, "
               f"'' AS grp, SUM(keyEvents) AS a FROM `{p}.ga4_key_events_by_first_channel` "
               f"WHERE client_slug=@slug AND eventName IN UNNEST(@evs) AND date BETWEEN @ps AND @e "
               f"GROUP BY per, label HAVING SUM(keyEvents) > 0 "
               # Review R264-M1: the first day this client's table holds, in
               # the same read, so a prior period it does not cover yet is
               # never a change against zero (and no day at all is not pulled).
               f"UNION ALL SELECT 'first' AS per, CAST(MIN(date) AS STRING) AS label, '' AS grp, 0.0 AS a "
               f"FROM `{p}.ga4_key_events_by_first_channel` WHERE client_slug=@slug")
    else:
        dim = "sessionSourceMedium" if by == "source" else "sessionDefaultChannelGroup"
        grp = "ANY_VALUE(IFNULL(sessionDefaultChannelGroup, ''))" if by == "source" else "''"
        sql = (f"SELECT IF(date >= @s, 'cur', 'pri') AS per, IFNULL({dim}, '(not set)') AS label, "
               f"{grp} AS grp, "
               f"SUM(keyEvents) AS a FROM `{p}.ga4_key_events_by_channel` "
               f"WHERE client_slug=@slug AND eventName IN UNNEST(@evs) AND date BETWEEN @ps AND @e "
               f"GROUP BY per, label HAVING SUM(keyEvents) > 0")
    try:
        rows = _rows(sql, params, token)
    except Exception as exc:  # noqa: BLE001 - absence, never zero
        # Round 264: before its first pull the first channel table does not
        # exist yet; that is said as such, never as a failed read or a zero.
        # Review R264-m1: only this table missing, never a dataset or a job.
        msg = str(exc)
        if by == "first" and "Not found: Table" in msg and "ga4_key_events_by_first_channel" in msg:
            return {"cur": {}, "pri": {}, "group": {}, "not_pulled": True}
        return None
    out = {"cur": {}, "pri": {}, "group": {}}
    if by == "landing":
        cap = [r for r in rows or [] if r.get("per") == "cap"]
        rows = [r for r in rows or [] if r.get("per") != "cap"]
        if cap:
            n = str(cap[0].get("label") or "")
            out["capped"] = int(n) if n.isdigit() else True
    if by == "first":
        mark = [r for r in rows or [] if r.get("per") == "first"]
        rows = [r for r in rows or [] if r.get("per") != "first"]
        try:
            first_day = dt.date.fromisoformat(str((mark[0] if mark else {}).get("label") or "")[:10])
        except ValueError:
            first_day = None
        if first_day is None:
            # Review R264-m3: no day stored for this client yet is not pulled, never a zero.
            return dict(out, not_pulled=True)
        if first_day > prior_start:
            out["prior_from"] = first_day.isoformat()
        if first_day > start:
            out["cur_from"] = first_day.isoformat()
        if first_day > end:
            # Review R267-2: a table that starts after the window holds none of it.
            out["cur_none"] = True
    for r in rows or []:
        side = "cur" if r.get("per") == "cur" else "pri"
        label = str(r.get("label") or "(not set)")
        out[side][label] = out[side].get(label, 0.0) + float(r.get("a") or 0)
        if r.get("grp") and side == "cur":  # review R258-5: the window's own rows name the group
            out["group"][label] = str(r["grp"])
    return out


def _key_events_sources(src: dict | None, by: str, picked: list, base: str = "", window: int = WINDOW,
                        expected: float | None = None) -> str:
    """Round 258 (Key events page, slice 5a): the picked key events by channel
    group (this visit or, round 264, first visit), source / medium, campaign
    or landing page, with each row's share and its change against the prior
    period. The view switches with plain links (?kby=), so
    it costs no script; the picks are the trend chart's."""
    by = by if by in dict(KE_SOURCES) or by == "first" else "channel"
    tab = "channel" if by == "first" else by
    tabs = "".join(
        (f"<span class='on' aria-current='true'>{label}</span>" if k == tab else
         f"<a href='{html.escape(base + '&kby=' + k, quote=True)}'>{label}</a>")
        for k, label in KE_SOURCES)
    # Round 264: This visit / First visit, on the channel view only.
    visit = ""
    if tab == "channel":
        visit = "".join(
            (f"<span class='on' aria-current='true'>{label}</span>" if k == by else
             f"<a href='{html.escape(base + '&kby=' + k, quote=True)}'>{label}</a>")
            for k, label in KE_VISITS)
        visit = f"<nav class='ke-by ke-visit' aria-label='Count each key event under'>{visit}</nav>"
    head = (f"<div class='card ke-sources'><h3>Where key events come from</h3>"
            f"<nav class='ke-by' aria-label='Group key events by'>{tabs}</nav>{visit}")
    landing = by == "landing"
    if not picked and not landing:
        return head + "<p class='muted'>Pick at least one key event in the chart above.</p></div>"
    if src is None:
        return head + "<p class='muted'>This breakdown could not be read just now.</p></div>"
    if src.get("not_pulled"):
        return head + ("<p class='muted'>First visit channels are read from the next daily GA4 pull on. "
                       "This visit shows each key event under its session's channel now.</p></div>")
    cur, pri, grp = src.get("cur") or {}, src.get("pri") or {}, src.get("group") or {}
    total = sum(cur.values())
    if not total and not landing and expected is not None and expected >= 1:
        # Codex C258-1: the chart has key events for these picks, so an empty
        # breakdown is a table not loaded yet, never a recorded zero.
        return head + (f"<p class='muted ke-short'>This breakdown has none of the {expected:,.0f} key events the "
                       "chart shows for these picks: its table has not loaded this window yet.</p></div>")
    # Review R261-2 (round 269): the latest landing page pull reached GA4's
    # row cap and was not published, so these rows are the pull before it.
    capped = ""
    if landing and src.get("capped"):
        rows_n = src["capped"]
        capped = ("<p class='foot ke-short'>The latest landing page pull reached GA4's row limit"
                  + (f" of {rows_n:,} rows" if isinstance(rows_n, int) and not isinstance(rows_n, bool) else "")
                  + " and was not saved, so this breakdown shows the pull before it.</p>")
    if not total:
        if capped:
            # Review R269-3: the pull before it has nothing to show here.
            return head + capped.replace("so this breakdown shows the pull before it.",
                                         "and the pull before it has no key events on a landing page in this "
                                         "window.") + "</div>"
        return head + ("<p class='muted'>No key events were recorded on a landing page in this window.</p></div>"
                       if landing else
                       "<p class='muted'>None of the picked key events was recorded in this window.</p></div>")
    rows = sorted(cur.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    dim = dict(KE_SOURCES)[tab] + (" (first visit)" if by == "first" else "")
    body = ""
    for label, n in rows[:KE_SOURCES_SHOWN]:
        sub = (f"<span class='ke-sub'>{html.escape(grp[label])}</span>" if by == "source" and grp.get(label) else "")
        # Review R264-M1: a prior period the table does not cover has no change.
        chg = ("<span class='d flat'>not read</span>" if src.get("prior_from")
               else _delta(n, pri.get(label, 0.0), window))
        body += (f"<tr><td>{html.escape(label)}{sub}</td><td class='p-num'>{n:,.0f}</td>"
                 f"<td class='p-num'>{n / total * 100:.1f}%</td><td>{chg}</td></tr>")
    more = len(rows) - KE_SOURCES_SHOWN
    # Review R258-1: a breakdown table that lags the daily counts says so,
    # never a quiet shortfall (a refused pull leaves it on an earlier day).
    short = ""
    if expected is not None and expected - total >= 1 and not landing:
        short = (f"<p class='foot ke-short'>This breakdown counts {total:,.0f} of the {expected:,.0f} key events the "
                 f"chart shows for these picks: its table has not loaded every day of this window yet.</p>")
    if src.get("prior_from") or src.get("cur_from"):
        since = _ke_day(src.get("cur_from") or src.get("prior_from"))
        short += (f"<p class='foot ke-short'>First visit channels have been read since {html.escape(since)}"
                  # Review R267-3: a table that starts after the window holds none of it.
                  + (", after this window, so this window has none of them" if src.get("cur_none")
                     else ", so this window counts only the days since then" if src.get("cur_from") else "")
                  + "; the change against the prior period shows once that period has been read.</p>")
    names = "All key events" if landing else ", ".join(html.escape(n) for n in picked)
    return (head + f"<p class='foot'>{names}: {total:,.0f} key events in this window.</p>"
            f"<div style='overflow-x:auto'><table class='pages ke-src-table'><thead><tr><th>{dim}</th>"
            f"<th class='p-num'>Key events</th><th class='p-num'>Share</th><th>Change</th></tr></thead>"
            f"<tbody>{body}</tbody></table></div>"
            + (f"<p class='foot'>{more:,} more not shown, the smallest.</p>" if more > 0 else "")
            + short + capped
            + ("<p class='foot'>Landing pages count every key event of the session, not only the picked ones: "
               "GA4's landing page report does not split key events by event.</p></div>" if landing else
               "<p class='foot'>Each key event is counted under the channel that first brought its user, the way "
               "GA4's user acquisition report counts it, not under an attribution model.</p></div>"
               if by == "first" else
               "<p class='foot'>Each key event is counted under its session's source, the way GA4's traffic "
               "acquisition report counts it, not under an attribution model.</p></div>"))


def _small_multiples(trend: list, ev: str, ev_daily: dict | None,
                     ev_label: str) -> str:
    """All four daily metrics together, each with its OWN count scale --
    the v3 rule, because sessions dwarf key events on a shared axis.
    Daily values sit in a details fold per chart; no drawer needed."""
    if len(trend) < 2:
        return ""
    metrics = [("sessions", "Sessions"), ("engaged", "Engaged sessions"),
               ("key_events", ev_label if ev else "Key events"),
               ("new_users", "New users")]
    cards = ""
    for mid, label in metrics:
        if mid == "key_events" and ev and ev_daily is not None:
            series = [(d, ev_daily.get(str(d)[:10], 0.0)) for d, _v in trend]
            note = (f"{html.escape(ev)} only &middot; a day with no "
                    f"recorded row is a real zero inside this window")
        else:
            series = [(d, (v[mid] if isinstance(v, dict) else v))
                      for d, v in trend]
            note = ("All key events on the property" if mid == "key_events"
                    and ev else "")
        vals = [v for _, v in series]
        mx = max(max(vals), 1.0)
        n = len(vals)
        pts = " ".join(f"{10 + i * 580 / (n - 1):.1f},"
                       f"{130 - v / mx * 110:.1f}"
                       for i, v in enumerate(vals))
        dots = "".join(
            f"<circle cx='{10 + i * 580 / (n - 1):.1f}' "
            f"cy='{130 - v / mx * 110:.1f}' r='2.5' "
            f"style='fill:{_SM_VAR[mid]}'><title>{d}: {v:,.0f}</title>"
            f"</circle>" for i, (d, v) in enumerate(series))
        drows = "".join(f"<tr><td>{d}</td><td class='p-num'>{v:,.0f}"
                        f"</td></tr>" for d, v in series)
        import workspace as _ws
        hover = _ws.chart_hover([
            {"x": 10 + i * 580 / (n - 1), "y": 130 - v / mx * 110, "day": _ws.day_label(d), "value": f"{v:,.0f}"}
            for i, (d, v) in enumerate(series)], top=20, bottom=130, color=_SM_VAR[mid], label=label)
        cards += (
            f"<article class='sm-chart'><div class='sm-head'>"
            f"<span style='color:{_SM_VAR[mid]}'>&#9679; {label}"
            f"</span><strong>{sum(vals):,.0f}</strong></div>"
            f"<svg viewBox='0 0 600 160' role='img'{hover} aria-label='{label} "
            f"per day, own scale, maximum {mx:,.0f}'>"
            f"<path d='M10 20H590M10 75H590M10 130H590' "
            f"stroke='var(--border)' fill='none'/>"
            f"<polyline points='{pts}' fill='none' "
            f"style='stroke:{_SM_VAR[mid]}' stroke-width='2.5'/>{dots}"
            f"<text x='10' y='152'>{series[0][0]}</text>"
            f"<text x='500' y='152'>{series[-1][0]}</text></svg>"
            + (f"<p class='foot'>{note}</p>" if note else "")
            + f"<details class='sm-days'><summary>Daily values</summary>"
              f"<div style='overflow-x:auto'><table class='pages'>"
              f"<thead><tr><th>Date</th><th class='p-num'>{label}</th>"
              f"</tr></thead><tbody>{drows}</tbody></table></div>"
              f"</details></article>")
    return (f"<div class='card'><h3>Activity over time</h3>"
            f"<p class='foot'>All four metrics together, each on its own "
            f"count scale: a shared axis would flatten the "
            f"smaller series into false calm.</p>"
            f"<div class='sm-grid'>{cards}</div></div>")


KE_METHODS = {"ONCE_PER_EVENT": "Once per event", "ONCE_PER_SESSION": "Once per session"}
KE_ADS_STATE = {"no_ads": "Google Ads not connected", "unread": "Could not be read just now",
                "pending": "Not read yet"}


def _ke_links(name: str, ads: dict) -> tuple:
    """Round 253: (counting method, Google Ads) for one key event, from what
    the Google Ads account check recorded (app._ga4_key_event_links). Never
    a guess: what was not read says so."""
    state = (ads or {}).get("state")
    if state != "ok":
        return "Not read yet", KE_ADS_STATE.get(state, "Not read yet")
    counting, capped = ads.get("counting"), ads.get("capped") is True
    if not isinstance(counting, dict):
        # Review R253-2: GA4's methods are read for a property Google Ads imports from.
        method = "Not read"
    elif name not in counting:
        # GA4 listed this property's key events at the check and this one was not among them.
        method = "Not read yet" if capped else "Not a key event at the last check"
    else:
        method = KE_METHODS.get(str(counting.get(name) or ""), "Not read yet")
    mine = [i for i in ads.get("imports") or [] if isinstance(i, dict) and i.get("event") == name]
    if not mine:
        return method, "Not read yet" if capped else "Not imported"
    if any(i.get("primary") for i in mine):
        return method, "Imported as primary"
    # Review R253 recheck: a cut list may have dropped this event's primary import.
    return method, "Not read yet" if capped else "Imported as secondary"


def _ke_value(events: dict) -> float | None:
    """Round 255: the key event value of a window: eventValue summed over the
    events that recorded a key event in it. None when none of them carried a
    value read (rows from before the value was kept), never a 0 guess."""
    vals = [(v or {}).get("value") for v in (events or {}).values()
            if float((v or {}).get("key_events") or 0) > 0]
    vals = [float(x) for x in vals if isinstance(x, (int, float))]
    # Review R255-2: GA4 answers 0 for an event that carries no value, so an
    # all zero total is "no value recorded", never "$0".
    total = sum(vals) if vals else 0.0
    return total if total else None


def fetch_user_key_event_rate(slug: str, token: str, start, end) -> dict | None:
    """Round 262: GA4's user key event rate for this window, as the pipeline
    pulled it undimensioned (ga4_window_rates): only for a preset 7, 28 or
    90 day window ending yesterday's pull, the way the window totals are
    matched. {"state": "ok", "cur": fraction|None, "pri": fraction|None},
    {"state": "range"} for any other range, None when the read failed or
    the pull has not run (never a guess)."""
    window = (end - start).days + 1
    if window not in (7, 28, 90):
        return {"state": "range"}
    try:
        rows = _rows(
            f"SELECT range_name, userKeyEventRate FROM `{GCP_PROJECT}.{BQ_DATASET}.ga4_window_rates` "
            f"WHERE client_slug=@slug AND window_days=@w AND date = @pulled_on "
            f"QUALIFY ROW_NUMBER() OVER (PARTITION BY range_name ORDER BY date DESC) = 1",
            [_p("slug", slug), _p("w", window, "INT64"), _p("pulled_on", end + dt.timedelta(days=1), "DATE")], token)
    except Exception:  # noqa: BLE001 - the table may not exist before the first pull
        return None
    got = {str(r.get("range_name") or ""): r.get("userKeyEventRate") for r in rows or []}
    if "current" not in got:
        return None

    def num(v):
        try:
            return float(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None
    return {"state": "ok", "cur": num(got.get("current")), "pri": num(got.get("prior"))}


def _key_events_cards(events: dict, prior: dict | None, rate: dict | None, currency: str = "",
                      window: int = WINDOW, user_rate: dict | None = None) -> str:
    """Round 255 (Key events page, slice 3): the summary cards the GA4 tiles
    do not already carry (Key events and its change is the tile above).
    Session key event rate: sessions that held a key event over sessions,
    from GA4's own sessionKeyEventRate (the Overview's read, app passes
    {"cur": (key event sessions, sessions), "pri": ...}); None says it was
    not read. User key event rate is not in the daily pull yet and says so.
    Key event value: _ke_value in the GA4 property's currency."""
    def card(label, val, delta, note):
        return (f"<div class='tile ke-tile'><div class='t-label'>{label}</div>"
                f"<div class='t-value'>{val}</div>{delta}<p class='ke-note'>{note}</p></div>")

    def pct(pair):
        try:
            kes, ses = pair
            return (float(kes) / float(ses) * 100) if kes is not None and ses else None
        except (TypeError, ValueError):
            return None
    r_now = pct((rate or {}).get("cur") or (None, 0))
    r_pri = pct((rate or {}).get("pri") or (None, 0))
    if r_now is None:
        # Review R255-4: a read that did not answer is not the stored rows.
        rate_card = card("Session key event rate", "&mdash;", "<span class='d flat'>not read yet</span>",
                         "GA4's session key event rate could not be read just now." if not rate else
                         "GA4's session key event rate is not in the stored rows for these dates.")
    else:
        # Review R255-3: a prior period not read is said as such.
        delta = (_delta(r_now, r_pri, window) if r_pri is not None
                 else "<span class='d flat'>prior period not read</span>")
        rate_card = card("Session key event rate", f"{r_now:.1f}%", delta,
                         "Sessions with at least one key event, from GA4's own rate.")
    # Round 262: GA4's own user key event rate, pulled per preset window.
    u = user_rate or {}
    u_now = u.get("cur") if u.get("state") == "ok" else None
    if isinstance(u_now, (int, float)):
        u_pri = u.get("pri")
        delta = (_delta(u_now * 100, u_pri * 100, window) if isinstance(u_pri, (int, float))
                 else "<span class='d flat'>prior period not read</span>")
        user_card = card("User key event rate", f"{u_now * 100:.1f}%", delta,
                         "Users with at least one key event, GA4's own rate for this range.")
    elif u.get("state") == "range":
        user_card = card("User key event rate", "&mdash;", "<span class='d flat'>preset ranges only</span>",
                         "GA4 gives this rate for the last 7, 28 or 90 days; it cannot be added up across days.")
    else:
        # Review R262-1: only the last pull is kept, so name the ranges it covers.
        user_card = card("User key event rate", "&mdash;", "<span class='d flat'>not read yet</span>",
                         "GA4's user key event rate is read daily for the last 7, 28 and 90 days; it shows for "
                         "those ranges after the daily pull.")
    v_now, v_pri = _ke_value(events), _ke_value(prior or {})
    if v_now is None:
        value_card = card("Key event value", "&mdash;", "<span class='d flat'>not read yet</span>",
                          "No event value was recorded on these key events.")
    else:
        code = _norm_cur(currency)
        delta = (_delta(v_now, v_pri, window) if v_pri is not None
                 else "<span class='d flat'>no value in the prior period</span>")
        value_card = card("Key event value", money_in(v_now, code), delta,
                          "Event value on key events" + ("." if code else ", in the property's currency."))
    return f"<div class='tiles ke-tiles'>{rate_card}{user_card}{value_card}</div>"


KE_WITNESSES = (("ga4", "GA4"), ("google", "Google Ads"), ("meta", "Meta"))


def _ke_day(d) -> str:
    try:
        x = dt.date.fromisoformat(str(d)[:10])
    except ValueError:
        return ""
    return f"{x:%b} {x.day} {x.year}"


def _key_events_health(brief) -> str:
    """Round 256 (Key events page, slice 3b): the health strip, above the
    table because a broken event matters more than its volume. It reads the
    Brain's daily pass as it was stored (autopilot briefing: the goal event,
    each witness's last 30 days and Signal Watch's incidents), never Signal
    Watch live. One line per witness with the last day it recorded the goal,
    then each open incident in red with the spend that ran blind and the
    Tag Manager publish when one is named (Signal Watch's own sentence)."""
    sig = (brief or {}).get("signal") if isinstance(brief, dict) else None
    if not isinstance(sig, dict):
        return ("<div class='card ke-health'><h3>Event health</h3><p class='muted'>Event health comes from the "
                "Brain's daily pass, which has not checked this client yet.</p></div>")
    goal = sig.get("goal") if isinstance(sig.get("goal"), dict) else {}
    name = str(goal.get("ga4_event") or goal.get("label") or "the goal event")
    days = [str(d) for d in (sig.get("days") or []) if isinstance(d, str)]
    series = sig.get("series") if isinstance(sig.get("series"), dict) else {}
    read = sig.get("witnesses_read") if isinstance(sig.get("witnesses_read"), list) else None
    lines, watched, ok_read = [], [], []
    # Review R263-1: a witness the pass found not connected is said as such,
    # and never counts as the second witness of the all clear.
    trk = (brief or {}).get("tracking") if isinstance((brief or {}).get("tracking"), dict) else {}
    absent = {str(r.get("witness")) for r in (trk.get("witnesses") or [])
              if isinstance(r, dict) and r.get("state") == "not_connected"}
    for w, label in KE_WITNESSES:
        vals = series.get(w)
        if not isinstance(vals, list):
            continue
        if w in absent:
            lines.append(f"<li><b>{label}</b>: not connected</li>")
            continue
        watched.append(label)
        # Review R256-4: no days read is not "nothing recorded".
        if (read is not None and w not in read) or not days:
            lines.append(f"<li><b>{label}</b>: not read at the last pass</li>")
            continue
        ok_read.append(w)
        last = ""
        for d, v in zip(days, vals):
            try:
                if float(v or 0) > 0:
                    last = d
            except (TypeError, ValueError):
                continue
        lines.append(f"<li><b>{label}</b>: " + (f"last recorded {html.escape(_ke_day(last))}" if last and _ke_day(last)
                                                 else f"nothing recorded in the last {len(days)} days") + "</li>")
    incs = [i for i in (sig.get("incidents") or []) if isinstance(i, dict)]
    open_ = [i for i in incs if i.get("open")][:3]
    alerts = "".join(f"<p class='ke-alert' role='status'><b>Open:</b> {html.escape(str(i.get('sentence') or ''))}</p>"
                     for i in open_ if i.get("sentence"))
    errs0 = sig.get("errors") if isinstance(sig.get("errors"), dict) else {}
    top0 = (brief or {}).get("errors") if isinstance((brief or {}).get("errors"), dict) else {}
    # Codex C256-2: the all clear only when the pass established it: GA4 and
    # at least one other witness read over days that were read, and no read
    # of the check (a witness, its spend, GA4's day coverage) failed. A
    # witness this client does not have (not read, no error) does not block it.
    # Review R263-2: an error key counts as failed whatever its stored value,
    # the same rule as the footer below.
    failed = bool(errs0) or bool(top0.get("signal"))
    proven = bool(days) and "ga4" in ok_read and len(ok_read) >= 2 and not failed
    # Review R263-3: the reason it could not be determined, as it was.
    why = ("no day was read" if not days else
           "not every read it needs succeeded" if failed else
           "GA4 was not read" if "ga4" not in ok_read else
           "GA4 was the only witness read, so there was nothing to compare it against")
    if not alerts:
        alerts = (f"<p class='ke-ok'>No witness has gone quiet on {html.escape(name)} while money was spent.</p>"
                  if proven else
                  f"<p class='ke-unknown'>Whether {html.escape(name)} went quiet while money was spent could not be "
                  f"determined at the last pass: {why}.</p>" if lines else "")
    # Review R256-1: the pass that ran (generated_at), not the last live one.
    when = _ke_day((brief or {}).get("generated_at") or (brief or {}).get("live_at") or "")
    errs = sig.get("errors") if isinstance(sig.get("errors"), dict) else {}
    # Review R256-2: Signal Watch's own read failing leaves no series at all.
    top = (brief or {}).get("errors") if isinstance((brief or {}).get("errors"), dict) else {}
    if top.get("signal") or not lines:
        errs = dict(errs or {}, signal=True)
    # Review R256-3: name only the witnesses this pass carried.
    others = [x for x in watched if x != "GA4"]
    scope = (f"in GA4 against {' and '.join(others)}" if others and "GA4" in watched else
             f"in {' and '.join(watched)}" if watched else "")
    return ("<div class='card ke-health'><h3>Event health</h3>"
            f"<p class='foot'>Watching {html.escape(name)}, the goal event" + (f", {scope}" if scope else "") + ".</p>"
            + (f"<ul class='ke-witness'>{''.join(lines)}</ul>" if lines else "")
            + alerts
            + (("<p class='foot'>The last pass could not read the witnesses.</p>" if not lines else
                "<p class='foot'>Some witnesses could not be read at the last pass.</p>") if errs else "")
            + "<p class='foot'>From the Brain's daily pass" + (f" of {html.escape(when)}" if when else "")
            + ". Other key events are not watched across platforms.</p></div>")


def key_events_csv(events: dict, ads: dict | None, property_id: str, start, end, currency: str = "") -> str:
    """Round 260: the Key events table as CSV, most first: the same rows,
    shares and states the page shows (_ke_links), the value as GA4 returned
    it with the property's currency named once above. A text cell a
    spreadsheet would run as a formula is written as text."""
    import csv
    import io
    try:  # review R260-1: the one formula rule the other exports use
        from product_revenue import FORMULA_START as start_chars
    except ImportError:
        from portal.product_revenue import FORMULA_START as start_chars

    def safe(v):
        # Review R260-2: a leading space does not hide a formula.
        return ("'" + v) if isinstance(v, str) and v.lstrip(" ")[:1] in start_chars else v
    rows = [(str(n), float((v or {}).get("key_events") or 0), float((v or {}).get("count") or 0), (v or {}).get("value"))
            for n, v in (events or {}).items() if float((v or {}).get("key_events") or 0) > 0]
    rows.sort(key=lambda r: (-r[1], r[0].lower()))
    total = sum(r[1] for r in rows)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow([f"Source: GA4 property {property_id or 'not recorded'}, key events by event name"])
    w.writerow([f"Window: {start} to {end}"])
    w.writerow([f"Value currency: {_norm_cur(currency) or 'not recorded'}; counts are occurrences, not unique people"])
    if ads is not None and (ads or {}).get("state") == "ok":
        w.writerow([f"Counting method and Google Ads import from the Google Ads account check of "
                    f"{str(ads.get('at') or '')[:10] or 'its last run'}"])
    w.writerow([])
    w.writerow(["Key event", "Key events", "Share", "Events recorded", "Value", "Counting method", "Google Ads"])
    if not rows:  # review R260-3: said, as the page says it
        w.writerow(["No key events were recorded in this window."])
    for n, k, c, v in rows:
        m, g = _ke_links(n, ads) if ads is not None else ("", "")
        w.writerow([safe(n), f"{k:.0f}", f"{(k / total * 100 if total else 0):.1f}%", f"{c:.0f}",
                    ("" if not isinstance(v, (int, float)) else repr(float(v))), m, g])
    return buf.getvalue()


def _key_events_table(events: dict, sort: str = "", base: str = "", ads: dict | None = None,
                      currency: str = "", csv_href: str = "") -> str:
    """Round 252 (Key events page, slice 1): every event the property counts
    as a key event in this window, from the read the GA4 tab already made
    (ga4_key_events: eventCount and keyEvents per event), so the page adds no
    read. An event is listed when it recorded a key event. Counts are
    occurrences, never people. `sort` is name, count or events (by count
    when anything else); the headers sort with plain links, no script."""
    rows = [(str(n), float((v or {}).get("key_events") or 0), float((v or {}).get("count") or 0))
            for n, v in (events or {}).items() if float((v or {}).get("key_events") or 0) > 0]
    # Round 255: a Value column when any listed event carried a value read.
    vals = {str(n): (v or {}).get("value") for n, v in (events or {}).items()}
    show_value = any(isinstance(vals.get(r[0]), (int, float)) and vals.get(r[0]) for r in rows)
    if not rows:
        return ("<div class='card ke-card'><h3>Key events</h3><p class='muted'>No key events were recorded in "
                "this window.</p></div>")
    total = sum(r[1] for r in rows)
    key = {"name": lambda r: (r[0].lower(),), "events": lambda r: (-r[2], r[0].lower())}.get(
        sort, lambda r: (-r[1], r[0].lower()))
    rows.sort(key=key)
    on = sort if sort in ("name", "events") else "count"

    def head(k, label, cls=""):
        cur = " aria-sort='" + ("ascending" if k == "name" else "descending") + "'" if k == on else ""
        href = html.escape(f"{base}&ksort={k}" if base else f"?tab=ga4&area=keyevents&ksort={k}", quote=True)
        return f"<th{cls}{cur}><a href='{href}' data-ke-sort='{k}'>{label}</a></th>"
    def links(n):
        if ads is None:
            return ""
        m, g = _ke_links(n, ads)
        return f"<td>{html.escape(m)}</td><td>{html.escape(g)}</td>"
    def value(n):
        if not show_value:
            return ""
        v = vals.get(n)
        return (f"<td class='p-num'>{money_in(float(v), _norm_cur(currency))}</td>"
                if isinstance(v, (int, float)) else "<td class='p-num'>&mdash;</td>")
    body = "".join(
        f"<tr><td>{html.escape(n)}</td><td class='p-num'>{k:,.0f}</td>"
        f"<td class='p-num'>{(k / total * 100 if total else 0):.1f}%</td><td class='p-num'>{c:,.0f}</td>"
        f"{value(n)}{links(n)}</tr>"
        for n, k, c in rows)
    source = ""
    if ads is not None:
        at = str((ads or {}).get("at") or "")[:10]
        try:
            _d = dt.date.fromisoformat(at)
            at = f"{_d:%b} {_d.day} {_d.year}"
        except ValueError:
            at = ""
        if (ads or {}).get("state") == "ok":
            source = ("<p class='foot'>Counting method and Google Ads import from the Google Ads account check"
                      + (f" of {html.escape(at)}" if at else "")
                      + ". GA4's counting method is read for a property Google Ads imports from.</p>")
        else:
            source = ("<p class='foot'>Counting method and Google Ads import are read by the Google Ads account "
                      "check; " + ("this client has no Google Ads account." if (ads or {}).get("state") == "no_ads"
                                   else "its next run records them.") + "</p>")
    return (f"<div class='card ke-card'><h3>Key events</h3>"
            f"<p class='foot'>{len(rows)} key event{'' if len(rows) == 1 else 's'} recorded in this window, "
            f"{total:,.0f} in all. Counts are occurrences, not unique people.</p>"
            f"<div style='overflow-x:auto'><table class='pages ke-table'><thead><tr>"
            + head("name", "Key event") + head("count", "Key events", " class='p-num'")
            + "<th class='p-num'>Share</th>" + head("events", "Events recorded", " class='p-num'")
            + ("<th class='p-num'>Value</th>" if show_value else "")
            + ("<th>Counting method</th><th>Google Ads</th>" if ads is not None else "")
            + f"</tr></thead><tbody>{body}</tbody></table></div>{source}"
            + (f"<p class='foot'><a class='ke-csv' href='{html.escape(csv_href, quote=True)}' download>Download CSV</a></p>"
               if csv_href else "") + "</div>")


def _funnel_matrix(tree: dict | None, cfg: dict, ev: str) -> str:
    """The v3 funnel map by channel: each GA4 channel group's sessions,
    engaged sessions and the EVENT-type funnel steps' counts, plus the
    selected key event's own column. Counts, never a continuation claim
    -- the scope line repeats the rule."""
    if not tree or not tree.get("groups"):
        return ""
    steps = [s for s in (cfg.get("funnel_steps") or [])
             if s.get("source") == "event" and (s.get("ref") or "").strip()]
    ev_group = tree.get("ev_group") or {}
    cols = ["Sessions", "Engaged"] + [
        html.escape(s.get("label") or s["ref"]) for s in steps]
    if ev:
        cols.append(f"Key event: {html.escape(ev)}")
    head = "".join(f"<th class='p-num'>{c}</th>" for c in cols)
    body = ""
    for g, gv in sorted(tree["groups"].items(),
                        key=lambda kv: -kv[1].get("sessions", 0)):
        evs = ev_group.get(g) or {}
        cells = (f"<td class='p-num'>{gv.get('sessions', 0):,.0f}</td>"
                 f"<td class='p-num'>{gv.get('engaged', 0):,.0f}</td>")
        for s in steps:
            v = evs.get(s["ref"])
            cells += (f"<td class='p-num'>{v:,.0f}</td>" if v is not None
                      else "<td class='p-num muted'>&mdash;</td>")
        if ev:
            v = evs.get(ev)
            cells += (f"<td class='p-num'>{v:,.0f}</td>" if v is not None
                      else "<td class='p-num muted'>&mdash;</td>")
        body += f"<tr><td><b>{html.escape(g)}</b></td>{cells}</tr>"
    return (f"<div class='card'><h3>Funnel map by channel</h3>"
            f"<div style='overflow-x:auto'><table class='pages'>"
            f"<thead><tr><th>Channel</th>{head}</tr></thead>"
            f"<tbody>{body}</tbody></table></div>"
            f"<p class='foot'>Counts grouped by the session's own channel. "
            f"Sessions to engaged sessions follows the same sessions; the "
            f"event columns are counts in the same window, never proof the "
            f"same people moved through them in order. Key-event selection "
            f"changes the last column; the saved funnel keeps its defined "
            f"steps.</p></div>")


def render_ga4(data: dict | None, cfg: dict | None = None,
               geo_links: dict | None = None,
               jopts: dict | None = None) -> str:
    """Round 20: the GA4 tab in the v3 arrangement. Falls back to the
    classic single page when no area links are supplied (tests and any
    older caller keep their exact output through render())."""
    jopts = jopts or {}
    if not data or not jopts.get("area_links"):
        return render(data, cfg, geo_links, jopts)
    cfg = cfg or {}
    area = jopts.get("area") or "overview"
    if area not in dict(GA4_AREAS):
        area = "overview"
    ev = jopts.get("ev") or ""
    events = data.get("events") or {}
    key_events = sorted(n for n, v in events.items()
                        if (v or {}).get("key_events"))
    if ev and ev not in key_events:
        ev = ""
    cur = data["current"]
    window = int(data.get("window") or WINDOW)
    # Queue H4: fetch() compares with the equal length range just before.
    vs = _gov.prior_label(data.get("start"), data.get("end"))

    # The key-event selector: a GET form, the same server mechanics as
    # every other control. The chip beside it is the selected event's
    # own recorded count -- event occurrences, not unique people.
    filterbar = ""
    if key_events:
        opts = "<option value=''>All key events</option>" + "".join(
            f"<option value='{html.escape(n, quote=True)}'"
            f"{' selected' if n == ev else ''}>{html.escape(n)}</option>"
            for n in key_events)
        chip = ""
        if ev:
            cnt = (events.get(ev) or {}).get("key_events") or 0
            chip = (f"<span class='small'>{cnt:,.0f} {html.escape(ev)} "
                    f"events in this window &middot; occurrences, not "
                    f"unique people</span>")
        filterbar = (
            f"<form method='get' action='{jopts.get('action', '')}' "
            f"class='rangeform ga-eventbar'>{jopts.get('hidden', '')}"
            f"{jopts.get('keep_hidden', '')}"
            f"<div class='ctl-field'><label class='ctl-label' "
            f"for='ctl-ev'>Key event</label>"
            f"<select id='ctl-ev' name='ev' "
            f"onchange='this.form.requestSubmit()'>{opts}</select></div>"
            f"{chip}</form>")

    # The v3 prototype's worktabs, not the hidden top tabbar: the
    # workspace shell hides .tabbar (the rail is the navigation), so
    # the areas ride the same underline pills as the Google Ads head.
    tabs = ("<nav class='worktabs ga-areas' aria-label='GA4 areas'>"
            + "".join(
                f"<a class='{'on' if aid == area else ''}' "
                f"href='{jopts['area_links'].get(aid, '#')}'>"
                f"{html.escape(label)}</a>"
                for aid, label in GA4_AREAS
                if aid not in (jopts.get("hidden_areas") or ())) + "</nav>")
    # Round 164: How we group your traffic, reachable from every GA4 area.
    _gh = (jopts.get("grouping") or {}).get("href")
    if _gh:
        tabs += (f"<p class='rg-entry small'><a href='{html.escape(_gh, quote=True)}' class='rg-link'>"
                 f"How we group your traffic</a></p>")

    if area == "products":
        # Round 112: the product graph, for a property that records products.
        return tabs + (jopts.get("products_html") or "")
    if area == "overview":
        # The Overview carries its own filter bar and KPI rows, so the
        # summary, event bar and tiles above the strip are not repeated.
        return tabs + (jopts.get("overview_html") or "")

    out = (f"<div class='period'>{data['start']} to {data['end']} &middot; "
           f"compared with the previous {window} days</div>"
           + _exec_strip(data, cfg, window) + filterbar
           + _tiles(cur, data.get("prior", {}), window,
                    bool(data.get("exact_totals")), vs)
           + tabs)

    kpi_label = ((cfg.get("primary_kpi") or {}).get("label") or "Key events")
    scope = cfg.get("channels_in_scope") or []
    if area == "acquisition":
        ev_label = html.escape(ev) if ev else "Key events"
        out += _small_multiples(data.get("trend") or [], ev,
                                jopts.get("ev_daily"), ev_label)
        chan = _channels(data.get("channels", []), scope, kpi_label, jopts.get("grouping"))
        if chan:
            out += f"<div class='card'>{chan}</div>"
    elif area == "funnel":
        fun = _funnel(cfg, cur, events, data.get("tree"),
                      jopts.get("fsteps"), jopts.get("fmodes"),
                      (jopts.get("measurement") or {}).get("rows"),
                      jopts.get("funnel_pills") or "")
        if fun:
            out += f"<div class='card'>{fun}</div>"
        out += _funnel_matrix(data.get("tree"), cfg, ev)
        if data.get("tree"):
            out += _customer_journey(data["tree"], jopts)
    elif area == "pages":
        # Round 501: the campaign journey preview (cj=1); absent, nothing is added.
        out += jopts.get("cj_html") or ""
        flow = _sankey(data.get("flows", []))
        if flow:
            out += f"<div class='card'>{flow}</div>"
        if data.get("pages"):
            site_rate = (cur["engaged"] / cur["sessions"] * 100
                         if cur.get("sessions") else None)
            host = (data.get("tree") or {}).get("site_host")
            out += (f"<div class='card'>"
                    f"{_pages(data['pages'], site_rate, host)}</div>")
    elif area == "keyevents":
        # Round 255: the summary cards, the health strip, then the table.
        out += _key_events_cards(events, data.get("events_prior"), jopts.get("ke_rate"),
                                 jopts.get("ke_currency") or "", window, user_rate=jopts.get("ke_user_rate"))
        # Round 486 (queue H2): a logged change inside the cards' comparison is said beside them.
        out += str((jopts.get("ke_trend") or {}).get("note") or "")
        out += jopts.get("ke_health") or ""
        # Round 259: the table's sort links keep the chart's picks and views.
        _kt0 = jopts.get("ke_trend") or {}
        _tstate = ""
        if _kt0:
            _p0 = _kt0.get("picked") or []
            _tstate = ((("".join("&kev=" + urllib.parse.quote(n) for n in _p0) if _p0 else "&kev=-")
                        if _kt0.get("asked") else "")
                       + (f"&kby={_kt0['by']}" if _kt0.get("by") not in (None, "channel") else "")
                       + (f"&kgrain={_kt0['grain']}" if _kt0.get("grain") not in (None, "day") else ""))
        out += _key_events_table(events, jopts.get("ksort") or "",
                                 (jopts.get("area_links") or {}).get("keyevents", "") + _tstate,
                                 ads=jopts.get("ke_ads"), currency=jopts.get("ke_currency") or "",
                                 csv_href=jopts.get("ke_csv") or "")
        # Round 257: the trend chart with the multi select, below the table.
        if jopts.get("ke_trend") is not None:
            out += _key_events_trend([d for d, _v in (data.get("trend") or [])], jopts["ke_trend"].get("daily"),
                                     jopts["ke_trend"].get("picked") or [],
                                     {n: float((v or {}).get("key_events") or 0) for n, v in (events or {}).items()},
                                     form=dict(jopts["ke_trend"].get("form") or {},
                                               base=(jopts.get("area_links") or {}).get("keyevents", "")),
                                     marks=jopts["ke_trend"].get("marks"), window=window,
                                     prior_marks=jopts["ke_trend"].get("prior_marks"),
                                     span=jopts["ke_trend"].get("span"),
                                     incidents=jopts["ke_trend"].get("incidents"),
                                     grain=jopts["ke_trend"].get("grain") or "day",
                                     csv_href=jopts.get("ke_csv") or "")
            # Round 258: where the picked key events came from.
            _kt = jopts["ke_trend"]
            _picked = _kt.get("picked") or []
            _kbase = ((jopts.get("area_links") or {}).get("keyevents", "")
                      + ("".join("&kev=" + urllib.parse.quote(n) for n in _picked) if _picked else "&kev=-")
                      + str((_kt.get("form") or {}).get("sort_tail") or ""))
            _daily = _kt.get("daily") if isinstance(_kt.get("daily"), dict) else None
            _expected = (sum(float(v or 0) for n in _picked for v in ((_daily.get("cur") or {}).get(n) or {}).values())
                         if _daily is not None else None)
            out += _key_events_sources(_kt.get("sources"), _kt.get("by") or "channel", _picked,
                                       _kbase, window, expected=_expected)
            out += jopts.get("ke_attr") or ""  # round 265: the lazy comparison frame
        out += jopts.get("ke_config") or ""  # round 268: the Configure drawer
    elif area == "timing":
        hm = _hour_heatmap(data.get("hours", []))
        out += (f"<div class='card'>{hm}</div>" if hm else
                "<div class='card'><p class='muted'>No recorded hourly "
                "rows in this window.</p></div>")
        if ev:
            out += ("<p class='foot'>Timing counts all key events. "
                    f"Timing for {html.escape(ev)} alone needs the "
                    f"event-level hourly extract.</p>")
    else:  # audience
        # Round 506 (H6.2): purchases, revenue and change vs prior when
        # the caller read them (geo_money); absent, the table is as before.
        # Round 528: the page passes the money table as a lazy frame
        # (geo_money_frame); the frame renders audience_money_card.
        _gframe = jopts.get("geo_money_frame") or ""
        wide = "geo_money" in data or bool(_gframe and data.get("geo"))
        if "geo_money" in data:
            geo = audience_money_card(data, geo_links, jopts.get("geo_currency") or "")
        elif wide:
            geo = _gframe
        else:
            geo = _geo_table(data.get("geo", []),
                             data.get("geo_level", "country"), geo_links)
        dev = _device_donut(data.get("devices", []))
        if wide and geo:
            # The money table takes the full width; devices sit below it.
            out += geo
            if dev:
                out += f"<div class='half'><div class='card'>{dev}</div></div>"
        elif geo or dev:
            out += ("<div class='half'>"
                    + (f"<div class='card'>{geo}</div>" if geo else "")
                    + (f"<div class='card'>{dev}</div>" if dev else "")
                    + "</div>")
        # Round 507 (H6.3): compare areas (a link, or the open comparison).
        out += jopts.get("gc_html") or ""
        demo = _demographics(data.get("demo", []))
        if demo:
            out += f"<div class='card'>{demo}</div>"
        if not (geo or dev or demo):
            out += ("<div class='card'><p class='muted'>No recorded "
                    "audience rows in this window.</p></div>")
    return out


# ============================================================================
# META DASHBOARD
# ============================================================================

META_TREND_METRICS = [("spend", "Spend"), ("results", "Results"),
                      ("link_clicks", "Link clicks"),
                      ("impressions", "Impressions")]
# Reach and frequency are deliberately absent from anything summed: they are
# deduplicated metrics, and summing reach across rows counts the same person
# once per row. Their tiles come only from meta_window_totals (account-level,
# whole-range pulls). Same reasoning that fixed the GA4 Users tile.


# Meta reports the SAME event under up to five alias action types
# (complete_registration, omni_complete_registration, fb_pixel_..., offsite_
# ..._add_meta, ..._add_20_s) with identical counts. Listing all of them makes
# the dropdown unusable and invites double-counting reads. One family, one
# entry. Token order matters: specific event tokens before "lead", because
# alias suffixes like "_add_meta_leads" contain the word.
_EVENT_TOKENS = [
    ("complete_registration", "complete_registration"),
    ("landing_page_view", "landing_page_view"),
    ("content_view", "view_content"), ("view_content", "view_content"),
    ("add_to_cart", "add_to_cart"), ("initiate_checkout", "initiate_checkout"),
    ("add_payment_info", "add_payment_info"),
    ("add_to_wishlist", "add_to_wishlist"),
    ("start_trial", "start_trial"), ("subscribe", "subscribe"),
    ("purchase", "purchase"), ("donate", "donate"),
    ("submit_application", "submit_application"), ("schedule", "schedule"),
    ("messaging_conversation_started", "messaging_started"),
    ("search", "search"), ("lead", "lead"),
]


# Round 420 (section 8 round 4): Meta's lead family in the order
# src/transform.py counts it, and message conversations started. The same
# keys as portal/business_overview.py (tests/test_round420.py holds them
# equal), kept here so this module imports nothing new.
META_LEAD_KEYS = ("lead", "offsite_conversion.fb_pixel_lead", "onsite_conversion.lead_grouped")
META_MESSAGES = "onsite_conversion.messaging_conversation_started_7d"


def _canonical_action(atype: str) -> str:
    a = (atype or "").lower()
    if a.startswith("offsite_conversion.custom."):
        return a                       # individual customs are themselves
    for tok, canon in _EVENT_TOKENS:
        if tok in a:
            return canon
    return a[5:] if a.startswith("omni_") else a


def _dedupe_actions(atypes: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """One entry per event family. The representative is the plainest alias
    (exact canonical name, else omni_<name>, else first seen); volume is the
    family max, never the sum -- aliases are the same conversions recounted.
    The fb_pixel_custom rollup is dropped whenever individual custom
    conversions exist: it is their sum wearing a vaguer name."""
    have_customs = any(a.startswith("offsite_conversion.custom.")
                       for a, _n in atypes)
    fams: dict[str, tuple[str, float]] = {}
    order: list[str] = []
    for at, n in atypes:
        if at == "offsite_conversion.fb_pixel_custom" and have_customs:
            continue
        c = _canonical_action(at)
        if c not in fams:
            fams[c] = (at, n)
            order.append(c)
            continue
        rep, vol = fams[c]
        better = (at == c) or (at == f"omni_{c}" and rep != c)
        fams[c] = (at if better else rep, max(vol, n))
    return [fams[c] for c in order]


def custom_conversion_names(slug: str, token: str) -> dict:
    """{custom conversion id: the name the client gave it}, from the latest
    read of meta_custom_conversions (round 134: the settings list showed the
    bare id where the Meta tab showed Qualified_Signup). {} when unread."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    try:
        rows = _rows(f"SELECT custom_id, name FROM `{p}.meta_custom_conversions` WHERE client_slug=@slug "
                     f"AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 2 DAY) "
                     f"QUALIFY ROW_NUMBER() OVER (PARTITION BY custom_id ORDER BY date DESC) = 1",
                     [_p("slug", slug)], token)
    except Exception:  # noqa: BLE001 - a name that cannot be read falls back to the id
        return {}
    return {str(r["custom_id"]): str(r["name"]) for r in rows or [] if r.get("custom_id") and r.get("name")}


def _action_label(atype: str, cc_names: dict | None = None) -> str:
    """The human name for an action type. Custom conversions arrive from
    insights as offsite_conversion.custom.<numeric id>; the mapping table
    turns that into the name the client gave it. The fb_pixel_custom rollup
    is labeled as the rollup it is, never mistaken for one event."""
    a = atype or ""
    if a == "offsite_conversion.fb_pixel_custom":
        return "All custom conversions"
    if a.startswith("offsite_conversion.custom."):
        cid = a.rsplit(".", 1)[-1]
        name = (cc_names or {}).get(cid)
        return name or f"Custom conversion {cid[-4:]}"
    return a.split(".")[-1].replace("_", " ").strip().title() or "Results"


def _rank_action(atype: str) -> int:
    """Dropdown ordering: custom pixel conversions are what agencies optimize
    to, so they lead; standard conversion events next; engagement noise
    (post_engagement, video_view, link_click...) last -- selectable, because
    sometimes engagement IS the question, but never the accidental pick."""
    a = (atype or "").lower()
    if "custom" in a:
        return 0
    if a.startswith(("offsite_", "omni_", "onsite_conversion")) or a in (
            "lead", "purchase", "complete_registration", "add_to_cart",
            "initiate_checkout", "landing_page_view", "add_payment_info",
            "subscribe", "start_trial", "schedule", "contact",
            "submit_application"):
        return 1
    return 2


def fetch_meta(slug: str, token: str, start, end, camp: str = "",
               ra: str = "", default_action: str = "") -> dict | None:
    """Meta campaign data with a query-time result lens.

    `ra` is the result event the viewer picked on the tab; unset, it
    resolves to the client's default action -- and when THAT has no volume
    but a custom pixel conversion does, the top custom conversion wins
    (flagged as auto-picked). Results/cost-per-result recompute from
    meta_actions for the resolved event; everything additive else sums from
    meta_campaigns as before. No re-backfill is ever needed to change lens."""
    import datetime as dt
    window = (end - start).days + 1
    prior_end = start - dt.timedelta(days=1)
    prior_start = prior_end - dt.timedelta(days=window - 1)
    half_start = start + dt.timedelta(days=window // 2)
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    f = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731

    # Round 5d, from the live timeline: this function ran six statements one
    # after another, and the chain was the Meta document's critical path
    # (109 ms to 3,323 ms of a 3,354 ms request). Only two of the six depend
    # on the resolved lens. The other four are started here, together, and
    # waited for where their answers are used. The lens logic, the reporting
    # windows and every figure are unchanged; only the order is.
    mark("meta:lens-start")
    _pool = _futures.ThreadPoolExecutor(max_workers=4)

    def _q(sql_, params_):
        return submit(_pool, _rows, sql_, params_, token)

    _f_actions = _q(
        f"SELECT action_type, SUM(actions) AS n FROM `{p}.meta_actions` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end "
        f"AND (@camp = '' OR campaign_name = @camp) "
        f"GROUP BY action_type HAVING SUM(actions) > 0 "
        f"ORDER BY n DESC LIMIT 60",
        [_p("slug", slug), _p("start", start, "DATE"),
         _p("end", end, "DATE"), _p("camp", camp or "")])
    _f_cc = _q(
        f"SELECT custom_id, name FROM `{p}.meta_custom_conversions` "
        f"WHERE client_slug=@slug "
        f"AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 2 DAY) "
        f"QUALIFY ROW_NUMBER() OVER (PARTITION BY custom_id "
        f"ORDER BY date DESC) = 1",
        [_p("slug", slug)])
    # The window totals and the paid social context need neither the lens
    # nor the main rows, so they no longer wait behind them.
    _f_exact = None
    if window in (7, 28, 90) and not camp:
        _f_exact = _q(
            f"SELECT range_name, reach, frequency "
            f"FROM `{p}.meta_window_totals` "
            f"WHERE client_slug=@slug AND window_days=@w "
            f"AND date = @pulled_on "
            f"QUALIFY ROW_NUMBER() OVER (PARTITION BY range_name "
            f"ORDER BY date DESC) = 1",
            [_p("slug", slug), _p("w", window, "INT64"),
             _p("pulled_on", end + dt.timedelta(days=1), "DATE")])
    _f_ga4 = _q(
        f"SELECT SUM(keyEvents) AS ke FROM `{p}.ga4_traffic` "
        f"WHERE client_slug=@slug AND date BETWEEN @s AND @e "
        f"AND sessionDefaultChannelGroup = 'Paid Social'",
        [_p("slug", slug), _p("s", start, "DATE"), _p("e", end, "DATE")])
    # Round 131: a client can read several Meta ad accounts, and the tab adds
    # their spend up. The currencies recorded in the window, per campaign, in
    # one small read beside the others, so render_meta never adds two of
    # them. Submitted last: the four above start first.
    _f_cur = _q(_META_CUR_SQL.format(p=p), _meta_cur_params(slug, start, end, camp))
    _pool.shutdown(wait=False)

    atypes: list[tuple[str, float]] = []
    try:
        atypes = [(r["action_type"], f(r["n"])) for r in _f_actions.result()]
    except Exception:  # noqa: BLE001 - table may predate this feature
        pass
    raw_n = {a: n for a, n in atypes}      # round 420: the exact keys, before families merge
    raw_keys = set(raw_n)
    atypes = _dedupe_actions(atypes)
    # Round 420 (T417-3): the Leads default ("lead") on an account that
    # records no plain "lead" action reads the rest of Meta's lead family, in
    # the order src/transform.py counts it, never the custom auto pick. The
    # dropdown's lead family entry carries that same key (review T420-1), so
    # the page, its dropdown and a resubmitted form all agree.
    lead_fb = ""
    if default_action == "lead" and "lead" not in raw_keys:
        lead_fb = next((k for k in META_LEAD_KEYS[1:] if k in raw_keys), "")
        if lead_fb:
            atypes = [(lead_fb, raw_n[lead_fb]) if _canonical_action(a) == "lead" else (a, n)
                      for a, n in atypes]
    atypes.sort(key=lambda t: (_rank_action(t[0]), -t[1]))
    cc_names: dict = {}
    try:
        cc_names = {r["custom_id"]: r["name"] for r in _f_cc.result() if r.get("name")}
    except Exception:  # noqa: BLE001 - table may predate this feature
        pass
    avail = {a for a, _n in atypes}
    ra_auto = False
    if ra and (ra in avail or ra in raw_keys):
        pass                                   # explicit pick wins (review T420-1: any recorded key)
    elif default_action and default_action in avail:
        ra = default_action
    elif lead_fb:
        ra = lead_fb
    else:
        customs = [a for a, _n in atypes if _rank_action(a) == 0]
        # A NAMED individual custom conversion beats the fb_pixel_custom
        # rollup: "Qualified Signups 407" teaches; "Fb Pixel Customs 407"
        # confuses. Stable sort keeps volume order within each class.
        customs.sort(key=lambda a: 0 if a.startswith(
            "offsite_conversion.custom.") else 1)
        if customs:
            ra, ra_auto = customs[0], True     # the honest auto-pick
        else:
            ra = ""                            # fall back to the baked column

    C = ("SUM(spend) AS a, SUM(impressions) AS b, SUM(clicks) AS c, "
         "SUM(primary_conversions) AS d, SUM(purchase_value) AS e, "
         "SUM(link_clicks) AS f, SUM(landing_page_views) AS g, "
         "SUM(video_views) AS h, SUM(thruplays) AS i")
    AC = "SUM(actions) AS a, NULL AS b, NULL AS c, NULL AS d, NULL AS e, " \
         "NULL AS f, NULL AS g, NULL AS h, NULL AS i"
    NUL = "CAST(NULL AS STRING) AS obj"
    sql = f"""
    WITH base AS (
      SELECT * FROM `{p}.meta_campaigns`
      WHERE client_slug=@slug AND date BETWEEN @prior_start AND @end
        AND (@camp = '' OR campaign_name = @camp)
    ),
    abase AS (
      SELECT * FROM `{p}.meta_actions`
      WHERE client_slug=@slug AND date BETWEEN @prior_start AND @end
        AND (@camp = '' OR campaign_name = @camp) AND action_type = @ra
    ),
    kpi AS (
      SELECT 'kpi' AS kind, IF(date >= @start, 'current', 'prior') AS label,
             CAST(NULL AS DATE) AS day, {C}, {NUL}
      FROM base GROUP BY label
    ),
    halves AS (
      SELECT 'half' AS kind, IF(date >= @half_start, 'h2', 'h1') AS label,
             CAST(NULL AS DATE) AS day, {C}, {NUL}
      FROM base WHERE date >= @start GROUP BY label
    ),
    trend AS (
      SELECT 'trend' AS kind, CAST(NULL AS STRING) AS label, date AS day,
             {C}, {NUL}
      FROM base WHERE date >= @start GROUP BY date
    ),
    camp AS (
      SELECT 'camp' AS kind, campaign_name AS label, CAST(NULL AS DATE) AS day,
             {C}, ANY_VALUE(objective) AS obj
      FROM base WHERE date >= @start
      GROUP BY label HAVING SUM(spend) > 0
      ORDER BY a DESC LIMIT 15
    ),
    names AS (
      SELECT 'name' AS kind, campaign_name AS label, CAST(NULL AS DATE) AS day,
             SUM(spend) AS a, NULL AS b, NULL AS c, NULL AS d, NULL AS e,
             NULL AS f, NULL AS g, NULL AS h, NULL AS i, {NUL}
      FROM `{p}.meta_campaigns`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
      GROUP BY label HAVING SUM(spend) > 0 ORDER BY a DESC LIMIT 25
    ),
    recent AS (
      SELECT 'recent' AS kind, CAST(NULL AS STRING) AS label,
             CAST(NULL AS DATE) AS day,
             SUM(IF(date >= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY),
                    spend, 0)) AS a,
             NULL AS b, NULL AS c, NULL AS d, NULL AS e,
             NULL AS f, NULL AS g, NULL AS h, NULL AS i, {NUL}
      FROM base
    ),
    akpi AS (
      SELECT 'akpi' AS kind, IF(date >= @start, 'current', 'prior') AS label,
             CAST(NULL AS DATE) AS day, {AC}, {NUL}
      FROM abase GROUP BY label
    ),
    ahalf AS (
      SELECT 'ahalf' AS kind, IF(date >= @half_start, 'h2', 'h1') AS label,
             CAST(NULL AS DATE) AS day, {AC}, {NUL}
      FROM abase WHERE date >= @start GROUP BY label
    ),
    atrend AS (
      SELECT 'atrend' AS kind, CAST(NULL AS STRING) AS label, date AS day,
             {AC}, {NUL}
      FROM abase WHERE date >= @start GROUP BY date
    ),
    acamp AS (
      SELECT 'acamp' AS kind, campaign_name AS label, CAST(NULL AS DATE) AS day,
             {AC}, {NUL}
      FROM abase WHERE date >= @start GROUP BY label
    ),
    mkpi AS (
      SELECT 'mkpi' AS kind, IF(date >= @start, 'current', 'prior') AS label,
             CAST(NULL AS DATE) AS day, {AC}, {NUL}
      FROM `{p}.meta_actions`
      WHERE client_slug=@slug AND date BETWEEN @prior_start AND @end
        AND (@camp = '' OR campaign_name = @camp) AND action_type = @msg
      GROUP BY label
    )
    SELECT * FROM kpi
    UNION ALL SELECT * FROM halves
    UNION ALL SELECT * FROM trend
    UNION ALL SELECT * FROM camp
    UNION ALL SELECT * FROM names
    UNION ALL SELECT * FROM recent
    UNION ALL SELECT * FROM akpi
    UNION ALL SELECT * FROM ahalf
    UNION ALL SELECT * FROM atrend
    UNION ALL SELECT * FROM acamp
    UNION ALL SELECT * FROM mkpi
    """
    mark("meta:lens-resolved")
    try:
        rows = _rows(sql, [_p("slug", slug), _p("start", start, "DATE"),
                           _p("end", end, "DATE"),
                           _p("prior_start", prior_start, "DATE"),
                           _p("half_start", half_start, "DATE"),
                           _p("camp", camp or ""), _p("ra", ra or ""),
                           _p("msg", META_MESSAGES)], token)
    except Exception:  # noqa: BLE001
        return None
    mark("meta:main-read")
    if not rows:
        return None

    def bag(r):
        return {"spend": f(r["a"]), "impressions": f(r["b"]), "clicks": f(r["c"]),
                "results": f(r["d"]), "purchase_value": f(r["e"]),
                "link_clicks": f(r["f"]), "lpv": f(r["g"]),
                "video_views": f(r["h"]), "thruplays": f(r["i"])}

    out = {"start": start, "end": end, "window": window, "camp": camp,
           "current": {}, "prior": {}, "h1": {}, "h2": {}, "trend": [],
           "campaigns": [], "names": [], "recent_spend": 0.0, "exact": {},
           "half_start": half_start, "ga4_paid_social": None,
           "atypes": atypes, "ra": ra, "ra_auto": ra_auto,
           "ra_fallback": lead_fb if (lead_fb and ra == lead_fb) else "",
           "messages": {},
           "cc_names": cc_names,
           # Review T420-3: the lead family fallback IS the client's default
           # result, so the goal and the expected values read it as one.
           "ra_is_default": (not ra) or ra == default_action or bool(lead_fb and ra == lead_fb)}
    a_kpi, a_half, a_trend, a_camp = {}, {}, {}, {}
    for r in rows:
        if r["kind"] == "kpi":
            out[r["label"]] = bag(r)
        elif r["kind"] == "half":
            out[r["label"]] = bag(r)
        elif r["kind"] == "trend":
            out["trend"].append((r["day"], bag(r)))
        elif r["kind"] == "camp":
            out["campaigns"].append({"name": r["label"],
                                     "objective": r.get("obj") or "", **bag(r)})
        elif r["kind"] == "name":
            out["names"].append(r["label"])
        elif r["kind"] == "recent":
            out["recent_spend"] = f(r["a"])
        elif r["kind"] == "akpi":
            a_kpi[r["label"]] = f(r["a"])
        elif r["kind"] == "ahalf":
            a_half[r["label"]] = f(r["a"])
        elif r["kind"] == "atrend":
            a_trend[r["day"]] = f(r["a"])
        elif r["kind"] == "acamp":
            a_camp[r["label"]] = f(r["a"])
        elif r["kind"] == "mkpi":     # round 420: message conversations started
            out["messages"][r["label"]] = f(r["a"])
    out["trend"].sort()

    # Apply the lens: the picked event's counts REPLACE the baked results
    # everywhere at once, so tiles, trend, funnel, and table stay one story.
    if ra:
        for label, tgt in (("current", out["current"]), ("prior", out["prior"]),
                           ("h1", out["h1"]), ("h2", out["h2"])):
            if tgt:
                tgt["results"] = a_kpi.get(label, a_half.get(label, 0.0)) \
                    if label in ("current", "prior") else a_half.get(label, 0.0)
        for day, b in out["trend"]:
            b["results"] = a_trend.get(day, 0.0)
        for c in out["campaigns"]:
            c["results"] = a_camp.get(c["name"], 0.0)

    # Same rule as the GA4 exact totals: the row pulled the day after the
    # requested window ended, for that window length, or nothing.
    mark("meta:rows-assembled")
    if _f_exact is not None:
        try:
            for r in _f_exact.result():
                out["exact"][r["range_name"]] = {"reach": f(r["reach"]),
                                                 "frequency": f(r["frequency"])}
        except Exception:  # noqa: BLE001
            pass

    # Round 131: the currencies this window recorded. None when that read
    # failed; a list of codes, and the spend per currency and per campaign,
    # when it answered. Round 133: currency_unknown when a row had none. A
    # client whose accounts could mix then has its money held (MetaMoney);
    # one account renders in its one currency as round 132 did.
    out["currencies"] = None
    out["currency_unknown"] = False
    try:
        _split_c = _meta_cur_parse(_f_cur.result())
        out["currencies"] = _split_c["codes"]
        out["spend_by_currency"] = _split_c["by"]
        out["campaign_currencies"] = _split_c["by_camp"]
        out["currency_unknown"] = _split_c["unknown"]
    except Exception:  # noqa: BLE001 - an unread currency set is not "one currency" proven, nor two
        out["currencies"] = None
    _mixed = len(out["currencies"] or []) > 1

    # The Ads table: every ad in the account (or the scoped campaign) by
    # spend, with the same result lens. Ad-level detail is collected 30 days
    # back, so the section clamps itself to what exists and says so.
    out["ads"] = []
    try:
        _acur = "UPPER(ANY_VALUE(currency)) AS cur, " if _mixed else ""
        asql = f"""
        WITH a AS (
          SELECT ad_id, ANY_VALUE(ad_name) AS ad_name, {_acur}
                 ANY_VALUE(campaign_name) AS campaign_name,
                 ANY_VALUE(adset_name) AS adset_name,
                 SUM(spend) AS spend, SUM(impressions) AS impressions,
                 SUM(link_clicks) AS link_clicks,
                 SUM(primary_conversions) AS results,
                 ANY_VALUE(quality_ranking) AS quality
          FROM `{p}.meta_ads`
          WHERE client_slug=@slug AND date BETWEEN @start AND @end
            AND (@camp = '' OR campaign_name = @camp)
          GROUP BY ad_id HAVING SUM(spend) > 0
        ),
        r AS (
          SELECT ad_id, SUM(actions) AS n
          FROM `{p}.meta_actions_ads`
          WHERE client_slug=@slug AND date BETWEEN @start AND @end
            AND (@camp = '' OR campaign_name = @camp) AND action_type = @ra
          GROUP BY ad_id
        )
        SELECT a.*, r.n AS lens_results FROM a
        LEFT JOIN r USING (ad_id)
        ORDER BY a.spend DESC LIMIT 20
        """
        for r in _rows(asql, [_p("slug", slug), _p("start", start, "DATE"),
                              _p("end", end, "DATE"), _p("camp", camp or ""),
                              _p("ra", ra or "")], token):
            out["ads"].append({
                "ad_name": r.get("ad_name") or r.get("ad_id") or "",
                "campaign_name": r.get("campaign_name") or "",
                "adset_name": r.get("adset_name") or "",
                "spend": f(r["spend"]), "impressions": f(r["impressions"]),
                "link_clicks": f(r["link_clicks"]),
                "results": (f(r["lens_results"]) if ra
                            else f(r["results"])),
                "quality": r.get("quality") or ""})
            if _mixed:
                out["ads"][-1]["cur"] = str(r.get("cur") or "").strip().upper()
    except Exception:  # noqa: BLE001 - tables may predate this feature
        pass

    mark("meta:ads-done")
    try:
        gr = _f_ga4.result()
        if gr and gr[0].get("ke") not in (None, ""):
            out["ga4_paid_social"] = f(gr[0]["ke"])
    except Exception:  # noqa: BLE001
        pass
    mark("meta:done")
    return out if out.get("current") else None


def _meta_funnel(cur: dict) -> str:
    """Impressions -> link clicks -> landing page views -> results: the four
    summable stages Meta actually reports, with named step-to-step rates.
    Stages the account does not track (no LPV pixel event) drop out rather
    than render as a fake zero."""
    steps = [("Impressions", cur.get("impressions", 0)),
             ("Link clicks", cur.get("link_clicks", 0)),
             ("Landing page views", cur.get("lpv", 0)),
             ("Results", cur.get("results", 0))]
    steps = [(n, v) for n, v in steps if v > 0]
    if len(steps) < 3:
        return ""
    top = steps[0][1]
    cells = ""
    for i, (name, v) in enumerate(steps):
        rate = ""
        if i:
            pname, pv = steps[i - 1]
            rate = (f"<div class='fstep-rate'>{v / pv * 100:.1f}% of "
                    f"{html.escape(pname.lower())}</div>") if pv else ""
        w = max(v / top * 100, 4)
        cells += (f"<div class='fstep'><div class='fstep-name'>{i + 1} &middot; "
                  f"{name}</div><div class='fstep-val'>{_num(v)}</div>"
                  f"<div class='fstep-track'><div class='fstep-bar' "
                  f"style='width:{w:.1f}%'></div></div>{rate}</div>")
    return ("<div class='card'><h3 style='margin-top:0'>Path to results</h3>"
            "<style>.fstep{margin:10px 0}.fstep-name{font-size:.78rem;"
            "color:var(--muted)}.fstep-val{font-weight:700;font-size:1.05rem}"
            ".fstep-track{background:var(--inset);border-radius:4px;height:10px;"
            "margin:4px 0}.fstep-bar{background:var(--accent);height:10px;"
            "border-radius:4px}.fstep-rate{font-size:.75rem;color:var(--muted)}"
            "</style>" + cells +
            "<p class='foot'>Link clicks, not all clicks &mdash; reactions and "
            "profile taps are excluded on purpose.</p></div>")



def meta_trend_card(trend: list, metric: str, mlabel: str, rplural: str, mlinks: dict | None,
                    marks: list | None, mixed_words: str = "", mark_href: str = "",
                    mark_sep: str = " \u2014 ") -> str:
    """The Meta tab's daily trend card: the chosen metric per day with its
    metric links and the decision marks. Round 333: shared with Meta's
    Performance page; the tab's markup is unchanged byte for byte.
    `mixed_words` names the currencies when the accounts mix them (spend per
    day is then not drawn). Links and labels arrive ready for markup."""
    mlinks = mlinks or {}
    mpills = ("<span class='track' style='margin-left:auto'>" + "".join(
        f"<a class='rangepill{' active' if mid == metric else ''}' "
        f"href='{mlinks.get(mid, '#')}'>"
        f"{rplural if mid == 'results' else lbl}</a>"
        for mid, lbl in META_TREND_METRICS) + "</span>") if mlinks else ""
    if mixed_words and metric == "spend":
        _chart = (f"<p class='muted'>Spend per day is not drawn: these ad accounts report in "
                  f"{html.escape(mixed_words)}, and a day's spend in different currencies is not one number. "
                  "Pick another metric above.</p>")
    else:
        _chart = (_trend_svg(trend, metric, mlabel, marks=marks, mark_href=mark_href, mark_sep=mark_sep)
                  if (mark_href or mark_sep != " \u2014 ") else _trend_svg(trend, metric, mlabel, marks=marks))
    return ("<div class='card'><div style='display:flex;align-items:center;"
            "flex-wrap:wrap;gap:10px'>"
            f"<h3 style='margin:0'>{mlabel} per day</h3>{mpills}</div>"
            + _chart + "</div>")


def render_meta(data: dict | None, cfg: dict | None = None,
                jopts: dict | None = None) -> str:
    """The Meta tab with data: tiles with selectable comparison basis,
    a campaign scope, trend, funnel, attribution reconciliation, campaigns."""
    if not data:
        return ("<div class='card'><p class='muted'>Campaign data is syncing; "
                "this page fills in after the next daily run.</p></div>")
    cfg = cfg or {}
    jopts = jopts or {}
    cur, pri = data["current"], data.get("prior", {})
    h1, h2 = data.get("h1", {}), data.get("h2", {})
    slug = jopts.get("slug", "") if jopts else ""
    window = data["window"]
    exact = data.get("exact", {})
    ra = data.get("ra") or ""
    cc = data.get("cc_names") or {}
    # GATE 4 marks arrive pre-read from the decisions table. They are never
    # taken from the request: jopts carries what the SERVER fetched, and a
    # mark carries no numbers of its own -- before/after is recomputed below
    # from data["trend"], the same list the chart plots.
    marks = jopts.get("marks") or []
    if data.get("ra_fallback"):
        rlabel = "Lead"            # review T420-7: the lead family reads as leads
    elif ra:
        rlabel = _action_label(ra, cc)
    else:
        rlabel = (jopts.get("result_label") or "Results").strip() or "Results"
    rplural = rlabel + ("" if rlabel.lower().endswith("s") else "s")
    # Round 60 (Jefe): one comparison, the prior period. The split-window
    # mode answered a different question than the control next to it and made
    # this screen the odd one out among the three platforms.
    cmp_mode = jopts.get("cmp") or "prev"
    if cmp_mode not in ("prev", "off"):
        cmp_mode = "prev"
    # Round 131: a client can read several Meta ad accounts. When the window
    # recorded more than one currency, money is never added across them:
    # spend is shown per currency, cost per result and CPM are not added,
    # the purchase ROAS tile and the spend line are not drawn, and each
    # campaign is in its own currency. One currency renders exactly as
    # before (every change below sits behind `mixed`).
    curs = [c for c in (data.get("currencies") or []) if c]
    mixed = len(curs) > 1
    cur_words = " and ".join([", ".join(curs[:-1]), curs[-1]]) if mixed else ""
    spend_by = data.get("spend_by_currency") or {}
    camp_curs = data.get("campaign_currencies") or {}
    # Round 132: one currency is written in that currency (USD exactly as
    # before); none recorded in the rows falls back to the client's recorded
    # Meta currency (jopts meta_currency), else the bare number and one note.
    money = meta_money_of(data, (jopts or {}).get("meta_currency", ""))
    if money.held:
        # Round 133 (Codex R131-C03): the whole board, as his counter held
        # it, but only for a client whose accounts could mix (MetaMoney).
        return money.hold_card("The Meta report for these dates")

    def cpr(d):
        return (d.get("spend", 0) / d["results"]) if d.get("results") else 0
    def lctr(d):
        return (d.get("link_clicks", 0) / d["impressions"] * 100) if d.get("impressions") else 0
    def cpm(d):
        return (d.get("spend", 0) / d["impressions"] * 1000) if d.get("impressions") else 0
    def hook(d):
        return (d.get("video_views", 0) / d["impressions"] * 100) if d.get("impressions") else 0
    def hold(d):
        return (d.get("thruplays", 0) / d["video_views"] * 100) if d.get("video_views") else 0

    A, B = cur, pri
    hw = window - window // 2

    def dl(fn, good: str | None = "up"):
        if cmp_mode == "off":
            return ""
        a, b = fn(A), fn(B)
        if not b:
            return ""
        return _delta(a, b, window, good=good)

    goal = (cfg.get("primary_kpi") or {}).get("goal_cost")
    goal_chip = ""
    # The goal is a statement about the DEFAULT KPI. Comparing $30/signup
    # against cost-per-post-engagement would grade apples by an orange goal,
    # so the chip only renders when the picked lens IS the default.
    # goal_ok: the goal applies only under the default result lens; the
    # verdict sentence below reads the same flag as the chip. (It was read
    # there without ever being set: any client with a goal cost saw the
    # tab's error card instead of the tab.)
    goal_ok = bool(goal and data.get("ra_is_default")) and not mixed
    if goal and cpr(cur) and data.get("ra_is_default") and not mixed:
        ok = cpr(cur) <= goal
        goal_chip = (f"<span class='chip' style='color:var(--{'pos' if ok else 'neg'})'>"
                     f"goal {money(goal, ',.0f')}</span>")

    # Receipts: every tile can show exactly how its number was computed --
    # source, formula, window, and what was deliberately excluded. The data
    # to say this is already in scope at render time; showing it is the
    # feature. Competitors are black boxes on purpose; this is the opposite
    # bet.
    scope_txt = (f"{data['start']} to {data['end']}"
                 + (f", campaign &ldquo;{html.escape(data['camp'])}&rdquo;"
                    if data.get("camp") else ", all campaigns"))
    # Round 125: the schedule is not a sync time. The evidence view shows
    # the recorded one.
    src_c = ("Meta Insights, daily at campaign level")
    src_a = ("Meta Insights actions, one row per action type per campaign "
             "per day")
    lens_note = ("picked automatically (top custom conversion)"
                 if data.get("ra_auto") else
                 ("the client default, Meta's lead count from "
                  f"<code>{html.escape(data.get('ra_fallback') or '')}</code> because this account "
                  "records no plain lead action")
                 if data.get("ra_fallback") else
                 ("the client default" if data.get("ra_is_default")
                  else "picked in the dropdown"))
    _pslug = (jopts or {}).get("slug", "")

    def rc(formula, source, note="", mkey=""):
        n = f"<div class='rc-note'>{note}</div>" if note else ""
        paper = ""
        if mkey and _pslug:
            # Tier 2 on demand: the evidence route recomputes the value
            # server-side from the same parameters this page runs on
            # (carried by location.search), so the evidence can never be
            # forged by editing text into a URL.
            paper = (f"<a class='rc-paper' href='#' onclick=\"location="
                     f"'/c/{_pslug}/receipt?m={mkey}&'+"
                     f"location.search.slice(1);return false\">"
                     f"See the evidence &rarr;</a>")
        return (f"<div class='rc-f'>{formula}</div>"
                f"<div class='rc-s'>{source}</div>"
                f"<div class='rc-w'>{scope_txt}</div>{n}{paper}")
    tiles = [
        ("Spend", money(cur.get('spend', 0), ",.0f"),
         dl(lambda d: d.get("spend", 0), good=None), "",
         rc("SUM(spend)", src_c,
            "Delta shown neutral: spend moving is neither win nor loss by itself.",
            mkey="spend")),
        (html.escape(rlabel), _num(cur.get("results", 0)),
         dl(lambda d: d.get("results", 0)), "",
         rc(f"SUM(actions) where action_type = <code>{html.escape(ra or 'primary')}</code>",
            src_a, f"Result event is {lens_note}. Alias action types are "
            "deduplicated; families are never summed twice.", mkey="results")),
        (f"Cost / {html.escape(rlabel.lower())}",
         money(cpr(cur), ",.2f") if cpr(cur) else "&mdash;",
         dl(cpr, good="down"), goal_chip,
         rc(f"Spend &divide; {html.escape(rplural)}", src_c + " + " + src_a,
            "Falling is green: cost dropping is the win.", mkey="cpr")),
        ("Link CTR", f"{lctr(cur):.2f}%", dl(lctr), "",
         rc("SUM(link_clicks) &divide; SUM(impressions) &times; 100", src_c,
            "Link clicks, not all clicks &mdash; reactions, expands and "
            "profile taps are excluded on purpose.", mkey="lctr")),
        ("CPM", money(cpm(cur), ",.2f"), dl(cpm, good="down"), "",
         rc("SUM(spend) &divide; SUM(impressions) &times; 1000", src_c,
            "Recomputed from sums &mdash; per-row CPMs can never be averaged.")),
    ]
    if mixed:
        _why = f"<div class='t-sub muted'>Spend is in {html.escape(cur_words)}</div>"
        tiles[0] = ("Spend, per currency",
                    "<br>".join(_cur_money(spend_by.get(c, 0.0), c) for c in curs), "", "",
                    rc("SUM(spend) per currency", src_c,
                       "Never added across currencies: each ad account's spend stays in its own currency."))
        tiles[2] = (f"Cost / {html.escape(rlabel.lower())}", "Not added", _why, "",
                    rc(f"Spend &divide; {html.escape(rplural)}", src_c + " + " + src_a,
                       "Not computed: spend in different currencies is not one number."))
        tiles[4] = ("CPM", "Not added", _why, "",
                    rc("SUM(spend) &divide; SUM(impressions) &times; 1000", src_c,
                       "Not computed: spend in different currencies is not one number."))
    # Round 420 (section 8 round 4): a Leads client sees its Meta message
    # conversations beside the result, because a message conversation is a
    # lead (decisions Oct 18 2026, 6.4). Counts only, so currencies do not
    # matter. Not shown when the result already is message conversations,
    # and never for a Revenue client.
    msgs = data.get("messages") or {}
    if (_leads_mode(cfg) and (msgs.get("current") or msgs.get("prior"))
            and _canonical_action(ra) != "messaging_started"):
        _mc, _mp = msgs.get("current", 0.0), msgs.get("prior", 0.0)
        _md = (_delta(_mc, _mp, window) if cmp_mode == "prev" and _mp else "")
        tiles.insert(3, ("Message conversations", _num(_mc), _md, "",
                         rc(f"SUM(actions) where action_type = <code>{META_MESSAGES}</code>",
                            src_a, "Message conversations started from the ads, as Meta reports them. "
                            "Shown beside the result, never added to it.", mkey="")))
    # Video tiles only when video actually ran: hook = 3-second views over
    # impressions (does the first 3s stop the scroll), hold = thruplays over
    # 3-second views (does it keep them to 15s/end).
    if cur.get("video_views", 0) > 0:
        tiles.append(("Hook rate &middot; video", f"{hook(cur):.1f}%", dl(hook), "",
                      rc("3-second video views &divide; impressions", src_c,
                         "Does the first 3 seconds stop the scroll.")))
        if cur.get("thruplays", 0) > 0:
            tiles.append(("Hold rate &middot; video", f"{hold(cur):.1f}%", dl(hold), "",
                          rc("ThruPlays &divide; 3-second views", src_c,
                             "Of the people hooked, how many stay to 15s/end.")))
    # ROAS scoped by campaign OBJECTIVE, not by purchase presence: incidental
    # purchase value attributed to signup campaigns made a presence test
    # collapse back into blended spend. No sales-objective spend, no tile.
    sales = [c for c in data["campaigns"]
             if "SALES" in (c.get("objective") or "").upper()
             or "PURCHASE" in (c.get("objective") or "").upper()]
    p_spend = sum(c["spend"] for c in sales)
    p_val = sum(c.get("purchase_value", 0) for c in sales)
    # Round 414 (section 8 round 4): a Leads client sees no ROAS.
    if p_spend >= 100 and p_val > 0 and not mixed and not _leads_mode(cfg):
        tiles.append(("ROAS &middot; purchase campaigns",
                      f"{p_val / p_spend:.2f}x", "", "",
                      rc("purchase_value &divide; spend, SALES/PURCHASE-"
                         "objective campaigns only", src_c,
                         "Never blended with signup-campaign spend; hidden "
                         + ("under $100 of purchase-campaign spend." if money.unit == "USD" else
                            f"under {money(100, ',.0f')} of purchase campaign spend."))))
    ec, ep = exact.get("current", {}), exact.get("prior", {})
    exact_rc = rc(
        "One exact account-level pull for this whole window",
        "Meta Insights at account level, one pull per window",
        "Never summed from campaign or day rows &mdash; reach is "
        "deduplicated, and summing it counts the same person once per row.")
    if ec.get("reach"):
        rd = (_delta(ec["reach"], ep.get("reach", 0), window)
              if cmp_mode == "prev" and ep.get("reach") else "")
        tiles.append(("Reach", _num(ec["reach"]), rd, "", exact_rc))
        if ec.get("frequency"):
            fd = (_delta(ec["frequency"], ep.get("frequency", 0), window,
                         good="down")
                  if cmp_mode == "prev" and ep.get("frequency") else "")
            tiles.append(("Frequency", f"{ec['frequency']:.2f}", fd, "",
                          exact_rc))

    def _tile_row(items, cls):
        return (f"<div class='{cls}'>" + "".join(
            f"<div class='tile' data-layout-field='meta-{re.sub(r'[^a-z0-9]+', '-', html.unescape(n).lower()).strip('-')}' data-layout-label='{html.escape(html.unescape(n), quote=True)}'><div class='t-label'>{n}{chip}"
            + ("<span class='vmark' title='Open the calculation and source for this number'>"
               "Evidence</span>" if receipt else "")
            + f"</div>"
            f"<div class='t-value'>{v}</div>{d}"
            f"<details class='rcpt'><summary "
            f"title='How this number is computed'>"
            f"<span class='ws-receipt-link'>Explain</span></summary><div class='rcpt-pop'>{receipt}</div>"
            f"</details></div>"
            for n, v, d, chip, receipt in items) + "</div>")

    # Three numbers answer "did the money work": what went out, what came
    # back, what each one cost. Everything else is diagnostic and sits in a
    # quieter row underneath -- present, not competing.
    tile_html = _tile_row(tiles[:3], "tiles tiles-hero")
    if tiles[3:]:
        tile_html += _tile_row(tiles[3:], "tiles tiles-more")
    if not mixed:
        tile_html += money.note()  # round 132: "" whenever the currency is known
    if mixed:
        tile_html = (f"<p class='foot meta-mixed'>These Meta ad accounts report in {html.escape(cur_words)}. "
                     "Money is shown per currency and never added across them, so this tab has no total spend, "
                     f"cost per {html.escape(rlabel.lower())}"
                     # Round 455: a Leads client sees no ROAS (round 414), so the note names none.
                     + (" or CPM. " if _leads_mode(cfg) else ", CPM or return on spend. ")
                     + "Each campaign below is in its own account's currency.</p>" + tile_html)
    if (cmp_mode == "prev" and cur.get("spend", 0) > 0 and not mixed
            and pri.get("spend", 0) < 0.25 * cur["spend"]):
        tile_html += ("<p class='foot'>The prior period had little or no "
                      "spend (campaign launch or a pause sits inside it), so "
                      "these deltas measure against near-zero. Switch the "
                      "comparison to <b>first vs second half</b> for a "
                      "trend read inside this window.</p>")

    # Comparison + campaign scope controls, server-rendered like the date bar.
    # Round 15 (Growth workspace v3): the tab's three controls read as the
    # prototype's labeled control row -- Result event / Campaign scope /
    # Compare -- with the same server-rendered mechanics underneath (the
    # compare stays plain links; the selects stay a GET form).
    # The comparison choice moved into the date picker, so there is no second
    # control here. Two controls for one window was what made this screen busy.
    ctl = ""
    if jopts.get("action") and (data.get("names") or data.get("atypes")):
        selects = ""
        if data.get("atypes"):
            groups = {0: [], 1: [], 2: []}
            for at, n in data["atypes"]:
                groups[_rank_action(at)].append((at, n))
            gl = {0: "Custom conversions", 1: "Conversions", 2: "Engagement"}
            opts = ""
            for g in (0, 1, 2):
                if not groups[g]:
                    continue
                inner = ""
                for at, n in groups[g]:
                    pretty = _action_label(at, cc)[:38]
                    inner += (f"<option value='{html.escape(at, quote=True)}'"
                              f"{' selected' if at == ra else ''} "
                              f"title='{html.escape(at, quote=True)}'>"
                              f"{html.escape(pretty)} &middot; {n:,.0f}</option>")
                opts += f"<optgroup label='{gl[g]}'>{inner}</optgroup>"
            selects += (f"<div class='ctl-field'><label class='ctl-label' "
                        f"for='ctl-ra'>Result event</label>"
                        f"<select id='ctl-ra' name='ra' "
                        f"onchange='this.form.requestSubmit()' "
                        f"aria-label='Result event'>{opts}</select></div>")
        if data.get("names"):
            sel = "".join(
                f"<option value='{html.escape(n, quote=True)}'"
                f"{' selected' if n == data.get('camp') else ''}>"
                f"{html.escape(n)[:48]}</option>" for n in data["names"])
            selects += (f"<div class='ctl-field'><label class='ctl-label' "
                        f"for='ctl-camp'>Campaign scope</label>"
                        f"<select id='ctl-camp' name='camp' "
                        f"onchange='this.form.requestSubmit()' "
                        f"aria-label='Campaign scope'>"
                        f"<option value=''>All campaigns</option>{sel}</select></div>")
        ctl += (f"<form method='get' action='{jopts['action']}' "
                f"class='rangeform'>{jopts.get('hidden', '')}{selects}"
                f"<noscript><button class='rangego'>Go</button></noscript></form>")
    if ctl:
        ctl = f"<div class='rangebar'>{ctl}</div>"
    if data.get("ra_auto"):
        ctl += (f"<p class='foot'>Showing <b>{html.escape(rplural)}</b> "
                f"&mdash; the top custom conversion in this account, picked "
                f"automatically because no default result event is set. Any "
                f"event in the dropdown recomputes the whole page; the admin "
                f"console can pin a default.</p>")

    paused = ""
    if data["recent_spend"] == 0 and cur.get("spend", 0) > 0 and mixed:
        paused = ("<div class='card leak'><div class='leak-k'>Ads paused</div>"
                  "<p>No spend in the last 7 days while the period holds recorded spend (in "
                  f"{html.escape(cur_words)}), so the ads are currently paused. Performance below "
                  "reflects the period before the pause.</p></div>")
    elif data["recent_spend"] == 0 and cur.get("spend", 0) > 0:
        paused = ("<div class='card leak'><div class='leak-k'>Ads paused</div>"
                  "<p>No spend in the last 7 days while the period holds "
                  f"{money(cur.get('spend', 0), ',.0f')} of history &mdash; the account's "
                  "ads are currently paused (unsettled balance). Performance "
                  "below reflects the period before the pause.</p></div>")

    metric = jopts.get("metric") or "spend"
    if metric not in dict(META_TREND_METRICS):
        metric = "spend"
    mlabel = rplural if metric == "results" else dict(META_TREND_METRICS)[metric]
    mlinks = jopts.get("mlinks") or {}

    # Attribution reconciliation: Meta's multi-touch claim next to GA4's
    # last-click count for Paid Social, same window. The gap is a modeling
    # difference, not an error -- said once, in writing, before a client asks.
    attr = ""
    ga4v = data.get("ga4_paid_social")
    # GATE 1. The third slot. The card renders when there is at least one
    # thing to compare Meta against -- GA4, the CRM, or both -- rather than
    # requiring GA4 the way it used to, because a client can now arrive with
    # a CRM file and no analytics property.
    # Round 159 (docket T1): "Source of truth" marks the tile Configure (or
    # Automatic: the CRM when it has rows) names, rather than always the CRM.
    _tr = _truth_mod().resolve((cfg or {}).get("source_of_truth"), bool(data.get("crm")))
    crm_slot = _crm_slot(data, rplural, is_truth=_tr["source"] == "crm")
    _lead = {k: ("Source of truth &middot; " if _tr["source"] == k else "") for k in ("ga4", "pixel")}
    if (ga4v is not None or crm_slot) and cur.get("results", 0) > 0 \
            and not data.get("camp"):
        ga4_slot = ("" if ga4v is None else
                    f"<div class='tile'><div class='t-label'>{_lead['ga4']}GA4 Paid Social "
                    f"key events</div><div class='t-value'>{_num(ga4v)}</div>"
                    "<div class='muted' style='font-size:.75rem'>by session "
                    "source, GA4's own model</div></div>")
        heading = ("Attribution: Meta vs GA4 vs your CRM" if crm_slot and ga4_slot
                   else "Attribution: Meta vs your CRM" if crm_slot
                   else "Attribution: Meta vs GA4")
        # The closing sentence changes with what is actually on the card. The
        # CRM line only appears when a CRM number is standing next to it --
        # an explanation of a number nobody can see is just a claim.
        # Three different questions, three different answers; none of them
        # is a lift estimate, and the causal effect is not bounded by the
        # two platform numbers in either direction.
        foot = ("Meta reports what it attributes under the account's own "
                "window and settings, views included where configured; GA4 "
                "counts its configured key events by session source under "
                "its own model. These answer different questions and are not "
                "added together. Neither is a measure of incremental lift; "
                "only a controlled test is." if ga4_slot else
                "Meta reports what it attributes under the account's own "
                "window and settings. It is not a measure of incremental lift.")
        if crm_slot:
            foot += (" Your CRM is the only one of these that is not a model: "
                     "it counts what your own system confirmed. It is also "
                     "the only one that cannot see an ad, so it says how "
                     "many, never which ad earned them.")
        foot += " " + html.escape(_tr["why"])
        attr = (
            f"<div class='card'><h3 style='margin-top:0'>{heading}</h3>"
            "<div class='tiles'>"
            f"<div class='tile'><div class='t-label'>{_lead['pixel']}Meta-attributed "
            f"{html.escape(rplural.lower())}</div>"
            f"<div class='t-value'>{_num(cur['results'])}</div>"
            "<div class='muted' style='font-size:.75rem'>the account's "
            "own attribution window and settings</div></div>"
            f"{ga4_slot}{crm_slot}</div>"
            f"<p class='foot'>{foot}</p></div>")

    # One sentence, before any tile: what the money did. Built only from
    # figures already on the page, and it declines to compare when the
    # prior period is too thin to compare against (the same near-zero-prior
    # rule the tiles use), rather than reporting a meaningless percentage.
    _res = cur.get("results", 0) or 0
    _spend = cur.get("spend", 0) or 0
    if mixed:
        verdict_line = ((f"No {html.escape(rplural.lower())} recorded in this window." if not _res else
                         f"<b>{_res:,.0f} {html.escape(rplural)}</b> recorded in this window.")
                        + f" Spend is in {html.escape(cur_words)}, shown per currency and never added.")
    elif not _res:
        verdict_line = (f"No {html.escape(rplural.lower())} recorded in this "
                        f"window. {money(_spend, ',.0f')} spent.")
    else:
        _c = _spend / _res
        verdict_line = (f"{money(_spend, ',.0f')} produced <b>{_res:,.0f} "
                        f"{html.escape(rplural)}</b> at "
                        f"<b>{money(_c, ',.2f')}</b> each")
        _pc = (pri.get("spend", 0) / pri["results"]
               if pri.get("results") else 0)
        _thin = (pri.get("spend", 0) < 0.25 * _spend) if _spend else True
        if cmp_mode == "prev" and _pc and not _thin:
            _delta_pct = (_c - _pc) / _pc * 100
            if abs(_delta_pct) >= 1:
                _word = "cheaper" if _delta_pct < 0 else "dearer"
                verdict_line += (f", {abs(_delta_pct):.0f}% {_word} than the "
                                 f"previous {window} days")
        verdict_line += "."
        if goal and goal_ok:
            verdict_line += (f" Goal is {money(goal, ',.0f')} each, so this window is "
                             f"{'under' if _c <= goal else 'over'} it.")
    verdict_html = (f"<p class='verdict'>{verdict_line}</p>")

    hi = {k: max((c[k] for c in data["campaigns"]), default=0)
          for k in ("spend", "impressions", "link_clicks", "results")}
    rows_html = ""
    # A campaign with no spend in the window made no decision and costs a
    # row of attention. They are still counted everywhere else.
    for c in [c for c in data["campaigns"] if (c.get("spend") or 0) > 0]:
        crr = (c["spend"] / c["results"]) if c["results"] else None
        cl = (c["link_clicks"] / c["impressions"] * 100) if c["impressions"] else 0
        spend_td = money(c['spend'], ",.0f")
        each_td = money(crr, ".2f") if crr else '&mdash;'
        if mixed:
            # Round 131: each campaign in its own account's currency; a name
            # two accounts share in different currencies says so and adds
            # neither.
            own = camp_curs.get(c["name"]) or {}
            if len(own) == 1:
                (_oc, _ov), = own.items()
                spend_td = _cur_money(c["spend"], _oc)
                each_td = _cur_money(crr, _oc) if crr else "No results"
            elif own:
                spend_td = ("<br>".join(_cur_money(v, k) for k, v in sorted(own.items()))
                            + f"<br><small class='muted'>this name runs in {len(own)} currencies</small>")
                each_td = "Not added"
            else:
                spend_td = "Currency not recorded"
                each_td = "Not added"
        rows_html += (
            f"<tr><td class='p-label' title='{html.escape(c['name'])}'>"
            f"<a class='drill' href='/c/{slug}/campaign?name="
            f"{urllib.parse.quote_plus(c['name'])}'>"
            f"{html.escape(c['name'])[:60]}</a></td>"
            f"<td class='p-num'{'' if mixed else _heat(c['spend'], hi['spend'])}>{spend_td}</td>"
            f"<td class='p-num'{_heat(c['impressions'], hi['impressions'])}>"
            f"{_num(c['impressions'])}</td>"
            f"<td class='p-num'{_heat(c['link_clicks'], hi['link_clicks'])}>"
            f"{c['link_clicks']:,.0f}</td>"
            f"<td class='p-num'>{cl:.2f}%</td>"
            f"<td class='p-num'{_heat(c['results'], hi['results'])}>{c['results']:,.0f}</td>"
            f"<td class='p-num'>{each_td}</td></tr>")
    table = ("<div class='card'><h3 style='margin-top:0'>Campaigns</h3>"
             "<div style='overflow-x:auto'><table class='pages'><thead><tr>"
             "<th>Campaign</th><th class='p-num'>Spend</th>"
             "<th class='p-num'>Impressions</th><th class='p-num'>Link clicks</th>"
             "<th class='p-num'>Link CTR</th>"
             f"<th class='p-num'>{html.escape(rplural)}</th>"
             "<th class='p-num'>Cost each</th>"
             "</tr></thead><tbody>" + rows_html + "</tbody></table></div>"
             f"<p class='foot'>Campaigns with spend in the period. Results "
             f"count <b>{html.escape(rlabel)}</b> for every campaign; a "
             f"campaign optimizing for a different goal (e.g. purchase "
             f"retargeting) shows incidental counts here and is judged on its "
             f"own goal, not this column.</p></div>"
             ) if data["campaigns"] else ""

    ads_html = ""
    if data.get("ads"):
        show_camp = not data.get("camp")
        ahi = {k: max((a[k] for a in data["ads"]), default=0)
               for k in ("spend", "impressions", "link_clicks", "results")}
        arows = ""
        for a in data["ads"]:
            actr = (a["link_clicks"] / a["impressions"] * 100) if a["impressions"] else 0
            acost = (a["spend"] / a["results"]) if a["results"] else None
            q = (a.get("quality") or "").replace("_", " ").lower()
            qbadge = (f"<span class='chip'>{html.escape(q)}</span>"
                      if q and q != "unknown" else "")
            camp_td = (f"<td class='p-label muted' "
                       f"title='{html.escape(a['campaign_name'])}'>"
                       f"{html.escape(a['campaign_name'])[:34]}</td>"
                       if show_camp else "")
            a_spend = money(a['spend'], ",.0f")
            a_each = money(acost, ".2f") if acost else '&mdash;'
            if mixed:
                _acur = str(a.get("cur") or "")
                a_spend = _cur_money(a["spend"], _acur) if _acur else "Currency not recorded"
                a_each = (_cur_money(acost, _acur) if acost else "No results") if _acur else "Not added"
            arows += (
                f"<tr><td class='p-label' title='{html.escape(a['ad_name'])}'>"
                f"{html.escape(a['ad_name'])[:48]}{qbadge}</td>{camp_td}"
                f"<td class='p-num'{'' if mixed else _heat(a['spend'], ahi['spend'])}>"
                f"{a_spend}</td>"
                f"<td class='p-num'{_heat(a['impressions'], ahi['impressions'])}>"
                f"{_num(a['impressions'])}</td>"
                f"<td class='p-num'{_heat(a['link_clicks'], ahi['link_clicks'])}>"
                f"{a['link_clicks']:,.0f}</td>"
                f"<td class='p-num'>{actr:.2f}%</td>"
                f"<td class='p-num'{_heat(a['results'], ahi['results'])}>"
                f"{a['results']:,.0f}</td>"
                f"<td class='p-num'>{a_each}</td></tr>")
        camp_th = "<th>Campaign</th>" if show_camp else ""
        ads_html = (
            "<div class='card'><h3 style='margin-top:0'>Ads</h3>"
            "<div style='overflow-x:auto'><table class='pages'><thead><tr>"
            f"<th>Ad</th>{camp_th}<th class='p-num'>Spend</th>"
            "<th class='p-num'>Impressions</th><th class='p-num'>Link clicks</th>"
            "<th class='p-num'>Link CTR</th>"
            f"<th class='p-num'>{html.escape(rplural)}</th>"
            "<th class='p-num'>Cost each</th>"
            "</tr></thead><tbody>" + arows + "</tbody></table></div>"
            "<p class='foot'>Every ad with spend in the window, all campaigns "
            "unless one is scoped above. Ad-level history is collected 30 "
            "days back, so a longer window shows ads from its most recent 30 "
            "days.</p></div>")

    scope = (f" &middot; campaign: <b>{html.escape(data['camp'])}</b>"
             if data.get("camp") else "")
    # The dates and the comparison are both stated by the picker directly
    # above. Repeating them here was noise; what is left is what the picker
    # cannot say.
    period_html = (f"<div class='period'>{scope.lstrip(' &middot;') + ' &middot; ' if scope else ''}"
                   f"dates in the ad account's timezone "
                   f"&middot; Meta account-default attribution</div>")
    trend_card = meta_trend_card(data["trend"], metric, mlabel, rplural, mlinks, marks,
                                 cur_words if mixed else "")
    # Round 131: before and after a decision is never read in spend added
    # across currencies; with the spend line not drawn, it reads results.
    d_metric, d_label = (("results", rplural) if mixed and metric == "spend" else (metric, mlabel))
    decisions_html = render_decisions(marks, data["trend"], d_metric, d_label,
                                      can_mark=bool(jopts.get("mark_token")),
                                      action=jopts.get("mark_action") or "",
                                      hidden=(jopts.get("mark_hidden")
                                              or jopts.get("hidden") or ""),
                                      token=jopts.get("mark_token") or "",
                                      err=jopts.get("mark_err") or "",
                                      default_at=str(data.get("end") or ""))
    roster_html = (f"<details class='roster'><summary>Every ad with spend"
                   f"</summary>{ads_html}</details>" if ads_html else "")
    marea_links = jopts.get("marea_links") or {}
    if not marea_links:
        # The classic single page, byte for byte: every older caller and
        # test keeps its exact output.
        return (period_html
                + ctl + paused + verdict_html + tile_html
                + trend_card
                # GATE 4. The timeline sits directly under the chart it
                # annotates, never in a drawer: a decision you have to go
                # looking for is a decision nobody reads next to the line
                # it explains.
                + decisions_html
                # Chapter one, in order: path to results, then the Meta vs
                # GA4 attribution reconciliation right beside it (not lost
                # under tables), then the campaign roster as the spine.
                + _meta_funnel(cur) + attr
                + table
                # the full ad roster is a reference table, not a decision
                # surface: kept, folded, never competing with the creatives
                + roster_html)
    # Round 26 (v5 Meta): the prototype's arrangement. One area at a
    # time under the worktabs; the head (period, controls, verdict,
    # KPI cards) rides every area, so the three selects keep working
    # everywhere. GATE 4 honored in spirit: the chart keeps its mark
    # pins on Performance, and the full timeline owns the Decisions
    # area instead of being a drawer.
    marea = jopts.get("marea") or "performance"
    if marea not in ("performance", "creatives", "delivery", "decisions"):
        marea = "performance"
    mtabs = ("<nav class='worktabs meta-areas' aria-label='Meta areas'>"
             + "".join(
                 f"<a class='{'on' if aid == marea else ''}' "
                 f"href='{marea_links.get(aid, '#')}'>{lbl}</a>"
                 for aid, lbl in (("performance", "Performance"),
                                  ("creatives", "Creative review"),
                                  ("delivery", "Placements &amp; context"),
                                  ("decisions", "Decisions")))
             + "</nav>")
    head = period_html + ctl + paused + verdict_html + tile_html + mtabs
    if marea == "performance":
        path_card = (
            "<div class='card'><span class='label'>Delivery context</span>"
            "<h2 class='mv5-title'>The path to results</h2>"
            + "".join(
                f"<div class='mv5-ev'><span>{lbl}</span><b>{val}</b></div>"
                for lbl, val in (
                    ("Impressions", f"{cur.get('impressions', 0):,.0f}"),
                    ("Link clicks", f"{cur.get('link_clicks', 0):,.0f}"),
                    (f"Selected results &middot; {html.escape(rplural)}",
                     f"{cur.get('results', 0):,.0f}")))
            + "<p class='scope'>Meta counts under its own attribution "
              "settings. This is not a matched customer journey.</p>"
            + (f"<a class='text-btn' href='{marea_links.get('delivery', '#')}'>"
               f"Compare platform and site views &rarr;</a>")
            + "</div>")
        return (head + f"<div class='mv5-grid'>{trend_card}{path_card}</div>"
                + table + roster_html)
    if marea == "creatives":
        return (head
                + "<div class='mv5-intro'><h2>Creative worth a closer look."
                  "</h2><p class='muted'>Independent seven-day fatigue read "
                  "&middot; its own completed window and baseline &middot; "
                  "does not inherit the campaign table's result filter."
                  "</p></div>")
    if marea == "delivery":
        return (head
                + "<div class='mv5-intro'><h2>Placements &amp; context</h2>"
                  "<p class='muted'>Where the selected results happened, and "
                  "the platform's count beside the site's. The two views "
                  "answer different questions and are never added together."
                  "</p></div>" + attr)
    # decisions
    return (head
            + "<div class='mv5-intro'><h2>Decisions alongside performance"
              "</h2><p class='muted'>Record what changed and when. A mark is "
              "context, not proof that the change caused the result."
              "</p></div>"
            + decisions_html
            + (f"<p class='foot'><a href='/c/{html.escape(slug)}/pacing"
               f"?k={jopts.get('key', '')}'>Open the account's budget plan "
               f"&rarr;</a></p>" if jopts.get("key") else ""))

# ============================================================================
# GATE 3: TEN DATA HEALTH CHECKS
# ============================================================================
# Ten NAMED checks, run before the page paints a chart. Not decoration and
# not a vibe on top of sept-verify: each one reads real rows and can fail.
# "not connected" is a PASS WITH A LABEL, never a silent skip that quietly
# leaves you at nine. The list is fixed at ten by HEALTH_NAMES, and a test
# asserts it, so nobody can pad the count to make the homepage line true.

HEALTH_NAMES = [
    "GA4 freshness",
    "Meta freshness",
    "Google Ads freshness",
    "Window totals",
    "Empty extract did not wipe",
    "Result lens named",
    "Custom conversion names",
    "Sampling and thresholding",
    "Funnel narrows",
]

# The three checks a client can act on, and the only ones a client is shown.
# Everything else on this list is our quality control on our own pipeline;
# putting it in front of a client turns routine engineering noise into an
# alarm about their account. The agency view still carries all of them.
CONNECTION_CHECKS = ("GA4 freshness", "Meta freshness", "Google Ads freshness")

# What a client should read instead of our internal names for the same thing.
CLIENT_CHECK_NAMES = {
    "GA4 freshness": "Google Analytics",
    "Meta freshness": "Meta Ads",
    "Google Ads freshness": "Google Ads",
}


# Round 1039 (circles audit Dec 5, rank 19): which run_log platform names
# belong to which freshness row, and the client record key for each.
AUTH_ERROR_PLATFORMS = {"GA4 freshness": ("ga4",),
                        "Meta freshness": ("meta", "facebook"),
                        "Google Ads freshness": ("google_ads", "gads")}
AUTH_CLIENT_KEY = {"GA4 freshness": "ga4", "Meta freshness": "meta",
                   "Google Ads freshness": "gads"}
AUTH_ERROR_TEXT = ("Sign in expired or was refused.", "Reconnect",
                   "to resume the nightly read.")


def _health_probe(slug: str, token: str, start, end) -> dict:
    """Every fact the ten checks need, in one round trip."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    rl = (f"FROM `{p}.run_log` WHERE client_slug=@slug AND ts >= "
          f"TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)")
    # Round 1039 (circles audit Dec 5, rank 19): the sign in failure count is
    # also split by platform (autherr:<platform>), inside this same query, so
    # render_health can say which connection it was. No new read.
    auth = ("status = 'ERROR' AND ("
            "LOWER(IFNULL(message,'')) LIKE '%token%' "
            "OR LOWER(IFNULL(message,'')) LIKE '%auth%' "
            "OR LOWER(IFNULL(message,'')) LIKE '%oauth%' "
            "OR LOWER(IFNULL(message,'')) LIKE '%credential%' "
            "OR LOWER(IFNULL(message,'')) LIKE '%reconnect%' "
            "OR LOWER(IFNULL(message,'')) LIKE '%permission%')")
    sql = f"""
    SELECT 'ga4_lag' AS k, IFNULL(DATE_DIFF(CURRENT_DATE(), MAX(date), DAY),
      999) AS v FROM `{p}.ga4_traffic` WHERE client_slug=@slug
    UNION ALL SELECT 'meta_lag', IFNULL(DATE_DIFF(CURRENT_DATE(),
      MAX(date), DAY), 999) FROM `{p}.meta_campaigns` WHERE client_slug=@slug
    UNION ALL SELECT 'gads_lag', IFNULL(DATE_DIFF(CURRENT_DATE(),
      MAX(date), DAY), 999) FROM `{p}.gads_campaigns` WHERE client_slug=@slug
    UNION ALL SELECT 'wt_meta', COUNT(*) FROM `{p}.meta_window_totals`
      WHERE client_slug=@slug AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY)
    UNION ALL SELECT 'wt_ga4', COUNT(*) FROM `{p}.ga4_window_totals`
      WHERE client_slug=@slug AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY)
    UNION ALL SELECT 'cc_names', COUNT(*) FROM `{p}.meta_custom_conversions`
      WHERE client_slug=@slug
    UNION ALL SELECT 'zero_ok', COUNTIF(row_count = 0 AND status = 'OK') {rl}
    UNION ALL SELECT 'kept_warn', COUNTIF(status = 'WARN') {rl}
    UNION ALL SELECT 'sampled', COUNTIF(IFNULL(sampled, FALSE)) {rl}
    UNION ALL SELECT 'dataloss', COUNTIF(IFNULL(data_loss, FALSE)) {rl}
    UNION ALL SELECT 'autherr', COUNTIF({auth}) {rl}
    UNION ALL SELECT CONCAT('autherr:', LOWER(IFNULL(platform, ''))),
      COUNTIF({auth}) {rl} GROUP BY 1
    UNION ALL SELECT 'runs3', COUNT(*) FROM `{p}.run_log`
      WHERE client_slug=@slug AND ts >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(),
        INTERVAL 3 DAY)
    UNION ALL SELECT 'sessions', CAST(IFNULL(SUM(sessions),0) AS INT64)
      FROM `{p}.ga4_traffic`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    UNION ALL SELECT 'engaged', CAST(IFNULL(SUM(engagedSessions),0) AS INT64)
      FROM `{p}.ga4_traffic`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    UNION ALL SELECT CONCAT('ev:', eventName),
      CAST(IFNULL(SUM(eventCount),0) AS INT64) FROM `{p}.ga4_key_events`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
      GROUP BY eventName
    """
    rows = _rows(sql, [_p("slug", slug), _p("start", start, "DATE"),
                       _p("end", end, "DATE")], token)
    return {r["k"]: float(r["v"] or 0) for r in rows}


# Round 484 (queue H3, Oct 23 2026): Example Nonprofit paused every Meta campaign on
# Oct 13. Meta returns no rows for a campaign that delivers nothing, so the
# newest meta_campaigns row stopped moving and "Meta freshness" failed, red,
# every day after, for an account that was doing exactly what its owner
# asked. A paused account is not a broken read. It is shown as neutral only
# when every one of these is true, and as failed otherwise (a failure is
# never hidden behind a pause):
#   * the latest Meta read (not the hourly one) recorded no error, at least
#     one report OK, within META_PAUSED_MAX_AGE_H hours;
#   * the campaign settings snapshot (meta_campaign_config, replaced whole
#     each pull) is as recent and holds at least one campaign, none of them
#     in a delivering state;
#   * nothing was spent in the freshness window (today and the 2 days
#     before). Review T484-2: this is a consistency guard, not a separate
#     signal; the row only fails when no rows landed in those days, so the
#     real evidence is the clean read plus no delivering campaign;
# Limitation (review T484-3): a client read through the views path
# (meta_accounts or meta_campaign_ids, src/main.py) never publishes
# meta_campaign_config, so its row keeps failing, the safe direction.
#   * the Meta sign in has not failed (meta_auth_failed_at).
META_PAUSED_LABEL = "Paused, nothing to fetch"
META_PAUSED_STATUSES = ("PAUSED", "CAMPAIGN_PAUSED", "ADSET_PAUSED", "ARCHIVED", "DELETED")
META_PAUSED_MAX_AGE_H = 48
META_PAUSED_WINDOW_DAYS = 3


# Round 512 (circles audit Oct 24, rank 8): the paused check's answer is
# kept five minutes per client. The facts it reads change only when a Meta
# pull lands (a few times a day); a raised read is never kept. Review
# R512-N1: a kept answer's ages keep counting (the hours since it was read
# are added), and the keep is short, so a failure is hidden by a pause for
# five minutes at most; a failed Meta sign in is read fresh every time.
META_PAUSED_KEEP_SECONDS = 300
_META_PAUSED_KEPT: dict = {}
_META_PAUSED_LOCK = threading.Lock()


def _meta_paused_kept(slug: str, token: str) -> dict:
    """_meta_paused_probe through a five minute keep (a successful read only)."""
    now = time.monotonic()
    with _META_PAUSED_LOCK:
        hit = _META_PAUSED_KEPT.get(slug)
    if hit and now - hit[0] < META_PAUSED_KEEP_SECONDS:
        out = dict(hit[1])
        later = (now - hit[0]) / 3600.0
        for age in ("run_age_h", "settings_age_h"):
            if age in out:
                out[age] = float(out[age]) + later
        return out
    facts = _meta_paused_probe(slug, token)
    with _META_PAUSED_LOCK:
        if len(_META_PAUSED_KEPT) >= 512 and slug not in _META_PAUSED_KEPT:
            _META_PAUSED_KEPT.pop(min(_META_PAUSED_KEPT, key=lambda k: _META_PAUSED_KEPT[k][0]), None)
        _META_PAUSED_KEPT[slug] = (time.monotonic(), dict(facts))
    return facts


def _meta_paused_probe(slug: str, token: str) -> dict:
    """The facts behind META_PAUSED_LABEL, one warehouse read of rows the
    pipeline already wrote. Asked only when Meta freshness would otherwise
    fail, so a current account never pays for it, and kept out of
    _health_probe so a dataset without the settings table can never cost
    the other checks. A raised read means not shown as paused."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    paused = ", ".join(f"'{s}'" for s in META_PAUSED_STATUSES)
    run = (f"`{p}.run_log` WHERE client_slug=@slug AND LOWER(IFNULL(platform, '')) IN ('meta', 'facebook') "
           f"AND IFNULL(report, '') != 'intraday' "
           f"AND ts >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)")   # review T484-6
    sql = f"""
    WITH latest AS (SELECT run_id, MAX(ts) AS t FROM {run}
                    GROUP BY run_id ORDER BY t DESC LIMIT 1)
    SELECT
      (SELECT IFNULL(TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), MAX(t), HOUR), 9999) FROM latest) AS run_age_h,
      (SELECT COUNTIF(status = 'ERROR') FROM {run} AND run_id IN (SELECT run_id FROM latest)) AS run_errors,
      (SELECT COUNTIF(status = 'OK') FROM {run} AND run_id IN (SELECT run_id FROM latest)) AS run_ok,
      (SELECT IFNULL(SUM(spend), 0) FROM `{p}.meta_campaigns` WHERE client_slug=@slug
         AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL {META_PAUSED_WINDOW_DAYS - 1} DAY)) AS spend,
      (SELECT COUNT(*) FROM `{p}.meta_campaign_config` WHERE client_slug=@slug) AS campaigns,
      (SELECT COUNTIF(UPPER(TRIM(IFNULL(effective_status, ''))) NOT IN ({paused}))
         FROM `{p}.meta_campaign_config` WHERE client_slug=@slug) AS delivering,
      (SELECT IFNULL(TIMESTAMP_DIFF(CURRENT_TIMESTAMP(),
         MAX(SAFE.PARSE_TIMESTAMP('%Y-%m-%d %H:%M:%S', read_at)), HOUR), 9999)
         FROM `{p}.meta_campaign_config` WHERE client_slug=@slug) AS settings_age_h
    """
    rows = _rows(sql, [_p("slug", slug)], token)
    # Review T484-5: a missing value is dropped, so meta_paused's safe
    # defaults apply (0 would read as "fresh" for an age).
    return {k: float(v) for k, v in (rows[0] if rows else {}).items() if v is not None}


def meta_paused(facts: dict | None, client: dict | None = None) -> bool:
    """True only when the account is paused AND its latest read worked.
    Any missing fact reads as not paused, so the check keeps failing."""
    f, client = facts or {}, client or {}
    if str(client.get("meta_auth_failed_at") or "").strip():
        return False
    try:
        return (float(f.get("run_age_h", 9999)) <= META_PAUSED_MAX_AGE_H
                and float(f.get("run_errors", 1)) == 0
                and float(f.get("run_ok", 0)) > 0
                and float(f.get("settings_age_h", 9999)) <= META_PAUSED_MAX_AGE_H
                and float(f.get("campaigns", 0)) > 0
                and float(f.get("delivering", 1)) == 0
                and float(f.get("spend", 1)) <= 0)
    except (TypeError, ValueError):
        return False


def health_checks(slug: str, token: str, client: dict | None = None,
                  cfg: dict | None = None, start=None, end=None,
                  lens: dict | None = None) -> list[dict]:
    """The ten, evaluated. Each returns state in pass|warn|fail|na|unknown.
    'na' is a PASS carrying a label (a platform this client does not use);
    'unknown' appears only when the probe itself could not run, because
    claiming a check passed when it never ran would be the exact lie this
    product exists to refuse."""
    client, cfg, lens = client or {}, cfg or {}, lens or {}
    ga4_on = bool(client.get("ga4_property_id"))
    meta_on = bool(client.get("meta_ad_account_id"))
    gads_on = bool(client.get("gads_customer_id"))
    try:
        f = _health_probe(slug, token, start, end)
    except Exception:  # noqa: BLE001
        return [{"n": i + 1, "name": nm, "state": "unknown",
                 "note": "the health probe could not run"}
                for i, nm in enumerate(HEALTH_NAMES)]

    def fresh(on, lag, label):
        if not on:
            return ("na", f"{label} not connected")
        if lag >= 999:
            return ("fail", f"no {label} rows at all")
        if lag <= 2:
            return ("pass", f"latest row {lag:.0f} day"
                            f"{'' if lag == 1 else 's'} old")
        return ("fail", f"{lag:.0f} days stale")

    out = []
    s, n = fresh(ga4_on, f.get("ga4_lag", 999), "GA4"); out.append((s, n))
    s, n = fresh(meta_on, f.get("meta_lag", 999), "Meta")
    meta_label = ""
    if meta_on and s == "fail":
        # Round 484: no new rows from an account whose campaigns are all
        # paused is the expected answer, not a stale read (see meta_paused).
        try:
            paused_now = meta_paused(_meta_paused_kept(slug, token), client)
        except Exception:  # noqa: BLE001 - unread facts never hide a failure
            paused_now = False
        if paused_now:
            meta_label = META_PAUSED_LABEL
            s, n = ("na", f"{META_PAUSED_LABEL}. Every Meta campaign is paused and the latest read "
                          f"worked, so no new rows are expected.")
    out.append((s, n))
    s, n = fresh(gads_on, f.get("gads_lag", 999), "Google Ads"); out.append((s, n))

    # 4. exact window totals, or reach and frequency get approximated
    want = [("Meta", meta_on, f.get("wt_meta", 0)),
            ("GA4", ga4_on, f.get("wt_ga4", 0))]
    missing = [nm for nm, on, c in want if on and c <= 0]
    if not any(on for _n, on, _c in want):
        out.append(("na", "no platform connected"))
    elif missing:
        out.append(("warn", f"{' and '.join(missing)} window totals missing, "
                            f"so reach and frequency would be approximations"))
    else:
        out.append(("pass", "exact totals present for the window"))

    # 5. the delete-on-empty guard
    if f.get("zero_ok", 0) > 0:
        out.append(("warn", f"{f['zero_ok']:.0f} empty payload(s) recorded as "
                            f"a normal load in the last 7 days"))
    else:
        kept = f.get("kept_warn", 0)
        out.append(("pass", (f"{kept:.0f} empty payload(s) kept prior rows"
                             if kept else "no empty payloads in 7 days")))

    # 6. the result lens is a named event, not a silent default
    ra = lens.get("ra") or client.get("meta_primary_action") or ""
    basis = "resolved on this page" if lens.get("ra") else "from client config"
    # Round 420 (T417-2): the lead default for a Leads client that never
    # chose a Meta result is the mode's default, not a configured choice.
    if (not lens.get("ra") and ra == "lead" and "meta_primary_action_set" in client
            and not client.get("meta_primary_action_set")):
        basis = "the default for Leads clients"
    if not meta_on:
        out.append(("na", "Meta not connected"))
    elif not ra:
        out.append(("warn", "no result event set; the tab auto picks one and "
                            "flags it"))
    elif ra == "omni_purchase" and not lens.get("is_default"):
        out.append(("warn", "defaulted to purchases without being configured"))
    else:
        lbl = _action_label(ra, lens.get("cc_names"))
        out.append(("pass", f"{html.escape(lbl)} ({basis})"))

    # 7. custom conversions show their names, not raw ids
    if not meta_on:
        out.append(("na", "Meta not connected"))
    elif ra.startswith("offsite_conversion.custom."):
        named = bool((lens.get("cc_names") or {}).get(ra.rsplit(".", 1)[-1]))             or f.get("cc_names", 0) > 0
        out.append(("pass", "names table populated") if named
                   else ("warn", "showing a raw id: names table is empty"))
    elif f.get("cc_names", 0) > 0:
        out.append(("pass", f"{f['cc_names']:.0f} custom conversion name(s) "
                            f"on file"))
    else:
        out.append(("na", "no custom conversions on this account"))

    # 8. sampling and thresholding are declared, not swallowed
    sm, dl = f.get("sampled", 0), f.get("dataloss", 0)
    if sm or dl:
        bits = ([f"{sm:.0f} sampled run(s)"] if sm else []) +                ([f"{dl:.0f} run(s) with rows withheld"] if dl else [])
        out.append(("warn", " and ".join(bits) + "; the banner says so"))
    else:
        out.append(("pass", "no sampling or withheld rows in 7 days"))

    # 9. a funnel must narrow
    steps_cfg = (cfg or {}).get("funnel_steps") or []
    if not steps_cfg:
        out.append(("na", "no funnel saved"))
    else:
        events = {k[3:]: v for k, v in f.items() if k.startswith("ev:")}
        plans = _resolve_funnel(cfg, events, None, None, None)
        vals = [s["value"] for s in _steps(plans, f.get("sessions", 0),
                                           f.get("engaged", 0), events)
                if not s["missing"]]
        grew = [i for i in range(1, len(vals)) if vals[i] > vals[i - 1]]
        if len(vals) < 2:
            out.append(("na", "not enough of the funnel is collected yet"))
        elif grew:
            # 2026-09-14 (Jefe): a growing funnel is not automatically a
            # failure. Someone who mistyped a form and corrected it later
            # produces a real purchase with no matching qualified signup, and
            # that is a customer, not a fault. It is equally consistent with a
            # purchase event firing on traffic that never registered, or a
            # deduplication failure. We cannot tell which from the numbers, so
            # this names the step and asks, rather than calling it broken or
            # waving it through.
            out.append(("warn", "a later step is larger than the one before "
                                "it. Either people are completing the later "
                                "step without a matching earlier one, or the "
                                "later event is firing too widely. Worth "
                                "confirming which"))
        else:
            out.append(("pass", f"{len(vals)} steps, each no larger than the "
                                f"one before"))

    # 10. tokens -- removed 2026-09-14 (Jefe). The credentials this was
    # watching are September's own: the Google Ads developer token, the MCC
    # refresh token, the Meta system user token. A client supplies none of
    # them and can fix none of them, so "a reconnect is required" on a client
    # dashboard asks the wrong person to do an impossible thing. This is the
    # same mistake portal/agency_creds.py was written to correct on
    # 2026-09-09, when a broken developer token surfaced through a client's
    # connect screen and blamed their sign in for it. agency_creds owns this;
    # it does not belong in a per client check.

    checks = [{"n": i + 1, "name": nm, "state": st, "note": nt}
              for i, (nm, (st, nt)) in enumerate(zip(HEALTH_NAMES, out))]
    # Round 1039 (circles audit Dec 5, rank 19): autherr was computed and
    # never shown. Each connected platform's sign in failures in the last 7
    # days ride on its freshness row for render_health to draw. auth_own says
    # the client's own sign in is marked failed (<p>_auth_failed_at, the flag
    # the Connections tab already reads), the only case a client is asked to
    # reconnect: a failure of September's shared credentials is not theirs
    # to fix (see check 10 above and portal/agency_creds.py).
    on_by_name = {"GA4 freshness": ga4_on, "Meta freshness": meta_on,
                  "Google Ads freshness": gads_on}
    for c in checks:
        plats = AUTH_ERROR_PLATFORMS.get(c["name"])
        if not plats or not on_by_name.get(c["name"]):
            continue
        try:
            n_auth = int(sum(float(f.get(f"autherr:{p}", 0) or 0) for p in plats))
        except (TypeError, ValueError):
            n_auth = 0
        if n_auth > 0:
            c["auth_errors"] = n_auth
            c["auth_own"] = bool(str(client.get(
                f"{AUTH_CLIENT_KEY[c['name']]}_auth_failed_at") or "").strip())
    if meta_label:   # review T484-7: found by name, not by position
        for c in checks:
            if c["name"] == "Meta freshness":
                c["label"] = meta_label
    return checks


def render_health(checks: list[dict], checked_at: str = "",
                  agency: bool = False, always: bool = False,
                  connections_url: str = "") -> str:
    """The row, above every chart on the page.

    2026-09-14 (Jefe): "The health checks are meaningless and it is scary for
    most clients unless that is based on connections."

    He is right, and the count was the worst of it. "5 of 10 passing, 3
    warnings, 2 failing" on a client's own dashboard reads as an emergency in
    their account, when most of those checks are our quality control on our
    own pipeline. A client cannot act on a sampled run or an empty payload,
    and being told about them buys alarm and nothing else.

    So the audience decides the panel. The agency sees every check, because
    that is the point of having them. A client sees no panel at all while
    every platform is current, and sees one named broken connection when one
    breaks. Nothing is deleted and nothing is hidden from the person who can
    act on it."""
    if not checks:
        return ""
    # 2026-09-14 (Jefe): "health checks are still on the top of the screen
    # across the website it needs to be removed". The client side went quiet
    # earlier today and the agency side did not, so every page he opened still
    # led with "9 data health checks" before the numbers he came for. The rule
    # is now the same for both audiences: nothing is drawn while every
    # platform is current. The checks still run ahead of every chart and they
    # still say everything they said; they just stop being the first thing on
    # the page when there is nothing to say.
    #
    # `always` is the one exception, for the Connections tab, which exists to
    # answer this exact question and is not "the top of the screen across the
    # website". That is where he can read all nine on demand.
    #
    # Round 1042 (Codex C1039-1): a sign in failure is reason enough to draw
    # the panel, even while every freshness check still passes. Yesterday's
    # rows keep freshness green for a day or two after a sign in is refused,
    # and waiting for the data to go stale is the delay round 1039 meant to
    # end. _auth_shown is round 1039's rule for the line on a row: the agency
    # sees any failure counted in the 7 day window, a client only their own.
    # _auth_current is what opens the panel and names it in the summary: the
    # client's own <p>_auth_failed_at, which the loader clears on the next
    # read that works, so a failure already fixed by a reconnect does not
    # hold the panel open for the rest of the window. The health query has
    # counts and no timestamps, so the flag is the only sign of "still
    # failing" available without a new query. A failure of our shared
    # credentials sets no client flag, so a client page stays silent, and
    # the agency reads those through portal/agency_creds.py.
    def _auth_shown(c) -> bool:
        return bool(c.get("auth_errors")) and (agency or bool(c.get("auth_own")))

    def _auth_current(c) -> bool:
        return bool(c.get("auth_errors")) and bool(c.get("auth_own"))

    if not always and not any(c["state"] in ("fail", "unknown") or _auth_current(c)
                              for c in checks):
        return ""
    if not agency:
        checks = [c for c in checks if c["name"] in CONNECTION_CHECKS]
        checks = [dict(c, name=CLIENT_CHECK_NAMES.get(c["name"], c["name"]))
                  for c in checks]
        if not checks:
            return ""
        # A client's silence is judged on their connection checks alone, so a
        # warning in our own plumbing never surfaces on a client page.
        # "Unreadable" counts as appearing either way: silence must mean
        # current, never mean we could not tell. Round 1042: the client's own
        # sign in failure counts too (see _auth_current above).
        if not always and not any(c["state"] in ("fail", "unknown") or _auth_current(c)
                                  for c in checks):
            return ""
    tone = {"pass": "var(--pos)", "na": "var(--muted)", "warn": "var(--warn)",
            "fail": "var(--neg)", "unknown": "var(--muted)"}
    glyph = {"pass": "&#10003;", "na": "&#9679;", "warn": "!",
             "fail": "&#10005;", "unknown": "?"}
    npass = sum(1 for c in checks if c["state"] in ("pass", "na"))
    nwarn = sum(1 for c in checks if c["state"] == "warn")
    nfail = sum(1 for c in checks if c["state"] == "fail")
    # Round 1042 (review B1): the summary is the one line a closed panel
    # shows, so a current sign in failure is named there too, or a passing
    # count would hide it again.
    nauth = sum(1 for c in checks if _auth_current(c))
    if agency:
        summary = f"{npass} of {len(checks)} passing"
        if nwarn:
            summary += f" &middot; {nwarn} warning{'s' if nwarn > 1 else ''}"
        if nfail:
            summary += f" &middot; {nfail} failing"
        if nauth:
            summary += f" &middot; {nauth} sign in{'s' if nauth > 1 else ''} failing"
        title = f"{len(checks)} data health checks"
    else:
        # A client is told what is true about their connections and nothing
        # about our plumbing. A count of failures is not information to them,
        # it is an alarm they cannot answer.
        broken = [c["name"] for c in checks if c["state"] == "fail"]
        # Round 1042 (review B1): the client's own sign in failure is named
        # too, ahead of "all current", since the data can still be fresh.
        broken += [f"{c['name']} sign in" for c in checks if _auth_current(c)]
        unknown = [c["name"] for c in checks if c["state"] == "unknown"]
        title = "Your connections"
        if broken:
            summary = ("needs attention: "
                       + html.escape(", ".join(broken)))
        elif unknown:
            summary = "we could not check just now"
        else:
            summary = "all current"
    # Round 1039 (circles audit Dec 5, rank 19): a row whose platform had a
    # sign in failure carries one more line under its note, in the failing
    # tone, linking to Connections when the caller passed that link (only a
    # person who may connect gets one). The agency sees it whenever the
    # health query counted one; a client only when their own sign in is
    # marked failed. Drawn from what health_checks already returned.
    def _auth_line(c) -> str:
        if not _auth_shown(c):
            return ""
        a, verb, b = AUTH_ERROR_TEXT
        if connections_url:
            verb = (f"<a href='{html.escape(connections_url, quote=True)}'>"
                    f"{html.escape(verb)}</a>")
        else:
            verb = html.escape(verb)
        return (f"<span class='hck-t hck-auth' style='color:var(--neg)'>"
                f"{html.escape(a)} {verb} {html.escape(b)}</span>")

    items = "".join(
        f"<div class='hck hck-{c['state']}' style='--tone:{tone[c['state']]}'>"
        f"<span class='hck-g'>{glyph[c['state']]}</span>"
        f"<span class='hck-n'>{html.escape(c['name'])}</span>"
        f"<span class='hck-t'>{c['note']}</span>{_auth_line(c)}</div>" for c in checks)
    if agency:
        foot = (f"These run before any chart on this page is drawn; an "
                f"identical authorized view may reuse the displayed check for "
                f"up to 45 seconds. A platform this client does not use "
                f"passes with a label rather than being skipped, so the count "
                f"is always out of {len(checks)}. September's own credentials "
                f"are not checked here: they are shared across every client "
                f"and are reported at the agency level.")
    else:
        foot = ("This is the freshness of the data behind every number on "
                "this page. A platform you do not use is listed as not "
                "connected rather than left out.")
    # 2026-09-14 (Jefe): "the health check is still there it should not be".
    # It was forced open on the agency view, so every client page opened with
    # nine rows of our own quality control above the numbers he came to read.
    # The checks still run and still say everything they said; they just stop
    # occupying the top of the page. It opens itself only when something has
    # actually failed, which is the only moment the panel is the point.
    # Round 488 (Jefe, Oct 22): "should only appear on the overview page
    # closed not open". It never opens itself now, failing or not; the
    # summary line already says how many are failing.
    return (f"<details class='health'><summary><span class='hh-k'>"
            f"{title}</span>"
            f"<span class='hh-s'>{summary}</span>"
            + (f"<span class='ws-checked'>Checked {html.escape(checked_at)}</span>" if checked_at else "") + "</summary>"
            f"<div class='hck-grid'>{items}</div>"
            f"<p class='foot'>{foot}</p></details>")


# ============================================================================
# SPEND-DAY: creative gallery + fatigue, placements, dual-lens
# ============================================================================

def render_spend_day(slug: str, token: str, start, end, ra: str = "",
                     rlabel: str = "Results", goal: float | None = None,
                     camp: str = "", goal_ok: bool = False,
                     crn: int = 20, crlinks: dict | None = None,
                     gcamp: str = "", gadset: str = "",
                     pcamp: str = "", padset: str = "",
                     scopes: list | None = None, action: str = "",
                     hidden: str = "", crwin: int = 30,
                     cmpids: list | None = None,
                     split: bool = False, allow_briefs: bool = False,
                     crs: str = "", cre: str = "", popup_url: str = "",
                     only: tuple | None = None, angle_layer=None, meta_cur: str = "",
                     ra_is_default: bool = False):
    """The spend-day sections, each independently fallible: a section that
    cannot load renders nothing rather than costing the page. gcamp/pcamp
    scope the gallery and placements independently of the page-level
    campaign scope (falling back to it when unset), so the tiles can stay
    account-wide while a section drills into one campaign."""
    out = ""
    g_eff = gcamp or camp
    p_eff = pcamp or camp

    def _hid(pairs):
        return "".join(
            f"<input type='hidden' name='{k}' "
            f"value='{html.escape(v, quote=True)}'>"
            for k, v in pairs if v)

    g_hidden = hidden + _hid([("pcamp", pcamp), ("padset", padset)])
    p_hidden = hidden + _hid([("gcamp", gcamp), ("gadset", gadset)])
    parts = {"gallery": "", "placements": "", "dual_lens": "", "breakdowns": ""}
    # Round 4y: the three sections read the warehouse independently and
    # ran one after another; they run together. A section that fails is
    # still empty on its own, as before. Round 5b: `only` computes the
    # named sections and no other, for the section frames.
    wanted = tuple(only) if only else ("gallery", "placements", "dual_lens")
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            "gallery": submit(pool, _creative_gallery, slug, token, start, end, ra, rlabel, goal,
                                   g_eff, goal_ok, crn=crn, crlinks=crlinks, scopes=scopes, action=action,
                                   hidden=g_hidden, sel=gcamp, adset=gadset,
                                   crwin=crwin, cmpids=cmpids, allow_briefs=allow_briefs, crs=crs, cre=cre, popup_url=popup_url, angle_layer=angle_layer,
                                   meta_cur=meta_cur) if "gallery" in wanted else None,
            "placements": submit(pool, _placement_table, slug, token, start, end, ra, rlabel, goal,
                                      p_eff, goal_ok, scopes=scopes, action=action,
                                      hidden=p_hidden, sel=pcamp, adset=padset, meta_cur=meta_cur) if "placements" in wanted else None,
            "dual_lens": submit(pool, _dual_lens, slug, token, start, end, ra, rlabel, goal, camp, goal_ok,
                                meta_cur=meta_cur) if "dual_lens" in wanted else None,
            # Round 340: age, gender and devices ride with the placements, read
            # at the same time; never raises, so it never costs the frame.
            "breakdowns": submit(pool, _breakdown_cards, slug, token, start, end, ra, rlabel, p_eff,
                                 adset=padset, meta_cur=meta_cur,
                                 ra_is_default=ra_is_default) if "placements" in wanted else None,
        }
    for name, future in futures.items():
        if future is None:
            continue
        try:
            parts[name] = future.result() or ""
            if name == "gallery" and angle_layer is not None:
                try:
                    import angles as angle_module
                except ImportError:
                    from portal import angles as angle_module
                parts[name] = angle_module.render(angle_layer['model']) + parts[name]
        except Exception:  # noqa: BLE001
            # Round 5b: on the tab a failing section is empty (it never costs
            # the page). Rendered alone for its own frame, the failure is the
            # answer: the route says so and offers a retry for that frame.
            if only:
                raise
    # Round 340: the age, gender and device card sits under the placements
    # it splits, inside the same section (and frame); never on its own.
    breakdowns = parts.pop("breakdowns")
    if parts["placements"]:
        parts["placements"] += breakdowns

    # split lets the Meta tab put the instrument on stage and file the
    # tables behind Evidence; the default keeps every existing caller
    # (campaign page) rendering exactly as before.
    if split:
        return parts
    return out + parts["gallery"] + parts["placements"] + parts["dual_lens"]


def fetch_scope_names(slug: str, token: str) -> list[dict]:
    """campaign -> ad set structure (by spend, rolling 30d) that feeds the
    cascading section scopes. One cheap query, shared by both sections."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    try:
        rows = _rows(
            f"SELECT campaign_name, adset_name, SUM(spend) AS s "
            f"FROM `{p}.meta_ads` WHERE client_slug=@slug "
            f"AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY) "
            f"GROUP BY 1, 2 HAVING s > 0 ORDER BY s DESC LIMIT 120",
            [_p("slug", slug)], token)
        return [{"campaign": r["campaign_name"] or "",
                 "adset": r["adset_name"] or ""} for r in rows]
    except Exception:  # noqa: BLE001
        return []


def _scope_selects(prefix: str, scopes: list | None, sel_c: str, sel_a: str,
                   action: str, hidden: str, extra_hidden: str = "") -> str:
    """Cascading campaign -> ad set scope for one section. The campaign
    select resets the ad set on change (a new campaign's ad sets are a new
    list); the ad set select carries its campaign. All campaigns is always
    the first option; the ad set select only exists once a campaign is
    chosen."""
    if not scopes or not action:
        return ""
    camps, seen = [], set()
    for r in scopes:
        c = r["campaign"]
        if c and c not in seen:
            seen.add(c)
            camps.append(c)
    copts = "".join(
        f"<option value='{html.escape(c, quote=True)}'"
        f"{' selected' if c == sel_c else ''}>{html.escape(c)[:48]}</option>"
        for c in camps)
    out = (f"<form method='get' action='{action}' class='rangeform' "
           f"style='margin-left:auto'>{hidden}{extra_hidden}"
           f"<select name='{prefix}camp' onchange='this.form.requestSubmit()' "
           f"aria-label='Campaign scope'>"
           f"<option value=''>All campaigns</option>{copts}</select>"
           f"<noscript><button class='rangego'>Go</button></noscript></form>")
    if sel_c:
        adsets, aseen = [], set()
        for r in scopes:
            if r["campaign"] == sel_c and r["adset"] and r["adset"] not in aseen:
                aseen.add(r["adset"])
                adsets.append(r["adset"])
        if adsets:
            aopts = "".join(
                f"<option value='{html.escape(a, quote=True)}'"
                f"{' selected' if a == sel_a else ''}>{html.escape(a)[:44]}</option>"
                for a in adsets)
            out += (f"<form method='get' action='{action}' class='rangeform'>"
                    f"{hidden}{extra_hidden}"
                    f"<input type='hidden' name='{prefix}camp' "
                    f"value='{html.escape(sel_c, quote=True)}'>"
                    f"<select name='{prefix}adset' "
                    f"onchange='this.form.requestSubmit()' aria-label='Ad set scope'>"
                    f"<option value=''>All ad sets</option>{aopts}</select>"
                    f"<noscript><button class='rangego'>Go</button></noscript>"
                    f"</form>")
    return out


# Drop zones: the five segments between Meta's video checkpoints. Meta does
# not expose per-second retention for ads -- seven checkpoints are the whole
# truth -- so this reads SEGMENTS, never invents seconds, and says so. The
# comparator is LOSS SHARE (share of entrants lost inside a zone) against the
# account's own loss share for the same zone over an uncontaminated 8-30 day
# baseline: unitless, length-independent, honest when a video's length is
# unknown. Seconds appear only where the true length was fetched.
_ZONE_DEFS = [("0–25%", 0.00, 0.25), ("25–50%", 0.25, 0.50),
              ("50–75%", 0.50, 0.75), ("75–95%", 0.75, 0.95),
              ("95–100%", 0.95, 1.00)]


def _zone_read(seq: list, norm_seq: list | None, floor: float = 1000):
    """seq / norm_seq: [plays, p25, p50, p75, p95, p100] as SUMMED counts.
    Returns (zones, verdict, vcolor, why). Each zone dict carries loss,
    norm, ratio, flagged. Zone 5 (95-100%) is displayed but never
    benchmarked -- the outro is a completion artifact, not a leak. A flag
    needs BOTH conditions: >= 1.5x the account's zone loss AND >= 8% of
    entrants actually lost, so a 2%-vs-1% ripple never reads as a leak."""
    plays = seq[0]
    n_ok = bool(norm_seq) and norm_seq[0] >= floor
    zones = []
    for i in range(5):
        a, b = seq[i], seq[i + 1]
        loss = (max(a - b, 0.0) / a) if a > 0 else None
        norm = None
        if n_ok and i < 4 and norm_seq[i] > 0:
            norm = max(norm_seq[i] - norm_seq[i + 1], 0.0) / norm_seq[i]
        ratio = (loss / norm) if (loss is not None and norm) else None
        zones.append({"label": _ZONE_DEFS[i][0], "loss": loss, "norm": norm,
                      "ratio": ratio,
                      "flagged": bool(ratio and ratio >= 1.5 and loss >= 0.08
                                      and i < 4)})
    if plays < floor:
        return (zones, "low volume", "var(--muted)",
                f"{plays:,.0f} video plays in the window (floor 1,000), "
                f"too little evidence to name a leak.")
    if not n_ok:
        return (zones, "no baseline", "var(--muted)",
                "The account's 8 to 30 day baseline has under 1,000 plays, "
                "so zone losses are shown without a benchmark.")
    flagged = [z for z in zones if z["flagged"]]
    if flagged:
        w = max(flagged, key=lambda z: z["ratio"])
        return (zones, f"leak at {w['label']}", "var(--neg)",
                f"Losing {w['loss']*100:.0f}% of the viewers who enter "
                f"{w['label']}, {w['ratio']:.1f}x this account's "
                f"normal loss for that zone. The other zones are within "
                f"range: this is where the edit goes.")
    return (zones, "balanced retention", "var(--pos)",
            "No zone loses meaningfully more than this account's own norm. "
            "Viewers leave at the expected rhythm, nothing to cut.")


def _filmstrip(seq: list, norm_seq: list | None, video_len_s: float = 0.0,
               thumb: str = "", spend: float = 0.0, v3: float = 0.0,
               avg_watch_s: float = 0.0, impressions: float = 0.0,
               preview: str = "", uid: str = "f",
               heading: str = "Drop zones", window_days: int = 30,
               plain: bool = False, money=None) -> str:
    """The filmstrip: retention drawn ON the ad. The video runs left to
    right as frames between sprocket rails; each zone's frame is stained by
    how its loss compares to the account's own rhythm, wears its loss and
    ratio, and CLICKING a frame opens that zone's panel -- entered/reached,
    loss vs norm, cost-per-survivor, impression reach, the receipt, and a
    labeled suggestion. An average-exit marker sits where avg watch time
    falls when the true length is known. plain=True renders a neutral
    reference strip (the account-rhythm spine): no verdict, no panels.
    Empty string when there is nothing honest to draw."""
    if not seq:
        return ""
    # Meta occasionally returns checkpoint counts with no play count for a
    # window. That is a missing FIELD, not missing delivery -- so measure
    # from the first checkpoint we actually have, mark the opening zone
    # unmeasurable, and say so. Silence would have claimed "no video".
    no_plays = False
    if seq[0] <= 0:
        if len(seq) > 1 and seq[1] > 0:
            seq = [seq[1]] + list(seq[1:])
            no_plays = True
        else:
            return ""
    zones, verdict, vcolor, why = _zone_read(seq, norm_seq)
    if no_plays:
        zones[0] = dict(zones[0], loss=None, ratio=None, flagged=False)
        why = ("Meta returned no play count for this window, so the curve "
               "starts at the 25% checkpoint and the opening zone cannot be "
               "measured. " + why)
    plays = seq[0]
    pcts = [100.0] + [max(min(x / plays * 100, 100.0), 0.0) for x in seq[1:]]
    widths = [25, 25, 25, 20, 5]
    uid = "".join(ch for ch in str(uid) if ch.isalnum())[:24] or "f"

    # One thumbnail, five frames: each frame shows a different horizontal
    # slice of it, so the strip reads as film rather than five copies of
    # the same crop. The veil is light enough to SEE the ad -- the whole
    # point of drawing retention on the creative -- and the text carries
    # its own shadow instead of relying on a blackout.
    bgbase = (f"background-image:linear-gradient(rgba(6,10,18,.30),"
              f"rgba(6,10,18,.66)),url({json.dumps(thumb)});"
              if thumb else "")
    frames, panels = "", ""
    for i, z in enumerate(zones):
        if plain or z["loss"] is None:
            sev = "var(--muted)" if plain else "var(--border2)"
        elif z["flagged"]:
            sev = "var(--neg)"
        elif z["ratio"] is not None and z["ratio"] >= 1.2:
            sev = "var(--warn)"
        elif z["ratio"] is None:
            sev = "var(--muted)"
        else:
            sev = "var(--pos)"
        loss_t = ("&mdash;" if z["loss"] is None
                  else f"&minus;{z['loss']*100:.0f}%")
        ratio_t = ("" if plain else
                   (f"{z['ratio']:.1f}x acct" if z["ratio"] is not None
                    else ("outro" if i == 4 else "")))
        secs = ""
        if video_len_s and video_len_s > 0:
            lo = _ZONE_DEFS[i][1] * video_len_s
            hi = _ZONE_DEFS[i][2] * video_len_s
            secs = f"{lo:.0f}&ndash;{hi:.0f}s"
        frame_tag = "div" if plain else "button"
        click = ("" if plain else
                 f" type='button' onclick=\"fsp('{uid}',{i})\" "
                 f"aria-controls='fsp-{uid}-{i}' aria-label='Inspect {z['label']} retention'")
        # The outro zone is a 5% sliver; its full label cannot fit and was
        # clipping to "95-100...". It gets the short form.
        zshort = "95%+" if i == 4 else z["label"]
        zlabel = (f"{zshort} &middot; {secs}" if secs else zshort)
        bgstyle = (bgbase + f"background-position:{i * 25}% center;"
                   if bgbase else "")
        frames += (
            f"<{frame_tag} class='fs-frame' style='flex:{widths[i]};--sev:{sev};"
            f"{html.escape(bgstyle, quote=True)}'{click}>"
            f"<b>{loss_t}</b>"
            + (f"<i>{ratio_t}</i>" if ratio_t else "")
            + f"<span>{zlabel}</span>"
            + f"</{frame_tag}>")
        if not plain:
            a = seq[i]
            b = seq[i + 1]
            # Round 132: money(value) writes the ad account's currency (the
            # caller's MetaMoney); without one the figure has no symbol.
            cps = ((money(spend / b) if money else f"{spend / b:,.2f}") if (spend and b) else "&mdash;")
            reach = (f"{b / impressions * 100:.1f}%"
                     if impressions else "&mdash;")
            normline = (f"account &minus;{z['norm']*100:.0f}% &middot; "
                        f"this ad {z['ratio']:.1f}x"
                        if z["ratio"] is not None else
                        ("not benchmarked (outro)" if i == 4
                         else "no account baseline"))
            panels += (
                f"<details class='fs-panel' id='fsp-{uid}-{i}'>"
                f"<summary class='fs-panel-h'>{z['label']}"
                + (f" &middot; {secs}" if secs else "")
                + " evidence</summary>"
                f"<div class='cgp-grid'>"
                f"<span><b>{a:,.0f}</b> <em>entered</em></span>"
                f"<span><b>{b:,.0f}</b> <em>reached next mark</em></span>"
                f"<span><b>{loss_t}</b> <em>zone loss</em></span>"
                f"<span><b>{normline}</b> <em>vs rhythm</em></span>"
                f"<span><b>{cps}</b> <em>cost per survivor</em></span>"
                f"<span><b>{reach}</b> <em>of all impressions</em></span>"
                f"</div>"
                f"<p class='cgp-note'>How it is calculated: (entered &minus; reached) "
                f"&divide; entered &middot; counts summed over "
                f"{window_days}d &middot; meta_video_retention. Benchmark: "
                f"account days 8&ndash;30.</p></details>")

    holes = "<div class='fs-holes'>" + "<i></i>" * 16 + "</div>"
    marks = "".join(
        f"<span><b>{pct:.0f}%</b><em>{lab}</em></span>"
        for lab, pct in zip(["start", "25%", "50%", "75%", "95%", "end"],
                            pcts))
    exit_mark = ""
    if not plain and video_len_s and video_len_s > 0 and avg_watch_s > 0:
        left = max(min(avg_watch_s / video_len_s * 100, 100), 0)
        exit_mark = (f"<div class='fs-exit' style='left:{left:.1f}%' "
                     f"title='average watch time {avg_watch_s:.0f}s'>"
                     f"<i></i><span>avg viewer exits &middot; "
                     f"{avg_watch_s:.0f}s</span></div>")
    bounce = ""
    if not plain and v3 > 0 and plays >= v3:
        bounce = (f"<span class='fs-bounce'>3s bounce "
                  f"<b>{(1 - v3 / plays) * 100:.0f}%</b> "
                  f"<em>left before 3 seconds</em></span>")
    watch = (f"<a class='fs-watch' href='{html.escape(preview, quote=True)}'"
             f" target='_blank' rel='noopener'>&#9654; Watch the ad</a>"
             if preview else "")
    chip = ("" if plain else
            f"<span class='chip' style='color:{vcolor}'>{verdict}</span>")
    how = "" if plain else (
        f"<details class='dz-how'><summary>How this is measured</summary>"
        f"<p>Meta reports seven checkpoints, not seconds &mdash; these are "
        f"zones, not moments. Zone loss = viewers entering &minus; viewers "
        f"reaching the next checkpoint, &divide; entering, from counts "
        f"summed over the last {window_days} days. Benchmark: this "
        f"account's loss for the same zone over days 8&ndash;30, the "
        f"current week excluded. <b>Red</b> needs both &ge; 1.5x the "
        f"account norm and &ge; 8% of entrants lost; <b>amber</b> is "
        f"&ge; 1.2x. 95&ndash;100% is never benchmarked (outro artifact). "
        f"{'Second ranges and the exit marker use the fetched video length.' if video_len_s else 'Video length unavailable, so ranges stay in percent.'} "
        f"Source: meta_video_retention.</p></details>")
    why_html = "" if plain else f"<p class='dz-why'>{why}</p>"
    return (
        f"{_FS_JS if not plain else ''}"
        f"<div class='cgp-sec dzsec'><div class='cgp-h'>{heading} "
        f"{chip}{watch}{bounce}</div>"
        f"<p class='ws-band-note'>Retention bands show aggregate checkpoints. The poster is not a frame from each moment.</p>"
        f"<div class='fs-strip'>{holes}"
        f"<div class='fs-frames'>{frames}{exit_mark}</div>"
        f"{holes}</div>"
        f"<div class='dz-marks'>{marks}</div>"
        f"{panels}{why_html}{how}</div>")


_FS_JS = (
    "<script>if(!window.fsp){window.fsp=function(u,i){"
    "var selected=document.getElementById('fsp-'+u+'-'+i);"
    "if(!selected)return;var opening=!selected.open;"
    "document.querySelectorAll(\"[id^='fsp-\"+u+\"-']\").forEach(function(p){"
    "p.open=(p===selected)&&opening;});"
    "if(opening)selected.querySelector('summary').focus();};}</script>")


_QP_JS = (
    "<script>function qp(k,v){var u=new URL(location);"
    "if(v===null){u.searchParams.delete(k)}else{u.searchParams.set(k,v)}"
    "if(window.September){September.visit(u,{preserveScroll:true})}else{location=u}}\n"
    "function qp2(o){var u=new URL(location);Object.keys(o).forEach(function(k){"
    "if(o[k]===null){u.searchParams.delete(k)}else{u.searchParams.set(k,o[k])}});"
    "if(window.September){September.visit(u,{preserveScroll:true})}else{location=u}}\n"
    "function lsT(k,id,mx){var u=new URL(location);"
    "var s=(u.searchParams.get(k)||'').split(',').filter(Boolean);"
    "var i=s.indexOf(id);if(i>=0){s.splice(i,1)}else{s.push(id)}"
    "s=s.slice(-mx);if(s.length){u.searchParams.set(k,s.join(','))}"
    "else{u.searchParams.delete(k)}if(window.September){September.visit(u,{preserveScroll:true})}else{location=u}}</script>")


def _creative_dates(crwin: int, crs: str = "", cre: str = ""):
    """The creative section's own dates, as (start, end).

    A preset is exactly N completed days through yesterday (7d is seven
    dates, never eight; the platforms lag a day, the same contract as the
    page's own picker). An explicit from and to wins when both are valid:
    from <= to, to no later than yesterday, from no earlier than 400 days
    back. Anything else falls back to the preset; creative_dates_state()
    says whether the request was honoured so the page can say so too."""
    return _creative_dates_state(crwin, crs, cre)["range"]


def _creative_dates_state(crwin: int, crs: str = "", cre: str = ""):
    """{'range': (start, end), 'custom': bool, 'invalid': str|'', 'latest': iso}:
    the resolved dates, whether an explicit range is in force, why a
    requested one was refused (empty when it was not), and the latest date
    the picker may offer (yesterday)."""
    import datetime as _cd
    latest = _cd.date.today() - _cd.timedelta(days=1)
    preset = ((latest - _cd.timedelta(days=crwin - 1)).isoformat(), latest.isoformat())
    if not (crs or cre):
        return {"range": preset, "custom": False, "invalid": "", "latest": latest.isoformat()}
    try:
        a = _cd.date.fromisoformat(crs); b = _cd.date.fromisoformat(cre)
    except ValueError:
        return {"range": preset, "custom": False, "invalid": "Both dates are needed, as YYYY-MM-DD.", "latest": latest.isoformat()}
    if a > b:
        why = "The from date is after the to date."
    elif b > latest:
        why = f"The to date can be no later than yesterday ({latest.isoformat()}); the platforms lag a day."
    elif a < latest - _cd.timedelta(days=400):
        why = "The from date can be no earlier than 400 days back."
    else:
        return {"range": (a.isoformat(), b.isoformat()), "custom": True, "invalid": "", "latest": latest.isoformat()}
    return {"range": preset, "custom": False, "invalid": why, "latest": latest.isoformat()}


def _decision_tile(key: str, n: int, label: str) -> str:
    """One review count. With JavaScript it filters the returned cards to
    that state (a second press clears it); without, it is a plain count."""
    return (f"<div class='ws-decision'><button type='button' class='ws-dfilter' data-review-filter='{html.escape(key)}' "
            f"aria-pressed='false'><b>{n}</b><span>{html.escape(label)}</span></button></div>")


def _evidence_breakdown(states: dict, expired_n: int, unconfirmed_n: int) -> str:
    """What "need more evidence" is made of, as one mutually exclusive
    breakdown of the returned ads: each state once, and the unavailable
    state split into expired completed reads, unconfirmed publications and
    no read at all. Every item is a filter on the cards; the sum equals the
    tile. Longer explanations stay on the cards and in the inspector."""
    unavailable = states.get("unavailable", 0)
    no_read = max(unavailable - expired_n - unconfirmed_n, 0)
    parts = []
    for key, n, label in (("low volume", states.get("low volume", 0), "low volume"),
                          ("no delivery", states.get("no delivery", 0), "no delivery"),
                          ("fresh:expired", expired_n, "read expired"),
                          ("fresh:unconfirmed", unconfirmed_n, "publication unconfirmed"),
                          ("fresh:noread", no_read, "no seven day read")):
        if n:
            parts.append(f"<button type='button' class='ws-dsub' data-review-filter='{key}' aria-pressed='false'>"
                         f"<b>{n}</b> {label}</button>")
    for key, n in sorted(states.items()):
        if key not in ("refresh signal", "not triggered", "unavailable", "low volume", "no delivery") and n:
            parts.append(f"<button type='button' class='ws-dsub' data-review-filter='{html.escape(key)}' aria-pressed='false'>"
                         f"<b>{n}</b> {html.escape(key)}</button>")
    if not parts:
        return ""
    return (f"<div class='ws-dbreak' aria-label='Need more evidence, by reason'>"
            f"<span class='ws-dbreak-l'>Need more evidence, by reason:</span>{''.join(parts)}</div>")


def _creative_gallery(slug, token, start, end, ra, rlabel, goal, camp,
                      goal_ok, crn: int = 20, crlinks: dict | None = None,
                      scopes: list | None = None, action: str = "",
                      hidden: str = "", sel: str = "", adset: str = "",
                      crwin: int = 30, cmpids: list | None = None,
                      allow_briefs: bool = False, crs: str = "", cre: str = "",
                      popup_url: str = "", popup_for: str = "",
                      angle_layer=None, meta_cur: str = "", **_kw) -> str:
    """Every ad as a creative card: thumbnail, lens results, cost, fatigue
    verdict -- and each card OPENS: the popup shows the exact numbers behind
    the verdict (7d vs baseline CTR and CPM, the evidence floor), per-ad
    video hook/hold when the ad ran video, and the ad's campaign-level GA4
    post-click read (per-ad post-click waits on ad-id URL tagging -- the
    popup says campaign level because that is what it is)."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    # The window (@cs to @ce) scopes what the cards REPORT: spend, results,
    # cost, CTR, video counts, drop zones. The fatigue verdict deliberately
    # ignores it -- fatigue is a statement about NOW (last 7 days vs its own
    # 8-30 day baseline), and letting a date range redefine "fatigued" would
    # quietly change what the chip means. The scan covers whichever is
    # longer so both reads are always complete.
    sql = f"""
    WITH base AS (
      SELECT ad_id, ANY_VALUE(ad_name) AS ad_name,
        ANY_VALUE(campaign_name) AS campaign_name,
        UPPER(ANY_VALUE(currency)) AS cur,
        SUM(IF(date BETWEEN @cs AND @ce,
               spend, 0)) AS spend,
        SUM(IF(date BETWEEN @cs AND @ce,
               impressions, 0)) AS impressions,
        SUM(IF(date BETWEEN @cs AND @ce,
               link_clicks, 0)) AS link_clicks,
        SUM(IF(date BETWEEN @cs AND @ce,
               primary_conversions, 0)) AS primary_results,
        SUM(IF(date BETWEEN @cs AND @ce,
               video_views, 0)) AS video_views,
        SUM(IF(date BETWEEN @cs AND @ce,
               thruplays, 0)) AS thruplays,
        COUNTIF(date >= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY)
                AND link_clicks IS NULL) AS missing_link_r,
        COUNTIF(date BETWEEN DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
                AND DATE_SUB(CURRENT_DATE(), INTERVAL 8 DAY)
                AND link_clicks IS NULL) AS missing_link_b,
        SUM(IF(date >= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY),
               link_clicks, 0)) AS clicks_r,
        SUM(IF(date >= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY),
               impressions, 0)) AS impr_r,
        SUM(IF(date >= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY),
               spend, 0)) AS spend_r,
        SUM(IF(date BETWEEN DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
               AND DATE_SUB(CURRENT_DATE(), INTERVAL 8 DAY),
               link_clicks, 0)) AS clicks_b,
        SUM(IF(date BETWEEN DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
               AND DATE_SUB(CURRENT_DATE(), INTERVAL 8 DAY),
               impressions, 0)) AS impr_b,
        SUM(IF(date BETWEEN DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
               AND DATE_SUB(CURRENT_DATE(), INTERVAL 8 DAY),
               spend, 0)) AS spend_b
      FROM `{p}.meta_ads`
      WHERE client_slug=@slug
        AND date >= LEAST(@cs, DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY))
        AND (@camp = '' OR campaign_name = @camp)
        AND (@adset = '' OR adset_name = @adset OR adset_id = @adset)
      GROUP BY ad_id HAVING spend > 0
    ),
    f7 AS (
      -- The seven day read at ad scope (meta_ads_7d): Meta's own
      -- deduplicated frequency for the period and the same period's link
      -- clicks and impressions, so the primary signal's two operands share
      -- one scope. Freshest pull per ad, no older than two days.
      SELECT ad_id, frequency AS freq_7, impressions AS impr_7, link_clicks AS clicks_7,
             CAST(date AS STRING) AS f7_date, CAST(since AS STRING) AS f7_since, CAST(until AS STRING) AS f7_until,
             CAST(baseline_since AS STRING) AS baseline_since, CAST(baseline_until AS STRING) AS baseline_until,
             baseline_impressions, baseline_link_clicks, baseline_spend,
             report_timezone, report_run_id, report_complete, report_pulled_at
      FROM `{p}.meta_ads_7d`
      WHERE client_slug=@slug AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 2 DAY)
      QUALIFY ROW_NUMBER() OVER (PARTITION BY ad_id ORDER BY date DESC, report_pulled_at DESC) = 1
    ),
    r7 AS (
      -- The latest recorded seven day read for this client, whatever its
      -- outcome: freshness on the cards is stated from this row (failed,
      -- ran without the ad, not recorded yet), never inferred from a
      -- bundle's age. One row, read in the same job as the ads.
      SELECT status AS r7_status, UNIX_SECONDS(ts) AS r7_ts
      FROM `{p}.run_log`
      WHERE client_slug=@slug AND platform='meta' AND report='ads_7d'
      ORDER BY ts DESC LIMIT 1
    ),
    lens AS (
      SELECT ad_id, SUM(actions) AS lens_results
      FROM `{p}.meta_actions_ads`
      WHERE client_slug=@slug AND action_type=@ra
        AND date BETWEEN @cs AND @ce
        AND (@camp = '' OR campaign_name = @camp)
        AND (@adset = '' OR adset_name = @adset OR adset_id = @adset)
      GROUP BY ad_id
    ),
    g AS (
      SELECT sessionCampaignName AS campaign_name,
        SUM(sessions) AS g_sessions,
        SAFE_DIVIDE(SUM(engagedSessions), SUM(sessions)) AS g_er,
        SAFE_DIVIDE(SUM(averageSessionDuration * sessions),
                    SUM(sessions)) AS g_dur,
        SUM(keyEvents) AS g_key_events
      FROM `{p}.ga4_landing_pages`
      WHERE client_slug=@slug
        AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
      GROUP BY 1
    ),
    site AS (
      SELECT SAFE_DIVIDE(SUM(engagedSessions), SUM(sessions)) AS site_er,
        SAFE_DIVIDE(SUM(averageSessionDuration * sessions),
                    SUM(sessions)) AS site_dur
      FROM `{p}.ga4_landing_pages`
      WHERE client_slug=@slug
        AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
    ),
    vid AS (
      SELECT ad_id, SUM(plays) AS v_plays, SUM(p25) AS v_p25,
        SUM(p50) AS v_p50, SUM(p75) AS v_p75, SUM(p95) AS v_p95,
        SUM(p100) AS v_p100, SUM(v3) AS v_v3,
        SAFE_DIVIDE(SUM(avg_watch_s * plays), SUM(plays)) AS v_avgw
      FROM `{p}.meta_video_retention`
      WHERE client_slug=@slug
        AND date BETWEEN @cs AND @ce
      GROUP BY ad_id
    ),
    vnorm AS (
      -- Account-wide zone baseline, uncontaminated: days 8-30 only. Summed
      -- counts; rates are recomputed from these sums at render time.
      SELECT SUM(plays) AS n_plays, SUM(p25) AS n_p25, SUM(p50) AS n_p50,
        SUM(p75) AS n_p75, SUM(p95) AS n_p95, SUM(p100) AS n_p100
      FROM `{p}.meta_video_retention`
      WHERE client_slug=@slug
        AND date BETWEEN DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
                     AND DATE_SUB(CURRENT_DATE(), INTERVAL 8 DAY)
    )
    SELECT b.*, l.lens_results, c.thumbnail_url, c.video_len_s,
      c.preview_link,
      v.v_plays, v.v_p25, v.v_p50, v.v_p75, v.v_p95, v.v_p100,
      v.v_v3, v.v_avgw,
      n.n_plays, n.n_p25, n.n_p50, n.n_p75, n.n_p95, n.n_p100,
      g.g_sessions, g.g_er, g.g_dur, g.g_key_events,
      (SELECT site_er FROM site) AS site_er,
      (SELECT site_dur FROM site) AS site_dur,
      SAFE_DIVIDE(b.clicks_r, b.impr_r) AS ctr_r,
      SAFE_DIVIDE(b.clicks_b, b.impr_b) AS ctr_b,
      SAFE_DIVIDE(b.spend_r * 1000, b.impr_r) AS cpm_r,
      SAFE_DIVIDE(b.spend_b * 1000, b.impr_b) AS cpm_b,
      f.freq_7, f.impr_7, f.clicks_7, f.f7_date, f.f7_since, f.f7_until,
      f.baseline_since, f.baseline_until, f.baseline_impressions, f.baseline_link_clicks,
      f.baseline_spend, f.report_timezone, f.report_run_id, f.report_complete, f.report_pulled_at,
      (SELECT r7_status FROM r7) AS r7_status, (SELECT r7_ts FROM r7) AS r7_ts
    FROM base b
    LEFT JOIN f7 f USING (ad_id)
    LEFT JOIN lens l USING (ad_id)
    LEFT JOIN vid v USING (ad_id)
    LEFT JOIN g ON g.campaign_name = b.campaign_name
    LEFT JOIN `{p}.meta_creatives` c
      ON c.ad_id = b.ad_id AND c.client_slug = @slug
    CROSS JOIN vnorm n
    ORDER BY b.spend DESC LIMIT @n
    """
    if crwin not in (7, 14, 30, 60, 90):
        crwin = 30
    # The creative section has its own dates, apart from the page's range:
    # a window of N days through yesterday from the pills, or an explicit
    # from and to (crs, cre). The fatigue read stays anchored to now either
    # way; only what the cards report moves.
    _cds = _creative_dates_state(crwin, crs, cre)
    (cs, ce), custom, cr_invalid = _cds["range"], _cds["custom"], _cds["invalid"]
    win_label = (f"{cs} to {ce}" if custom else f"{crwin} completed day ({cs} to {ce})")
    rows = _rows(sql, [_p("slug", slug), _p("camp", camp or ""),
                       _p("adset", adset or ""),
                       _p("ra", ra or ""), _p("n", 10001 if angle_layer is not None else crn, "INT64"),
                       _p("cs", cs, "DATE"), _p("ce", ce, "DATE")], token)
    if angle_layer is not None and len(rows) > 10000:
        raise ValueError("The creative card budget was exceeded. Narrow the campaign or ad set.")
    angle_module = None
    angle_ads = {}
    if angle_layer is not None:
        try:
            import angles as angle_module
        except ImportError:
            from portal import angles as angle_module
        angle_ads = {a['ad_id']: a for a in angle_layer['model']['ads']}
        rows = [r for r in rows if str(r.get('ad_id')) in angle_ads]
        if len({str(r['ad_id']) for r in rows}) != len(rows):
            raise ValueError('Duplicate creative cards were returned. Repair the creative identity join before ranking.')
        if angle_layer.get('sort') == 'longevity':
            eligible = [a for a in angle_ads.values() if a['live'] is True and a['reason'] is None
                        and a['cost'] is not None and angle_layer.get('goal') is not None
                        and a['cost'] < angle_layer['goal'] and a['span'] is not None]
            eligible.sort(key=lambda a: (-a['span'], a['cost'], a['ad_id']))
            positions = {a['ad_id']: i for i, a in enumerate(eligible)}
            rows = sorted([r for r in rows if str(r.get('ad_id')) in positions],
                          key=lambda r: positions[str(r['ad_id'])])
    if not rows:
        return ('<p>No ads meet this view’s requirements. Check the evidence or change the sort.</p>') if angle_layer is not None else ""
    f = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731
    # Round 132: each card's money in its ad account's currency, read with
    # the ads (meta_ads carries it); the client's recorded Meta currency when
    # the rows record none; cards from accounts in different currencies are
    # each in their own and nothing is added across them.
    money = MetaMoney([r.get("cur") for r in rows], meta_cur)
    if money.held:  # round 133: an ad with no recorded currency, in a client whose accounts could mix
        return money.hold_card("The creative cards for these dates")

    def pct_delta(now, base):
        if not base:
            return "no baseline"
        d = (now - base) / base * 100
        return f"{'+' if d >= 0 else ''}{d:.0f}%"

    card_items, picked_rows = [], []
    states, stale_reads, read_dates = {}, {}, set()
    expired_n = unconfirmed_n = 0
    need_n = 0  # set after the loop: every state that is not a verdict
    for r in rows:
        spend = f(r["spend"])
        rc = r.get("cur") if money.mixed else None

        def m_(v, spec, _rc=rc):
            return money(v, spec, _rc)
        results = f(r["lens_results"]) if ra else f(r["primary_results"])
        cost = spend / results if results else None
        impr_r, spend_r = f(r["impr_r"]), f(r["spend_r"])
        ctr_r, ctr_b = f(r["ctr_r"]), f(r["ctr_b"])
        cpm_r, cpm_b = f(r["cpm_r"]), f(r["cpm_b"])
        recent_ok = r.get("ctr_r") not in (None, "") and not f(r.get("missing_link_r"))
        baseline_ok = r.get("ctr_b") not in (None, "") and ctr_b > 0 and not f(r.get("missing_link_b"))
        # THE PRIMARY SIGNAL (status gate doctrine v3.4): trailing seven
        # day frequency over 2.5 AND link CTR down more than 15 percent
        # against the ad's own days 8 to 30. Frequency is Meta's own
        # deduplicated figure from the seven day ad level read
        # (meta_ads_7d); link CTR is that same read's period totals, so
        # both operands share one scope and one period. Strict boundaries:
        # frequency exactly 2.5 does not pass, and a decline to exactly 85
        # percent does not pass. Gates: current complete account days, 1,000
        # recent impressions, a positive own baseline. Every missing input
        # is "unavailable", never healthy. A refresh signal proposes a new
        # variant; it never pauses an ad.
        policy = _fatigue.evaluate(r)
        pstate, pwhy = policy["state"], policy["reason"]
        states[pstate] = states.get(pstate, 0) + 1
        freq_7, ctr_7 = policy["frequency"], policy["ctr"]
        primary_base_label = (f"{policy['baseline_ctr'] * 100:.2f}%" if policy["baseline_ctr"] is not None else "&mdash;")
        pcolor = {"refresh signal": "var(--neg)", "not triggered": "var(--pos)"}.get(pstate, "var(--muted)")
        primary = f"Fatigue: {pstate}"
        # Freshness travels beside the result, never inside it: the bundle's
        # own period and read date, and what the recorded run says about a
        # newer read. Shown on the closed card and counted in the summary.
        fresh = _fatigue.freshness(policy, r, {"status": r.get("r7_status"), "ts": r.get("r7_ts")})
        if fresh["stale"]:
            stale_reads[fresh["detail"]] = stale_reads.get(fresh["detail"], 0) + 1
        # One freshness key per card, mutually exclusive, for the counts
        # under the "need more evidence" tile and their filters.
        fresh_key = "none"
        if policy.get("period"):
            # Existence, completion and age are separate facts: an expired
            # completed read keeps its dates on the card and is counted as
            # expired, never as absent; an unconfirmed publication is
            # shown dated and never counted as a completed read.
            if not fresh["completed"]:
                unconfirmed_n += 1
                fresh_key = "unconfirmed"
            elif fresh["expired"]:
                expired_n += 1
                fresh_key = "expired"
            else:
                read_dates.add(str(r.get("f7_date")))
                fresh_key = "previous" if fresh["stale"] else "current"
            f7_period = (f"{policy['period']}, {r.get('report_timezone') or 'timezone unavailable'}; "
                         f"{fresh['label']}; {fresh['detail']}")
            card_fresh = (f"<div class='cg-fresh'>{html.escape(policy['period'])} <em>{html.escape(fresh['label'])}"
                          + (f"; {html.escape(fresh['detail'])}" if (fresh["stale"] or fresh["expired"] or not fresh["completed"]) else "")
                          + "</em></div>")
        else:
            f7_period = "no completed read"
            card_fresh = "<div class='cg-fresh'><em>no completed seven day read for this ad</em></div>"
        freq_label = f"{f(freq_7):.2f}" if freq_7 not in (None, "") else "&mdash;"
        if impr_r == 0 or spend_r == 0:
            st, sc = "no recent delivery", "var(--muted)"
            why = "No delivery in the last 7 days. There is no recent evidence to grade."
        elif impr_r < 1000:
            st, sc = "low volume", "var(--muted)"
            why = f"Only {impr_r:,.0f} recent impressions; the evidence floor is 1,000."
        elif not recent_ok or not baseline_ok or cpm_b <= 0 or r.get("cpm_r") in (None, ""):
            st, sc = "cost pressure unavailable", "var(--muted)"
            why = "The secondary diagnostic requires recorded Link CTR in both periods, a positive own baseline and CPM inputs. Missing values are not zero."
        elif ctr_r < ctr_b * 0.75 and cpm_r > cpm_b * 1.2:
            st, sc = "delivery cost pressure", "var(--neg)"
            why = "Secondary diagnostic: Link CTR fell more than 25% against this ad's baseline AND CPM rose more than 20%. This does not establish primary fatigue or its cause."
        elif ctr_r < ctr_b * 0.85:
            st, sc = "Link CTR decline", "var(--muted)"
            why = "Link CTR fell more than 15% against this ad's baseline but CPM has not surged: trending the wrong way, not cost pressure yet."
        else:
            st, sc = "no cost pressure signal", "var(--muted)"
            why = "Link CTR is within 15% of its baseline or CPM has not surged; the delivery cost pressure rule did not fire."
        ctr_recent_label = f"{ctr_r * 100:.2f}%" if recent_ok else "&mdash;"
        ctr_base_label = f"{ctr_b * 100:.2f}%" if baseline_ok else "&mdash;"
        name = r.get("ad_name") or r.get("ad_id") or ""
        thumb_url = r.get("thumbnail_url") or ""
        if thumb_url:
            thumb = (f"<img class='cg-img' src='{html.escape(thumb_url)}' "
                     f"alt='' loading='lazy'>")
        else:
            initial = html.escape((name.strip()[:1] or "?").upper())
            thumb = f"<div class='cg-img cg-letter'>{initial}</div>"
        gchip = ""
        if goal and cost is not None and goal_ok and not money.mixed:
            okg = cost <= goal
            gchip = (f"<span class='chip' style='color:var(--{'pos' if okg else 'neg'})'>"
                     f"goal {money(goal, ',.0f')}</span>")

        # ---- popup body ----
        scls = {"delivery cost pressure": "s-neg", "Link CTR decline": "s-warn"}.get(st, "s-mut")
        pcls = {"refresh signal": "s-neg", "not triggered": "s-pos"}.get(pstate, "s-mut")
        verdict_math = (
            f"<div class='cgp-sec {pcls}'><div class='cgp-h'>Fatigue "
            f"<b style='color:{pcolor}'>{pstate}</b> <em>the primary signal: seven day frequency over 2.5 AND "
            f"link CTR more than 15% below this ad's own days 8 to 30</em></div><p>{html.escape(pwhy)}</p>"
            f"<div class='cgp-grid'>"
            f"<span>7d frequency <b>{freq_label}</b> <em>Meta's own figure for the period, ad scope; {html.escape(f7_period)}</em></span>"
            f"<span>7d link CTR <b>{(f'{ctr_7 * 100:.2f}%' if ctr_7 is not None else '&mdash;')}</b> <em>vs base "
            f"{primary_base_label}; link clicks &divide; impressions, period totals from the same completed bundle</em></span>"
            f"</div></div>"
            f"<div class='cgp-sec {scls}'><div class='cgp-h'>Delivery cost pressure: "
            f"<b style='color:{sc}'>{st}</b> <em>the secondary read, always the last 7 days "
            f"vs its own 8&ndash;30d baseline, from daily rows</em></div><p>{why}</p>"
            f"<div class='cgp-grid'>"
            f"<span>7d Link CTR <b>{ctr_recent_label}</b> <em>vs base "
            f"{ctr_base_label}; link clicks &divide; impressions, period totals</em></span>"
            f"<span>7d CPM <b>{m_(cpm_r, ',.2f')}</b> <em>vs base "
            f"{m_(cpm_b, ',.2f')} ({pct_delta(cpm_r, cpm_b)})</em></span>"
            f"<span>7d impressions <b>{impr_r:,.0f}</b> "
            f"<em>floor 1,000</em></span>"
            f"<span>7d spend <b>{m_(spend_r, ',.0f')}</b></span>"
            f"</div></div>")
        video_html = ""
        vv, thru = f(r["video_views"]), f(r["thruplays"])
        if vv > 0:
            hook = vv / f(r["impressions"]) * 100 if f(r["impressions"]) else 0
            hold = thru / vv * 100 if vv else 0
            video_html = (
                f"<div class='cgp-sec'><div class='cgp-h'>Video</div>"
                f"<div class='cgp-grid'>"
                f"<span>Hook rate <b>{hook:.1f}%</b> <em>3s views &divide; "
                f"impressions</em></span>"
                f"<span>Hold rate <b>{hold:.1f}%</b> <em>ThruPlays &divide; "
                f"3s views</em></span>"
                f"<span>3s views <b>{_num(vv)}</b></span>"
                f"<span>ThruPlays <b>{_num(thru)}</b></span>"
                f"</div></div>")
        # The fatigue chip answers ONE question -- is this ad wearing out --
        # from 7 days of impressions. "Low volume" means that question
        # cannot be answered, and nothing more. Printing it as the card's
        # headline on an ad whose retention read IS proven (thousands of
        # plays, a named leak) says "we know nothing here" about an ad we
        # know plenty about. So when fatigue is unjudgeable and the zone
        # read is judged, the card leads with the read we can defend; the
        # fatigue state stays in the popup where it is explained.
        zone_verdict, zone_color = "", ""
        zones_html = ""
        if f(r.get("v_plays")) > 0 or f(r.get("v_p25")) > 0:
            vlen = f(r.get("video_len_s"))
            if vlen and vlen < 15:
                # ThruPlay on a sub-15s video IS completion; the hold tile
                # above would double-speak, so the zone block says so.
                zones_html += ("<p class='cgp-note'>Under 15s: ThruPlay "
                               "here means completed views.</p>")
            _zseq = [f(r.get("v_plays")), f(r.get("v_p25")),
                     f(r.get("v_p50")), f(r.get("v_p75")),
                     f(r.get("v_p95")), f(r.get("v_p100"))]
            _znorm = [f(r.get("n_plays")), f(r.get("n_p25")),
                      f(r.get("n_p50")), f(r.get("n_p75")),
                      f(r.get("n_p95")), f(r.get("n_p100"))]
            if _zseq[0] > 0 or _zseq[1] > 0:
                _zs = _zseq if _zseq[0] > 0 else [_zseq[1]] + _zseq[1:]
                _zv = _zone_read(_zs, _znorm)
                if _zv[1] not in ("low volume", "no baseline"):
                    zone_verdict, zone_color = _zv[1], _zv[2]
            zones_html += _filmstrip(
                _zseq, _znorm,
                vlen, thumb=thumb_url, spend=spend,
                v3=f(r.get("v_v3")), avg_watch_s=f(r.get("v_avgw")),
                impressions=f(r["impressions"]),
                preview=r.get("preview_link") or "",
                uid=str(r.get("ad_id") or ""), window_days=crwin,
                money=lambda v, _m=m_: _m(v, ",.2f"))
        ga4_html = ""
        if r.get("g_sessions") not in (None, ""):
            g_er, g_dur = f(r["g_er"]), f(r["g_dur"])
            site_er, site_dur = f(r["site_er"]), f(r["site_dur"])
            er_cmp = (f" <em>site {site_er*100:.0f}%</em>" if site_er else "")
            du_cmp = (f" <em>site {site_dur:.0f}s</em>" if site_dur else "")
            ga4_html = (
                f"<div class='cgp-sec'><div class='cgp-h'>After the click "
                f"&middot; GA4, campaign level, last 30 days</div>"
                f"<div class='cgp-grid'>"
                f"<span>Sessions <b>{_num(f(r['g_sessions']))}</b></span>"
                f"<span>Engagement <b>{g_er*100:.1f}%</b>{er_cmp}</span>"
                f"<span>Avg time <b>{g_dur:.0f}s</b>{du_cmp}</span>"
                f"<span>Key events <b>{f(r['g_key_events']):,.0f}</b></span>"
                f"</div><p class='cgp-note'>Campaign-level: GA4 joins this "
                f"ad's CAMPAIGN via utm_campaign. Per-ad post-click unlocks "
                f"once ad URLs carry utm_content with the ad id.</p></div>")
        angle_badge, angle_popup = "", ""
        if angle_layer is not None and str(r.get('ad_id')) in angle_ads:
            angle_badge, angle_popup = angle_module.card(
                angle_ads[str(r['ad_id'])], slug, angle_layer.get('csrf'), angle_layer['names'])
        brief_link = (f"<p><a class='btn' href='/c/{html.escape(slug)}/creative-briefs?ad={html.escape(str(r.get('ad_id') or ''))}'>Create variant brief</a></p>" if allow_briefs else "")
        popup = (f"<div class='cg-pop'>{angle_popup}{brief_link}"
                 f"{verdict_math}{video_html}"
                 f"{zones_html}{ga4_html}"
                 f"<div class='cgp-note'>Figures cover the selected "
                 f"{win_label} window for creative performance. GA4 campaign context covers the last 30 days. "
                 f"Diagnostic inputs cover the recent 7 days versus this ad's own days 8 to 30.</div>"
                 f"{money.note()}</div>")

        ad_id = str(r.get("ad_id") or "")
        # Round 5a: the evidence behind a card (the verdict's arithmetic,
        # the retention strip, the GA4 context) is nine tenths of a card's
        # markup and is read only when the card is opened. With popup_url
        # the card carries a lazy frame that fetches it on open (Turbo
        # loads a lazy frame when it becomes visible; without JavaScript
        # the link inside opens the same evidence as a page); with
        # popup_for the function answers that one ad's evidence and stops.
        if popup_for:
            if ad_id == popup_for:
                return popup
            continue
        if popup_url and angle_layer is None:
            src = popup_url.replace("{ad}", urllib.parse.quote(ad_id))
            popup = (f"<turbo-frame id='cgp-{html.escape(ad_id)}' src='{html.escape(src, quote=True)}' loading='lazy' target='_top' class='cg-pop-frame'>"
                     f"<div class='cg-pop'><p class='cgp-note'>Loading the evidence for this ad&hellip; "
                     f"<a href='{html.escape(src, quote=True)}' data-turbo-frame='_top'>open it as a page</a>.</p></div></turbo-frame>")
        picked = ad_id in (cmpids or [])
        if picked:
            vv_all = max(f(r.get("v_plays")), f(r.get("v_p25")))
            picked_rows.append({
                "name": name, "thumb": thumb, "spend": spend,
                "results": results, "cost": cost, "cur": rc,
                "ctr": (f(r["link_clicks"]) / f(r["impressions"]) * 100
                        if f(r["impressions"]) else 0),
                "hook": (f(r["video_views"]) / f(r["impressions"]) * 100
                         if f(r["impressions"]) else 0),
                "hold": (f(r["thruplays"]) / f(r["video_views"]) * 100
                         if f(r["video_views"]) else 0),
                "st": st, "sc": sc,
                "zones": (_filmstrip(
                    [vv_all, f(r.get("v_p25")), f(r.get("v_p50")),
                     f(r.get("v_p75")), f(r.get("v_p95")),
                     f(r.get("v_p100"))],
                    [f(r.get("n_plays")), f(r.get("n_p25")),
                     f(r.get("n_p50")), f(r.get("n_p75")),
                     f(r.get("n_p95")), f(r.get("n_p100"))],
                    f(r.get("video_len_s")), thumb=thumb_url, spend=spend,
                    v3=f(r.get("v_v3")), avg_watch_s=f(r.get("v_avgw")),
                    impressions=f(r["impressions"]),
                    preview=r.get("preview_link") or "",
                    uid=f"c{ad_id}", heading="Drop zones",
                    window_days=crwin, money=lambda v, _m=m_: _m(v, ",.2f")) if vv_all > 0 else
                    "<p class='cgp-note'>No video delivery.</p>"),
            })
        cmp_link = (f"<a class='cmp-pick{' on' if picked else ''}' href='#' "
                    f"onclick=\"lsT('crcmp','{ad_id}',6);return false\">"
                    f"{'&#10005; comparing' if picked else '&#8644; compare'}"
                    f"</a>")

        if angle_layer is not None:
            gchip, cmp_link = "", ""  # legacy goal/compare math does not carry angle coverage

        # Decision weight, not alphabetical order. An ad that needs a call
        # (a named retention leak, or fatigue setting in) outranks one that
        # is merely fine, and both outrank an ad we cannot judge at all --
        # paused, under the evidence floor, or with no spend in the window.
        if pstate == "refresh signal" or zone_verdict.startswith("leak") or st in ("delivery cost pressure", "Link CTR decline"):
            rank = 0
        elif pstate == "not triggered" and spend > 0:
            rank = 1
        else:
            rank = 2
        angle_stats = ""
        if angle_layer is not None:
            ar = angle_ads[str(r['ad_id'])]
            angle_stats = ("<div class='cg-stats'><span>" + angle_module.display(ar['spend'], True) + " <em>spend</em></span><span>"
                           + angle_module.display(ar['results']) + " <em>results</em></span><span>"
                           + angle_module.display(ar['cost'], True) + " <em>cost per result</em></span></div><p>"
                           + html.escape(ar['reason'] or 'Selected window evidence complete.') + "</p>")
        card_items.append((rank, -spend, (
            f"<details class='cgd' data-review='{html.escape(pstate)}' data-fresh='{fresh_key}'><summary><div class='cg-card'>{thumb}"
            f"<div class='cg-body'>"
            f"<div class='cg-name' title='{html.escape(name)}'>"
            f"{html.escape(name)}</div>"
            f"<div class='cg-row'>"
            + f"<span class='chip' style='color:{pcolor}'>{html.escape(primary)}</span>"
            + (f"<span class='chip' style='color:{sc}'>{st}</span>" if st in ("delivery cost pressure", "Link CTR decline") else "")
            + (f"<span class='chip' style='color:{zone_color}'>{zone_verdict}</span>"
               if (zone_verdict and zone_verdict.startswith("leak")) else "")
            + f"{gchip}{cmp_link}</div>"
            + (angle_stats if angle_layer is not None else (
            f"<div class='cg-stats'>"
            f"<span>{m_(spend, ',.0f')} <em>spend</em></span>"
            f"<span>{results:,.0f} <em>{html.escape((rlabel + ('' if rlabel.lower().endswith('s') else 's')).lower())}</em></span>"
            f"<span>{m_(cost, '.2f') if cost is not None else '&mdash;'} "
            f"<em>each</em></span>"
            f"<span>{(f'{ctr_7 * 100:.2f}%' if ctr_7 is not None else '&mdash;')} <em>7d Link CTR · primary</em></span>"
            f"</div>"))
            + f"{angle_badge}{card_fresh}</div></div></summary>{popup}</details>")))

    if popup_for:
        return ""  # the ad is not in this view's rows
    need_n = sum(v for k, v in states.items() if k not in ("refresh signal", "not triggered"))
    # Three to five decision rows stand on the stage. Everything we cannot
    # judge is folded, NOT dropped, and the fold says what is inside it so
    # nobody has to wonder whether data went missing.
    if angle_layer is not None and angle_layer.get('sort') == 'longevity':
        card_items = [(0, i, c[2]) for i, c in enumerate(card_items)]
    card_items.sort(key=lambda t: (t[0], t[1]))
    decisions = [c for c in card_items if c[0] <= 1][:5]
    if len(decisions) < 3:
        decisions = card_items[:3]
    rest = [c for c in card_items if c not in decisions]
    cards = "".join(c[2] for c in decisions)
    if rest:
        quiet = sum(1 for c in rest if c[0] == 2)
        label = (f"Show the other {len(rest)} creatives"
                 + (f" &middot; {quiet} unavailable, under the evidence floor, "
                    f"or no spend in this window" if quiet else ""))
        cards += ("</div>"
                  + f"<details class='cgfold'><summary>{label}</summary>"
                  + "<div class='cg-grid'>"
                  + "".join(c[2] for c in rest))
    npills = ""
    if crlinks:
        npills = ("<span class='track'>" + "".join(
            f"<a class='rangepill{' active' if n == crn else ''}' "
            f"href='{crlinks.get(n, '#')}'>{n}</a>"
            for n in (10, 20, 30, 50, 100)) + "</span>")
    # Round 146 (Jefe: one date selection across the board): the creatives'
    # own window is the one date control too, named "Creatives" because it
    # sits under the page's own dates and counts apart from them. Its presets
    # and its range of your own change crwin, crs and cre on the page around
    # this section (date-control.js), where the pills' qp2 changed them.
    def _win_href(w):
        base_link = (crlinks or {}).get(crn) or ""
        return re.sub(r"crwin=\d+", f"crwin={w}", base_link) if base_link else "#"
    def _as_day(v):
        return v if isinstance(v, dt.date) else dt.date.fromisoformat(str(v))
    try:
        _ws_, _we_ = _as_day(cs), _as_day(ce)
    except (TypeError, ValueError):
        _ws_ = _we_ = None
    wpills = (_dc.render(
        active="custom" if custom else str(crwin), start=_ws_, end=_we_,
        presets=[(str(w), _dc.LABELS[str(w)]) for w in (7, 14, 30, 60, 90)],
        href=_win_href,
        custom={"action": "", "from": "crs", "to": "cre", "max": _cds['latest']},
        sub="completed days for the creatives, apart from the page's dates", scope="Creatives",
        qp=("crwin", "crs", "cre"))
        + (f"<em class='cr-err' role='alert'>{html.escape(cr_invalid)} Showing the {crwin} day preset.</em>"
           if cr_invalid else ""))

    # ---- compare panel: the picked ads side by side ----
    cmpbar = ""
    if cmpids:
        cols = ""
        for pr in picked_rows:
            cost_t = (money(pr['cost'], ",.2f", pr.get("cur")) if pr["cost"] is not None
                      else "&mdash;")
            cols += (
                f"<div class='cmp-col'>"
                f"<div class='cmp-head'>{pr['thumb']}"
                f"<div><div class='cg-name' title='{html.escape(pr['name'])}'>"
                f"{html.escape(pr['name'])}</div>"
                f"<span class='chip' style='color:{pr['sc']}'>{pr['st']}"
                f"</span></div></div>"
                f"<div class='cmp-stats'>"
                f"<span><b>{money(pr['spend'], ',.0f', pr.get('cur'))}</b><em>spend</em></span>"
                f"<span><b>{pr['results']:,.0f}</b>"
                f"<em>{html.escape((rlabel + ('' if rlabel.lower().endswith('s') else 's')).lower())}</em></span>"
                f"<span><b>{cost_t}</b><em>each</em></span>"
                f"<span><b>{pr['ctr']:.2f}%</b><em>Link CTR</em></span>"
                f"<span><b>{pr['hook']:.1f}%</b><em>hook</em></span>"
                f"<span><b>{pr['hold']:.1f}%</b><em>hold</em></span>"
                f"</div>{pr['zones']}</div>")
        missing = len(cmpids) - len(picked_rows)
        note = ""
        if missing > 0:
            note = (f"<p class='cgp-note'>{missing} picked ad(s) not in the "
                    f"current view &mdash; widen the count or clear a "
                    f"scope to see them.</p>")
        cols = cols or ("<p class='muted'>None of the picked ads are in "
                        "the current view.</p>")
        # The account-rhythm spine: the same five zones, account-wide,
        # uncontaminated days 8-30, rendered as a neutral reference strip
        # so every compared ad reads against the same yardstick the
        # ratios already use -- now visible, aligned, frame for frame.
        spine = ""
        r0 = rows[0] if rows else {}
        if f(r0.get("n_plays")) > 0:
            spine = _filmstrip(
                [f(r0.get("n_plays")), f(r0.get("n_p25")),
                 f(r0.get("n_p50")), f(r0.get("n_p75")),
                 f(r0.get("n_p95")), f(r0.get("n_p100"))],
                None, uid="acct", plain=True,
                heading="Account rhythm &middot; days 8&ndash;30")
        cmpbar = (
            f"<div class='cmpbar'><div class='cgp-h'>Comparing "
            f"{len(picked_rows)} ad(s) &middot; {win_label} window "
            f"<a class='cmp-pick on' href='#' "
            f"onclick=\"qp('crcmp',null);return false\">&#10005; clear</a>"
            f"</div>{spine}<div class='cmp-cols'>{cols}</div>{note}"
            f"<p class='cgp-note'>Every zone strip is already benchmarked "
            f"against this account's own rhythm, so two strips side by "
            f"side read ad vs ad AND each ad vs the account at once."
            f"</p></div>")

    csel = _scope_selects("g", scopes, sel, adset, action,
                          hidden,
                          f"<input type='hidden' name='crn' value='{crn}'>"
                          f"<input type='hidden' name='crwin' "
                          f"value='{crwin}'>")
    return (
        f"{_QP_JS}"
        "<div class='card'><div style='display:flex;align-items:center;"
        "flex-wrap:wrap;gap:10px'>"
        "<h3 style='margin:0'>Creatives &middot; evidence and next decisions</h3>"
        f"{npills}{wpills}{csel}</div>"
        f"<div class='ws-decisions' aria-label='Current view review summary'>"
        f"{_decision_tile('refresh signal', states.get('refresh signal', 0), 'refresh signals')}"
        f"{_decision_tile('not triggered', states.get('not triggered', 0), 'not triggered')}"
        f"{_decision_tile('evidence', need_n, 'need more evidence')}"
        f"{_evidence_breakdown(states, expired_n, unconfirmed_n)}"
        "</div>"
        f"<p class='foot'>Within the {len(rows)} ads returned for this view, not an account wide count. "
        f"Each card shows its report period, pull time and freshness. "
        + (f"Current completed reads dated {', '.join(sorted(read_dates))}"
           + (("; " + "; ".join(f"{n} on the previous account day's read ({why})" for why, n in sorted(stale_reads.items())))
              if stale_reads else "") + "."
           if read_dates else "No current completed seven day read is behind these states yet.")
        + "</p>"
        f"{cmpbar}"
        f"<div class='cg-grid'>{cards}</div>"
        + ("</details>" if "cgfold" in cards else "")
        + f"<p class='foot'>Click any creative for the why: the verdict "
        f"math, video hook/hold and drop zones when it ran video, and the "
        f"campaign's GA4 post-click read (last 30 days). Spend, results, Link CTR and zones "
        f"cover the selected <b>{win_label}</b> window. The fatigue chip is the primary signal "
        f"(seven day frequency over 2.5 and link CTR down more than 15% against the ad's own days 8 to 30, "
        f"from the latest completed seven day bundle in the account's timezone; each card shows its read date and, "
        f"when it is the previous day's, what the recorded run says about today's); delivery cost pressure is the secondary read "
        f"from daily rows. Unavailable, no delivery and low volume are states, not verdicts. "
        f"A refresh signal proposes a fresh variant of the same message; nothing here pauses an ad. "
        f"Pick <b>&#8644; compare</b> on up to "
        f"six ads to line them up. Thumbnails refresh with the daily "
        f"sync.</p>"
        + (f"<p class='foot'>These ads come from ad accounts that report in {html.escape(money.words)}: each "
           "card's money is in its own account's currency, and none is added across currencies.</p>"
           if money.mixed else "")
        + money.note() + "</div>")


def _placement_table(slug, token, start, end, ra, rlabel, goal, camp,
                     goal_ok, scopes: list | None = None, action: str = "",
                     hidden: str = "", sel: str = "", adset: str = "",
                     meta_cur: str = "", **_kw) -> str:
    """Spend and results by platform x position, drillable all ->
    campaign -> ad set. The pull is ad-set level and every metric is
    additive, so each roll-up equals the sum of its parts exactly."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    # Round 132: placements carry no currency of their own. The window's
    # currencies (the Meta tab's own read, remembered) decide: one currency
    # writes every amount in it (USD exactly as before) with the query as it
    # always was; two or more split every placement by its campaign's
    # currency (meta_campaigns), and each currency gets its own rows, shares
    # and total, never added to another.
    # Results follow the page's result event (the lens): the placement pull
    # publishes every action type per placement (meta_placements_actions),
    # so the results column here is the same act the tiles count and the
    # cost each column adds up to the campaign's cost per result. Without a
    # lens (no result event chosen anywhere) the pinned default applies and
    # the footer says so. Placements are never left out: a placement with
    # spend and none of the chosen act shows 0, not a blank.
    mixed_sql = f"""
    WITH cc AS (
      SELECT campaign_id, UPPER(ANY_VALUE(currency)) AS cur
      FROM `{p}.meta_campaigns`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
      GROUP BY campaign_id
    ),
    pl AS (
      SELECT publisher_platform, platform_position, IFNULL(cc.cur, '') AS cur,
        SUM(spend) AS spend, SUM(impressions) AS impressions,
        SUM(link_clicks) AS link_clicks,
        SUM(primary_conversions) AS default_results
      FROM `{p}.meta_placements` LEFT JOIN cc USING (campaign_id)
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
        AND (@camp = '' OR campaign_name = @camp)
        AND (@adset = '' OR adset_name = @adset OR adset_id = @adset)
      GROUP BY 1, 2, 3 HAVING spend > 0
    ),
    lens AS (
      SELECT publisher_platform, platform_position, IFNULL(cc.cur, '') AS cur, SUM(actions) AS lens_results
      FROM `{p}.meta_placements_actions` LEFT JOIN cc USING (campaign_id)
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
        AND @ra != '' AND action_type = @ra
        AND (@camp = '' OR campaign_name = @camp)
        AND (@adset = '' OR adset_name = @adset OR adset_id = @adset)
      GROUP BY 1, 2, 3
    ),
    cov AS (
      SELECT MIN(date) AS lo, MAX(date) AS hi, COUNT(*) AS n
      FROM `{p}.meta_placements_actions`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    ),
    spend_cov AS (
      SELECT MIN(date) AS lo, MAX(date) AS hi FROM `{p}.meta_placements`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    )
    SELECT pl.publisher_platform, pl.platform_position, pl.cur, pl.spend, pl.impressions,
      pl.link_clicks, pl.default_results,
      IF(@ra = '', pl.default_results, IFNULL(l.lens_results, 0)) AS results,
      (SELECT n FROM cov) AS act_rows, CAST((SELECT lo FROM cov) AS STRING) AS act_lo, CAST((SELECT hi FROM cov) AS STRING) AS act_hi,
      CAST((SELECT lo FROM spend_cov) AS STRING) AS sp_lo, CAST((SELECT hi FROM spend_cov) AS STRING) AS sp_hi
    FROM pl LEFT JOIN lens l USING (publisher_platform, platform_position, cur)
    ORDER BY pl.cur, pl.spend DESC
    """
    one_sql = f"""
    WITH pl AS (
      SELECT publisher_platform, platform_position,
        SUM(spend) AS spend, SUM(impressions) AS impressions,
        SUM(link_clicks) AS link_clicks,
        SUM(primary_conversions) AS default_results
      FROM `{p}.meta_placements`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
        AND (@camp = '' OR campaign_name = @camp)
        AND (@adset = '' OR adset_name = @adset OR adset_id = @adset)
      GROUP BY 1, 2 HAVING spend > 0
    ),
    lens AS (
      SELECT publisher_platform, platform_position, SUM(actions) AS lens_results
      FROM `{p}.meta_placements_actions`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
        AND @ra != '' AND action_type = @ra
        AND (@camp = '' OR campaign_name = @camp)
        AND (@adset = '' OR adset_name = @adset OR adset_id = @adset)
      GROUP BY 1, 2
    ),
    -- Coverage of the action publication in this window, any action type:
    -- a missing lens row is a recorded zero only when the publication
    -- landed for the day; before it lands, results are unavailable.
    cov AS (
      SELECT MIN(date) AS lo, MAX(date) AS hi, COUNT(*) AS n
      FROM `{p}.meta_placements_actions`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    ),
    spend_cov AS (
      SELECT MIN(date) AS lo, MAX(date) AS hi FROM `{p}.meta_placements`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    )
    SELECT pl.publisher_platform, pl.platform_position, pl.spend, pl.impressions,
      pl.link_clicks, pl.default_results,
      IF(@ra = '', pl.default_results, IFNULL(l.lens_results, 0)) AS results,
      (SELECT n FROM cov) AS act_rows, CAST((SELECT lo FROM cov) AS STRING) AS act_lo, CAST((SELECT hi FROM cov) AS STRING) AS act_hi,
      CAST((SELECT lo FROM spend_cov) AS STRING) AS sp_lo, CAST((SELECT hi FROM spend_cov) AS STRING) AS sp_hi
    FROM pl LEFT JOIN lens l USING (publisher_platform, platform_position)
    ORDER BY pl.spend DESC
    """
    params = [_p("slug", slug), _p("start", start, "DATE"),
              _p("end", end, "DATE"), _p("camp", camp or ""),
              _p("adset", adset or ""), _p("ra", ra or "")]

    # Round 962: the currency split and the one currency pull read at once
    # (before, the pull waited on the split). Almost every window holds one
    # currency, so the pull's answer is the one used; a failure in it is
    # raised exactly where it was raised before. Only a mixed window reads
    # the split pull afterwards, as it always did, and drops the first one.
    def _one():
        try:
            return True, _rows(one_sql, params, token)
        except Exception as exc:  # noqa: BLE001 - raised below when this pull is the one used
            return False, exc
    _split, (_one_ok, _one_got) = together(
        lambda: meta_currency_split(slug, token, start, end, camp or ""), _one)
    money = meta_split_money(_split, meta_cur)
    if money.mixed:
        rows = _rows(mixed_sql, params, token)
    elif _one_ok:
        rows = _one_got
    else:
        raise _one_got
    if not rows:
        return ""
    if money.held:  # round 133: shares of spend that could add two currencies are not drawn
        return money.hold_card("Placements for these dates")
    # Lens results are usable only when the action publication landed in
    # the window; otherwise every result cell reads unavailable (never 0).
    _f0 = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731
    act_rows = _f0(rows[0].get("act_rows"))
    lens_ok = (not ra) or act_rows > 0
    act_hi, sp_hi = str(rows[0].get("act_hi") or ""), str(rows[0].get("sp_hi") or "")
    partial_cov = bool(ra and lens_ok and act_hi and sp_hi and act_hi < sp_hi)
    f = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731

    def _group(grows, cur=None, label="All placements"):
        """One currency's rows, their shares and their total (every row
        when the window holds one currency)."""
        shown, rest = grows[:14], grows[14:]
        hi = max(f(r["spend"]) for r in grows)
        tot_spend = sum(f(r["spend"]) for r in grows)
        tot_res = sum(f(r["results"]) for r in grows) if lens_ok else None
        body = ""

        def _row(r, cls=""):
            spend, res = f(r["spend"]), f(r["results"])
            cost = spend / res if (res and lens_ok) else None
            ctr = (f(r["link_clicks"]) / f(r["impressions"]) * 100
                   if f(r["impressions"]) else 0)
            plat = html.escape(str(r.get("publisher_platform") or ""))
            pos = html.escape(str(r.get("platform_position") or "")
                              .replace("_", " "))
            share = f"{spend / tot_spend * 100:.0f}%" if tot_spend else "&mdash;"
            rshare = (f"{res / tot_res * 100:.0f}%" if (lens_ok and tot_res) else "&mdash;")
            return (
                f"<tr{(' class=' + chr(39) + cls + chr(39)) if cls else ''}><td class='p-label'><b>{plat}</b> &middot; {pos}</td>"
                f"<td class='p-num'{_heat(spend, hi)}>{money(spend, ',.0f', cur)}</td>"
                f"<td class='p-num'>{share}</td>"
                f"<td class='p-num'>{_num(f(r['impressions']))}</td>"
                f"<td class='p-num'>{f(r['link_clicks']):,.0f}</td>"
                f"<td class='p-num'>{ctr:.2f}%</td>"
                f"<td class='p-num'>{(f'{res:,.0f}' if lens_ok else 'unavailable')}</td>"
                f"<td class='p-num'>{rshare}</td>"
                f"<td class='p-num'>{money(cost, '.2f', cur) if cost else '&mdash;'}</td></tr>")
        for r in shown:
            body += _row(r)
        if rest:
            # The remainder, so the total row is the whole mix, never the top 14.
            body += _row({"publisher_platform": f"{len(rest)} more placement{'s' if len(rest) != 1 else ''}", "platform_position": "",
                          "spend": sum(f(r["spend"]) for r in rest), "impressions": sum(f(r["impressions"]) for r in rest),
                          "link_clicks": sum(f(r["link_clicks"]) for r in rest), "results": sum(f(r["results"]) for r in rest)})
        # Blended cost per result is total spend over total results, never a sum
        # or an average of the rows' own costs.
        blended = (tot_spend / tot_res) if (lens_ok and tot_res) else None
        body += (f"<tr class='pl-total'><td class='p-label'>{label} ({len(grows)})</td>"
                 f"<td class='p-num'>{money(tot_spend, ',.0f', cur)}</td><td class='p-num'>100%</td>"
                 f"<td class='p-num'>{_num(sum(f(r['impressions']) for r in grows))}</td>"
                 f"<td class='p-num'>{sum(f(r['link_clicks']) for r in grows):,.0f}</td><td class='p-num'></td>"
                 f"<td class='p-num'>{(f'{tot_res:,.0f}' if lens_ok else 'unavailable')}</td><td class='p-num'>{'100%' if (lens_ok and tot_res) else '&mdash;'}</td>"
                 f"<td class='p-num'>{money(blended, '.2f', cur) if blended else '&mdash;'}</td></tr>")
        return body

    if money.mixed:
        by_cur: dict = {}
        for r in rows:
            by_cur.setdefault(_norm_cur(r.get("cur")), []).append(r)
        body = ""
        for code in sorted(by_cur, key=lambda c: (c == "", c)):
            body += _group(by_cur[code], code or None,
                           f"All placements in {code}" if code else "All placements, currency not recorded")
        body += ("<tr><td class='p-label muted' colspan='9'>These ad accounts report in "
                 f"{html.escape(money.words)}: each currency has its own rows, shares and total, and none is "
                 "added to another.</td></tr>")
    else:
        body = _group(rows)
    scope_note = ""
    if camp:
        scope_note = f" Scoped to campaign &ldquo;{html.escape(camp)}&rdquo;"
        if adset:
            scope_note += f", ad set &ldquo;{html.escape(adset)}&rdquo;"
        scope_note += "."
    psel = _scope_selects("p", scopes, sel, adset, action, hidden)
    return (
        "<div class='card'><div style='display:flex;align-items:center;"
        "flex-wrap:wrap;gap:10px'>"
        f"<h3 style='margin:0'>Placements</h3>{psel}</div>"
        "<div style='overflow-x:auto'><table class='pages'><thead><tr>"
        "<th>Platform &middot; position</th><th class='p-num'>Spend</th><th class='p-num'>Spend share</th>"
        "<th class='p-num'>Impressions</th><th class='p-num'>Link clicks</th>"
        "<th class='p-num'>Link CTR</th>"
        f"<th class='p-num'>{html.escape(rlabel or 'Results')}</th><th class='p-num'>Result share</th><th class='p-num'>Cost each</th>"
        "</tr></thead><tbody>" + body + "</tbody></table></div>"
        + ((f"<p class='foot'>Results are <b>{html.escape(rlabel or 'results')}</b>, the same result event as the tiles on this "
            f"page, counted per placement from Meta's own action breakdown for the same dates and scope. The total row's cost each is the "
            f"blended cost per result: all spend over all results of that event, never the rows' costs added or averaged. A placement with spend "
            f"and none of them shows 0 and no finite cost; its spend still counts in the blend. Attribution settings and reporting coverage can "
            f"still make this differ from the campaign tiles; a difference is a question to open, not a number to force."
            + (f" The action breakdown covers through {html.escape(act_hi)} while spend covers through {html.escape(sp_hi)}; results after that are not in yet." if partial_cov else "")
            if lens_ok else
            f"<p class='foot'>Results for <b>{html.escape(rlabel or 'results')}</b> by placement are unavailable: the action breakdown by placement "
            f"has not landed for these dates (it publishes with the daily pull). Spend, impressions and clicks are complete; nothing here is zero by assumption.")
           if ra else
           "<p class='foot'>Results use the client's pinned default result event because no result event is "
           "chosen on this page; pick one in the lens above or pin a default in Settings.")
        + f" Placement history is collected 30 days back.{scope_note}</p>" + money.note() + "</div>")


_GENDER_WORDS = {"female": "Women", "male": "Men", "unknown": "Unknown"}
_DEVICE_WORDS = {"iphone": "iPhone", "ipad": "iPad", "android_smartphone": "Android phone",
                 "android_tablet": "Android tablet", "desktop": "Desktop", "ipod": "iPod",
                 "other": "Other", "unknown": "Unknown"}


def _breakdown_cards(slug, token, start, end, ra, rlabel, camp, adset: str = "",
                     meta_cur: str = "", ra_is_default: bool = False, **_kw) -> str:
    """Round 340 (Meta 3): spend, clicks and results by age, by gender and
    by device, under the placements, for the same dates and scope. One
    warehouse read (meta_age_gender and meta_devices, round 339). Without a
    result event chosen, or with the client's own default event
    (ra_is_default), results are the default event and the read is exactly
    the round 340 one. Round 347: with another event chosen (the lens) the
    same single read also sums that event from meta_age_gender_actions and
    meta_devices_actions (round 346), with the coverage of those tables in
    the window, so a slice with spend and no rows of the event is a recorded
    0 only when the action publication landed; before it lands the results
    read unavailable. Never raises: before the tables' first nightly pull it
    says they are not in yet, and any other failed read says it could not be
    read."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    sql = f"""
    SELECT 'age' AS kind, age AS slice, SUM(spend) AS spend, SUM(impressions) AS impressions,
      SUM(link_clicks) AS link_clicks, SUM(primary_conversions) AS results
    FROM `{p}.meta_age_gender`
    WHERE client_slug=@slug AND date BETWEEN @start AND @end
      AND (@camp = '' OR campaign_name = @camp)
      AND (@adset = '' OR adset_name = @adset OR adset_id = @adset)
    GROUP BY 2 HAVING SUM(spend) > 0
    UNION ALL
    SELECT 'gender', gender, SUM(spend), SUM(impressions), SUM(link_clicks), SUM(primary_conversions)
    FROM `{p}.meta_age_gender`
    WHERE client_slug=@slug AND date BETWEEN @start AND @end
      AND (@camp = '' OR campaign_name = @camp)
      AND (@adset = '' OR adset_name = @adset OR adset_id = @adset)
    GROUP BY 2 HAVING SUM(spend) > 0
    UNION ALL
    SELECT 'device', impression_device, SUM(spend), SUM(impressions), SUM(link_clicks), SUM(primary_conversions)
    FROM `{p}.meta_devices`
    WHERE client_slug=@slug AND date BETWEEN @start AND @end
      AND (@camp = '' OR campaign_name = @camp)
      AND (@adset = '' OR adset_name = @adset OR adset_id = @adset)
    GROUP BY 2 HAVING SUM(spend) > 0
    """
    lens = bool(ra) and not ra_is_default
    params = [_p("slug", slug), _p("start", start, "DATE"), _p("end", end, "DATE"),
              _p("camp", camp or ""), _p("adset", adset or "")]
    wait = ("<div class='card bd-wait'><h3 style='margin:0'>Age, gender and devices</h3>"
            "<p class='muted'>These splits come from the nightly pull and are not in yet for these dates.</p></div>")

    def _missing(e):
        return "not found" in str(e).lower() and "table" in str(e).lower()
    try:
        if lens:
            try:
                rows = _rows(_breakdown_lens_sql(p, sql), params + [_p("ra", ra)], token)
            except Exception as e:  # noqa: BLE001 - the action tables land after their first pull
                if not (_missing(e) and "_actions" in str(e)):
                    raise
                # The action tables are not there yet: the plain read, with
                # results for the chosen event unavailable (no coverage).
                rows = _rows(sql, params, token)
        else:
            rows = _rows(sql, params, token)
    except Exception as e:  # noqa: BLE001 - the tables exist after their first pull
        if _missing(e):
            return wait
        return ("<div class='card bd-fail' role='status'><h3 style='margin:0'>Age, gender and devices</h3>"
                "<p class='muted'>These splits could not be read just now; reload the section to try again. "
                "Nothing here is shown as zero.</p></div>")
    if not rows:
        return wait
    try:
        return _breakdown_body(rows, slug, token, start, end, ra, rlabel, camp, meta_cur, ra_is_default) or wait
    except Exception:  # noqa: BLE001 - never costs the placements' frame
        return ("<div class='card bd-fail' role='status'><h3 style='margin:0'>Age, gender and devices</h3>"
                "<p class='muted'>These splits could not be shown just now; reload the section to try again.</p></div>")


def _breakdown_lens_sql(p: str, base: str) -> str:
    """Round 347: the round 340 read as a CTE, joined to the chosen event's
    count per slice (action_type = @ra, same dates and scope) and to the
    coverage of each action table in the window (any action type), plus the
    spend tables' own dates so a short publication is named. One query."""
    scope = ("client_slug=@slug AND date BETWEEN @start AND @end\n"
             "        AND (@camp = '' OR campaign_name = @camp)\n"
             "        AND (@adset = '' OR adset_name = @adset OR adset_id = @adset)")
    win = "client_slug=@slug AND date BETWEEN @start AND @end"
    return f"""
    WITH base AS ({base}),
    lens AS (
      SELECT 'age' AS kind, age AS slice, SUM(actions) AS lens_results
      FROM `{p}.meta_age_gender_actions`
      WHERE {scope}
        AND @ra != '' AND action_type = @ra
      GROUP BY 2
      UNION ALL
      SELECT 'gender', gender, SUM(actions)
      FROM `{p}.meta_age_gender_actions`
      WHERE {scope}
        AND @ra != '' AND action_type = @ra
      GROUP BY 2
      UNION ALL
      SELECT 'device', impression_device, SUM(actions)
      FROM `{p}.meta_devices_actions`
      WHERE {scope}
        AND @ra != '' AND action_type = @ra
      GROUP BY 2
    ),
    cov AS (
      SELECT 'ag' AS t, COUNT(*) AS n, CAST(MIN(date) AS STRING) AS lo, CAST(MAX(date) AS STRING) AS hi
      FROM `{p}.meta_age_gender_actions` WHERE {win}
      UNION ALL
      SELECT 'dv', COUNT(*), CAST(MIN(date) AS STRING), CAST(MAX(date) AS STRING)
      FROM `{p}.meta_devices_actions` WHERE {win}
      UNION ALL
      SELECT 'sag', COUNT(*), CAST(MIN(date) AS STRING), CAST(MAX(date) AS STRING)
      FROM `{p}.meta_age_gender` WHERE {win}
      UNION ALL
      SELECT 'sdv', COUNT(*), CAST(MIN(date) AS STRING), CAST(MAX(date) AS STRING)
      FROM `{p}.meta_devices` WHERE {win}
    ),
    -- Review R347-3: coverage as one pivoted row joined to every slice, so
    -- the read needs no correlated subquery.
    covp AS (
      SELECT
        MAX(IF(t = 'ag', n, NULL)) AS ag_n, MAX(IF(t = 'ag', lo, NULL)) AS ag_lo, MAX(IF(t = 'ag', hi, NULL)) AS ag_hi,
        MAX(IF(t = 'dv', n, NULL)) AS dv_n, MAX(IF(t = 'dv', lo, NULL)) AS dv_lo, MAX(IF(t = 'dv', hi, NULL)) AS dv_hi,
        MAX(IF(t = 'sag', lo, NULL)) AS sag_lo, MAX(IF(t = 'sag', hi, NULL)) AS sag_hi,
        MAX(IF(t = 'sdv', lo, NULL)) AS sdv_lo, MAX(IF(t = 'sdv', hi, NULL)) AS sdv_hi
      FROM cov
    )
    SELECT b.kind, b.slice, b.spend, b.impressions, b.link_clicks, b.results,
      IFNULL(l.lens_results, 0) AS lens_results,
      IF(b.kind = 'device', c.dv_n, c.ag_n) AS act_rows,
      IF(b.kind = 'device', c.dv_lo, c.ag_lo) AS act_lo,
      IF(b.kind = 'device', c.dv_hi, c.ag_hi) AS act_hi,
      IF(b.kind = 'device', c.sdv_lo, c.sag_lo) AS sp_lo,
      IF(b.kind = 'device', c.sdv_hi, c.sag_hi) AS sp_hi
    FROM base b LEFT JOIN lens l USING (kind, slice) CROSS JOIN covp c
    """


def _breakdown_body(rows, slug, token, start, end, ra, rlabel, camp, meta_cur, ra_is_default) -> str:
    money = meta_split_money(meta_currency_split(slug, token, start, end, camp or ""), meta_cur)
    if money.held:
        return money.hold_card("Age, gender and devices for these dates")
    if money.mixed:
        # Splits carry no currency of their own; across currencies no
        # amount here could be added honestly. One campaign is one currency.
        return ("<div class='card warn cur-held-card bd-mixed' role='status'><b>Age, gender and devices</b>"
                f"<p>These ad accounts report in {html.escape(money.words)}. These splits carry no currency, so they "
                "are not shown across currencies; choose one campaign above to see them.</p></div>")
    f = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731
    lens = bool(ra) and not ra_is_default
    # Round 347: with a lens, each split's results are the chosen event's
    # count when its action table landed in the window (act_rows > 0), else
    # unavailable. Age and gender share one action table, device the other.
    cover = {}
    for k in ("age", "gender", "device"):
        kr = [r for r in rows if r.get("kind") == k]
        r0 = kr[0] if kr else {}
        ok = bool(lens and f(r0.get("act_rows")) > 0)
        a_lo, a_hi = str(r0.get("act_lo") or ""), str(r0.get("act_hi") or "")
        s_lo, s_hi = str(r0.get("sp_lo") or ""), str(r0.get("sp_hi") or "")
        part = bool(ok and ((a_lo and s_lo and a_lo > s_lo) or (a_hi and s_hi and a_hi < s_hi)))
        cover[k] = (ok, part, a_lo, a_hi, s_lo, s_hi)

    def _table(kind, title, first, words):
        grows = sorted((r for r in rows if r.get("kind") == kind), key=lambda r: -f(r["spend"]))
        if kind == "age":
            grows = sorted(grows, key=lambda r: (str(r.get("slice")) == "unknown", str(r.get("slice"))))
        if not grows:
            return ""
        ok = cover[kind][0]
        unav = lens and not ok
        rkey = "lens_results" if ok else "results"
        tot_spend = sum(f(r["spend"]) for r in grows)
        tot_res = sum(f(r.get(rkey)) for r in grows)
        hi = max(f(r["spend"]) for r in grows)

        def _row(label, spend, imp, clicks, res, cls=""):
            ctr = clicks / imp * 100 if imp else 0
            cost = spend / res if (res and not unav) else None
            share = f"{spend / tot_spend * 100:.0f}%" if tot_spend else "none"
            return (f"<tr{(' class=' + chr(39) + cls + chr(39)) if cls else ''}><td class='p-label'>{label}</td>"
                    f"<td class='p-num'{'' if cls else _heat(spend, hi)}>{money(spend, ',.0f')}</td>"
                    f"<td class='p-num'>{share}</td><td class='p-num'>{_num(imp)}</td>"
                    f"<td class='p-num'>{clicks:,.0f}</td><td class='p-num'>{ctr:.2f}%</td>"
                    f"<td class='p-num'>{'unavailable' if unav else f'{res:,.0f}'}</td>"
                    f"<td class='p-num'>{money(cost, '.2f') if cost else 'none'}</td></tr>")
        body = "".join(_row(html.escape(words.get(str(r.get("slice") or "unknown"),
                                                  str(r.get("slice") or "unknown").replace("_", " "))),
                            f(r["spend"]), f(r["impressions"]), f(r["link_clicks"]), f(r.get(rkey)))
                       for r in grows)
        body += _row("All", tot_spend, sum(f(r["impressions"]) for r in grows),
                     sum(f(r["link_clicks"]) for r in grows), tot_res, "pl-total")
        return (f"<div style='overflow-x:auto'><table class='pages bd-{kind}'><caption class='bd-cap' style='caption-side:top;text-align:left;font-weight:600;padding:14px 0 6px'>{title}</caption>"
                f"<thead><tr><th>{first}</th><th class='p-num'>Spend</th><th class='p-num'>Spend share</th>"
                "<th class='p-num'>Impressions</th><th class='p-num'>Link clicks</th><th class='p-num'>Link CTR</th>"
                "<th class='p-num'>Results</th><th class='p-num'>Cost each</th></tr></thead>"
                f"<tbody>{body}</tbody></table></div>")

    tables = (_table("age", "By age", "Age", {"unknown": "Unknown"})
              + _table("gender", "By gender", "Gender", _GENDER_WORDS)
              + _table("device", "By device", "Device", _DEVICE_WORDS))
    if not tables:
        return ""
    totals = {k: sum(f(r["spend"]) for r in rows if r.get("kind") == k) for k in ("age", "device")}
    differ = bool(totals["age"] and totals["device"]
                  and abs(totals["age"] - totals["device"]) > 0.01 * max(totals.values()))
    split_note = (f"Meta returns each split on its own, and here they differ: {money(totals['age'], ',.0f')} by age and "
                  f"gender against {money(totals['device'], ',.0f')} by device, because Meta leaves some delivery out of a "
                  "split. " if differ else "")
    results_note = (_breakdown_lens_note(rows, rlabel, cover) if lens else
                    "Results are the client's default result event.")
    return ("<div class='card bd-card'><h3 style='margin:0'>Age, gender and devices</h3>" + tables
            + "<p class='foot'>Meta moves delivery toward the slices where results come cheapest as a campaign runs, so "
            "a slice's cost each is not a target to bid or cut by: turning off a costly slice usually raises the cost of "
            "the rest. The All row's cost each is all spend over all results. " + split_note
            + results_note + " Collected 30 days back.</p>" + money.note() + "</div>")


def _breakdown_lens_note(rows, rlabel, cover) -> str:
    """Round 347: the footnote with a result event chosen. It names the
    event, says results are that event's count, and says plainly which
    splits are not in yet and where a publication covers fewer days."""
    ev = f"<b>{html.escape(rlabel or 'the chosen result event')}</b>"
    kinds = {r.get("kind") for r in rows}
    groups = (("age and gender", ("age", "gender")), ("device", ("device",)))
    have = [(name, cover[ks[0]]) for name, ks in groups if any(k in kinds for k in ks)]
    ok = [name for name, c in have if c[0]]
    out = []
    if ok:
        out.append(f"Results are {ev}, the result event chosen on this page: each slice counts that event from Meta's "
                   f"own action breakdown by {' and by '.join(ok)} for the same dates and scope, and cost each is spend "
                   "over that count. A slice with spend and none of that event shows 0 and no cost each"
                   # Review R347-2: with a short publication a 0 may only mean not in yet.
                   + ("; where the dates below are short, a 0 can mean that count is not in yet."
                      if any(c[0] and c[1] for _n, c in have) else "."))
    missing = [name for name, c in have if not c[0]]
    if missing:
        out.append(f"Results for {ev} by {' and by '.join(missing)} are unavailable for these dates: they arrive with "
                   "the nightly pull and have not landed yet. Spend, impressions and clicks are complete; nothing here "
                   "is zero by assumption.")
    for name, c in have:
        _ok, part, a_lo, a_hi, s_lo, s_hi = c
        if part:
            out.append(f"The action breakdown by {name} covers {html.escape(a_lo)} to {html.escape(a_hi)} while spend "
                       f"covers {html.escape(s_lo)} to {html.escape(s_hi)}; results outside those days are not in yet.")
    return " ".join(out)


# Round 342 (Meta 3): the Pixel and events page, from meta_pixels and
# meta_pixel_events (round 341). Meta keeps seven days of pixel counts, so
# the page always shows the last seven days the collector stored.
PIXEL_DAYS_SHOWN = 7
_PIXEL_SQL = """
SELECT 'px' AS k, pixel_id, pixel_name, last_fired_time, is_unavailable, stats_access, read_at,
  CAST(NULL AS STRING) AS event, CAST(NULL AS STRING) AS source, CAST(NULL AS FLOAT64) AS n,
  CAST(NULL AS DATE) AS last_day, CAST(NULL AS STRING) AS dates
FROM `{p}.meta_pixels` WHERE client_slug=@slug
UNION ALL
SELECT 'ev', pixel_id, NULL, NULL, NULL, NULL, NULL, event, source, SUM(count), MAX(date),
  STRING_AGG(DISTINCT CAST(date AS STRING), ',')
FROM `{p}.meta_pixel_events`
WHERE client_slug=@slug AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL {d} DAY) AND count > 0
GROUP BY pixel_id, event, source
"""


def fetch_meta_pixels(slug: str, token: str) -> list[dict]:
    """Round 342: one warehouse read for the pixels and their last seven
    days of events by source. Raises as _rows does; the frame says so."""
    return _rows(_PIXEL_SQL.format(p=f"{GCP_PROJECT}.{BQ_DATASET}", d=PIXEL_DAYS_SHOWN - 1),
                 [_p("slug", slug)], token)


def _pixel_when(ts: str, now: dt.datetime):
    """(words, hours ago) for Meta's last fired time, or ("never", None)."""
    t = str(ts or "").strip()
    if not t:
        return "never", None
    try:
        # Meta writes an offset ("+0000"); any offset is turned into UTC.
        when = dt.datetime.strptime(t, "%Y-%m-%dT%H:%M:%S%z").astimezone(dt.timezone.utc).replace(tzinfo=None)
    except ValueError:
        try:
            when = dt.datetime.strptime(t[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return "unknown", None
    hours = max(0.0, (now - when).total_seconds() / 3600)
    if hours < 1:
        return "within the hour", hours
    if hours < 48:
        return f"{int(hours)} hour{'s' if int(hours) != 1 else ''} ago", hours
    return f"{int(hours // 24)} days ago", hours


def meta_pixel_card(rows: list, now: dt.datetime | None = None) -> str:
    """Round 342 (Meta 3): one card per pixel: its state, when it last fired,
    and its events over the last seven days, as the browser pixel and the
    Conversions API server sent them. Counts are what Meta received, before
    it removes duplicates between the two. Nothing is inferred: a pixel whose
    counts this sign in may not read says so, and no row is ever a zero that
    was not read."""
    now = now or dt.datetime.utcnow()
    esc = html.escape
    pixels = [r for r in rows if r.get("k") == "px"]
    events = [r for r in rows if r.get("k") == "ev"]
    if not pixels:
        return ("<div class='card px-none'><h2>Pixel and events</h2><p class='muted'>No pixel was found on this ad "
                "account in the last pull. If the client tracks with a pixel or the Conversions API, it is on another "
                "ad account or business, or this sign in cannot see it.</p></div>")
    f = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731
    out = []
    order = sorted(pixels, key=lambda r: (str(r.get("stats_access")) != "ok",
                                          -sum(f(e.get("n")) for e in events if e.get("pixel_id") == r.get("pixel_id")),
                                          str(r.get("pixel_name") or "")))
    for px in order:
        pid = str(px.get("pixel_id") or "")
        when, hours = _pixel_when(px.get("last_fired_time"), now)
        mine = [e for e in events if str(e.get("pixel_id") or "") == pid]
        if str(px.get("is_unavailable")) == "yes":
            state, cls = "Unavailable", "neg"
        elif str(px.get("stats_access")) != "ok":
            state, cls = "Counts not readable", "warn"
        elif hours is None or hours > 24 * PIXEL_DAYS_SHOWN:
            state, cls = "Silent", "neg"
        elif hours > 24:
            state, cls = "Quiet", "warn"
        else:
            state, cls = "Firing", "ok"
        by = {}
        for e in mine:
            row = by.setdefault(str(e.get("event") or "(no name)"), {"browser": 0.0, "server": 0.0, "last": "",
                                                                      "days": set()})
            src = "server" if str(e.get("source")) == "server" else "browser"
            row[src] += f(e.get("n"))
            row["last"] = max(row["last"], str(e.get("last_day") or "")[:10])
            # Review R342-2: a day seen from either source is a day seen.
            row["days"] |= {d for d in str(e.get("dates") or "").split(",") if d}
        body = ""
        for name, v in sorted(by.items(), key=lambda kv: -(kv[1]["browser"] + kv[1]["server"])):
            if v["browser"] and v["server"]:
                how = "Browser and server"
            elif v["server"]:
                how = "Server only"
            else:
                how = "Browser only"
            body += (f"<tr><td class='p-label'>{esc(name)}</td><td class='p-num'>{v['browser']:,.0f}</td>"
                     f"<td class='p-num'>{v['server']:,.0f}</td><td>{how}</td>"
                     f"<td class='p-num'>{min(len(v['days']), PIXEL_DAYS_SHOWN)} of {PIXEL_DAYS_SHOWN}</td>"
                     f"<td>{esc(v['last'])}</td></tr>")
        if str(px.get("stats_access")) != "ok":
            table = ("<p class='muted'>This sign in can list the pixel but may not read its counts; it is usually "
                     "owned by another business. Give the ad account's business access to the pixel to see them.</p>")
        elif not body:
            table = ("<p class='muted'>No event reached Meta from this pixel in the last seven days, from the browser "
                     "or the server.</p>")
        else:
            table = ("<div style='overflow-x:auto'><table class='pages px-events'><thead><tr><th>Event</th>"
                     "<th class='p-num'>Browser</th><th class='p-num'>Server</th><th>Sent from</th>"
                     "<th class='p-num'>Days seen</th><th>Last day</th></tr></thead>"
                     f"<tbody>{body}</tbody></table></div>")
        out.append(f"<div class='card px-card' data-pixel='{esc(pid, quote=True)}'>"
                   f"<div style='display:flex;flex-wrap:wrap;gap:8px;align-items:baseline;justify-content:space-between'>"
                   f"<h3 style='margin:0'>{esc(str(px.get('pixel_name') or 'Unnamed pixel'))}</h3>"
                   f"<span class='chip {cls} px-state'>{state}</span></div>"
                   f"<p class='muted' style='margin:4px 0 8px'>Pixel {esc(pid)} &middot; "
                   + ("never fired" if when == "never" else "last fired time unknown" if when == "unknown"
                      else f"last fired {esc(when)}") + "</p>"
                   + table + "</div>")
    read_at = max((str(p.get("read_at") or "") for p in pixels), default="")
    # Review R342-1: when any pixel could not be read, the collector keeps
    # the earlier days rather than publish a part, so the counts may be behind.
    stale = ("<p class='muted px-stale' role='status'>The last pull could not read every pixel's counts, so it "
             "kept the counts it had; they may be behind.</p>"
             if any(str(p.get("stats_access")) != "ok" for p in pixels) else "")
    note = stale + ("<p class='foot px-foot'>Counts are the events Meta received over the last seven days, by where they "
            "came from: the browser pixel or the Conversions API server. They are counted before Meta removes "
            "duplicates, so an event sent from both usually shows in both columns. Days are UTC days. "
            "Event match quality is not read yet."
            + (f" Last pulled {esc(read_at[:16])} UTC." if read_at else "") + "</p>")
    return "<div class='px-wrap'>" + "".join(out) + note + "</div>"


def _dual_lens(slug, token, start, end, ra, rlabel, goal, camp,
               goal_ok, meta_cur: str = "", **_kw) -> str:
    """Promise vs delivery. Meta sells the click; GA4 says who arrived and
    what they did. Every campaign gets two bars on ONE scale -- how it
    performs against the account's own feed average, and against the site's
    own engagement baseline -- so a campaign that wins the auction and loses
    the landing page is a shape, not a number hunt. Joined at campaign level
    via utm_campaign, the tagging clients already have."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    sql = f"""
    WITH site AS (
      SELECT SAFE_DIVIDE(SUM(engagedSessions), SUM(sessions)) AS er,
        SAFE_DIVIDE(SUM(averageSessionDuration * sessions), SUM(sessions)) AS dur
      FROM `{p}.ga4_landing_pages`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    ),
    acct AS (
      SELECT SAFE_DIVIDE(SUM(link_clicks), SUM(impressions)) AS ctr
      FROM `{p}.meta_campaigns`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
    ),
    m AS (
      SELECT campaign_name, SUM(spend) AS spend,
        SUM(impressions) AS impressions, SUM(link_clicks) AS link_clicks,
        SAFE_DIVIDE(SUM(link_clicks), SUM(impressions)) AS ctr
      FROM `{p}.meta_campaigns`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
        AND (@camp = '' OR campaign_name = @camp)
      GROUP BY 1 HAVING spend > 0
    ),
    g AS (
      SELECT sessionCampaignName AS campaign_name,
        SUM(sessions) AS sessions, SUM(engagedSessions) AS engaged,
        SAFE_DIVIDE(SUM(engagedSessions), SUM(sessions)) AS er,
        SAFE_DIVIDE(SUM(averageSessionDuration * sessions), SUM(sessions)) AS dur,
        SUM(keyEvents) AS key_events
      FROM `{p}.ga4_landing_pages`
      WHERE client_slug=@slug AND date BETWEEN @start AND @end
        -- Only sessions Meta could have sent: a campaign name reused on
        -- another platform, or an organic post with the same utm_campaign,
        -- must not be read as this ad's arrivals.
        AND REGEXP_CONTAINS(LOWER(IFNULL(sessionSourceMedium, '')),
                            r'(facebook|instagram|meta|fb|ig)')
      GROUP BY 1
    )
    SELECT m.*, g.sessions, g.er, g.dur, g.key_events,
      (SELECT er FROM site) AS site_er, (SELECT dur FROM site) AS site_dur,
      (SELECT ctr FROM acct) AS acct_ctr
    FROM m JOIN g USING (campaign_name)
    ORDER BY m.spend DESC LIMIT @lim
    """
    # On the Meta home this is a COMPACT strip: the campaigns that spent
    # the most, not a page-long list of every campaign. Scope to one
    # campaign and it becomes that campaign's read.
    lim = 12 if camp else 4
    rows = _rows(sql, [_p("slug", slug), _p("start", start, "DATE"),
                       _p("end", end, "DATE"), _p("camp", camp or ""),
                       _p("lim", lim, "INT64")], token)
    if not rows:
        return ""
    f = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731
    # Round 132: each campaign's spend in its ad account's currency (the
    # window's per campaign currencies, the Meta tab's own remembered read).
    _split = meta_currency_split(slug, token, start, end, camp or "")
    money = meta_split_money(_split, meta_cur)
    _by_camp = (_split or {}).get("by_camp") or {}

    def _spend_of(r) -> str:
        if not money.mixed:
            return money(f(r["spend"]), ",.0f")
        own = _by_camp.get(str(r.get("campaign_name") or "")) or {}
        if len(own) == 1:
            return money(f(r["spend"]), ",.0f", next(iter(own)))
        if own:
            return " &middot; ".join(_code_money(v, c) for c, v in sorted(own.items()))
        return money(f(r["spend"]), ",.0f")
    site_er = f(rows[0].get("site_er"))
    site_dur = f(rows[0].get("site_dur"))
    acct_ctr = f(rows[0].get("acct_ctr"))

    def bar(x, color):
        """One ratio bar on a fixed 0-2x scale with the baseline at the
        midpoint, so every campaign is read against the same yardstick."""
        pct = max(min(x, 2.0), 0.0) / 2.0 * 100
        return (f"<div class='dl-track'><div class='dl-fill' "
                f"style='width:{pct:.1f}%;background:{color}'></div>"
                f"<i class='dl-tick'></i></div>")

    body = ""
    for r in rows:
        name = r["campaign_name"]
        ctr, er, dur = f(r["ctr"]), f(r["er"]), f(r["dur"])
        clicks, sess = f(r["link_clicks"]), f(r["sessions"])
        ctr_x = (ctr / acct_ctr) if acct_ctr else 0
        er_x = (er / site_er) if site_er else 0
        dur_x = (dur / site_dur) if site_dur else 0
        arrival = (sess / clicks * 100) if clicks else 0
        leak = (ctr_x >= 1.25 and ((site_er and er_x < 0.5)
                                   or (site_dur and dur_x < 0.5)))
        if leak:
            chip, cc = "high click, low engagement", "var(--neg)"
            read = ("wins the feed, and the visitors it sends engage far less than "
                    "the site's own baseline &mdash; the shape of a promise the page "
                    "does not keep, worth checking; the numbers say what, not why")
        elif ctr_x >= 1.0 and er_x >= 0.9:
            chip, cc = "holds up", "var(--pos)"
            read = "beats the feed average and the visitors stay engaged"
        elif ctr_x < 0.8:
            chip, cc = "weak feed", "var(--warn)"
            read = "under-performs the account's own click rate before the click"
        else:
            chip, cc = "mixed", "var(--muted)"
            read = "feed and site performance are both near their baselines"
        acol = ("var(--pos)" if arrival >= 60 else
                "var(--warn)" if arrival >= 35 else "var(--neg)")
        body += (
            f"<div class='dl-row'>"
            f"<div class='dl-head'>"
            f"<b title='{html.escape(name)}'>{html.escape(name)[:52]}</b>"
            f"<span class='chip' style='color:{cc}'>{chip}</span>"
            f"<em>{_spend_of(r)} spend</em></div>"
            f"<div class='dl-bars'>"
            f"<div class='dl-bar'><span class='dl-l'>before the click"
            f"<b>{ctr_x:.2f}&times;</b> account CTR</span>"
            f"{bar(ctr_x, 'var(--accent)')}"
            f"<span class='dl-v'>{ctr*100:.2f}% link CTR</span></div>"
            f"<div class='dl-bar'><span class='dl-l'>after the click"
            f"<b>{er_x:.2f}&times;</b> site engagement</span>"
            f"{bar(er_x, cc if leak else 'var(--pos)')}"
            f"<span class='dl-v'>{er*100:.0f}% engaged &middot; "
            f"{dur:.0f}s ({dur_x:.2f}&times;)</span></div>"
            f"</div>"
            f"<div class='dl-foot'><span class='dl-arr' "
            f"style='color:{acol}'>{arrival:.0f}%</span>"
            f"<span class='dl-arr-l'>GA4 sessions from Meta sources per 100 link clicks Meta counted "
            f"({clicks:,.0f} clicks) &middot; {_num(sess)} sessions &middot; "
            f"{f(r['key_events']):,.0f} key events</span>"
            f"<span class='dl-read'>{read}</span></div></div>")
    return (
        "<div class='card'><h3 style='margin-top:0'>Promise vs delivery"
        + ("</h3>" if camp else " &middot; top spend</h3>")
        + "<p class='dl-scale'>Both bars run on one scale: the midpoint tick "
        "is the baseline &mdash; the account's own click rate before the "
        "click, the site's own engagement after it. Right of the tick beats "
        "its baseline, left of it trails.</p>"
        + body +
        "<p class='foot'>Meta's pre-click numbers joined to GA4's post-click "
        "behavior by campaign (utm_campaign), counting only GA4 sessions whose "
        "source is a Meta property, so a campaign name reused elsewhere does not "
        "join. <b>high click, low engagement</b> = link CTR at least 25% above the "
        "account average while on-site engagement or time runs under half the "
        "site's own baseline: a description, not a cause. The arrival figure is "
        "a ratio of two independent counts (GA4 sessions from Meta sources, Meta's "
        "link clicks); it does not match a click to a session and is not a "
        "billing figure. Campaigns whose URLs carry no matching utm_campaign do "
        "not join and are absent, not zero.</p>" + money.note() + "</div>")


# ============================================================================
# CAMPAIGN DETAIL PAGE (drill-down: one campaign, every lens)
# ============================================================================

def _stage_funnel(stages: list, side: dict | None = None,
                  title: str = "Funnel", klass: str = "") -> str:
    """Claritas-style branching funnel in this design system: big stage
    cards stacked vertically, a drop rail between them labeled with the
    retained share, and a branch card to the right of each transition
    naming what fell out. Stages: [(label, value, note)]."""
    side = side or {}
    rows = ""
    for i, (label, value, note) in enumerate(stages):
        note_html = (f"<div class='fn-note'>{note}</div>" if note else "")
        # A None value is an unavailable stage: it prints as such and no
        # retained share is computed into or out of it.
        rows += (f"<div class='fn-stage'><div class='fn-card'>"
                 f"<div class='fn-value'>{_num(value) if value is not None else 'unavailable'}</div>"
                 f"<div class='fn-label'>{label}</div>{note_html}</div>")
        if i < len(stages) - 1:
            nxt = stages[i + 1][1]
            kept = (nxt / value * 100) if (value and nxt is not None) else None
            branch = side.get(i, "")
            branch_html = (f"<div class='fn-branch'><div class='fn-branch-arm'>"
                           f"</div><div class='fn-branch-card'>{branch}</div>"
                           f"</div>" if branch else "")
            rows += (f"<div class='fn-drop'><div class='fn-rail'>"
                     f"<span class='fn-kept'>{(f'{kept:.1f}%' if kept is not None else '&mdash;')}</span>"
                     f"<div class='fn-arrow'></div></div>{branch_html}</div>")
        rows += "</div>"
    return (f"<div class='card {klass}'><h3 style='margin-top:0'>{title}"
            f"</h3><div class='fn-wrap'>{rows}</div></div>")


def _video_zone_card(slug: str, token: str, campaign: str, meta_cur: str = "") -> str:
    """Campaign-aggregated drop zones: checkpoint counts summed across every
    ad in the campaign (counts are additive; rates recomputed from the sums),
    benchmarked against the account's uncontaminated 8-30 day baseline.
    Second ranges are deliberately absent here -- a campaign mixes video
    lengths, and a blended length would be an invented number."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    sql = f"""
    WITH cz AS (
      SELECT SUM(plays) AS plays, SUM(p25) AS p25, SUM(p50) AS p50,
        SUM(p75) AS p75, SUM(p95) AS p95, SUM(p100) AS p100,
        SUM(v3) AS v3, SUM(impressions) AS imps,
        SAFE_DIVIDE(SUM(avg_watch_s * plays), SUM(plays)) AS avgw
      FROM `{p}.meta_video_retention`
      WHERE client_slug=@slug AND campaign_name=@camp
        AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
    ),
    sp AS (
      -- spend over the SAME ads the retention rows cover (video ads
      -- only), so cost-per-survivor never borrows image-ad dollars.
      SELECT SUM(a.spend) AS vspend,
        STRING_AGG(DISTINCT UPPER(IFNULL(a.currency, '')), ',') AS vcurs
      FROM `{p}.meta_ads` a
      WHERE a.client_slug=@slug AND a.campaign_name=@camp
        AND a.date >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
        AND a.ad_id IN (
          SELECT DISTINCT ad_id FROM `{p}.meta_video_retention`
          WHERE client_slug=@slug AND campaign_name=@camp
            AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY))
    ),
    nz AS (
      SELECT SUM(plays) AS n_plays, SUM(p25) AS n_p25, SUM(p50) AS n_p50,
        SUM(p75) AS n_p75, SUM(p95) AS n_p95, SUM(p100) AS n_p100
      FROM `{p}.meta_video_retention`
      WHERE client_slug=@slug
        AND date BETWEEN DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
                     AND DATE_SUB(CURRENT_DATE(), INTERVAL 8 DAY)
    ),
    dl AS (
      -- which video LENGTH carried the plays: if one length dominates
      -- (>=80%), its timestamps are honest for the campaign strip and
      -- the card says exactly what they are based on.
      SELECT c.video_len_s AS dom_len, SUM(v.plays) AS dom_plays,
        SUM(SUM(v.plays)) OVER () AS len_plays_total
      FROM `{p}.meta_video_retention` v
      JOIN `{p}.meta_creatives` c
        ON c.ad_id = v.ad_id AND c.client_slug = v.client_slug
      WHERE v.client_slug=@slug AND v.campaign_name=@camp
        AND v.date >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
        AND c.video_len_s > 0
      GROUP BY c.video_len_s
      ORDER BY dom_plays DESC LIMIT 1
    )
    SELECT cz.*, nz.*, sp.vspend, sp.vcurs,
      dl.dom_len, dl.dom_plays, dl.len_plays_total
    FROM cz CROSS JOIN nz CROSS JOIN sp
    LEFT JOIN dl ON TRUE
    """
    try:
        rows = _rows(sql, [_p("slug", slug), _p("camp", campaign)], token)
    except Exception:  # noqa: BLE001
        return ""
    if not rows:
        return ""
    r = rows[0]
    f = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731
    seq = [f(r.get("plays")), f(r.get("p25")), f(r.get("p50")),
           f(r.get("p75")), f(r.get("p95")), f(r.get("p100"))]
    if seq[0] <= 0 and seq[1] <= 0:
        return ""
    # Dominant-length rule: when one video length carried >= 80% of the
    # campaign's plays, its timestamps are honest for the aggregate strip
    # -- and the foot says exactly what they are based on. Below 80%,
    # percent-only stands (a blended length would be an invented number).
    dom_len = f(r.get("dom_len"))
    dom_share = (f(r.get("dom_plays")) / f(r.get("len_plays_total"))
                 if f(r.get("len_plays_total")) else 0.0)
    use_len = dom_len if (dom_len > 0 and dom_share >= 0.8) else 0.0
    avgw = f(r.get("avgw")) if use_len else 0.0
    # Round 132: cost per survivor in the video ads' own currency; spend
    # from accounts in different currencies is not one number, so then it is
    # not computed.
    money = MetaMoney(str(r.get("vcurs") or "").split(","), meta_cur)
    block = _filmstrip(
        seq,
        [f(r.get("n_plays")), f(r.get("n_p25")), f(r.get("n_p50")),
         f(r.get("n_p75")), f(r.get("n_p95")), f(r.get("n_p100"))],
        use_len, spend=f(r.get("vspend")), v3=f(r.get("v3")),
        avg_watch_s=avgw, impressions=f(r.get("imps")),
        uid="camp", heading="All video in this campaign",
        money=(lambda v: "Not added") if money.mixed else (lambda v: money(v, ",.2f")))
    if not block:
        return ""
    len_note = (f"Second ranges use the {dom_len:.0f}s video length that "
                f"carried {dom_share*100:.0f}% of this campaign's plays. "
                if use_len else
                "No single video length carried 80% of plays, so ranges "
                "stay in percent (a blended length would be invented). ")
    return (f"<div class='card'>{block}"
            f"<p class='foot'>Summed across every video ad in the campaign "
            f"over the rolling last 30 days. {len_note}Per-ad strips with "
            f"their own timestamps live in each creative's popup below."
            + (f" Its video ads report in {html.escape(money.words)}, so cost per survivor is not added "
               "across currencies." if money.mixed else "")
            + f"</p>{money.note()}</div>")


def _ribbon_funnel(stages: list, losses: dict | None = None,
                   title: str = "Funnel") -> str:
    """Meta's own stage counts as one ribbon whose height at each stage is
    proportional to the SQUARE ROOT of the count, so 136k and 331 are both
    readable. The square root is not a proportional scale: a 10 percent
    drop draws as about a 5 percent drop, and the footer says so; the exact
    counts sit on every label. The bands between stages are count
    differences within one report, not tracked people. stages:
    [(label, value, note)]; losses: {i: (label, value, note)} for the
    transition after stage i. Server-rendered, no libraries."""
    stages = [(l, max(float(v), 0.0), n) for l, v, n in stages]
    if len(stages) < 2 or stages[0][1] <= 0:
        return ""
    losses = losses or {}
    n = len(stages)
    W, H_MAX, TOP = 1040, 190, 78
    cy = TOP + H_MAX / 2
    xs = [60 + i * ((W - 200) / (n - 1)) for i in range(n)]
    k = H_MAX / math.sqrt(stages[0][1])
    hs = [max(k * math.sqrt(v), 3.0) if v > 0 else 0.0
          for _l, v, _n in stages]

    # main ribbon: smooth top edge left->right, bottom edge right->left
    top_pts = [(x, cy - h / 2) for x, h in zip(xs, hs)]
    bot_pts = [(x, cy + h / 2) for x, h in zip(xs, hs)]

    def _smooth(pts):
        d = f"M{pts[0][0]:.0f},{pts[0][1]:.1f} "
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            mx = (x0 + x1) / 2
            d += f"C{mx:.0f},{y0:.1f} {mx:.0f},{y1:.1f} {x1:.0f},{y1:.1f} "
        return d

    path = (_smooth(top_pts)
            + f"L{bot_pts[-1][0]:.0f},{bot_pts[-1][1]:.1f} "
            + _smooth(list(reversed(bot_pts)))[1:].replace("M", "L", 1)
            + "Z")
    # loss ribbons peel downward between stages
    loss_svg, ly = "", TOP + H_MAX + 46
    for i, (x0, x1) in enumerate(zip(xs, xs[1:])):
        lab = losses.get(i)
        d_h = max(hs[i] - hs[i + 1], 2.5)
        if not lab:
            continue
        llabel, lval, lnote = lab
        px = (x0 + x1) / 2
        y0 = cy + hs[i] / 2 - d_h / 2
        loss_svg += (
            f"<path d='M{x0:.0f},{cy + hs[i]/2:.1f} "
            f"C{px:.0f},{ly - 30:.1f} {px:.0f},{ly - 20:.1f} "
            f"{px - 14:.0f},{ly:.1f} L{px + 14:.0f},{ly:.1f} "
            f"C{px + 6:.0f},{ly - 24:.1f} {x0 + 30:.0f},"
            f"{y0:.1f} {x0:.0f},{y0:.1f} Z' "
            f"fill='var(--neg)' opacity='.28'/>"
            f"<text x='{px - 14:.0f}' y='{ly + 18:.0f}' font-size='13' "
            f"font-weight='700' fill='var(--neg)'>{lval:,.0f}</text>"
            f"<text x='{px - 14:.0f}' y='{ly + 34:.0f}' font-size='11' "
            f"fill='var(--muted)'>{html.escape(llabel)}</text>"
            + (f"<text x='{px - 14:.0f}' y='{ly + 49:.0f}' font-size='10' "
               f"fill='var(--muted)' opacity='.8'>{html.escape(lnote)}"
               f"</text>" if lnote else ""))
    heads = ""
    for (label, value, note), x, h in zip(stages, xs, hs):
        heads += (
            f"<text x='{x:.0f}' y='{TOP - 34:.0f}' font-size='19' "
            f"font-weight='800' fill='var(--text)'>{value:,.0f}</text>"
            f"<text x='{x:.0f}' y='{TOP - 16:.0f}' font-size='11' "
            f"fill='var(--muted)'>{html.escape(str(label)).upper()}</text>")
        if value and stages[0][1]:
            pct = value / stages[0][1] * 100
            heads += (f"<text x='{x:.0f}' y='{cy + h/2 + 16:.0f}' "
                      f"font-size='10' fill='var(--muted)'>"
                      f"{pct:.1f}% of top</text>")
    svg = (
        f"<svg viewBox='0 0 {W} {ly + 60}' role='img' "
        f"aria-label='{html.escape(title)}' "
        f"style='width:100%;height:auto;min-width:760px'>"
        f"<defs><linearGradient id='rbf' x1='0' y1='0' x2='1' y2='0'>"
        f"<stop offset='0' stop-color='var(--accent)' stop-opacity='.85'/>"
        f"<stop offset='1' stop-color='var(--pos)' stop-opacity='.8'/>"
        f"</linearGradient></defs>"
        f"<path d='{path}' fill='url(#rbf)'/>{loss_svg}{heads}</svg>")
    return (
        f"<div class='card'><h3 style='margin-top:0'>{title}</h3>"
        f"<div style='overflow-x:auto'>{svg}</div>"
        f"<p class='foot'>Ribbon height is proportional to the square root "
        f"of each count, so both ends stay readable; on that scale a drop "
        f"draws smaller than it is (a 10% drop draws as about 5%), so read "
        f"the numbers on the labels, not the shape. Every stage is Meta's "
        f"own count for this campaign; the bands between stages are "
        f"differences between those counts, not people followed from one "
        f"stage to the next.</p></div>")


def _adset_table(slug, token, start, end, ra, rlabel, goal, campaign, goal_ok,
                 adset: str = "", meta_cur: str = "") -> str:
    """The campaign's ad sets: spend, results on the page's lens, cost each,
    link CTR, and a link that scopes the ads and placements below to one
    ad set (?adset=). Results come from meta_actions_ads summed by ad set
    when a lens is set, the pinned default otherwise, so the column is the
    same act as the tiles. Additive metrics only; each row sums exactly."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    # Round 132: the ad sets' money in their ad account's currency. The read
    # is the one the campaign's tiles already made (fetch_meta), so it is
    # remembered; each ad set carries its own currency only when the
    # campaign's accounts report in more than one.
    _split = meta_currency_split(slug, token, start, end, campaign)
    money = meta_split_money(_split, meta_cur)
    _acur = ", UPPER(ANY_VALUE(currency)) AS cur" if money.mixed else ""
    sql = f"""
    WITH a AS (
      SELECT adset_id, ANY_VALUE(adset_name) AS adset_name, SUM(spend) AS spend, SUM(impressions) AS impressions,
        SUM(link_clicks) AS link_clicks, SUM(primary_conversions) AS default_results{_acur}
      FROM `{p}.meta_adsets`
      WHERE client_slug=@slug AND campaign_name=@camp AND date BETWEEN @start AND @end
      GROUP BY 1 HAVING spend > 0
    ),
    l AS (
      SELECT adset_id, SUM(actions) AS lens_results
      FROM `{p}.meta_actions_ads`
      WHERE client_slug=@slug AND campaign_name=@camp AND date BETWEEN @start AND @end
        AND @ra != '' AND action_type=@ra
      GROUP BY 1
    )
    SELECT a.adset_id, a.adset_name, {"a.cur, " if money.mixed else ""}a.spend, a.impressions, a.link_clicks,
      IF(@ra = '', a.default_results, IFNULL(l.lens_results, 0)) AS results
    FROM a LEFT JOIN l USING (adset_id)
    ORDER BY a.spend DESC LIMIT 40
    """
    rows = _rows(sql, [_p("slug", slug), _p("camp", campaign), _p("start", start, "DATE"),
                       _p("end", end, "DATE"), _p("ra", ra or "")], token)
    if not rows:
        return ""
    if money.held:  # round 133
        return money.hold_card("The ad sets for these dates")
    f = lambda v: float(v) if v not in (None, "") else 0.0  # noqa: E731
    hi = max(f(r["spend"]) for r in rows)
    body = ""
    for r in rows:
        name = str(r.get("adset_name") or "")
        aid = str(r.get("adset_id") or name)
        spend, res = f(r["spend"]), f(r["results"])
        cost = spend / res if res else None
        ctr = (f(r["link_clicks"]) / f(r["impressions"]) * 100 if f(r["impressions"]) else 0)
        active = " style='font-weight:700'" if adset and adset in (aid, name) else ""
        # The shell (workspace.js) reads data-qp-key / data-qp-value and calls
        # qp(), which keeps every other parameter (key, range, lens, dates)
        # on the URL. Attribute escaped, so a name with quotes or an ampersand
        # is still one working link. The value is the ad set id: names can
        # collide or change; the id is the identity.
        link = (f"<a href='#adsets' data-qp-key='adset' data-qp-value='{html.escape(aid, quote=True)}'{active}>"
                f"{html.escape(name)}</a>")
        rc = r.get("cur") if money.mixed else None
        body += (f"<tr><td class='p-label'>{link}</td>"
                 f"<td class='p-num'{'' if money.mixed else _heat(spend, hi)}>{money(spend, ',.0f', rc)}</td>"
                 f"<td class='p-num'>{_num(f(r['impressions']))}</td>"
                 f"<td class='p-num'>{f(r['link_clicks']):,.0f}</td>"
                 f"<td class='p-num'>{ctr:.2f}%</td>"
                 f"<td class='p-num'>{res:,.0f}</td>"
                 f"<td class='p-num'>{money(cost, '.2f', rc) if cost else '&mdash;'}</td></tr>")
    _aname = next((str(r.get("adset_name") or "") for r in rows if adset and adset in (str(r.get("adset_id") or ""), str(r.get("adset_name") or ""))), adset)
    scope = (f"<p class='foot'>Ads and placements below are scoped to ad set "
             f"&ldquo;{html.escape(_aname)}&rdquo;; the funnel and the Meta vs GA4 comparison above stay campaign wide. "
             f"<a href='#adsets' data-qp-key='adset' data-qp-value=''>Show the whole campaign</a>.</p>"
             if adset else "<p class='foot'>Pick an ad set to scope the ads and placements below to it; the sections above stay campaign wide.</p>")
    return (
        f"{_QP_JS}<div class='card'><h3 style='margin-top:0'>Ad sets</h3>"
        "<div style='overflow-x:auto'><table class='pages'><thead><tr>"
        "<th>Ad set</th><th class='p-num'>Spend</th><th class='p-num'>Impressions</th>"
        "<th class='p-num'>Link clicks</th><th class='p-num'>Link CTR</th>"
        f"<th class='p-num'>{html.escape(rlabel or 'Results')}</th><th class='p-num'>Cost each</th>"
        "</tr></thead><tbody>" + body + "</tbody></table></div>" + scope
        + (f"<p class='foot'>These ad sets report in {html.escape(money.words)}: each row is in its own ad "
           "account's currency, and none is added across currencies.</p>" if money.mixed else "")
        + money.note() + "</div>")


def _quiet(build) -> str:
    """Round 953: a campaign page section that fails is left out, as each try/except did inline."""
    try:
        return build()
    except Exception:  # noqa: BLE001
        return ""


def _campaign_ga4_compare(slug, token, campaign, start, end, p, cur, rplural, rlabel, ra, mapping,
                          kpi_event, kpi_label, goal_ok) -> str:
    """The campaign page's GA4 post click read and its Meta comparison (moved out of
    render_campaign_page unchanged in round 953, so it reads beside the other sections)."""
    ga4_cmp = ""
    try:
        gr = _rows(
            f"SELECT SUM(sessions) AS s, SUM(engagedSessions) AS e, "
            f"SUM(keyEvents) AS k, "
            f"SAFE_DIVIDE(SUM(averageSessionDuration * sessions), "
            f"SUM(sessions)) AS dur "
            f"FROM `{p}.ga4_landing_pages` "
            f"WHERE client_slug=@slug AND sessionCampaignName=@camp "
            f"AND date BETWEEN @start AND @end",
            [_p("slug", slug), _p("camp", campaign),
             _p("start", start, "DATE"), _p("end", end, "DATE")], token)
        g = gr[0] if gr else {}
        gs = float(g.get("s") or 0)
        if gs > 0:
            ge, gk = float(g.get("e") or 0), float(g.get("k") or 0)
            gd = float(g.get("dur") or 0)
            # The GA4 side ends at the SAME act the Meta side counts: the
            # client's configured result event by this campaign's name
            # (ga4_key_events_by_campaign), labelled with that event. Only
            # when no event is configured, or the by campaign read has no
            # row yet, does the column fall back to key events in general,
            # and then it says so.
            # The exact event stage is only claimed when the page's Meta result
            # is the client's configured result (that is the one mapping the
            # configuration establishes, Meta primary result <-> GA4 event).
            # Another lens has no mapping: say so, and keep all key events as
            # labelled context. A landed publication with no rows for this
            # campaign and event is a complete zero; an unlanded publication
            # is unavailable; the two never share a label.
            # The mapping table (round 4r) is the saved funnels: each names
            # its Meta result and its GA4 finish line, and the default pair
            # (the pinned Meta result, the configured event) is in it too.
            # The lens on this page finds its event there or has none.
            pair = (mapping or {}).get(ra) if ra else None
            if not pair and kpi_event and goal_ok:
                pair = (kpi_event, kpi_label or kpi_event)
            ga4_last = ("Key events", gk, "all GA4 key events, as context; no result event is configured for a mapping")
            if not pair and kpi_event:
                ga4_last = ("Key events", gk, f"all GA4 key events, as context; no saved funnel maps the result event on this page ({html.escape(rlabel)}) to a GA4 event")
            elif pair:
                m_ev, m_lab = pair
                try:
                    kr = _rows(
                        f"SELECT SUM(IF(sessionCampaignName=@camp AND eventName=@ev, eventCount, 0)) AS n, "
                        f"COUNT(*) AS landed "
                        f"FROM `{p}.ga4_key_events_by_campaign` "
                        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end",
                        [_p("slug", slug), _p("camp", campaign), _p("ev", m_ev),
                         _p("start", start, "DATE"), _p("end", end, "DATE")], token)
                    landed = float((kr[0].get("landed") if kr else 0) or 0)
                    if landed > 0:
                        ga4_last = (html.escape(m_lab or m_ev), float((kr[0].get("n") or 0)),
                                    f"GA4 event {html.escape(m_ev)} (event count) on sessions joined to this campaign by name; "
                                    f"a campaign name reused on another platform would be counted too")
                    else:
                        ga4_last = (html.escape(m_lab or m_ev), None,
                                    f"unavailable: the GA4 read of {html.escape(m_ev)} by campaign has not landed for these dates")
                except Exception:  # noqa: BLE001
                    pass
            meta_col = _stage_funnel(
                [("Impressions", cur["impressions"], ""),
                 ("Link clicks", cur["link_clicks"], ""),
                 (html.escape(rplural), cur.get("results", 0), "")],
                title="<span class='plat-chip pc-meta'>META</span> "
                      "The auction's account", klass="fn-meta")
            ga4_col = _stage_funnel(
                [("Sessions", gs, f"avg time on site {gd:.0f}s"),
                 ("Engaged sessions", ge, ""),
                 ga4_last],
                title="<span class='plat-chip pc-ga4'>GA4</span> "
                      "The site's account", klass="fn-ga4")
            arr = (gs / cur["link_clicks"] * 100
                   if cur.get("link_clicks") else 0)
            arr_cls = ("pos" if arr >= 60 else
                       "warn" if arr >= 35 else "neg")
            gap = (
                f"<div class='cmp-gap'><span class='cmp-gap-n' "
                f"style='color:var(--{arr_cls})'>{arr:.0f}%</span>"
                f"<span class='cmp-gap-l'>GA4 sessions per Meta link click on this "
                f"campaign: {gs:,.0f} sessions against {cur['link_clicks']:,.0f} link clicks, "
                f"two independent counts joined by campaign name. A comparability read, "
                f"not a count of people who arrived or were lost.</span>"
                f"</div>")
            ga4_cmp = (
                f"{gap}<div class='cmp-grid'>{meta_col}{ga4_col}</div>"
                f"<p class='foot'>Two independent witnesses to the same "
                f"campaign, joined by utm_campaign. Meta counts what its "
                f"attribution claims (view and click credit); GA4 counts "
                f"sessions that arrived and what they did. The stages "
                f"measure different things by design; the gap "
                f"between the columns is the modeling difference, not an "
                f"error and not a count of lost people.</p>")
    except Exception:  # noqa: BLE001
        pass
    if not ga4_cmp:
        ga4_cmp = ("<p class='muted'>No GA4 sessions joined to this "
                   "campaign in the window &mdash; its URLs may not carry "
                   "a matching utm_campaign.</p>")
    return ga4_cmp


def render_campaign_page(slug: str, token: str, campaign: str, start, end,
                         ra: str = "", rlabel: str = "Results",
                         goal: float | None = None,
                         goal_ok: bool = False,
                         fv: list | None = None,
                         fnview: str = "ribbon",
                         crwin: int = 30,
                         cmpids: list | None = None, allow_briefs: bool = False,
                         kpi_event: str = "", kpi_label: str = "",
                         adset: str = "", crs: str = "", cre: str = "",
                         mapping: dict | None = None, meta_cur: str = "") -> str:
    """One campaign, every lens, one page: overview tiles, the branching
    funnel, its ad sets, its ads, its placements, its GA4 post-click read,
    and a platform comparison -- with a sticky rail that glides to each
    section. Assembled from the fetchers the Meta tab already trusts.
    kpi_event is the client's configured GA4 result event, so the GA4 side
    of the comparison names the same act as the Meta side; adset scopes the
    ads and placements sections to one ad set."""
    data = fetch_meta(slug, token, start, end, camp=campaign, ra=ra)
    if not data or not data.get("current", {}).get("impressions"):
        return ("<div class='card'><p class='muted'>No data for this "
                "campaign in the selected window.</p></div>")
    cur = data["current"]
    rplural = rlabel + ("" if rlabel.lower().endswith("s") else "s")

    # ---- overview tiles ----
    def cpr():
        return cur["spend"] / cur["results"] if cur.get("results") else 0
    lctr = (cur["link_clicks"] / cur["impressions"] * 100
            if cur.get("impressions") else 0)
    cpm = (cur["spend"] / cur["impressions"] * 1000
           if cur.get("impressions") else 0)
    # Round 132: the campaign's money in its ad account's own currency (the
    # currencies fetch_meta read for this campaign, else the client's
    # recorded Meta currency); a name two accounts share in different
    # currencies shows spend per currency and adds neither.
    money = meta_money_of(data, meta_cur)
    if money.mixed:
        tiles = [("Spend, per currency", money.per_currency(data.get("spend_by_currency"))),
                 (html.escape(rplural), _num(cur.get("results", 0))),
                 (f"Cost / {html.escape(rlabel.lower())}", "Not added"),
                 ("Link CTR", f"{lctr:.2f}%"), ("CPM", "Not added")]
    else:
        tiles = [("Spend", money(cur['spend'], ",.0f")),
                 (html.escape(rplural), _num(cur.get("results", 0))),
                 (f"Cost / {html.escape(rlabel.lower())}",
                  money(cpr(), ",.2f") if cpr() else "&mdash;"),
                 ("Link CTR", f"{lctr:.2f}%"), ("CPM", money(cpm, ",.2f"))]
    tile_html = "<div class='tiles'>" + "".join(
        f"<div class='tile'><div class='t-label'>{n}</div>"
        f"<div class='t-value'>{v}</div></div>" for n, v in tiles) + "</div>"
    if money.mixed:
        tile_html = (f"<p class='foot meta-mixed'>This campaign name runs in ad accounts that report in "
                     f"{html.escape(money.words)}. Spend is shown per currency and never added, so there is no "
                     "total cost per result or CPM.</p>" + tile_html)
    tile_html += money.note()

    # ---- the branching funnel ----
    p = f"{GCP_PROJECT}.{BQ_DATASET}"

    def _events():
        try:
            er = _rows(
                f"SELECT action_type, SUM(actions) AS n FROM `{p}.meta_actions` "
                f"WHERE client_slug=@slug AND campaign_name=@camp "
                f"AND date BETWEEN @start AND @end "
                f"GROUP BY 1 HAVING n > 0 ORDER BY n DESC",
                [_p("slug", slug), _p("camp", campaign),
                 _p("start", start, "DATE"), _p("end", end, "DATE")], token)
            deduped = _dedupe_actions([(r["action_type"], float(r["n"] or 0))
                                       for r in er])[:8]
            ev_rows = "".join(
                f"<div class='fn-ev'><span>"
                f"{html.escape(_action_label(a, data.get('cc_names')))}</span>"
                f"<b>{n:,.0f}</b></div>" for a, n in deduped[:5])
            return ev_rows, deduped
        except Exception:  # noqa: BLE001
            return "", []

    # Round 953 (speed): every section below reads on its own and fails on its own (the funnel's
    # events, the GA4 compare, the gallery, the placements, the ad sets, the video zones), so their
    # reads run at once; a cold campaign page waits for two warehouse round trips, not nine. Each
    # section is still built exactly as before and the page is assembled in the same order.
    try:
        # Review R953-3: the request's write generations are looked up here, once, so the six readers
        # share them (fetch_meta has normally done it already; then this is free).
        snapshot_generation(slug)
    except Exception:  # noqa: BLE001 - a lookup never fails a page
        pass
    (ev_rows, deduped), ga4_cmp, ads, plc, adsets, vz = together(
        _events, lambda: _campaign_ga4_compare(
            slug, token, campaign, start, end, p, cur, rplural, rlabel, ra, mapping, kpi_event, kpi_label,
            goal_ok),
        lambda: _quiet(lambda: _creative_gallery(slug, token, start, end, ra, rlabel, goal,
                                                 campaign, goal_ok, crn=12,
                                                 crwin=crwin, cmpids=cmpids, allow_briefs=allow_briefs,
                                                 adset=adset, crs=crs, cre=cre, meta_cur=meta_cur)),
        lambda: _quiet(lambda: _placement_table(slug, token, start, end, ra, rlabel, goal,
                                                campaign, goal_ok, adset=adset, meta_cur=meta_cur)),
        lambda: _quiet(lambda: _adset_table(slug, token, start, end, ra, rlabel, goal, campaign, goal_ok,
                                            adset, meta_cur=meta_cur)),
        lambda: _quiet(lambda: _video_zone_card(slug, token, campaign, meta_cur=meta_cur)))
    drop1 = (f"<div class='fn-b-title'>Impressions without a link click</div>"
             f"<div class='fn-b-big'>"
             f"{_num(cur['impressions'] - cur['link_clicks'])}</div>"
             f"<div class='fn-note'>Impressions minus link clicks, both Meta's counts. "
             f"Reactions and profile taps are not link clicks. An impression is a delivery, not a person.</div>")
    drop2 = (f"<div class='fn-b-title'>Link clicks without a landing page view</div>"
             f"<div class='fn-b-big'>"
             f"{_num(max(cur['link_clicks'] - cur['lpv'], 0))}</div>"
             f"<div class='fn-note'>Link clicks minus landing page views, both Meta's counts. "
             f"A count difference within one report; it does not say why, and it is not a count of people.</div>")
    drop3 = ((f"<div class='fn-b-title'>Events on this campaign</div>"
              f"{ev_rows}") if ev_rows else "")
    stages = [("Impressions", cur["impressions"], ""),
              ("Link clicks", cur["link_clicks"], ""),
              ("Landing page views", cur["lpv"], ""),
              (html.escape(rplural), cur.get("results", 0),
               "the conversion event this page is scoped to")]
    stages = [(l, v, n) for l, v, n in stages if v > 0 or l == "Impressions"]
    stages_view = _stage_funnel(stages, {0: drop1, 1: drop2, 2: drop3},
                                title="This campaign's Meta counts, stage by stage")
    ribbon_losses = {
        0: ("impressions without a link click", max(cur["impressions"] - cur["link_clicks"], 0),
            "a count difference, not people"),
        1: ("link clicks without a landing page view",
            max(cur["link_clicks"] - cur["lpv"], 0),
            "a count difference, not people"),
    }
    ribbon_view = _ribbon_funnel(stages, ribbon_losses,
                                 title="This campaign's Meta counts, stage by stage")
    if fnview not in ("ribbon", "stages", "both"):
        fnview = "ribbon"
    if not ribbon_view:
        fnview = "stages"
    toggle = (
        f"{_QP_JS}<div style='display:flex;gap:8px;align-items:center;"
        f"margin:0 0 10px'>"
        f"<span class='trk-l'>view</span><span class='track'>" + "".join(
            f"<a class='rangepill{' active' if fnview == v else ''}' "
            f"href='#' onclick=\"qp('fnview','{v}');return false\">"
            f"{v.capitalize()}</a>" for v in ("ribbon", "stages", "both"))
        + "</span></div>")
    if fnview == "ribbon":
        funnel = toggle + ribbon_view
    elif fnview == "both":
        funnel = toggle + ribbon_view + stages_view
    else:
        funnel = toggle + stages_view

    # ---- funnel views: one funnel per chosen conversion event, side by
    # side. A software client watches leads AND purchases; each event gets
    # its own column ending Impressions -> Clicks -> LPV -> that event, so
    # the two reads sit next to each other instead of behind a lens swap.
    # (GA4- and CRM-bottomed funnels join once those land campaign-grain.)
    fv = [v for v in (fv or []) if v]
    ev_map = dict(deduped)
    chips = ""
    for a, n in deduped:
        on = a in fv
        lab = html.escape(_action_label(a, data.get("cc_names")))
        chips += (f"<a class='rangepill{' active' if on else ''}' href='#' "
                  f"onclick=\"lsT('fv','{html.escape(a, quote=True)}',4);"
                  f"return false\">{lab} &middot; {n:,.0f}</a>")
    fv_cols = ""
    for a in fv:
        if a not in ev_map:
            continue
        lab = html.escape(_action_label(a, data.get("cc_names")))
        fv_cols += _stage_funnel(
            [("Impressions", cur["impressions"], ""),
             ("Link clicks", cur["link_clicks"], ""),
             ("Landing page views", cur["lpv"], ""),
             (lab, ev_map[a], "")],
            title=lab, klass="fn-view")
    fv_html = ""
    if chips:
        fv_html = (
            f"{_QP_JS}<div class='card'><div style='display:flex;"
            f"align-items:center;flex-wrap:wrap;gap:10px'>"
            f"<h3 style='margin:0'>Funnel views</h3>"
            f"<span class='track'>{chips}</span></div>"
            + (f"<div class='fnv-grid'>{fv_cols}</div>" if fv_cols else
               "<p class='muted' style='margin-top:10px'>Pick any events "
               "above to stand up a funnel per event, side by side &mdash; "
               "leads next to purchases next to registrations. Counts are "
               "this campaign's, in the selected window, deduped across "
               "Meta's alias variants.</p>")
            + ("<p class='foot'>Each column ends at its own event; the "
               "top three stages are shared, so the columns differ only "
               "where the events do. Funnels bottoming out in GA4 or your "
               "CRM join here once those sources land campaign-grain."
               "</p>" if fv_cols else "") + "</div>")

    # ---- assemble with the sticky rail ----
    sections = [("overview", "Overview", tile_html),
                ("funnel", "Funnel", funnel + fv_html)]
    if vz:
        sections.append(("video", "Video retention", vz))
    sections += [("adsets", "Ad sets", adsets or "<p class='muted'>No ad set rows "
                 "in this window.</p>"),
                ("ads", "Ads", ads or "<p class='muted'>No ad-level rows "
                 "in the last 30 days.</p>"),
                ("placements", "Placements", plc or "<p class='muted'>No "
                 "placement rows yet.</p>"),
                ("compare", "Meta vs GA4", ga4_cmp)]
    nav = "".join(f"<a class='crail-link' href='#{sid}'>{label}</a>"
                  for sid, label, _b in sections)
    body = "".join(
        f"<section id='{sid}' class='csec'><h2 class='csec-h'>{label}</h2>"
        f"{b}</section>" for sid, label, b in sections)
    return (
        f"<div class='cpage'><nav class='crail'>{nav}</nav>"
        f"<div class='cbody'>{body}</div></div>")



# ------------------------------------------------------------ the evidence panel
# Round 125: the paper receipt look is gone (Jefe: "Replace it everywhere").
# The names stay (render_paper_receipt, the /receipt routes, the stored
# receipts) so every link already sent still opens; what they draw is the
# evidence panel in evidence_ui.py. Labels are sentence case, and a value
# that cannot be computed says so in words instead of a dash.

_NOT_AVAILABLE = "Not available"

_RECEIPT_METRICS = {
    # mkey -> (label, formula text, source text, value fn)
    # Round 132: money is written by the view's MetaMoney (m), in the ad
    # account's own currency; USD is exactly the dollar figure it was.
    "spend": ("Spend", "SUM(spend)", "meta_campaigns",
              lambda c, rl, m: m(c.get('spend', 0), ",.2f")),
    "results": (None, "SUM(actions) WHERE action_type = lens, deduped",
                "meta_actions",
                lambda c, rl, m: f"{c.get('results', 0):,.0f}"),
    "cpr": (None, "SUM(spend) \u00f7 results", "meta_campaigns + meta_actions",
            lambda c, rl, m: (m(c['spend'] / c['results'], ",.2f")
                              if c.get("results") else _NOT_AVAILABLE)),
    "lctr": ("Link CTR", "SUM(link_clicks) \u00f7 SUM(impressions)",
             "meta_campaigns",
             lambda c, rl, m: (f"{c['link_clicks'] / c['impressions'] * 100:.2f}%"
                               if c.get("impressions") else _NOT_AVAILABLE)),
    "cpm": ("CPM", "SUM(spend) \u00d7 1000 \u00f7 SUM(impressions)",
            "meta_campaigns",
            lambda c, rl, m: (m(c['spend'] / c['impressions'] * 1000, ",.2f")
                              if c.get("impressions") else _NOT_AVAILABLE)),
}


def _sentence(text: str) -> str:
    text = str(text or "").strip()
    return text[:1].upper() + text[1:]


def crm_count_in_window(crm: dict | None, trend: list,
                        wstart=None, wend=None) -> float:
    """The client's own confirmed count over the SELECTED CALENDAR DATES.

    Round 4i, H03. The first version summed the CRM's daily counts over
    the days the Meta trend had rows for, and the trend only has rows for
    days meta_campaigns has rows for. A purchase on a day with no ad
    delivery (Example Nonprofit's approved members buy days after the ad) fell
    out of a receipt whose window plainly included that day. Advertising
    activity does not decide whether a business outcome exists. Given the
    window, the count is the sum over every calendar day inside it; the
    trend path stays only for a caller without a window."""
    if not crm or not crm.get("by_day"):
        return 0.0
    if wstart and wend:
        lo, hi = str(wstart)[:10], str(wend)[:10]
        return float(sum(v for d, v in crm["by_day"].items() if lo <= str(d)[:10] <= hi))
    days = {str(d) for d, _v in trend}
    return float(sum(v for d, v in crm["by_day"].items() if str(d) in days))


def crm_interval_coverage(crm: dict | None, wstart, wend) -> dict:
    """Does the CRM file speak for the WHOLE selected calendar interval?
    Coverage on spending days (crm_coverage) is the reconciliation
    measure: it says the ad days are answered. This is the window
    measure: a receipt for Sep 1 to Sep 2 may only call its count
    complete when the file's declared range contains both days. Days the
    declaration does not reach are absent, not zero, and the count is a
    floor, said so on the paper."""
    import datetime as _cdt
    try:
        a = _cdt.date.fromisoformat(str(wstart)[:10])
        b = _cdt.date.fromisoformat(str(wend)[:10])
    except ValueError:
        return {"covers": False, "days": 0, "answered": 0, "missing": 0, "declared": False}
    n = (b - a).days + 1 if b >= a else 0
    if not crm or not crm.get("by_day") or n <= 0:
        return {"covers": False, "days": n, "answered": 0, "missing": n, "declared": False}
    lo, hi = str(crm.get("covers_from") or "")[:10], str(crm.get("covers_to") or "")[:10]
    if lo and hi:
        answered = sum(1 for i in range(n) if lo <= (a + _cdt.timedelta(days=i)).isoformat() <= hi)
    else:
        answered = sum(1 for i in range(n) if (a + _cdt.timedelta(days=i)).isoformat() in crm["by_day"])
    return {"covers": answered == n, "days": n, "answered": answered,
            "missing": n - answered, "declared": bool(lo and hi)}


def receipt_record(**fields) -> dict:
    """The canonical record a receipt number is the digest of. Version 2
    of the paper. Every field is a plain JSON value; floats are kept
    unrounded so two computations that round to one display value stay
    two records. The verification state (verified_at, empty when no
    freshness check is recorded) is a field like any other."""
    rec = {"receipt_version": 2}
    for k, v in fields.items():
        if isinstance(v, tuple):
            v = list(v)
        rec[k] = v
    return rec


def _completeness_record(completeness: dict) -> dict:
    """The collection state as it goes into the record: plain JSON values,
    every range the panel shows, and each report's own verdict, so a view
    saved before a repair and one saved after are two records."""
    def ranges(key, src=completeness):
        return [list(m) for m in (src or {}).get(key) or []]
    reports = {}
    for name, rep in sorted(((completeness or {}).get("reports") or {}).items()):
        rep = rep or {}
        reports[str(name)] = {"state": str(rep.get("state") or "unknown"), "kind": str(rep.get("kind") or ""),
                              "tracking_from": rep.get("tracking_from"), "latest_end": rep.get("latest_end"),
                              "missing": ranges("missing", rep), "partial": ranges("partial", rep),
                              "unverified": ranges("unverified", rep),
                              "unknown_before": rep.get("unknown_before"), "unknown_after": rep.get("unknown_after")}
    rc = completeness.get("read_complete")
    return {"state": str(completeness.get("state") or "unknown"), "missing": ranges("missing"),
            "partial": ranges("partial"), "unverified": ranges("unverified"),
            "unknown_before": completeness.get("unknown_before"),
            "unknown_after": completeness.get("unknown_after"), "reports": reports,
            # Round 126 (R125-03): whether every day is proven read, which a
            # partial headline does not say on its own.
            "read_complete": rc if isinstance(rc, bool) else None}


def receipt_label(record: dict) -> str:
    """The heading a saved record is shown under, from the record alone.
    A saved view keeps its record, not its display strings, so the name is
    rebuilt the way the live view names it; a CRM count says it is one."""
    rec = record or {}
    mkey = str(rec.get("metric") or "")
    lens = str(rec.get("lens_label") or "Result")
    crm = bool(rec.get("crm"))
    if mkey == "results":
        return "Results (CRM)" if crm else lens + ("" if lens.lower().endswith("s") else "s")
    if mkey == "cpr":
        return "Cost per result (CRM)" if crm else f"Cost per {lens}"
    spec = _RECEIPT_METRICS.get(mkey)
    return (spec[0] if spec and spec[0] else _sentence(mkey.replace("_", " "))) or "Result"


def receipt_crm_note(record: dict) -> str:
    """For a saved CRM count: which import it read, from the record."""
    crm = (record or {}).get("crm") or {}
    if not crm:
        return ""
    parts = ["Counted from your own system's export, joined by date, when this view was saved."]
    if crm.get("covers_from") and crm.get("covers_to"):
        parts.append(f"The file declared {crm['covers_from']} to {crm['covers_to']}.")
    if crm.get("imported_at"):
        parts.append(f"Imported {str(crm['imported_at'])[:19]} UTC"
                     + (f", file {str(crm['file_hash'])[:8]}" if crm.get("file_hash") else "") + ".")
    return " ".join(parts)


def render_paper_receipt(slug: str, client_name: str, mkey: str,
                         data: dict, rlabel: str, wstart, wend,
                         build_sha: str = "", synced_at: str = "",
                         verified_at: str = "", completeness: dict | None = None,
                         on_record=None, repair_href: str = "",
                         follow_note: str = "", meta_cur: str = "") -> str:
    """Tier 2: the evidence behind one number, recomputed server-side.
    mkey must be in the whitelist, so arbitrary text never reaches the
    panel and a view cannot be forged by editing the address. Returns ''
    for unknown metrics.

    `synced_at` and `verified_at` are RECORDED times (the platform's last
    successful pull, the last verify run) passed in by the route; the
    panel shows them when it has them and says "Not recorded" when it does
    not. A schedule is not evidence that a run happened. Since round 125 a
    freshness check is shown as a fact and never as a stamp: it says when
    the tables were checked, not which days were read (Codex's round 124
    review, F03). Which days were read is the collection status."""
    spec = _RECEIPT_METRICS.get(mkey)
    if not spec or not data or not data.get("current"):
        return ""
    try:
        import evidence_ui as _ev  # container layout
    except ImportError:
        from portal import evidence_ui as _ev  # repo layout
    label, formula, source, valfn = spec
    cur = data["current"]
    # Round 132: the evidence writes Meta money in the ad account's own
    # currency (the currencies fetch_meta read, else the client's recorded
    # Meta currency, else no symbol and a sentence saying so). Spend in two
    # currencies is shown per currency, and a ratio over it is not computed.
    money = meta_money_of(data, meta_cur)
    if money.held and mkey in ("spend", "cpr", "cpm"):
        # Round 133: no evidence is drawn (or kept) for a money figure whose
        # currency could not be verified.
        return money.hold_card("The evidence for this figure")
    # GATE 1. "CRM-verified" is a CLAIM, so it is gated on the join and
    # nothing else -- not on a config flag, not on the table merely existing.
    # crm_verified() is the single place allowed to answer this, so the words
    # cannot reach the evidence through a route that forgot to check.
    # The CRM's counts are client wide by day: a view scoped to one
    # campaign cannot be CRM-verified, because the file cannot say which
    # campaign a signup belonged to.
    crm_line = ""
    comparison = []
    if mkey in ("results", "cpr") and crm_verified(data) and not data.get("camp"):
        source = "crm_conversions (your export) + meta_campaigns (spend)" if mkey == "cpr" else "crm_conversions (your export)"
        _c = data.get("crm") or {}
        _cov = crm_coverage(_c, data.get("trend") or [])
        _icov = crm_interval_coverage(_c, wstart, wend)
        _n = crm_count_in_window(_c, data.get("trend") or [], wstart, wend)
        _lbl = (_c.get("label") or "confirmed results").strip()
        # The reported value follows its provenance: the CRM's own count
        # for these dates, and the cost per result over it. Meta's figure
        # sits beside it, named as Meta's, so the two are never one number.
        if mkey == "results":
            label = _sentence(_lbl) + " (CRM)"
            formula = "SUM(crm_conversions.count) over every calendar day in the window"
            valfn = lambda c, rl, m, n=_n: f"{n:,.0f}"  # noqa: E731
            comparison = [(f"Meta reported ({rlabel})", f"{cur.get('results', 0):,.0f}")]
        else:
            label = f"Cost per result, {_lbl} (CRM)"
            formula = "SUM(meta_campaigns.spend) \u00f7 SUM(crm_conversions.count)"
            valfn = lambda c, rl, m, n=_n: (m(c.get('spend', 0) / n, ",.2f") if n else _NOT_AVAILABLE)  # noqa: E731
            _mc = money(cur['spend'] / cur['results'], ",.2f") if cur.get("results") else _NOT_AVAILABLE
            if money.mixed:
                _mc = "Not added"
            comparison = [(f"Meta reported cost per {rlabel}", _mc)]
        crm_line = ("CRM-verified: counted from your own system's export and joined by date, "
                    "not Meta's modeled conversions. "
                    f"All {_cov['spend_days']} spending days accounted for. "
                    + (f"The file covers every one of the window's {_icov['days']} calendar days, "
                       "including days with no ad delivery."
                       if _icov["covers"] else
                       f"The file covers {_icov['answered']} of the window's {_icov['days']} calendar days; "
                       f"the other {_icov['missing']} are outside what it declares, so they are absent, "
                       "not zero, and this count is a floor.")
                    + " Client wide daily counts: they say how many your system confirmed on each day, "
                    "not which campaign each one came from.")
        # GATE 1c. WHICH IMPORT. A re-import legitimately changes history
        # (the CRM learned something), so the same window can show two
        # different values on two different days, and both are honest. What
        # would NOT be honest is evidence that cannot say which import it
        # read. The import time and file are what stop the second view
        # looking like a forgery of the first.
        if _c.get("imported_at"):
            crm_line += (f" Imported {str(_c['imported_at'])[:19]} UTC"
                         + (f", file {_c['file_hash'][:8]}"
                            if _c.get("file_hash") else "") + ".")
    if label is None:
        label = (rlabel + ("" if rlabel.lower().endswith("s") else "s")
                 if mkey == "results" else f"Cost per {rlabel}")
    if money.mixed and mkey == "spend":
        value = money.per_currency(data.get("spend_by_currency"), " \u00b7 ")
    elif money.mixed and mkey in ("cpr", "cpm"):
        value = "Not added"
    else:
        value = valfn(cur, rlabel, money)
    cur_note = ""  # kept apart from crm_line, which also decides the CRM claim below
    if money.mixed and mkey in ("spend", "cpr", "cpm"):
        cur_note = (f"These Meta ad accounts report in {money.words}: spend is shown per currency and never "
                    "added, so a cost over it is not computed.")
    elif money.missing:
        cur_note = CURRENCY_NOT_RECORDED
    import hashlib as _h
    import datetime as _rdt
    import json as _rj
    rendered_at = _rdt.datetime.now(_rdt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    # THE REFERENCE NUMBER (round 4i, H02). It is the digest of a canonical
    # structured record of everything the view is a claim about, not of the
    # display strings. The old digest bound client, metric, dates, the lens
    # LABEL, campaign text, the formatted value, the CRM file and the sync
    # minute; two views could carry one number while differing in the raw
    # action behind the label, the unrounded operands (2,000/200 and
    # 1,000/100 both show $10.00), the build that computed them, or the
    # verification evidence. The record below binds all of that, and the
    # verification STATE is part of it, so a view shown before a freshness
    # check and one shown after it are two records. The record is exactly
    # what receipt_record() returns, so a stored copy can be recomputed and
    # compared later, and the panel shows it whole.
    _crm_rec = data.get("crm") or {}
    _crm_n = crm_count_in_window(_crm_rec, data.get("trend") or [], wstart, wend) if crm_line else None
    record = receipt_record(
        slug=slug, metric=mkey, window=(str(wstart), str(wend)), lens_label=rlabel,
        action_id=str(data.get("ra") or ""), scope=str(data.get("camp") or ""),
        operands={"spend": cur.get("spend"), "results": cur.get("results"),
                  "link_clicks": cur.get("link_clicks"), "impressions": cur.get("impressions"),
                  "crm_count": _crm_n},
        value=value, formula=formula, source=source,
        crm={"file_hash": _crm_rec.get("file_hash") or "", "imported_at": str(_crm_rec.get("imported_at") or ""),
             "covers_from": str(_crm_rec.get("covers_from") or ""), "covers_to": str(_crm_rec.get("covers_to") or "")}
        if crm_line else None,
        synced_at=synced_at, verified_at=verified_at, build=build_sha)
    # Round 124 (Codex F12, L12), widened in round 125: collection
    # completeness is its own status beside freshness, and every range the
    # panel shows is in the record, so a view saved before a repair and one
    # saved after are two records, each kept.
    if completeness is not None:
        record["completeness"] = _completeness_record(completeness)
    rid = _h.sha256(_rj.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:12].upper()
    if on_record is not None:
        try:
            on_record(rid, record)
        except Exception:  # noqa: BLE001 - keeping a copy never stops the view
            pass
    state = (completeness or {}).get("state")
    return _ev.render(record, rid, client_name=client_name, label=label, collection=completeness,
                      calculated_at=rendered_at, repair_href=repair_href if state == "incomplete" else "",
                      note=(f"{crm_line} {cur_note}".strip() if cur_note else crm_line),
                      comparison=comparison, follow_note=follow_note)


# ============================================================================
# GATE 4: THE DECISION TIMELINE
# ============================================================================
# Every reporting tool can tell you the line moved. Almost none can tell you
# what somebody DID on the day it moved, and none of them can prove the two
# numbers under the change came from the same series as the picture above it.
# That is the whole gate.
#
# Three rules hold this together:
#   1. A mark is an ANCHOR, never a verdict. Neutral colour, no impact ink.
#      A decision is not a win; the metric delta beneath it is where impact
#      is allowed to be coloured.
#   2. Before/after is RECOMPUTED at render from the same list of days the
#      chart plotted. A mark row carries no numbers, so a row cannot lie and
#      a URL cannot suggest.
#   3. The server owns every stored field. A browser sends intent; what lands
#      in BigQuery is normalised, capped, and parameterised here.

DECISION_KINDS = ("budget", "pause", "creative", "pixel", "other")
# Round 111: change log drafts become marks only after a person approves
# them, and the mark says where the draft came from.
DECISION_SOURCES = ("manual", "meta_activity", "write_log", "google_change",
                    "gtm_version", "client_note")
_BA_SPAN = 7          # days each side, matching the shortest window on offer
_BA_MIN = 3           # fewer than this on either side and we say so instead

# Which direction is GOOD, per trend metric. Spend rising is neither a win
# nor a loss, so it stays neutral -- the same judgement _delta already makes
# for the tiles. A timeline that painted every budget increase green would be
# congratulating you for spending money.
_METRIC_GOOD = {"spend": None, "results": "up", "link_clicks": "up",
                "impressions": "up", "sessions": "up", "engagedSessions": "up"}

_SOURCE_LABEL = {"manual": "logged by hand",
                 "meta_activity": "Meta activity log",
                 "write_log": "September write path",
                 "google_change": "Google Ads change history, approved",
                 "gtm_version": "Tag Manager publish, approved",
                 "client_note": "the client, approved"}


def _valid_at(at) -> str:
    """A date, or a refusal. Marks hang off a day on the chart, so a value
    that is not a day has nowhere to hang and must not reach the table."""
    txt = str(at or "").strip()[:10]
    try:
        return dt.date.fromisoformat(txt).isoformat()
    except ValueError:
        raise ValueError("a mark needs a real date (YYYY-MM-DD)") from None


def fetch_decisions(slug: str, token: str, start, end) -> list[dict]:
    """Marks for this client inside this window, oldest first.

    Every field is read out by NAME into a fresh dict. Nothing a row happens
    to carry can ride along into the renderer, which is what keeps a stored
    row from ever supplying its own before/after.
    """
    # Round 112: `at` is a reserved word in BigQuery's SQL, so every
    # statement on this table quotes it. Unquoted, the read failed with a
    # syntax error and the Brain page said "could not be read (RuntimeError)"
    # (the collector has always quoted it; the portal never did).
    sql = (f"SELECT decision_id, CAST(`at` AS STRING) AS `at`, kind, title, "
           f"       detail, source, entity_id, plan_id, created_by "
           f"FROM `{GCP_PROJECT}.{BQ_DATASET}.decisions` "
           f"WHERE client_slug=@slug AND `at` BETWEEN @start AND @end "
           f"ORDER BY `at`, created_at")
    rows = _rows(sql, [_p("slug", slug), _p("start", start, "DATE"),
                       _p("end", end, "DATE")], token)
    out = []
    for i, r in enumerate(rows, 1):
        kind = (r.get("kind") or "other").strip().lower()
        src = (r.get("source") or "manual").strip().lower()
        out.append({
            "id": r.get("decision_id") or f"d{i}",
            "n": i,
            "at": r.get("at") or "",
            "kind": kind if kind in DECISION_KINDS else "other",
            "title": r.get("title") or "",
            "detail": r.get("detail") or "",
            "source": src if src in DECISION_SOURCES else "manual",
            "entity_id": r.get("entity_id") or "",
            "plan_id": r.get("plan_id") or "",
            "created_by": r.get("created_by") or "",
        })
    return out


def fetch_writes(slug: str, token: str, start, end, limit: int = 200, *, oldest_first: bool = False,
                 after: tuple | None = None) -> list[dict]:
    """Round 119: the write path's own receipts (src/write/audit.py), the
    changes this system APPLIED in the client's account inside the window,
    newest first. The first reader write_log has ever had.

    The payload column can hold a whole mutate body; only its head is read,
    which is where the operation type and a status change sit. The time
    filter is on `ts` itself so the partition is pruned.

    Round 123 (Codex F05): oldest_first pages through the whole window in a
    stable order, the row's time to the microsecond and then its action and
    receipts, from `after` = (us, key) of the last row of the previous
    page (each row carries both), so a backlog of any size drains and two
    rows written in the same microsecond are neither skipped nor read
    twice."""
    params = [_p("slug", slug), _p("start", start, "DATE"), _p("end", end, "DATE")]
    order = "ts DESC"
    cursor = ""
    if oldest_first:
        order = "us, k"
        if after:
            cursor = "  AND (UNIX_MICROS(ts) > @a_us OR (UNIX_MICROS(ts) = @a_us AND " \
                     "CONCAT(action, '|', IFNULL(resource_names, '')) > @a_k)) "
            params += [_p("a_us", int(after[0]), "INT64"), _p("a_k", str(after[1]))]
    sql = (f"SELECT CAST(ts AS STRING) AS ts, UNIX_MICROS(ts) AS us, "
           f"       CONCAT(action, '|', IFNULL(resource_names, '')) AS k, run_id, action, status, resource_names, "
           f"       SUBSTR(IFNULL(payload, ''), 1, 4000) AS payload, message, actor "
           f"FROM `{GCP_PROJECT}.{BQ_DATASET}.write_log` "
           f"WHERE client_slug=@slug AND status='APPLIED' "
           f"  AND ts >= TIMESTAMP(@start) AND ts < TIMESTAMP(DATE_ADD(@end, INTERVAL 1 DAY)) "
           f"{cursor}"
           f"ORDER BY {order} LIMIT {max(1, min(int(limit), 500))}")
    return _rows(sql, params, token)


# Round 513 (circles audit Oct 24, rank 10): the write_log rows no reader
# had. A write the guards refused, Google refused or failed on, Google's own
# check refused, one sent and read back absent (FAILED, the land passes), or
# one kept only in September (LOCAL), so a failed write
# reaches a person. Newest first, across clients, for September's staff.
FAILED_WRITE_STATUSES = ("REFUSED", "ERROR", "VALIDATE_ERROR", "FAILED", "LOCAL")   # FAILED: review R513-B1


def fetch_failed_writes(token: str, days: int = 7, limit: int = 100, slug: str | None = None,
                        statuses: tuple | None = None) -> list[dict]:
    """write_log rows in FAILED_WRITE_STATUSES from the last `days` days
    (1 to 30), newest first, at most `limit` (1 to 200). The payload is never
    read; the message is shown as the writer recorded it (Google's or the
    guard's sentence, or the error).

    Round 515 (circles audit Oct 24, rank 9): `slug` narrows the read to one
    client's rows, as a query parameter, for that client's Manage page. An
    empty slug is refused rather than read as every client."""
    days = max(1, min(int(days), 30))
    limit = max(1, min(int(limit), 200))
    # Round 663: a caller may narrow the statuses (the Brain's notice reads
    # only real failures); each must be one of these, never free text.
    wanted = tuple(statuses) if statuses else FAILED_WRITE_STATUSES
    if not wanted or any(s_ not in FAILED_WRITE_STATUSES for s_ in wanted):
        raise ValueError("statuses must be among FAILED_WRITE_STATUSES")
    statuses = ", ".join(f"'{s_}'" for s_ in wanted)
    params: list = []
    one_client = ""
    if slug is not None:
        if not str(slug).strip():
            raise ValueError("a client read needs a client")
        one_client = "  AND client_slug = @slug "
        params = [_p("slug", str(slug))]
    sql = (f"SELECT CAST(ts AS STRING) AS ts, client_slug, action, status, "
           f"       SUBSTR(IFNULL(message, ''), 1, 600) AS message, actor, run_id "
           f"FROM `{GCP_PROJECT}.{BQ_DATASET}.write_log` "
           f"WHERE status IN ({statuses}) "
           f"  AND ts >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {days} DAY) "
           f"{one_client}"
           f"ORDER BY ts DESC LIMIT {limit}")
    return _rows(sql, params, token)


DECISIONS_DDL = (
    "decision_id STRING, client_slug STRING, `at` DATE, kind STRING, "
    "title STRING, detail STRING, source STRING, entity_id STRING, "
    "plan_id STRING, created_by STRING, created_at TIMESTAMP")


def _ensure_decisions(token: str) -> None:
    """Make the table exist before the first mark, not after the next 5 AM run.

    The pipeline creates every table it loads, but the timeline is the one
    table a HUMAN writes to first, and it can be written to hours before the
    next sync. Without this, the very first mark somebody logs disappears
    into a "table not found" and the feature looks broken on the day it
    ships. DDL, so it scans nothing and is a no-op every time after the
    first. The column list is asserted against src/load_bq.py by the tests,
    so the two cannot drift apart in silence.
    """
    _rows(f"CREATE TABLE IF NOT EXISTS "
          f"`{GCP_PROJECT}.{BQ_DATASET}.decisions` ({DECISIONS_DDL})",
          [], token)


class PublicationInFlight(RuntimeError):
    """An earlier attempt's warehouse job for this publication is still
    running; nothing was written by this call."""


class PublicationFenced(RuntimeError):
    """A newer owner fenced this attempt's job id before it could run;
    nothing was written by this call."""


FENCE_SQL = "SELECT 'september publication fence' AS fence"


def _mark_job_id(did: str, epoch: int) -> str:
    return f"sept_mark_{did}_e{int(epoch)}"


def _bq_job(sql: str, params: list, token: str, job_id: str) -> tuple:
    """Submit one statement as a BigQuery job with a FIXED id (round 113,
    Codex R01). BigQuery refuses a second job with the same id (409), so a
    job id can run at most once: ('created', job) when this call made it,
    ('existing', job) when it already existed (a retry, or a fence)."""
    headers = {"Authorization": f"Bearer {token}"}
    base = f"https://bigquery.googleapis.com/bigquery/v2/projects/{GCP_PROJECT}"
    location = os.environ.get("BQ_LOCATION", "US")
    body = {"jobReference": {"projectId": GCP_PROJECT, "jobId": job_id, "location": location},
            "configuration": {"query": {"query": sql, "useLegacySql": False, "parameterMode": "NAMED",
                                        "queryParameters": params,
                                        "maximumBytesBilled": str(MAX_BYTES)}}}
    r = requests.post(f"{base}/jobs", headers=headers, json=body, timeout=60)
    if getattr(r, "status_code", 200) == 409:
        return "existing", _bq_job_get(job_id, token)
    out = r.json()
    if getattr(r, "status_code", 200) >= 300 or "error" in out:
        raise RuntimeError(((out.get("error") or {}).get("message") or "BigQuery job refused")[:300])
    return "created", out


def _bq_job_get(job_id: str, token: str) -> dict:
    base = f"https://bigquery.googleapis.com/bigquery/v2/projects/{GCP_PROJECT}"
    out = requests.get(f"{base}/jobs/{job_id}", params={"location": os.environ.get("BQ_LOCATION", "US")},
                       headers={"Authorization": f"Bearer {token}"}, timeout=60).json()
    if "error" in out:
        raise RuntimeError((out["error"].get("message") or "BigQuery job read failed")[:300])
    return out


def _bq_job_wait(job: dict, token: str, budget_s: float = 50.0) -> dict:
    import time as _t
    deadline = _t.monotonic() + budget_s
    job_id = (job.get("jobReference") or {}).get("jobId", "")
    while ((job.get("status") or {}).get("state") != "DONE"):
        if not job_id or _t.monotonic() > deadline:
            return job
        _t.sleep(0.5)
        job = _bq_job_get(job_id, token)
    return job


def _job_query(job: dict) -> str:
    return str(((job.get("configuration") or {}).get("query") or {}).get("query") or "").strip()


def insert_decision(slug: str, token: str, at, kind: str, title: str,
                    detail: str = "", source: str = "manual",
                    entity_id: str = "", plan_id: str = "",
                    created_by: str = "", decision_id: str = "", job_epoch: int | None = None) -> str:
    """Write one mark. Returns its id.

    This is the only way a mark is created, and it is reachable only from a
    POST. There is no GET that writes, so no URL anybody can paste, forward
    or tamper with puts a mark on a client's timeline.

    Round 112 (Codex R01): a caller that passes a stable `decision_id` gets
    a MERGE on that id, which makes replays IN SEQUENCE land one mark. It
    does not stop two concurrent MERGEs on an absent row from both
    inserting (Codex, round 112 review), so round 113 adds `job_epoch`:
    the caller owns epoch n of the publication (change_drafts.claim, an
    atomic create), and the write runs as a BigQuery job with the fixed id
    sept_mark_<id>_e<n> after every earlier epoch's id has been fenced.
    Concurrency is controlled by job id uniqueness, not by checking for a
    row first. Callers without an epoch (a person's one off mark) keep the
    plain path.
    """
    at = _valid_at(at)
    kind = (kind or "other").strip().lower()
    if kind not in DECISION_KINDS:
        kind = "other"
    if source not in DECISION_SOURCES:
        source = "manual"
    title = " ".join((title or "").split())[:160]
    if not title:
        raise ValueError("a mark needs a title")
    detail = (detail or "").strip()[:1000]
    stable = bool(decision_id)
    did = str(decision_id)[:64] if stable else os.urandom(8).hex()
    _ensure_decisions(token)
    cols = ("(decision_id, client_slug, `at`, kind, title, detail, source, "
            " entity_id, plan_id, created_by, created_at) ")
    vals = ("VALUES (@did, @slug, @at, @kind, @title, @detail, @source, "
            "        @entity, @plan, @by, CURRENT_TIMESTAMP())")
    if stable:
        sql = (f"MERGE `{GCP_PROJECT}.{BQ_DATASET}.decisions` T "
               f"USING (SELECT @did AS decision_id, @slug AS client_slug) S "
               f"ON T.decision_id = S.decision_id AND T.client_slug = S.client_slug "
               f"WHEN NOT MATCHED THEN INSERT " + cols + vals)
    else:
        sql = f"INSERT INTO `{GCP_PROJECT}.{BQ_DATASET}.decisions` " + cols + vals
    params = [_p("did", did), _p("slug", slug), _p("at", at, "DATE"),
              _p("kind", kind), _p("title", title), _p("detail", detail),
              _p("source", source), _p("entity", entity_id[:120]),
              _p("plan", plan_id[:120]), _p("by", created_by[:160])]
    if not (stable and job_epoch):
        _rows(sql, params, token)
        return did
    # Round 113 (Codex R01): an owned publication. Every earlier epoch's job
    # id is fenced first: taking it with a no op job means an old owner that
    # has not started can never start; finding it taken tells us what that
    # owner did. Then this epoch's write runs under its own fixed job id, so
    # a retry of this same epoch attaches to the job instead of running a
    # second one. Two concurrent MERGEs can no longer both insert, because
    # only one job per epoch can exist and a new epoch waits on the last.
    for e in range(1, int(job_epoch)):
        how, job = _bq_job(FENCE_SQL, [], token, _mark_job_id(did, e))
        if how == "created" or _job_query(job) == FENCE_SQL:
            continue
        state = (job.get("status") or {})
        if state.get("state") != "DONE":
            raise PublicationInFlight(f"attempt {e} of this publication is still running")
        if not state.get("errorResult"):
            # An earlier attempt's write finished: published, nothing more to write.
            read_cache_clear()
            _snap_bump(_scope_of(params))
            return did
    how, job = _bq_job(sql, params, token, _mark_job_id(did, job_epoch))
    if how == "existing" and _job_query(job) == FENCE_SQL:
        raise PublicationFenced("a newer attempt took over this publication")
    job = _bq_job_wait(job, token)
    status = job.get("status") or {}
    if status.get("state") != "DONE":
        raise PublicationInFlight("the mark write is still running; the next attempt reconciles it")
    if status.get("errorResult"):
        raise RuntimeError((status["errorResult"].get("message") or "BigQuery error")[:300])
    read_cache_clear()
    _snap_bump(_scope_of(params))
    return did


def _before_after(series: list, metric: str, at: str,
                  span: int = _BA_SPAN) -> dict:
    """Before and after for one mark, off THE SAME series the chart drew.

    Not a second query. If these numbers came from their own trip to
    BigQuery they could disagree with the line they are printed under, and a
    timeline that argues with its own chart is worse than no timeline.

    The day of the change counts as AFTER. A budget edit at 10am moves that
    day's spend; filing it under `before` would credit the old setting with
    hours it never ran.
    """
    vals = sorted((str(d), float((v[metric] if isinstance(v, dict) else v) or 0))
                  for d, v in series)
    at = str(at)
    before = [v for d, v in vals if d < at][-span:]
    after = [v for d, v in vals if d >= at][:span]
    nb, na = len(before), len(after)
    ab = sum(before) / nb if nb else 0.0
    aa = sum(after) / na if na else 0.0
    return {"nb": nb, "na": na, "avg_before": ab, "avg_after": aa,
            "pct": (((aa - ab) / ab * 100) if ab else None),
            "enough": nb >= _BA_MIN and na >= _BA_MIN}


def _ba_delta(pct, good) -> str:
    """Glyph and word first, colour second -- the same contract as _delta."""
    if pct is None:
        return "<span class='d flat'>no baseline before this mark</span>"
    if abs(pct) < 0.5:
        return "<span class='d flat'>&#9644; flat</span>"
    up = pct > 0
    cls = "flat" if good is None else ("up" if (up == (good == "up")) else "down")
    return (f"<span class='d {cls}'>{'&#9650;' if up else '&#9660;'} "
            f"{abs(pct):.0f}% {'up' if up else 'down'}</span>")


def _mark_form(action: str, hidden: str, token: str, default_at: str) -> str:
    if not action or not token:
        return ""
    opts = "".join(f"<option value='{k}'>{k}</option>" for k in DECISION_KINDS)
    return (
        f"<details class='addmk'><summary>Add a mark</summary>"
        f"<form method='post' action='{html.escape(action)}'>{hidden}"
        f"<input type='hidden' name='t' value='{html.escape(token)}'>"
        f"<div class='mkgrid'>"
        f"<label>Date<input type='date' name='at' required "
        f"value='{html.escape(default_at)}'></label>"
        f"<label>Kind<select name='kind'>{opts}</select></label>"
        f"<label class='wide'>What changed<input type='text' name='title' "
        f"required maxlength='160' placeholder='Raised budget on Prospecting "
        f"to $400/day'></label>"
        f"<label class='wide'>Why<textarea name='detail' rows='2' "
        f"maxlength='1000' placeholder='Optional. The reasoning you will "
        f"want back in three months.'></textarea></label>"
        f"</div><button class='btn' type='submit'>Log this decision</button>"
        f"</form>"
        f"<p class='foot'>A mark records what a person did. It never changes "
        f"a number on this page &mdash; the before and after are read back "
        f"out of the same days the chart above already plotted.</p>"
        f"</details>")


def render_decisions(marks: list, series: list, metric: str, mlabel: str,
                     can_mark: bool = False, action: str = "",
                     hidden: str = "", token: str = "",
                     default_at: str = "", err: str = "") -> str:
    """The timeline under the chart it annotates."""
    good = _METRIC_GOOD.get(metric, "up")
    form = _mark_form(action, hidden, token, default_at) if can_mark else ""
    # A write that failed says so. A decision log that quietly loses a
    # decision is worse than no log at all: the gap reads as "nothing
    # happened that day", which is the one thing it definitely is not.
    if err:
        form = ("<p class='mkerr'>" + (
            "That mark needs a real date and a short description of what "
            "changed. Nothing was saved." if err == "bad" else
            "The mark could not be saved just now. Nothing was written, so "
            "try again in a minute rather than assuming it landed.")
            + "</p>") + form
    days = {str(d) for d, _ in series}

    if not marks:
        return ("<div class='card'><h3 style='margin-top:0'>Decisions</h3>"
                "<p class='muted'>No logged decisions in this window.</p>"
                + form + "</div>")

    items = ""
    for m in marks:
        ba = _before_after(series, metric, m["at"])
        on_chart = str(m["at"]) in days
        if not ba["enough"]:
            why = ("too early to judge &mdash; "
                   f"{ba['na']} day{'' if ba['na'] == 1 else 's'} of data "
                   f"since" if ba["na"] < _BA_MIN else
                   f"only {ba['nb']} day{'' if ba['nb'] == 1 else 's'} "
                   f"of history before this")
            read = f"<span class='d flat'>{why}</span>"
        else:
            read = (f"{mlabel.lower()} averaged "
                    f"<b class='mono'>{_num(ba['avg_before'])}</b> a day over "
                    f"the {ba['nb']} days before, "
                    f"<b class='mono'>{_num(ba['avg_after'])}</b> a day over "
                    f"the {ba['na']} since &nbsp;{_ba_delta(ba['pct'], good)}")
        by = (f" &middot; {html.escape(m['created_by'])}"
              if m.get("created_by") else "")
        detail = (f"<p class='mkwhy'>{html.escape(m['detail'])}</p>"
                  if m.get("detail") else "")
        off = ("" if on_chart else
               " <span class='mkoff'>outside the charted days</span>")
        items += (
            f"<li class='mk' id='mk-{html.escape(str(m['id']))}'>"
            f"<span class='mkn'>{html.escape(str(m['n']))}</span>"
            f"<div class='mkbody'><b>{html.escape(m['title'])}</b> "
            f"<span class='kindchip'>{html.escape(m['kind'])}</span>{off}"
            f"<p class='mkmeta'>{html.escape(m['at'])} &middot; "
            f"{_SOURCE_LABEL.get(m['source'], m['source'])}{by}</p>"
            f"{detail}<p class='mkba'>{read}</p></div></li>")

    return (
        "<div class='card'><h3 style='margin-top:0'>Decisions</h3>"
        f"<ol class='mks'>{items}</ol>"
        f"<p class='foot'>Before and after are read from the same {len(series)} "
        f"days the chart above plots, at the metric it is currently showing "
        f"({html.escape(mlabel.lower())}), up to {_BA_SPAN} days each side. "
        f"The day of the change counts as after, because a change made that "
        f"morning was already running that afternoon. A mark records what "
        f"somebody did; it never moves a number.</p>"
        + form + "</div>")


# ============================================================================
# GATE 1: CRM CONVERSION INGESTION
# ============================================================================
# The homepage receipt wants to say "counts CRM-verified signups only, not
# Meta's modeled conversions." Today that sentence has nothing behind it.
# This is the join that makes it a query instead of a claim.
#
# The privacy design is the DATE GRAIN, and it is not a limitation we are
# apologising for. A daily count cannot identify anybody, so this table can
# carry the one number the ad platforms cannot supply -- what actually turned
# out to be real -- without ever holding a person. There is no email, phone,
# name, address or zip column, and no way to add one by accident: the
# importer reads ONLY the columns somebody explicitly mapped, and refuses to
# map a column whose header looks like a person.
#
# The other rule, inherited from the loader: a day with Meta data and no CRM
# row is ABSENT, never zero. Zero is a claim that nothing converted. Absent
# is the truth, which is that we were not told.

# Column headers we refuse to map, whatever a person clicks. The mapper only
# ever reads mapped columns, so this is a second lock on the same door -- it
# exists because the first lock depends on somebody choosing correctly.
# Unambiguous person-fields: if a header CONTAINS one of these, it is a
# person, whatever else is in the name.
_PII_HEADERS = (
    "email", "e_mail", "phone", "tel", "mobile", "cell", "address",
    "street", "city", "zip", "postal", "postcode", "ssn", "dob",
    "birth", "ip_address", "first_name", "last_name", "full_name",
    "customer_name", "contact_name", "user_name", "username", "person",
    "recipient", "subscriber", "household",
)
# Bare words that mean a person on their own but are innocent as part of a
# longer name. "name" alone is somebody; "campaign_name" is not, and
# refusing that would be a false alarm that teaches people to ignore this.
_PII_EXACT = ("name", "customer", "contact", "user", "lead", "client",
              "member", "donor", "patient", "student")

CRM_EACH_ROW = "__each_row__"   # "this file has one row per conversion"


def _pii_header(col: str) -> bool:
    c = (col or "").strip().lower().replace(" ", "_").replace("-", "_")
    return c in _PII_EXACT or any(h in c for h in _PII_HEADERS)


def _crm_date(raw: str) -> str:
    """A date, or ''. Ambiguity is refused rather than guessed.

    ISO and unambiguous US forms only. A file written as 03/04/2026 could be
    March or April and there is no honest way to pick, so anything that is
    not clearly one of these is reported as a bad row rather than quietly
    landing on the wrong day.
    """
    t = (raw or "").strip()
    if not t:
        return ""
    t = t.split("T")[0].split(" ")[0]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y"):
        try:
            return dt.datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def _crm_num(raw: str) -> float | None:
    t = (raw or "").strip().replace(",", "").replace("$", "").strip()
    if not t:
        return None
    try:
        v = float(t)
    except ValueError:
        return None
    return v if (math.isfinite(v) and v >= 0) else None


def parse_crm_csv(text: str, date_col: str, count_col: str,
                  value_col: str = "", campaign_col: str = "",
                  max_rows: int = 20000) -> tuple[list[dict], dict]:
    """CSV in, daily totals out. Returns (rows, report).

    Two shapes are supported because CRMs export both: a file that already
    has a count per day, and a file with one row per conversion. The second
    is the common one, and forcing somebody to pivot it in Excel first is
    how a weekend-scale feature stops getting used by the second weekend.

    Nothing but the mapped columns is ever read, so whatever else the export
    carries -- and a CRM export carries plenty -- cannot reach the table.
    """
    rep = {"read": 0, "kept": 0, "bad_date": 0, "bad_count": 0, "days": 0,
           "errors": []}
    if _pii_header(date_col) or _pii_header(count_col) or \
            _pii_header(value_col) or _pii_header(campaign_col):
        rep["errors"].append(
            "That column looks like it holds personal data. This table is "
            "daily counts only -- map the date and the count, nothing else.")
        return [], rep
    try:
        rdr = csv.DictReader(_io.StringIO(text))
        headers = [h.strip() for h in (rdr.fieldnames or [])]
    except Exception:  # noqa: BLE001
        rep["errors"].append("That file could not be read as CSV.")
        return [], rep
    if not headers:
        rep["errors"].append("That file has no header row.")
        return [], rep

    def _find(want):
        w = (want or "").strip().lower()
        for h in headers:
            if h.strip().lower() == w:
                return h
        return None

    dcol = _find(date_col)
    if not dcol:
        rep["errors"].append(f"No column named {date_col!r} in that file.")
        return [], rep
    ccol = None if count_col == CRM_EACH_ROW else _find(count_col)
    if count_col != CRM_EACH_ROW and not ccol:
        rep["errors"].append(f"No column named {count_col!r} in that file.")
        return [], rep
    vcol, mcol = _find(value_col), _find(campaign_col)

    agg: dict[tuple, dict] = {}
    for row in rdr:
        rep["read"] += 1
        if rep["read"] > max_rows:
            rep["errors"].append(
                f"Stopped at {max_rows:,} rows. Split the file, or "
                f"pre-aggregate it to one row per day.")
            break
        d = _crm_date(row.get(dcol, ""))
        if not d:
            rep["bad_date"] += 1
            continue
        if ccol is None:
            c = 1.0
        else:
            c = _crm_num(row.get(ccol, ""))
            if c is None:
                rep["bad_count"] += 1
                continue
        camp = (row.get(mcol) or "").strip()[:200] if mcol else ""
        key = (d, camp)
        bucket = agg.setdefault(key, {"date": d, "campaign_name": camp,
                                      "count": 0.0, "value": 0.0})
        bucket["count"] += c
        if vcol:
            v = _crm_num(row.get(vcol, ""))
            if v is not None:
                bucket["value"] += v
        rep["kept"] += 1

    rows = sorted(agg.values(), key=lambda r: (r["date"], r["campaign_name"]))
    rep["days"] = len({r["date"] for r in rows})
    return rows, rep


def replace_crm_window(slug: str, token: str, rows: list[dict],
                       source: str = "csv", label: str = "",
                       covers_from: str = "", covers_to: str = "",
                       file_hash: str = "") -> int:
    """Idempotent by DAY: replaces exactly the days the file covers.

    Two rules carried over from the pipeline loader, for the same reasons.
    ABSENCE OF EVIDENCE NEVER DESTROYS EVIDENCE -- an empty parse returns
    before touching the table, so a mis-mapped column cannot erase a good
    import. And the delete is scoped to the dates PRESENT IN THIS FILE, so
    re-uploading April does not silently wipe March.
    """
    if not rows:
        return 0
    _ensure_crm(token)
    full = f"`{GCP_PROJECT}.{BQ_DATASET}.crm_conversions`"
    # GATE 1c. The delete is scoped to the DECLARED RANGE, not to the days
    # that happen to carry rows. This is a correctness fix that falls out of
    # the range: if a lead counted last week is rejected this week, that day
    # now has no row, and a row-scoped delete would leave the stale count
    # standing forever. The file is authoritative for the span it covers.
    # Row-scoped remains the fallback for a payload with no declared range.
    if covers_from and covers_to:
        _rows(f"DELETE FROM {full} WHERE client_slug=@slug "
              f"AND date BETWEEN @lo AND @hi",
              [_p("slug", slug), _p("lo", covers_from, "DATE"),
               _p("hi", covers_to, "DATE")], token)
    else:
        days = sorted({r["date"] for r in rows})
        _rows(f"DELETE FROM {full} WHERE client_slug=@slug "
              f"AND date IN UNNEST(@days)",
              [_p("slug", slug), _parr("days", days, "DATE")], token)

    label = (label or "").strip()[:120]
    source = source if source in ("csv", "webhook") else "csv"
    written = 0
    for i in range(0, len(rows), 200):     # chunked: parameters, never text
        chunk = rows[i:i + 200]
        vals, params = [], [_p("slug", slug), _p("src", source),
                            _p("lbl", label), _p("fh", file_hash[:64]),
                            _p("lo", covers_from or rows[0]["date"], "DATE"),
                            _p("hi", covers_to or rows[-1]["date"], "DATE")]
        for j, r in enumerate(chunk):
            vals.append(f"(@d{j}, @slug, @c{j}, @v{j}, @m{j}, '', @src, @lbl, "
                        f"CURRENT_TIMESTAMP(), @lo, @hi, @fh)")
            params += [_p(f"d{j}", r["date"], "DATE"),
                       _p(f"c{j}", r.get("count") or 0, "FLOAT64"),
                       _p(f"v{j}", r.get("value") or 0, "FLOAT64"),
                       _p(f"m{j}", r.get("campaign_name") or "")]
        _rows(f"INSERT INTO {full} (date, client_slug, count, value, "
              f"campaign_name, campaign_id, source, label, imported_at, "
              f"covers_from, covers_to, file_hash) "
              f"VALUES {', '.join(vals)}", params, token)
        written += len(chunk)
    return written


CRM_DDL = ("date DATE, client_slug STRING, count FLOAT64, value FLOAT64, "
           "campaign_name STRING, campaign_id STRING, source STRING, "
           "label STRING, imported_at TIMESTAMP, covers_from DATE, "
           "covers_to DATE, file_hash STRING")


def _ensure_crm(token: str) -> None:
    """Same reason as the decisions table: the first import happens when a
    human uploads a file, which can be hours before the next sync would
    create it. Column list is asserted against src/load_bq.py by the tests."""
    _rows(f"CREATE TABLE IF NOT EXISTS "
          f"`{GCP_PROJECT}.{BQ_DATASET}.crm_conversions` ({CRM_DDL})",
          [], token)


def fetch_crm(slug: str, token: str, start, end) -> dict | None:
    """CRM rows for this window, by day. None when this client has none.

    None and zero are different answers and the difference is the whole
    gate: None means nobody told us, zero would mean nothing converted.
    """
    rows = _rows(
        f"SELECT CAST(date AS STRING) AS d, SUM(count) AS c, SUM(value) AS v, "
        f"       ANY_VALUE(label) AS lbl, ANY_VALUE(source) AS src, "
        f"       CAST(MIN(covers_from) AS STRING) AS lo, "
        f"       CAST(MAX(covers_to) AS STRING) AS hi, "
        f"       CAST(MAX(imported_at) AS STRING) AS imp, "
        f"       ANY_VALUE(file_hash) AS fh "
        f"FROM `{GCP_PROJECT}.{BQ_DATASET}.crm_conversions` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end "
        f"GROUP BY d ORDER BY d",
        [_p("slug", slug), _p("start", start, "DATE"), _p("end", end, "DATE")],
        token)
    if not rows:
        return None
    by_day = {r["d"]: float(r["c"] or 0) for r in rows}
    return {"by_day": by_day,
            "total": sum(by_day.values()),
            "value": sum(float(r["v"] or 0) for r in rows),
            "label": (rows[0].get("lbl") or "").strip(),
            "source": (rows[0].get("src") or "csv").strip(),
            "first": rows[0]["d"], "last": rows[-1]["d"],
            # The declared range, widened across every import in the window.
            "covers_from": min((r["lo"] for r in rows if r.get("lo")),
                               default=""),
            "covers_to": max((r["hi"] for r in rows if r.get("hi")),
                             default=""),
            "imported_at": max((r["imp"] for r in rows if r.get("imp")),
                               default=""),
            "file_hash": (rows[0].get("fh") or "")}


def fetch_redactions(slug: str, token: str, days: int = 30) -> list[dict] | None:
    """What the tag did NOT store, for the admin page (CRM spec §4, §13).

    Layer 1 rows carry the matching token (`ebt`, `eligib*`), never the
    field name, because on HIT a field name like `ebt_case_number` is
    itself sensitive. Layer 2 rows carry the field name and the pattern,
    because the point is to catch a scheduling field being eaten, and the
    value is never anywhere. None when the table does not exist yet,
    which is a different answer from "nothing redacted".
    """
    try:
        rows = _rows(
            f"SELECT layer, key, pattern, SUM(n) AS n, CAST(MAX(ts) AS STRING) AS last "
            f"FROM `{GCP_PROJECT}.{BQ_DATASET}.crm_redactions` "
            f"WHERE client_slug=@slug AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL @days DAY) "
            f"GROUP BY layer, key, pattern ORDER BY layer, n DESC, key",
            [_p("slug", slug), _p("days", int(days), "INT64")], token)
    except Exception:  # noqa: BLE001
        return None
    return [{"layer": int(r["layer"] or 0), "key": r["key"] or "", "pattern": r["pattern"] or "",
             "n": int(float(r["n"] or 0)), "last": (r["last"] or "")[:19]} for r in rows]


def fetch_campaign_names(slug: str, token: str, days: int = 400) -> dict[str, str]:
    """Campaign id -> name from the reporting rows, every platform. A
    Google Ads URL template passes the campaign ID as utm_campaign; the
    CRM shows the name a person would recognise. Empty on any failure:
    the id still renders."""
    try:
        rows = _rows(
            f"SELECT campaign_id, ANY_VALUE(campaign_name) AS campaign_name "
            f"FROM `{GCP_PROJECT}.{BQ_DATASET}.norm_performance` "
            f"WHERE client_slug=@slug AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL @days DAY) "
            f"  AND campaign_id IS NOT NULL AND campaign_name IS NOT NULL "
            f"GROUP BY campaign_id",
            [_p("slug", slug), _p("days", int(days), "INT64")], token)
    except Exception:  # noqa: BLE001
        return {}
    return {str(r["campaign_id"]): str(r["campaign_name"]) for r in rows if r.get("campaign_id")}


def render_redactions(rows: list[dict] | None, days: int = 30) -> str:
    """The card. Nothing here can carry a value: the query never selects one."""
    head = ("<div class='card'><h2 style='font-size:1.05rem'>What the tag did not store</h2>"
            "<p class='muted'>Every field the collector dropped in the last "
            f"{days} days, by rule. Layer 1 is the exclusion list and shows the "
            "rule that fired, never the field. Layer 2 is value detection "
            "(card, SSN, date of birth, street address) and shows the field, "
            "never the value. A pattern firing a hundred times on one field is "
            "a scheduling date being eaten; that is what this card is for.</p>")
    if rows is None:
        return head + "<p class='muted'>No collector data yet. The counters appear once the tag is live.</p></div>"
    if not rows:
        return head + "<p class='muted'>Nothing redacted in this window.</p></div>"
    l1 = [r for r in rows if r["layer"] == 1]
    l2 = [r for r in rows if r["layer"] == 2]
    out = [head]
    if l1:
        out.append("<h3 style='font-size:.85rem;margin:14px 0 6px'>Layer 1 &middot; exclusion list</h3>"
                   "<table class='tbl'><tr><th>rule</th><th>dropped</th><th>last</th></tr>")
        for r in l1:
            out.append(f"<tr><td><code>{html.escape(r['key'])}</code></td><td>{r['n']:,}</td>"
                       f"<td class='muted'>{html.escape(r['last'])}</td></tr>")
        out.append("</table>")
    if l2:
        out.append("<h3 style='font-size:.85rem;margin:14px 0 6px'>Layer 2 &middot; value patterns</h3>"
                   "<table class='tbl'><tr><th>field</th><th>pattern</th><th>dropped</th><th>last</th></tr>")
        for r in l2:
            hot = " style='color:var(--warn)'" if r["n"] >= 50 else ""
            out.append(f"<tr{hot}><td><code>{html.escape(r['key'])}</code></td><td>{html.escape(r['pattern'])}</td>"
                       f"<td>{r['n']:,}</td><td class='muted'>{html.escape(r['last'])}</td></tr>")
        out.append("</table>")
    out.append("</div>")
    return "".join(out)


def crm_coverage(crm: dict | None, trend: list) -> dict:
    """Which spending days the CRM actually speaks for.

    GATE 1c. The first version asked "does every spending day have a CRM
    row", and that question can never be answered yes. A CRM export does
    not emit a row for a day that had no conversions, so a correct file
    would leave the gate dark forever -- the client could upload the truth
    and never earn the words. Cursor caught it; the fix is below.

    A row is not the only way to answer for a day. The DECLARED RANGE --
    the span the file itself covered, read from its date column across
    every row including the ones the status filter excluded -- answers for
    every day inside it. Inside the range, no row means a real zero: the
    file looked at that day and reported nothing. Outside the range the day
    is genuinely unknown, and stays unknown.

    That keeps "absent is never zero" intact where it belongs (outside the
    declaration) and retires it where it was wrong (inside it).
    """
    spend_days = {str(d) for d, v in trend
                  if (v.get("spend", 0) if isinstance(v, dict) else v)}
    n = len(spend_days)
    if not crm or not crm.get("by_day"):
        return {"covers": False, "spend_days": n, "answered": 0,
                "unknown": n, "with_rows": 0, "declared": False,
                "covers_from": "", "covers_to": ""}
    lo, hi = str(crm.get("covers_from") or ""), str(crm.get("covers_to") or "")
    with_rows = len(spend_days & set(crm["by_day"]))
    if lo and hi:
        answered = {d for d in spend_days if lo <= d <= hi}
    else:
        # Legacy rows imported before the declaration existed. They can
        # still be shown, but they may not claim to answer for a day they
        # merely failed to mention.
        answered = spend_days & set(crm["by_day"])
    return {"covers": bool(spend_days) and len(answered) == n,
            "spend_days": n, "answered": len(answered),
            "unknown": n - len(answered), "with_rows": with_rows,
            "declared": bool(lo and hi), "covers_from": lo, "covers_to": hi}


def crm_verified(data: dict | None) -> bool:
    """THE gate. The only place allowed to answer 'may we say CRM-verified'.

    Every caller asks this rather than checking rows itself, so the words
    cannot leak onto a page through a route that forgot to look.
    """
    if not data:
        return False
    crm = data.get("crm")
    if not crm:
        return False
    cov = crm_coverage(crm, data.get("trend") or [])
    # Every spending day accounted for -- by a row, or by the file's own
    # declaration that it covered that day and found nothing.
    return bool(cov["covers"])


def _crm_slot(data: dict, rplural: str, is_truth: bool = True) -> str:
    """The third slot on the reconciliation card."""
    crm = data.get("crm")
    if not crm:
        return ""
    cov = crm_coverage(crm, data.get("trend") or [])
    lbl = html.escape(crm.get("label") or f"verified {rplural.lower()}")
    # GATE 1c. State the fraction rather than withholding the number. A
    # partial file must not be silent and must not look complete -- so the
    # count always shows, and the line underneath says exactly how much of
    # the window it speaks for.
    if cov["covers"]:
        note = (f"your CRM, joined by date &middot; all "
                f"{cov['spend_days']} spending days answered")
        if cov["declared"] and cov["with_rows"] < cov["spend_days"]:
            note += (f" &middot; {cov['spend_days'] - cov['with_rows']} of "
                     f"them had none, which the file says outright")
    else:
        note = (f"your CRM, joined by date &middot; <b>{cov['answered']} of "
                f"{cov['spend_days']}</b> spending days answered &mdash; "
                f"the other {cov['unknown']} are outside what this file "
                f"covers, so they are absent, not zero")
    if cov["covers_from"] and cov["covers_to"]:
        note += (f"<br>file covers {html.escape(cov['covers_from'])} to "
                 f"{html.escape(cov['covers_to'])}")
    return (f"<div class='tile'><div class='t-label'>"
            + ("Source of truth &middot; CRM" if is_truth else "Your CRM") + "</div>"
            f"<div class='t-value'>{_num(crm['total'])}</div>"
            f"<div class='muted' style='font-size:.75rem'>{lbl}<br>{note}"
            f"</div></div>")


# ============================================================================
# GATE 1b: EXCEL, GOOGLE SHEETS, COLUMN MATCHING, AND THE STATUS FILTER
# ============================================================================
# Three things the first CSV-only cut got wrong about real exports.
#
# 1. Nobody exports CSV. CRMs hand you .xlsx, and agencies keep the working
#    copy in a Google Sheet. Telling somebody to "save as CSV first" is how a
#    weekend-scale feature stops being used by the second weekend.
#
# 2. Headers never match. A file says "Created Date" and "Status", not "date"
#    and "count". Rejecting it is the wrong answer; showing the columns with
#    their real values and letting a person point at the right ones is what
#    every import tool worth using does.
#
# 3. THE BIG ONE: a CRM export is usually a LEAD list, not a conversion list.
#    Eleven rows can contain one signup and eight rejections. Counting rows
#    would report eleven verified conversions -- inflating the one number in
#    this product whose entire job is to be the number nobody inflated. So a
#    filter is not a convenience here, it is the difference between the gate
#    working and the gate lying.

MAX_TABULAR_BYTES = 12 * 1024 * 1024

_DATE_HINTS = ("date", "created", "signed", "converted", "closed", "won",
               "timestamp", "day")
_COUNT_HINTS = ("count", "conversions", "signups", "sign ups", "leads",
                "qty", "quantity", "num")
_VALUE_HINTS = ("value", "revenue", "amount", "price", "mrr")
_FILTER_HINTS = ("status", "stage", "state", "result", "outcome",
                 "disposition", "qualified", "type")


def gsheet_csv_url(url: str) -> str:
    """A Google Sheets share link -> its CSV export link, or ''.

    Works for any sheet shared as "anyone with the link can view", which is
    what an agency already does to share a working file. No OAuth scope, no
    new consent screen, no token to rotate -- the cheapest honest path to
    "it reads my Google Sheet".
    """
    import re as _re
    m = _re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", url or "")
    if not m:
        return ""
    sid = m.group(1)
    g = _re.search(r"[#&?]gid=([0-9]+)", url or "")
    gid = g.group(1) if g else "0"
    return (f"https://docs.google.com/spreadsheets/d/{sid}"
            f"/export?format=csv&gid={gid}")


def read_tabular(raw: bytes, filename: str = "") -> tuple[list[str], list[dict]]:
    """CSV or XLSX in, (headers, row dicts) out. Raises ValueError with a
    sentence a person can act on."""
    name = (filename or "").lower()
    is_x = name.endswith((".xlsx", ".xlsm")) or raw[:2] == b"PK"
    if is_x:
        try:
            import openpyxl
        except ImportError:  # pragma: no cover - container always has it
            raise ValueError("Excel support is not installed on this server. "
                             "Save the sheet as CSV and try again.") from None
        try:
            wb = openpyxl.load_workbook(_io.BytesIO(raw), read_only=True,
                                        data_only=True)
        except Exception:  # noqa: BLE001
            raise ValueError("That file could not be opened as Excel.") from None
        ws = wb[wb.sheetnames[0]]
        it = ws.iter_rows(values_only=True)
        try:
            head = next(it)
        except StopIteration:
            raise ValueError("That sheet is empty.") from None
        headers = [str(h).strip() if h is not None else "" for h in head]
        rows = []
        for r in it:
            if all(v is None or str(v).strip() == "" for v in r):
                continue
            rows.append({headers[i]: ("" if v is None else v)
                         for i, v in enumerate(r) if i < len(headers)})
        wb.close()
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1", errors="replace")
        rdr = csv.DictReader(_io.StringIO(text))
        headers = [h.strip() for h in (rdr.fieldnames or [])]
        rows = list(rdr)
    headers = [h for h in headers if h]
    if not headers:
        raise ValueError("That file has no header row.")
    return headers, rows


def _looks_dateish(vals) -> bool:
    hits = sum(1 for v in vals if _crm_date(str(v)))
    return bool(vals) and hits >= max(1, len(vals) // 2)


def _looks_numeric(vals) -> bool:
    hits = sum(1 for v in vals if _crm_num(str(v)) is not None)
    return bool(vals) and hits >= max(1, len(vals) // 2)


def crm_preview(headers: list[str], rows: list[dict],
                sample_n: int = 3) -> dict:
    """What the column-matching screen needs: every column with real sample
    values, a suggested role, and the distinct values of anything that looks
    like a status so it can become a filter.

    PII columns are listed so a person can SEE they were left alone, but
    their sample values are never returned -- the screen shows "withheld",
    which is also the honest way to say the importer will not read them.
    """
    cols = []
    for h in headers:
        vals = [r.get(h, "") for r in rows]
        vals = [v for v in vals if str(v).strip() != ""][:60]
        pii = _pii_header(h)
        distinct = sorted({str(v).strip() for v in vals})
        low = h.lower()
        role = ""
        if pii:
            role = "skip"
        elif _looks_dateish(vals) and any(k in low for k in _DATE_HINTS):
            role = "date"
        elif any(k in low for k in _VALUE_HINTS) and _looks_numeric(vals):
            role = "value"
        elif any(k in low for k in _COUNT_HINTS) and _looks_numeric(vals):
            role = "count"
        elif (any(k in low for k in _FILTER_HINTS)
              and 1 < len(distinct) <= 12):
            role = "filter"
        cols.append({
            "name": h,
            "pii": pii,
            "samples": [] if pii else [str(v)[:40] for v in vals[:sample_n]],
            "distinct": [] if pii or len(distinct) > 25 else distinct,
            "n_distinct": len(distinct),
            "suggest": role,
        })
    # Exactly ONE date can be selected, so suggest exactly one. A CRM export
    # usually carries several -- created, last status change, closed -- and
    # leaving two dropdowns both reading "the date" invites a silent wrong
    # answer. Prefer the date the PERSON acted on; the screen lets a human
    # move it, which is the point of having a screen.
    dates = [c for c in cols if c["suggest"] == "date"]
    if len(dates) > 1:
        def _rank(c):
            low = c["name"].lower()
            for i, k in enumerate(("created", "signed", "converted", "closed",
                                   "won", "date")):
                if k in low:
                    return i
            return 9
        keep = min(dates, key=_rank)
        for c in dates:
            if c is not keep:
                c["suggest"] = ""
                c["alt_date"] = True      # the screen can still offer it
    # Nothing looked like a date but something IS one: suggest it anyway,
    # because a file whose date column is called "When" is still importable.
    if not any(c["suggest"] == "date" for c in cols):
        for c in cols:
            if c["pii"]:
                continue
            if _looks_dateish([r.get(c["name"], "") for r in rows][:60]):
                c["suggest"] = "date"
                break
    return {"columns": cols, "rows": len(rows)}


def parse_crm_rows(rows: list[dict], date_col: str, count_col: str = "",
                   value_col: str = "", filter_col: str = "",
                   filter_vals: list | None = None,
                   max_rows: int = 50000) -> tuple[list[dict], dict]:
    """Mapped columns in, daily totals out.

    Only the columns named here are ever read. Everything else in the export
    -- and a CRM export carries names, emails, phones, addresses and notes --
    is untouched and unreachable.
    """
    rep = {"read": 0, "kept": 0, "filtered_out": 0, "bad_date": 0,
           "bad_count": 0, "days": 0, "errors": []}
    for col in (date_col, count_col, value_col, filter_col):
        if col and col != CRM_EACH_ROW and _pii_header(col):
            rep["errors"].append(
                f"{col!r} looks like personal data. This table stores daily "
                f"counts only. Point at the date and the status instead.")
            return [], rep
    if not date_col:
        rep["errors"].append("Pick which column holds the date.")
        return [], rep

    keep = {str(v).strip().lower() for v in (filter_vals or [])}
    seen_dates: set = set()
    # GATE 1c RULING. A mapped status column with nothing chosen is the
    # 11-vs-1 failure as the DEFAULT path: the sample export had 11 rows,
    # 8 of them Rejected, and a skipped filter reports all 11 as verified
    # conversions. Refusing is not a nag -- it is the difference between
    # the gate working and the gate lying, so it cannot be clicked past.
    if filter_col and not keep:
        rep["errors"].append(
            f"You mapped {filter_col!r} as the status column but did not "
            f"choose which values count. Every row would be counted as a "
            f"verified conversion, including the rejected ones. Pick the "
            f"values that mean converted.")
        return [], rep
    agg: dict = {}
    for row in rows:
        rep["read"] += 1
        if rep["read"] > max_rows:
            rep["errors"].append(f"Stopped at {max_rows:,} rows.")
            break
        # The declared range is read BEFORE the filter, from every row that
        # carries a usable date. A Rejected lead still proves the file
        # covered that day -- which is exactly how a day with spend and no
        # conversions becomes a knowable zero instead of a silent gap.
        d = _crm_date(str(row.get(date_col, "")))
        if d:
            seen_dates.add(d)
        if filter_col and keep:
            if str(row.get(filter_col, "")).strip().lower() not in keep:
                rep["filtered_out"] += 1
                continue
        if not d:
            rep["bad_date"] += 1
            continue
        if not count_col or count_col == CRM_EACH_ROW:
            c = 1.0
        else:
            c = _crm_num(str(row.get(count_col, "")))
            if c is None:
                rep["bad_count"] += 1
                continue
        b = agg.setdefault(d, {"date": d, "campaign_name": "",
                               "count": 0.0, "value": 0.0})
        b["count"] += c
        if value_col:
            v = _crm_num(str(row.get(value_col, "")))
            if v is not None:
                b["value"] += v
        rep["kept"] += 1
    out = sorted(agg.values(), key=lambda r: r["date"])
    rep["days"] = len(out)
    if seen_dates:
        rep["covers_from"], rep["covers_to"] = min(seen_dates), max(seen_dates)
    # A filter that excluded EVERY row is not the same event as a file that
    # would not parse. The first is information -- zero conversions in this
    # range -- and the second is a mapping mistake. Both must stop the
    # write, and neither may pass as a quiet success that leaves last
    # week's numbers standing while the operator believes they refreshed.
    rep["filtered_to_zero"] = bool(
        not out and rep["filtered_out"] and not rep["bad_date"])
    return out, rep


# ============================================================================
# THE MEASUREMENT MAP: what each event IS, read from how it was built
# ============================================================================
# The tab that closes the last blind spot. Every number on the GA4 and
# Meta tabs, and every outcome the ledger credits, rests on a definition
# of a conversion. Until now that definition was inferred from a name.
# This tab shows the definition itself: the GTM trigger that fires the
# tag, the tags that share it (GA4's form_submit and Meta's
# CompleteRegistration are ONE act when one trigger fires both), the
# funnel stage that counts it, the CRM outcome it becomes. Read only,
# live version only; configuration is not delivery, so the audit says
# where the two disagree.

def fetch_measurement(slug: str, token: str) -> dict | None:
    """The client's measurement map and audit findings, one read each.
    None when the tables do not exist yet or the client has no map.

    Round 960: the map, the findings and the Google Ads conversion catalog are
    read at once (they were three round trips one after another, and this is
    the longest chain left on the GA4 tab). The findings and the catalog are
    used exactly as before: only when the map has rows, and the catalog only
    when a map row is a Google Ads tag; otherwise their answers are dropped."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"

    def caught(sql):
        def run():
            try:
                return _rows(sql, [_p("slug", slug)], token), None
            except Exception as exc:  # noqa: BLE001 - kept with its slot, decided below
                return None, exc
        return run
    (rows, map_exc), (findings, find_exc), (cat, cat_exc) = together(
        caught(f"SELECT * FROM `{p}.measurement_map` WHERE client_slug=@slug "
               f"ORDER BY source, event_name, tag_name"),
        caught(f"SELECT * FROM `{p}.measurement_findings` WHERE client_slug=@slug "
               f"ORDER BY severity, kind, tag_name"),
        caught(f"SELECT name, send_to FROM `{p}.gads_conversion_catalog` WHERE client_slug=@slug"))
    if map_exc is not None:   # table may predate this feature
        return None
    if not rows:
        return None
    if find_exc is not None:
        findings = []
    for r in rows:
        for k in ("dynamic_event_name", "paused"):
            v = r.get(k)
            r[k] = (str(v).lower() == "true") if isinstance(v, str) else bool(v)
    # Round 115: a Google Ads tag is known by its send_to; the conversion
    # catalog gives it the action's own name. Unread or unmatched keeps the
    # send_to, which is what the tag actually says.
    if any(r.get("source") == "gads" for r in rows):
        if cat_exc is not None:   # table may predate this feature
            cat = []
        names = {}
        for c in cat:
            for st in str(c.get("send_to") or "").split(","):
                if st and c.get("name"):
                    names.setdefault(st, c["name"])
        for r in rows:
            if r.get("source") == "gads" and r.get("event_name") in names:
                r["action_name"] = names[r["event_name"]]
    return {"rows": rows, "findings": findings,
            "synced_at": max((str(r.get("synced_at") or "") for r in rows), default=""),
            "version": next((r.get("version_id") for r in rows if r.get("version_id")), ""),
            "container": next((r.get("container_public_id") for r in rows if r.get("container_public_id")), "")}


_SEV_WORD = {"fail": "Fix", "warn": "Check", "info": "Note"}
_KIND_WORD = {
    "every_page": "fires on every page",
    "double_fire": "counted twice at the source",
    "no_trigger": "never fires",
    "paused": "paused, still in reports",
    "manual_mapping_required": "needs a hand mapping",
    "pixel_without_ga4_twin": "Meta sees it, GA4 does not",
    "gads_without_ga4_twin": "Google Ads counts it, GA4 does not",
    # Round 117 addendum: risks to the conversion itself.
    "collector_on_conversion_pages": "our tag runs where conversions fire",
    "conversion_on_form_submit": "sent on form submit",
}


def _mm_name(r: dict) -> str:
    """How a map row is shown: a Google Ads tag by its action's name with
    the send_to beside it, everything else by its event name."""
    if r.get("source") == "gads" and r.get("action_name"):
        return f"{html.escape(str(r['action_name']))}</code> <code class='mm-sendto'>{html.escape(str(r['event_name']))}"
    return html.escape(str(r.get("event_name") or ""))
_SRC_WORD = {"ga4": "GA4", "meta": "Meta pixel", "gads": "Google Ads"}


def render_measurement(mm: dict | None, cfg: dict | None, plans: list[dict] | None,
                       gtm: dict | None = None, ledger_kinds: dict | None = None,
                       slug: str = "", tz: str | None = None) -> str:
    """The full funnel map, as one screen: the acts on the left, every
    source that measures each act with its provenance and confidence,
    the stage that counts it, the outcome the ledger confirms. Then
    every act the container measures, then the audit. Server rendered;
    the only script is a filter box and the confidence toggles, and the
    page works without it."""
    cfg = cfg or {}
    gtm = gtm or {}
    try:
        from src import measurement as _mm
    except ImportError:  # container layout
        import measurement as _mm  # type: ignore
    if not mm:
        stages = ""
        for pl in plans or []:
            if pl.get("source") != "event":
                continue
            refs = pl.get("refs") or []
            state = "chosen" if pl.get("confidence") == "manual" else "inferred"
            combine = "largest value (MAX)" if pl.get("combine") == "max" else "sum of the selected events"
            stages += (f"<section class='mm-stage'><div class='mm-act'><b>{html.escape(pl.get('label') or '')}</b>"
                       f"<span class='mm-confpill mm-inferred'>{state}</span></div><div class='mm-lanes'>"
                       f"<p>{', '.join('<code>' + html.escape(str(r)) + '</code>' for r in refs) or 'No event selected'}</p>"
                       f"<p class='muted'>GA4 event definition; {combine}. Container verification unavailable.</p></div></section>")
        return ("<div class='card mm'><div class='eyebrow'>Measurement</div><h2>Your current result definitions</h2>"
                "<p class='ws-definition-note'>These are the configured reporting definitions. An event name or chosen mapping "
                "does not confirm a business outcome. Confirmed outcomes and attribution credit keep their own evidence.</p>"
                + (stages or "<p>No event stages are configured yet.</p>") + "</div>" + _measurement_connect_card(gtm, slug))
    rows = mm["rows"]
    groups = _mm.groups(rows)
    findings = mm.get("findings") or []
    stage_html = ""
    plans = plans or []
    for pl in plans:
        if pl.get("source") != "event":
            continue
        refs = pl.get("refs") or []
        conf = pl.get("confidence") or "inferred"
        lanes = ""
        seen_groups = set()
        for ref in refs:
            a = _mm.act_of(rows, ref)
            if a is None:
                lanes += (f"<div class='mm-lane mm-inferred'><span class='mm-src'>GA4</span>"
                          f"<code>{html.escape(ref)}</code><span class='mm-conf'>not in the container</span>"
                          f"<span class='mm-why'>counted by name; GTM does not send it, or it is sent by code outside GTM</span></div>")
                continue
            r = a["row"]
            gid = a["group"]
            trig = html.escape(r.get("trigger_names") or r.get("firing_trigger_ids") or "no trigger")
            twins = ""
            if gid and gid not in seen_groups:
                seen_groups.add(gid)
                for t in a["twins"]:
                    twins += (f"<span class='mm-twin'><span class='mm-src'>{_SRC_WORD.get(t['source'], t['source'])}</span>"
                              f"<code>{_mm_name(t)}</code> same trigger</span>")
            paused = " <span class='mm-paused'>paused</span>" if a["paused"] else ""
            lanes += (f"<div class='mm-lane mm-{a['confidence']}'><span class='mm-src'>{_SRC_WORD.get(r['source'], r['source'])}</span>"
                      f"<code>{html.escape(ref)}</code>{paused}"
                      f"<span class='mm-conf'>{'verified' if a['confidence'] == 'fact' else 'inferred'}</span>"
                      f"<span class='mm-why'>trigger: {trig}"
                      + (f" &middot; tag: {html.escape(r.get('tag_name') or '')}" if r.get("tag_name") else "")
                      + (" &middot; the name comes from a variable, so one trigger sends several events" if r.get("dynamic_event_name") else "")
                      + f"</span>{twins}</div>")
        rule = ""
        if len(refs) > 1:
            head = ("largest count estimate; not deduplicated" if pl.get("combine") == "max"
                    else "event counts added together" if conf in ("fact", "manual")
                    else "added together; overlap not ruled out")
            rule = (f"<div class='mm-rule mm-{conf}'><b>{head}</b>"
                    f" &middot; {pl.get('why', '')}</div>")
        ledger_note = ""
        if ledger_kinds and ledger_kinds.get(pl.get("base")):
            ledger_note = (f"<div class='mm-ledger'><span class='mm-src'>Ledger</span>{html.escape(ledger_kinds[pl['base']])}"
                           f"<span class='mm-why'>confirmed by the client's own system, credited by the named rule</span></div>")
        conf_word = {"fact": "verified", "inferred": "inferred", "manual": "chosen"}[conf]
        empty_lane = "<div class='mm-lane mm-inferred'><span class='mm-why'>no event chosen for this stage yet</span></div>"
        stage_html += (f"<section class='mm-stage mm-{conf}'><div class='mm-act'><span class='mm-n'>{pl.get('i', 0) + 1}</span>"
                       f"<b>{html.escape(pl.get('label') or '')}</b>"
                       f"<span class='mm-confpill mm-{conf}'>{conf_word}</span></div>"
                       f"<div class='mm-lanes'>{lanes or empty_lane}"
                       f"{rule}{ledger_note}</div></section>")
    # Every act the container measures, grouped by trigger expression.
    acts = ""
    for gid, grp in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        r0 = grp[0]
        names = ""
        for r in grp:
            paused_tag = " <span class='mm-paused'>paused</span>" if r.get("paused") else ""
            names += (f"<span class='mm-twin mm-{r['confidence']}'><span class='mm-src'>{_SRC_WORD.get(r['source'], r['source'])}</span>"
                      f"<code>{_mm_name(r)}</code>{paused_tag}</span>")
        acts += (f"<div class='mm-group' data-conf='{r0['confidence']}' data-text='{html.escape(' '.join(r['event_name'] + ' ' + (r.get('action_name') or '') + ' ' + (r.get('tag_name') or '') for r in grp).lower(), quote=True)}'>"
                 f"<div class='mm-gtrig'>trigger: <b>{html.escape(r0.get('trigger_names') or r0.get('firing_trigger_ids') or '')}</b>"
                 f"<span class='muted'> &middot; {html.escape(r0.get('trigger_types') or '')}</span></div>"
                 f"<div class='mm-gnames'>{names}</div>"
                 f"<div class='mm-why'>{len(grp)} tag{'s' if len(grp) > 1 else ''} on one firing expression"
                 + (": shared trigger configuration; delivery not verified" if len(grp) > 1 else "") + f" &middot; group {gid[:8]}</div></div>")
    loose = [r for r in rows if not r.get("same_act_group")]
    for r in loose:
        why = ("GA4 key event, by the property's own configuration" if r.get("provenance") == "ga4_key_event"
               else "the event name comes from a variable" if r.get("dynamic_event_name")
               else "custom HTML; parsed, not configured" if r.get("provenance") == "gtm_custom_html"
               else "no firing trigger")
        acts += (f"<div class='mm-group mm-loose' data-conf='{r['confidence']}' data-text='{html.escape((r['event_name'] + ' ' + (r.get('action_name') or '') + ' ' + (r.get('tag_name') or '')).lower(), quote=True)}'>"
                 f"<div class='mm-gnames'><span class='mm-twin mm-{r['confidence']}'><span class='mm-src'>{_SRC_WORD.get(r['source'], r['source'])}</span>"
                 f"<code>{_mm_name(r)}</code></span></div><div class='mm-why'>{why}</div></div>")
    audit = ""
    for f in findings:
        audit += (f"<li class='mm-f mm-f-{html.escape(str(f.get('severity') or 'info'))}'><span class='mm-fsev'>{_SEV_WORD.get(f.get('severity'), 'Note')}</span>"
                  f"<b>{html.escape(_KIND_WORD.get(f.get('kind'), str(f.get('kind') or '')))}</b>"
                  + (f" <code>{html.escape(str(f.get('event_name')))}</code>" if f.get("event_name") else "")
                  + (f" <span class='muted'>{html.escape(str(f.get('tag_name')))}</span>" if f.get("tag_name") else "")
                  + f"<span class='mm-why'>{html.escape(str(f.get('detail') or ''))}</span></li>")
    n_fact = sum(1 for r in rows if r.get("confidence") == "fact")
    n_inf = len(rows) - n_fact
    synced = html.escape(str(mm.get("synced_at") or "")[:16].replace("T", " "))
    head = (f"<div class='mm-head'><div><div class='eyebrow'>Measurement map</div>"
            f"<h2 style='margin:2px 0 4px'>How every conversion here is built</h2>"
            f"<p class='muted' style='margin:0'>Read from the live published version of container "
            f"<b>{html.escape(str(mm.get('container') or gtm.get('public_id') or ''))}</b> (version {html.escape(str(mm.get('version') or ''))}), "
            f"synced {synced} UTC. Read only: this page never changes a tag. "
            f"<b>{n_fact}</b> event{'s' if n_fact != 1 else ''} verified from configuration, <b>{n_inf}</b> inferred, "
            f"<b>{len(findings)}</b> finding{'s' if len(findings) != 1 else ''}.</p></div>"
            f"<div class='mm-legend'><span class='mm-confpill mm-fact'>verified</span> read from the container "
            f"<span class='mm-confpill mm-inferred'>inferred</span> from a name or a parse "
            f"<span class='mm-confpill mm-manual'>chosen</span> by a person</div></div>")
    no_stages = "<p class='muted'>No funnel stages are configured yet; set them in Configure or Funnel Studio.</p>"
    no_acts = "<p class='muted'>The container has no measurement tags.</p>"
    script = ("<script>(function(){var q=document.getElementById('mmq');if(!q)return;"
              "function run(){var t=q.value.toLowerCase();var on={};document.querySelectorAll('.mm-tog').forEach(function(b){on[b.getAttribute('data-conf')]=b.classList.contains('on');});"
              "document.querySelectorAll('.mm-group').forEach(function(g){var ok=(!t||(g.getAttribute('data-text')||'').indexOf(t)>=0)&&on[g.getAttribute('data-conf')]!==false;g.hidden=!ok;});}"
              "q.addEventListener('input',run);document.querySelectorAll('.mm-tog').forEach(function(b){b.addEventListener('click',function(e){e.preventDefault();b.classList.toggle('on');run();});});})();</script>")
    return (f"<div class='card mm'>{head}"
            f"<h3 style='margin-top:18px'>The funnel, by definition</h3>"
            f"<p class='muted' style='margin-top:0'>Each event stage on the GA4 tab, with the events that count it and where each event comes from. "
            f"A stage is <b>verified</b> when the container itself says how its events are built.</p>"
            f"<div class='mm-stages'>{stage_html or no_stages}</div>"
            f"</div>"
            f"<div class='card mm'><h3 style='margin-top:0'>Every act the container measures</h3>"
            f"<div class='mm-tools'><input id='mmq' type='search' placeholder='Filter by event or tag name' aria-label='Filter'>"
            f"<a href='#' class='mm-tog on' data-conf='fact'>verified</a><a href='#' class='mm-tog on' data-conf='inferred'>inferred</a></div>"
            f"<div class='mm-groups'>{acts or no_acts}</div></div>"
            f"<div class='card mm'><h3 style='margin-top:0'>Measurement audit</h3>"
            f"<p class='muted' style='margin-top:0'>What the container does that a dashboard cannot see. Configuration is not delivery: "
            f"GTM says what should fire, the data says what did, and a disagreement is a finding, never a number to prefer.</p>"
            + (f"<ul class='mm-audit'>{audit}</ul>" if audit else "<p class='muted'>Nothing to flag in this version.</p>")
            + f"</div>{script}")


def _measurement_connect_card(gtm: dict, slug: str) -> str:
    status = str(gtm.get("status") or "")
    if status == "error":
        body = (f"<p class='muted'>The container is recorded but the last read failed: "
                f"<code>{html.escape(str(gtm.get('error') or ''))}</code>. The map keeps its last good version until a read succeeds.</p>")
    elif status == "pending":
        body = "<p class='muted'>The container is recorded; the map fills in after the next sync (four times a day).</p>"
    else:
        body = ("<p class='muted'>Not connected. Every stage on the GA4 tab is counted by event <b>name</b> until it is, "
                "which is an inference. Connecting the container makes the definition itself visible: which trigger fires which tag, "
                "which events share triggers, and where delivery or overlapping outcomes still need verification.</p>"
                "<p><b>One step, read only:</b> on the Connections tab, <b>Connect Google</b> with the login that already "
                "sits in the client's Tag Manager and pick the container from the list; it is read as that login. "
                "Or, with no login to connect, add "
                "<code>sept-reporting@septembers-ops.iam.gserviceaccount.com</code> to the container in GTM under Admin, User Management, with <b>Read</b> permission. "
                "Nothing here ever writes to a tag.</p>")
    return (f"<div class='card mm'><div class='eyebrow'>Measurement map</div><h2 style='margin:2px 0 6px'>How every conversion here is built</h2>{body}</div>")


# ============================================================================
# TAKEAWAYS: the Overview. What happened, in the client's own result, from the
# figures already on the tabs. Every line is computed from a number that has
# a receipt on its own tab; nothing here is a new source of numbers, and each
# line links to the tab that owns it. Deterministic today; the assisted
# suggestions layer, when it comes, writes on top of these lines and never
# invents a figure.
# ============================================================================

def _fatigue_counts(slug: str, token: str) -> dict:
    """Refresh signals among the ads with a current seven day read: the
    same evaluator as the creative cards (portal/fatigue.py), over the
    freshest bundle per ad, no older than two days."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    rows = _rows(f"""
      SELECT ad_id, frequency AS freq_7, impressions AS impr_7, link_clicks AS clicks_7,
             CAST(date AS STRING) AS f7_date, CAST(since AS STRING) AS f7_since, CAST(until AS STRING) AS f7_until,
             CAST(baseline_since AS STRING) AS baseline_since, CAST(baseline_until AS STRING) AS baseline_until,
             baseline_impressions, baseline_link_clicks, report_timezone, report_run_id, report_complete
      FROM `{p}.meta_ads_7d`
      WHERE client_slug=@slug AND date >= DATE_SUB(CURRENT_DATE(), INTERVAL 2 DAY)
      QUALIFY ROW_NUMBER() OVER (PARTITION BY ad_id ORDER BY date DESC, report_pulled_at DESC) = 1
    """, [_p("slug", slug)], token)
    out = {}
    for r in rows or []:
        st = _fatigue.evaluate(r)["state"]
        out[st] = out.get(st, 0) + 1
    out["ads"] = len(rows or [])
    return out


def render_takeaways(slug: str, token: str, start, end, cfg: dict | None,
                     client: dict | None, links: dict | None = None,
                     window: int = 28, cmp_days: int | None = None) -> str:
    """The Overview: three to six lines a client can act on, each from a
    figure with a receipt on its own tab, each linking there. Sections
    that cannot load say so instead of costing the page."""
    cfg, client, links = cfg or {}, client or {}, links or {}
    cmp_days = cmp_days or window
    kpi = (cfg.get("primary_kpi") or {})
    lines = []

    # Round 4y: the four reads (Meta, the creative counts, GA4, the CRM)
    # are independent and ran one after another; they run together now.
    # Each still fails on its own and says so in its own line.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_meta = submit(pool, lambda: fetch_meta(slug, token, start, end, ra="",
                                                 default_action=(client.get("meta_primary_action") or ""))
                        if client.get("meta_ad_account_id") or client.get("meta") else None)
        f_fc = submit(pool, _fatigue_counts, slug, token)
        f_g = submit(pool, fetch, slug, token, start, end)
        f_crm = submit(pool, fetch_crm, slug, token, start, end)

    # 1. The money and the result, in the client's own result event.
    meta_note = ""
    try:
        m = f_meta.result()
    except Exception:  # noqa: BLE001
        m = None; meta_note = "Meta could not be read for this window."
    if m and m.get("current"):
        cur, pri = m["current"], m.get("prior") or {}
        ra = m.get("ra") or ""
        rl = _action_label(ra, m.get("cc_names")) if ra else "Results"
        rl = rl + ("" if rl.lower().endswith("s") else "s")
        spend, res = float(cur.get("spend") or 0), float(cur.get("results") or 0)
        # Round 132: Meta money in the ad account's currency; accounts in two
        # currencies are summed per currency and never added together.
        money = meta_money_of(m, meta_cur_of(client))
        if money.held:
            lines.append(("Meta", (f"<b>{res:,.0f} {html.escape(rl)}</b> recorded" if res else
                                   f"No {html.escape(rl)} recorded on Meta in this window")
                          + f"; spend is not shown. {money.why}", links.get("meta")))
        elif money.mixed:
            per = money.per_currency(m.get("spend_by_currency"), " and ")
            lines.append(("Meta", (f"<b>{res:,.0f} {html.escape(rl)}</b> recorded" if res else
                                   f"No {html.escape(rl)} recorded on Meta in this window")
                          + f"; spend is {per}, shown per currency and never added, so there is no single "
                            "cost per result.", links.get("meta")))
        elif res:
            cost = spend / res
            line = f"<b>{money(spend, ',.0f')} produced {res:,.0f} {html.escape(rl)}</b> at {money(cost, ',.2f')} each"
            pres = float(pri.get("results") or 0); pspend = float(pri.get("spend") or 0)
            thin = pspend < 0.25 * spend if spend else True
            if pres and not thin:
                pc = pspend / pres
                d = (cost - pc) / pc * 100
                if abs(d) >= 1:
                    line += f", {abs(d):.0f}% {'cheaper' if d < 0 else 'dearer'} than the previous {cmp_days} days"
            goal = kpi.get("goal_cost")
            if goal and m.get("ra_is_default"):
                line += f". Goal {money(float(goal), ',.0f')}: {'under' if cost <= float(goal) else 'over'} it"
            line += "."
            if money.missing:
                line += " " + CURRENCY_NOT_RECORDED
            lines.append(("Meta", line, links.get("meta")))
        else:
            line = f"No {html.escape(rl)} recorded on Meta in this window; {money(spend, ',.0f')} spent."
            if money.missing:
                line += " " + CURRENCY_NOT_RECORDED
            lines.append(("Meta", line, links.get("meta")))
    elif meta_note:
        lines.append(("Meta", meta_note, links.get("meta")))

    # 2. The creative review: how many ads carry a refresh signal now.
    try:
        fc = f_fc.result()
        if fc.get("ads"):
            rs, nt = fc.get("refresh signal", 0), fc.get("not triggered", 0)
            other = fc["ads"] - rs - nt
            line = (f"<b>{rs} ad{'s' if rs != 1 else ''} carr{'y' if rs != 1 else 'ies'} a refresh signal</b> "
                    f"(seven day frequency over 2.5 and link CTR more than 15% below the ad's own baseline); "
                    f"{nt} not triggered; {other} need more evidence. A signal proposes a fresh variant; nothing is paused.")
            lines.append(("Creative review", line, links.get("meta")))
    except Exception:  # noqa: BLE001
        pass

    # 3. The site: the GA4 executive strip's own lines, unchanged.
    try:
        g = f_g.result()
    except Exception:  # noqa: BLE001
        g = None
    if g and g.get("current"):
        cur = g["current"]
        line = f"<b>{_num(cur.get('sessions') or 0)} sessions</b>"
        pri = g.get("prior") or {}
        if pri.get("sessions"):
            pct = (cur["sessions"] - pri["sessions"]) / pri["sessions"] * 100
            line += f", {'up' if pct >= 0 else 'down'} {abs(pct):.0f}% vs the prior {cmp_days} days"
        ev = kpi.get("ga4_event"); lab = kpi.get("label") or ev
        # fetch() keys GA4's events by name: {"events": {name: {"count", "key_events"}}}
        ke = None
        evs = g.get("events") or {}
        if ev and isinstance(evs, dict) and isinstance(evs.get(ev), dict):
            ke = evs[ev].get("count")
        if ke is not None:
            line += f"; <b>{_num(ke)} {html.escape(str(lab))}</b> on the site"
        elif cur.get("key_events") is not None:
            line += f"; {_num(cur.get('key_events') or 0)} key events (all GA4 key events; set a result event in Settings to name one here)"
        line += "."
        lines.append(("GA4", line, links.get("ga4")))

    # 4. The client's own record, when a CRM file or the ledger covers the window.
    try:
        crm = f_crm.result()
    except Exception:  # noqa: BLE001
        crm = None
    if crm and crm.get("total") is not None:
        lab = crm.get("label") or "confirmed results"
        # The count is confirmed; whether it speaks for the whole selected
        # period is a separate fact (crm_interval_coverage, the receipts'
        # own rule): days the declaration does not reach are absent, not
        # zero, and the period's total is then a floor, said so.
        cov = crm_interval_coverage(crm, start, end)
        known = crm_count_in_window(crm, [], start, end) if crm.get("by_day") else float(crm["total"] or 0)
        if cov["covers"]:
            text = (f"<b>{known:,.0f} {html.escape(lab)}</b> confirmed by the client's own record "
                    f"({html.escape(crm.get('source') or 'import')}) for the whole period, the number the evidence views check against.")
        else:
            lo, hi = str(crm.get("covers_from") or crm.get("first") or "")[:10], str(crm.get("covers_to") or crm.get("last") or "")[:10]
            text = (f"<b>{known:,.0f} {html.escape(lab)}</b> confirmed by the client's own record "
                    f"({html.escape(crm.get('source') or 'import')}) for {cov['answered']} of the {cov['days']} days "
                    f"({lo} to {hi}); the other {cov['missing']} day{'s are' if cov['missing'] != 1 else ' is'} not answered yet, "
                    f"so the period's confirmed total is a floor, not the month.")
        lines.append(("CRM", text, links.get("crm")))

    if not lines:
        return ("<div class='card'><h2>Takeaways</h2><p class='muted'>Nothing to summarise yet: connect a source on the "
                "Connections tab and the first sync writes the first line here.</p></div>")
    items = "".join(
        f"<li><span class='tk-src'>{html.escape(src)}</span><span class='tk-line'>{text}</span>"
        + (f"<a class='tk-open' href='{html.escape(href, quote=True)}'>Open</a>" if href else "") + "</li>"
        for src, text, href in lines)
    return (f"<div class='card tk'><h2 style='margin-top:0'>Takeaways</h2>"
            f"<p class='muted'>{start} to {end}, through yesterday, in the account's timezone. "
            f"Open a takeaway to explore the underlying performance.</p>"
            f"<ul class='tk-list'>{items}</ul></div>")


# ============================================================================
# BUDGET PACING (round 4r)
# ============================================================================
# The sheet Jefe paces with, as a section on the platform tab: media
# budget, spent (the platform's read, or a manual figure when the operator
# has one), daily spent, remaining, fulfilment, time used, the difference
# in points, pace, and a verdict; then the same per campaign for every
# campaign with a budget set. Billing (to bill, pending to bill) shows only
# to the agency, from the media share of the invoice, never to the client.
# The read is through yesterday: today is never a complete day.

PACE_BAND = 5.0  # points of difference either way that still read as on pace
# Round 144 (Jefe, Oct 2): the 5 point band alone called day one of a month
# long line "Pacing ok" at 41% and at 215% of expected spend. From the third
# completed day a line is also judged by spend against expected spend:
# below 95% is Underpace (Jefe's number), above 120% is Overpace.
SPEND_CHECK_AFTER_DAYS = 3
UNDERPACE_BELOW = 95.0   # percent of expected spend
OVERPACE_ABOVE = 120.0   # percent of expected spend


def pace_verdict(fulfilment: float | None, time_used: float | None, elapsed: int | None = None) -> tuple[str, str]:
    """(word, class) from fulfilment and time used, both in percent.
    Difference is time used minus fulfilment, in points, the way the
    pacing sheet reads it: positive means behind. Within PACE_BAND either
    way is on pace. With `elapsed` completed days of at least
    SPEND_CHECK_AFTER_DAYS, spend against expected spend (fulfilment over
    time used) below UNDERPACE_BELOW or above OVERPACE_ABOVE decides first."""
    if fulfilment is None or time_used is None:
        return "no read", "muted"
    if elapsed is not None and elapsed >= SPEND_CHECK_AFTER_DAYS and time_used > 0:
        ratio = fulfilment / time_used * 100
        if ratio < UNDERPACE_BELOW:
            return "Underpace", "warn"
        if ratio > OVERPACE_ABOVE:
            return "Overpace", "neg"
    diff = time_used - fulfilment
    if abs(diff) <= PACE_BAND:
        return "Pacing ok", "pos"
    return ("Underpace", "warn") if diff > 0 else ("Overpace", "neg")


PACE_RULE_SENTENCE = (f"A line is pacing ok within {PACE_BAND:.0f} points of the time used; from its third completed day, "
                      f"spend under {UNDERPACE_BELOW:.0f}% of expected is underpace and over {OVERPACE_ABOVE:.0f}% is overpace.")


def month_clock(today) -> dict:
    """The calendar month as a plan window, read through yesterday."""
    import calendar
    y = today - dt.timedelta(days=1)
    if y.month != today.month:
        start = today.replace(day=1)
        end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    else:
        start = y.replace(day=1)
        end = y.replace(day=calendar.monthrange(y.year, y.month)[1])
    return plan_clock(start, end, today)


def plan_clock(start, end, today) -> dict:
    """A plan window (start to end, inclusive) read through yesterday:
    completed days inside the window, days left, time used in percent.
    Before the window starts nothing is complete; after it ends the whole
    window is complete. `today` is the client's local date."""
    y = today - dt.timedelta(days=1)
    through = min(end, y)
    if through < start:
        return {"start": start, "end": end, "through": None, "dim": (end - start).days + 1, "elapsed": 0,
                "left": (end - start).days + 1, "time_used": 0.0, "label": _window_label(start, end), "ended": False}
    dim = (end - start).days + 1
    elapsed = (through - start).days + 1
    return {"start": start, "end": end, "through": through, "dim": dim, "elapsed": elapsed, "left": dim - elapsed,
            "time_used": elapsed / dim * 100, "label": _window_label(start, end), "ended": through >= end}


def _window_label(start, end) -> str:
    import calendar
    if start.day == 1 and end == start.replace(day=calendar.monthrange(start.year, start.month)[1]):
        return start.strftime("%B %Y")
    return f"{start.isoformat()} to {end.isoformat()}"


def fetch_window_rows(slug: str, token: str, plat: str, start, through, account: str | None = None) -> list:
    """The campaign and date rows fetch_window_spend parses: one client's
    recorded spend for these dates, narrowed to one ad account when
    `account` is given (round 144). Flightdeck adds up the readers of an
    account several clients read through this."""
    if plat not in ("meta", "gads", "msads"):
        raise ValueError("Choose Meta, Google Ads or Microsoft Ads.")
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    # Round 280: msads_campaigns carries Google's column names; its
    # customer_id is Microsoft's AccountId, which `account` narrows on.
    table, value, unit = (("meta_campaigns", "spend", "currency") if plat == "meta" else
                          ("msads_campaigns", "cost", "customer_currency_code") if plat == "msads" else
                          ("gads_campaigns", "cost", "customer_currency_code"))
    narrow, params = "", [_p("slug", slug), _p("start", start, "DATE"), _p("through", through, "DATE")]
    if account:
        narrow = f" AND {'account_id' if plat == 'meta' else 'customer_id'}=@acct"
        params.append(_p("acct", re.sub(r"\D", "", str(account))))
    sql = (f"SELECT campaign_id AS id, date, ANY_VALUE(campaign_name) AS name, SUM({value}) AS s, "
           f"{unit} AS currency, COUNT(*) AS n, COUNT({value}) AS valued_rows "
           f"FROM `{p}.{table}` WHERE client_slug=@slug AND date BETWEEN @start AND @through{narrow} "
           f"GROUP BY campaign_id, date, {unit} ORDER BY date, campaign_id")
    return _rows(sql, params, token)


def fetch_window_spend(slug: str, token: str, plat: str, start, through, currency: str = "USD",
                       account: str | None = None) -> dict:
    """One date-granular read for the account and every allocation's dates.

    Returned amounts are recorded subtotals, not a completeness certificate.
    Null currency, partial values and absent rows never become assumed zero.
    Round 144: `account` narrows the read to one ad account (Flightdeck paces
    one account of a client that reads several).
    """
    try:
        import budget_reporting as reporting
    except ImportError:
        from portal import budget_reporting as reporting
    if not through:
        return reporting.parse_daily_spend([], start, through, currency)
    if plat not in ("meta", "gads", "msads"):
        raise ValueError("Choose Meta, Google Ads or Microsoft Ads.")
    rows = fetch_window_rows(slug, token, plat, start, through, account=account)
    return reporting.parse_daily_spend(rows, start, through, currency)


def fetch_month_spend(slug: str, token: str, plat: str, start, through, currency: str = "USD") -> dict:
    """The calendar month read (the all clients page and Billing)."""
    return fetch_window_spend(slug, token, plat, start, through, currency)


def _dec(v, default=None):
    from decimal import Decimal, InvalidOperation
    try:
        if isinstance(v, bool):
            return default
        value = Decimal(str(v))
        return value if value.is_finite() else default
    except (TypeError, ValueError, InvalidOperation):
        return default


def plan_allocations(plan: dict) -> list[dict]:
    """[{id, name, reserved, start, end}] from a plan (budgets.read_plan):
    a period amount is reserved once, a daily amount for each day."""
    out = []
    for a in (plan or {}).get("allocations") or []:
        amt = _dec(a.get("amount"))
        if amt is None:
            continue
        try:
            s, e = dt.date.fromisoformat(str(a.get("start"))), dt.date.fromisoformat(str(a.get("end")))
        except (TypeError, ValueError):
            s = e = None
        reserved = _dec(a.get("reserved"))
        if reserved is None:
            reserved = amt * (((e - s).days + 1) if (a.get("mode") == "daily" and s and e and e >= s) else 1)
        out.append({"id": str(a.get("campaign_id") or ""), "name": str(a.get("name") or a.get("campaign_id") or ""),
                    "reserved": reserved, "start": s, "end": e})
    return out


def _pace_row(label: str, budget: float | None, spent: float | None, clock: dict,
              manual: bool = False, klass: str = "", note: str = "", currency: str = "USD",
              money_formatter=None) -> str:
    """One pacing row. Budget None: spend only, no verdict. Money to bill
    is never on this row: billing is the agency's, at the agency level."""
    budget, spent = _dec(budget), _dec(spent)
    el, left = clock["elapsed"], clock["left"]
    tu = _dec(clock["time_used"]) if clock["through"] else None
    daily = (spent / el) if (spent is not None and el) else None
    if budget and spent is not None:
        remaining = budget - spent
        ful = spent / budget * 100
        diff = (tu - ful) if tu is not None else None
        pace = (100 - diff) if diff is not None else None
        need = (remaining / left) if left else None
        word, wc = pace_verdict(ful, tu, el)
    else:
        remaining = budget - spent if budget is not None and spent is not None else None
        need = remaining / left if remaining is not None and left else None
        ful = diff = pace = None
        word, wc = ("no read" if spent is None else "zero budget" if budget == 0 else "no budget", "muted")

    def money(v, dash="&mdash;"):
        if v is None:
            return dash
        if money_formatter:
            return html.escape(str(money_formatter(v, currency)))
        # 2026-09-14 (Jefe): the currency code cleanup landed on the Google
        # board and stopped there, so this table read "USD 11,500.00" a few
        # hundred pixels under tiles reading "$7,604" on the same page. On
        # screen money is the symbol. The code still belongs on receipts and
        # on billing, which call format_money directly.
        #
        # money_display only knows the currencies in its minor unit table and
        # answers "Currency unavailable" for the rest, which would erase a
        # real figure from the table. Losing a number is worse than printing
        # its code, so an unknown currency keeps the older formatting.
        shown = _display_money(v, currency)
        if shown and "unavailable" not in shown.lower():
            return shown
        try:
            from client_reporting import format_money
        except ImportError:
            from portal.client_reporting import format_money
        return html.escape(format_money(v, currency))

    def pct(v):
        return f"{v:.2f}%" if v is not None else "&mdash;"

    note_html = f" <span class='muted'>{note}</span>" if note else ""
    manual_html = " <span class='muted' title='a figure the agency entered for this period'>manual</span>" if manual else ""
    cells = (f"<td>{label}{note_html}</td>"
             f"<td class='p-num'>{money(budget)}</td>"
             f"<td class='p-num'>{money(spent)}{manual_html}</td>"
             f"<td class='p-num'>{money(daily)}</td>"
             f"<td class='p-num'>{money(remaining)}</td>"
             f"<td class='p-num'>{money(need)}</td>"
             f"<td class='p-num'>{pct(ful)}</td>"
             f"<td class='p-num'>{pct(tu)}</td>"
             f"<td class='p-num'>{(f'{diff:+.2f}' if diff is not None else '&mdash;')}</td>"
             f"<td class='p-num'>{pct(pace)}</td>"
             f"<td><span class='pace-word {wc}'>{word}</span></td>")
    return f"<tr class='{klass}'>{cells}</tr>"


def render_pacing(slug: str, token: str, plat: str, plan: dict, today, admin: bool = False,
                  spend: dict | None = None, names: dict | None = None, manual: dict | None = None,
                  budgets_url: str = "", money_formatter=None) -> str:
    """The pacing section for one platform tab, against the plan the
    Budgets workspace holds (budgets.read_plan: the saved dated plan, or
    the legacy monthly budget read as this calendar month). Spent is the
    platform's own campaign rows for the plan's completed days in the
    plan's currency, or the agency's manual figure; a read that fails or
    carries another currency is unavailable, never zero. Nothing about
    billing is here: to bill and pending to bill live on the agency's
    Billing page, never in a client's view."""
    try:
        import budget_reporting as reporting
    except ImportError:
        from portal import budget_reporting as reporting
    plan = plan or {}
    btn = (f"<a class='rangego' href='{html.escape(budgets_url, quote=True)}'>Budgets</a>" if (admin and budgets_url) else "")
    if plan.get("kind") == "empty":
        # Round 144 (Jefe, Oct 2): a plan is optional, so no plan set is a
        # quiet line, never a table of missing budgets or a nudge to add one.
        return (f"<div class='card' id='pacing'><div style='display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap'>"
                f"<h3 style='margin:0'>Budget pacing</h3>{btn}</div><p class='foot'>No budget plan set.</p></div>")
    acct = plan.get("account") or {}
    try:
        start = dt.date.fromisoformat(str(acct.get("start")))
        end = dt.date.fromisoformat(str(acct.get("end")))
    except (TypeError, ValueError):
        start, end = None, None
    if not start or not end or end < start:
        clock = month_clock(today)
    else:
        clock = plan_clock(start, end, today)
    budget = _dec(acct.get("amount"))
    currency = str(plan.get("currency") or "").upper()
    allocs = plan_allocations(plan)
    state = "ok"
    if spend is None:
        try:
            spend = fetch_window_spend(slug, token, plat, clock["start"], clock["through"], currency)
        except Exception as e:  # noqa: BLE001 - a failed read is not zero spend
            state = f"unavailable ({type(e).__name__})"
            spend = {"total": None, "rows": [], "through": None, "state": "unavailable"}
    rows_currency = ""
    if spend.get("state") == "ok" and not currency and spend.get("currency_source") == "rows":
        currency = rows_currency = str(spend.get("currency") or "")
    if (spend.get("state") == "ok" and
            (spend.get("currency") != currency or spend.get("start") != clock["start"] or spend.get("through") != clock["through"])):
        spend = {"total": None, "rows": [], "state": "unavailable",
                 "detail": "Recorded spend does not match this plan's currency and exact completed dates."}
    state = spend.get("state", state) if spend.get("state") not in (None, "ok") else state
    manual_amount = reporting.matched_manual_spend(plan, manual, clock["through"])
    total = manual_amount if manual_amount is not None else spend.get("total")
    head = ("<tr><th>Line</th><th class='p-num'>Media budget</th><th class='p-num'>Spent</th><th class='p-num'>Daily spent</th>"
            "<th class='p-num'>Remaining</th><th class='p-num'>Daily to finish</th><th class='p-num'>Fulfillment</th>"
            "<th class='p-num'>Time used</th><th class='p-num'>Difference, points</th><th class='p-num'>Pace</th><th>Status</th></tr>")
    body = ""
    # Round 885: when the spend read is incomplete there is no row to pace, so
    # the reason is a paragraph, not one cell of an eleven column table that a
    # phone had to scroll sideways to read.
    unavailable = ""
    if state not in ("ok", "missing") and manual_amount is None and clock["through"]:
        unavailable = (f"<p class='muted pace-unavail'>Pacing unavailable: the spend read for these dates is incomplete "
                       f"({html.escape(str(state))}). {html.escape(spend.get('detail') or 'A missing or failed read is not zero spend.')}</p>")
    else:
        body += _pace_row("<b>Account</b>", budget, total, clock, manual=manual_amount is not None,
                          klass="pl-total", currency=currency, money_formatter=money_formatter)
        rows = spend.get("rows") or []
        alloc_ids = {a["id"] for a in allocs}
        others = [r for r in rows if r["id"] not in alloc_ids]
        by_id = {r["id"]: r for r in rows}
        for a in allocs:
            r = by_id.get(a["id"])
            label = html.escape((names or {}).get(a["id"]) or (r["name"] if (r and a["name"] in ("", a["id"])) else a["name"]) or a["id"])
            if a["start"] and a["end"] and (a["start"], a["end"]) != (clock["start"], clock["end"]):
                sub = plan_clock(a["start"], a["end"], today)
                label += f" <span class='muted'>{a['start'].isoformat()} to {a['end'].isoformat()}</span>"
            else:
                sub = clock
            sliced = reporting.slice_campaign_spend(spend, a["id"], sub["start"], sub["through"])
            note = "" if sliced["state"] == "ok" else "no recorded spend; zero is not confirmed"
            if sliced["state"] == "not_started":
                note += "; no completed day yet"
            elif sliced["state"] == "unavailable":
                note = "spend for these exact dates is unavailable"
            body += _pace_row(label, a["reserved"], sliced["spend"], sub, note=note,
                              currency=currency, money_formatter=money_formatter)
        if others:
            body += _pace_row(f"Other campaigns ({len(others)})", None, sum(r["spend"] for r in others), clock,
                              note="no allocation in the plan" if admin else "", currency=currency,
                              money_formatter=money_formatter)
    through = clock["through"]
    when = (f"through {through.isoformat()} ({clock['elapsed']} of {clock['dim']} days)" if through
            else f"{clock['label']}: no completed day yet")
    notes = [f"{clock['label']}, {when}, in {html.escape(currency or 'unknown account currency')}. Spent is recorded platform campaign spend for the plan's completed days. "
             f"Pacing is an estimate from recorded rows; coverage of every campaign and day is not confirmed. "
             f"Fulfillment is spent over the media budget, time used is completed days over the plan's days, difference is time used minus fulfillment in points, "
             f"and pace is 100 minus the difference. {PACE_RULE_SENTENCE} "
             f"Daily to finish is what remains over the days left. A campaign row paces its own allocation over its own dates."]
    if manual_amount is not None:
        notes.append(f"The account spent figure is the agency's manual figure for this plan ({html.escape(str((manual or {}).get('currency') or currency))}, "
                     f"entered for spend through {html.escape(str((manual or {}).get('through') or '')) or 'an unrecorded date'}); the campaign rows are the platform's own.")
    if rows_currency:
        notes.append(f"The plan records no currency; {html.escape(rows_currency)} is the currency the platform's own rows carry.")
    if plan.get("kind") == "legacy_monthly":
        notes.append("This plan is the monthly budget read as the calendar month; open Budgets to set dates, the currency and each campaign's allocation.")
    if not budget:
        notes.append("No account budget is set, so the account row has no verdict; the spend is still recorded.")
    if admin:
        notes.append("Billing (to bill, pending to bill) is on the agency's Billing page, not here.")
    return (f"<div class='card' id='pacing'><div style='display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap'>"
            f"<h3 style='margin:0'>Budget pacing</h3>{btn}</div>"
            + (unavailable or f"<div style='overflow-x:auto'><table class='pages pace-table'><thead>{head}</thead><tbody>{body}</tbody></table></div>")
            + "".join(f"<p class='foot'>{n}</p>" for n in notes) + "</div>")


# ============================================================================
# MEASUREMENT: CROSS PLATFORM (round 4s)
# ============================================================================
# Jefe, 2026-09-07: "Measurement in my mind is insights on the measurements:
# cross platform tracking, the insights you get from connecting all of
# these data sources, so you can find your MER, AOV, LTV, CAC by integrated
# platform." This page is that, from what is connected today, and it says
# what each figure is made of. Spend is the platform's own rows. Sessions
# are GA4's, credited to the session's own source. Confirmed results and
# orders are the client's own records, read by channel under one named
# model from the person's own touches. The join between spend and
# outcomes is by channel, never by person; MER, CAC and AOV are ratios of
# those counts and nothing here is modelled.

INSIGHT_MODELS = [("first", "First click"), ("signup", "Last click at signup"), ("last", "Last marketing touch")]
PLATFORM_CHANNEL = {"meta": "meta_ads", "gads": "google_ads"}


def fetch_spend_by_platform(slug: str, token: str, start, end) -> dict:
    """{'meta': spend, 'gads': spend} for the window from the platforms'
    own campaign rows; a platform with no rows is absent, not zero."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    rows = _rows(
        f"SELECT 'meta' AS plat, SUM(spend) AS s, COUNT(*) AS n FROM `{p}.meta_campaigns` WHERE client_slug=@slug AND date BETWEEN @start AND @end "
        f"UNION ALL SELECT 'gads', SUM(cost), COUNT(*) FROM `{p}.gads_campaigns` WHERE client_slug=@slug AND date BETWEEN @start AND @end",
        [_p("slug", slug), _p("start", start, "DATE"), _p("end", end, "DATE")], token)
    return {r["plat"]: float(r["s"] or 0) for r in rows if int(r.get("n") or 0) > 0}


GADS_TREND_METRICS = [("spend", "Spend"), ("conversions", "Conversions"),
                      ("clicks", "Clicks"), ("impressions", "Impressions")]
GADS_ALL = "__all__"


def gads_action_names(slug: str, token: str, days: int = 28, source: str = "gads") -> list[tuple[str, float]]:
    """The conversion actions Google recorded for this client in the last
    `days` days, by volume: what Settings offers as the Google Ads default
    conversion (round 130)."""
    import datetime as _dt
    end = _dt.date.today()
    rows = _rows(
        f"SELECT conversion_action_name AS a, SUM(conversions) AS n FROM `{GCP_PROJECT}.{BQ_DATASET}."
        f"{'msads' if source == 'msads' else 'gads'}_conversion_actions` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end AND conversion_action_name IS NOT NULL "
        f"GROUP BY a ORDER BY n DESC LIMIT 200",
        [_p("slug", slug), _p("start", end - _dt.timedelta(days=days), "DATE"), _p("end", end, "DATE")], token)
    return [(str(r["a"]), float(r.get("n") or 0)) for r in rows if r.get("a")]


def render_gads_report(slug: str, token: str, start, end,
                       compare: str = "prev", *, metric: str = "spend", action: str = "",
                       default_action: str = "", links: dict | None = None,
                       hidden: str = "", form_action: str = "", source: str = "gads",
                       sot: dict | None = None, target: float | None = None, terms_link: str = "",
                       mode: str = "revenue") -> str:
    """The Google Ads report: the window's money and results first, then every
    campaign, then the search terms the money was actually spent on.

    2026-09-10, built the evening the first campaign rows landed. The same
    honesty rules as Meta: CTR is clicks over impressions, never an average
    of the daily ctr column; a cost per result exists only where results
    exist; the comparison line appears only when the prior window has spend
    to compare against; and impression share is absent until it can be day
    weighted, because an average of averages is not a number that gets a
    receipt. Conversions here are the account's own conversion actions, named
    as Google records them, never blended with another platform's counts.
    """
    # Round 150d (Jefe, docket item 4: the Microsoft Ads tab identical to the
    # Google Ads tab): Microsoft's msads_* tables are their gads_* twins column
    # for column (load_bq, round 149), so the one report reads either; only the
    # table names and the platform's name change.
    tbl = "msads" if source == "msads" else "gads"   # never `t`: the search terms loop below uses it
    who, brand = ("Microsoft", "Microsoft Ads") if tbl == "msads" else ("Google", "Google Ads")
    import datetime as _dt
    from concurrent import futures as _fut
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    days = (end - start).days + 1
    p_start = start - _dt.timedelta(days=days)
    p_end = start - _dt.timedelta(days=1)
    prm = [_p("slug", slug), _p("start", start, "DATE"), _p("end", end, "DATE")]
    prm_prev = [_p("slug", slug), _p("start", p_start, "DATE"), _p("end", p_end, "DATE")]

    # Round 130 (Jefe: "Google Ads section needs this as well its only on
    # Meta ... it can be anything shown in the platform"): the conversion the
    # board counts is chosen, from the conversion actions Google records for
    # this account; the client's saved default when none is picked; Google's
    # Conversions column (its primary actions) when neither is set.
    act = str(action or default_action or "").strip()[:200]
    if act == GADS_ALL:
        act = ""
    prm_act = prm + [_p("act", act)]
    pool = _fut.ThreadPoolExecutor(max_workers=9)
    # Round 159 (docket T1): the platform, GA4 and the CRM side by side, as
    # the Meta tab has had since Gate 1. GA4's slot counts key events on
    # sessions GA4 attributes to this platform's paid clicks by source and
    # medium; the CRM slot is the client's own confirmed count by date.
    f_ga4 = submit(pool, _rows,
        f"SELECT SUM(keyEvents) AS ke, COUNT(*) AS n FROM `{p}.ga4_traffic` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end "
        f"AND LOWER(sessionSourceMedium) IN UNNEST(@sms)",
        prm + [_parr("sms", list(TRUTH_GA4_SOURCES[tbl]))], token)
    f_crm = submit(pool, fetch_crm, slug, token, start, end)
    f_daily = submit(pool, _rows,
        f"SELECT CAST(date AS STRING) AS d, SUM(cost) AS cost, SUM(impressions) AS imp, "
        f"SUM(clicks) AS clk, SUM(conversions) AS conv FROM `{p}.{tbl}_campaigns` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end GROUP BY d ORDER BY d", prm, token)
    f_actions = submit(pool, _rows,
        f"SELECT conversion_action_name AS a, ANY_VALUE(conversion_action_category) AS cat, "
        f"SUM(conversions) AS n FROM `{p}.{tbl}_conversion_actions` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end AND conversion_action_name IS NOT NULL "
        f"GROUP BY a ORDER BY n DESC LIMIT 200", prm, token)
    f_act_daily = submit(pool, _rows,
        f"SELECT CAST(date AS STRING) AS d, SUM(conversions) AS n FROM `{p}.{tbl}_conversion_actions` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end AND conversion_action_name=@act "
        f"GROUP BY d", prm_act, token) if act else None
    f_act_camps = submit(pool, _rows,
        f"SELECT campaign_name AS c, SUM(conversions) AS n FROM `{p}.{tbl}_conversion_actions` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end AND conversion_action_name=@act "
        f"GROUP BY c", prm_act, token) if act else None
    f_act_prev = submit(pool, _rows,
        f"SELECT SUM(conversions) AS n FROM `{p}.{tbl}_conversion_actions` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end AND conversion_action_name=@act",
        prm_prev + [_p("act", act)], token) if act and compare == "prev" else None
    f_camps = submit(pool, _rows,
        f"SELECT campaign_id, ANY_VALUE(campaign_name) AS name, ANY_VALUE(campaign_status) AS st, "
        f"ANY_VALUE(campaign_advertising_channel_type) AS ch, ANY_VALUE(customer_currency_code) AS cur, "
        f"SUM(cost) AS cost, SUM(impressions) AS imp, SUM(clicks) AS clk, "
        f"SUM(conversions) AS conv, SUM(conversions_value) AS val, "
        # Round 198b (redesign F): impression share lost, day weighted by the
        # impressions the campaign was eligible for (impressions over its
        # impression share), never an average of daily averages. Columns
        # the platform does not fill stay NULL and the cell says nothing.
        f"SUM(IF(search_impression_share > 0 AND search_budget_lost_impression_share IS NOT NULL, "
        f"impressions / search_impression_share, NULL)) AS elig_b, "
        f"SUM(IF(search_impression_share > 0, impressions / search_impression_share "
        f"* search_budget_lost_impression_share, NULL)) AS lost_b"
        + (f", SUM(IF(search_impression_share > 0 AND search_rank_lost_impression_share IS NOT NULL, "
           f"impressions / search_impression_share, NULL)) AS elig_r, "
           f"SUM(IF(search_impression_share > 0, impressions / search_impression_share "
           f"* search_rank_lost_impression_share, NULL)) AS lost_r " if tbl == "msads" else " ")
        + f"FROM `{p}.{tbl}_campaigns` WHERE client_slug=@slug AND date BETWEEN @start AND @end "
        f"GROUP BY campaign_id ORDER BY cost DESC", prm, token)
    f_prev = submit(pool, _rows,
        f"SELECT SUM(cost) AS cost, SUM(impressions) AS imp, SUM(clicks) AS clk, "
        f"SUM(conversions) AS conv FROM `{p}.{tbl}_campaigns` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end", prm_prev, token)
    f_terms = submit(pool, _rows,
        f"SELECT search_term_view_search_term AS term, SUM(cost) AS cost, SUM(clicks) AS clk, "
        f"SUM(conversions) AS conv FROM `{p}.{tbl}_search_terms` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end "
        f"GROUP BY term ORDER BY cost DESC LIMIT 25", prm, token)
    pool.shutdown(wait=False)

    camps = f_camps.result()
    cur = str((camps[0].get("cur") if camps else "") or "").upper()
    tot = {k: sum(float(r.get(k) or 0) for r in camps) for k in ("cost", "imp", "clk", "conv", "val")}
    # Round 130: a client can read several Google Ads accounts, and they need
    # not share a currency. Money in different currencies is never added:
    # the board then shows spend per currency, each campaign in its own, and
    # no summed spend, cost per conversion, value or return on spend.
    curs = sorted({str(r.get("cur") or "").upper() for r in camps if str(r.get("cur") or "").strip()})
    mixed = len(curs) > 1
    if len(curs) == 1:
        cur = curs[0]
    spend_by = {c: sum(float(r.get("cost") or 0) for r in camps if str(r.get("cur") or "").upper() == c)
                for c in curs}
    cur_words = " and ".join([", ".join(curs[:-1]), curs[-1]]) if len(curs) > 1 else (curs[0] if curs else "")

    def _got(f, empty):
        # An extra read that fails hides its part and says so; it never
        # becomes a zero and never takes the board down.
        if f is None:
            return empty, ""
        try:
            return f.result(), ""
        except Exception as e:  # noqa: BLE001
            return empty, type(e).__name__
    actions, actions_err = _got(f_actions, [])
    actions = [(str(r.get("a")), float(r.get("n") or 0), str(r.get("cat") or "")) for r in actions if r.get("a")]
    known = {a for a, _n, _c in actions}
    # The chosen action and whether it can be counted here: the action level
    # rows must be recorded for this window (else the board keeps Google's
    # Conversions column and says why).
    act_note = ""
    act_by_day, act_by_camp, act_prev = {}, {}, None
    if act and not actions:
        act_note = (f"Conversion actions are not recorded for this window, so {html.escape(act)} cannot be "
                    f"counted on its own. The board shows {who}'s Conversions column instead."
                    + (f" (The read failed: {html.escape(actions_err)}.)" if actions_err else ""))
        act = ""
    elif act:
        rows_d, err_d = _got(f_act_daily, [])
        rows_c, err_c = _got(f_act_camps, [])
        if err_d or err_c:
            act_note = (f"{html.escape(act)} could not be read just now ({html.escape(err_d or err_c)}). The board "
                        f"shows {who}'s Conversions column instead.")
            act = ""
        else:
            act_by_day = {str(r.get("d")): float(r.get("n") or 0) for r in rows_d}
            act_by_camp = {str(r.get("c")): float(r.get("n") or 0) for r in rows_c}
            rows_p, err_p = _got(f_act_prev, [])
            act_prev = (float((rows_p[0].get("n") if rows_p else 0) or 0) if not err_p and f_act_prev else None)
            if act not in known:
                act_note = (f"{who} recorded no {html.escape(act)} in this window; every day of it counts as none. "
                            f"Pick another conversion above.")
    conv_label = act or "Conversions"
    conv_total = sum(act_by_day.values()) if act else tot["conv"]
    # 2026-09-14 (Jefe): the board shows the account's currency as a symbol,
    # not as a three letter code. The code still appears once, on the receipt
    # below, which is where a reader who needs to know the currency looks.
    # `m` stays the ledger form for anywhere that is not a headline tile.
    # The whole board speaks in the symbol. The three letter code appears
    # exactly once, on the receipt, which is where a reader who needs to know
    # the currency goes looking.
    # The only change here is the symbol. Rounding the headline to whole units
    # would be a second decision Jefe did not ask for, so the figures keep the
    # currency's own scale exactly as they had it.
    m = lambda v: _display_money(v, cur)  # noqa: E731
    m_tile = m
    m_unit = m

    def _rate(clk, imp):
        return f"{clk / imp * 100:.1f}%" if imp else "&mdash;"

    def _per(cost, n):
        return m_unit(cost / n) if n else "&mdash;"

    def tile(label, value, sub=""):
        return (f"<div class='tile'><div class='t-label'>{label}</div>"
                f"<div class='t-value'>{value}</div>"
                + (f"<div class='t-sub muted'>{sub}</div>" if sub else "") + "</div>")

    # The comparison earns its place only against a real prior window, and
    # only when the reader asked for one. Round 60 (Jefe): the compare choice
    # lives in this tab's own date picker, so "no comparison" has to actually
    # mean no comparison here rather than being a control that changes nothing.
    try:
        prev = (f_prev.result()[0] if f_prev.result() else {}) if compare == "prev" else {}
    except Exception:  # noqa: BLE001 - a failed compare read hides the compare, never the report
        prev = {}
    p_cost = float(prev.get("cost") or 0)

    # 2026-09-14 (Jefe): "the card graphic are not the same with meta and
    # google ... This needs to take the meta way of it as it looks better."
    # This board had its own delta, rendered as a sentence with a coloured
    # word inside it. Meta's is a pill with a glyph, a percentage and a
    # direction. Two shapes for the same idea in one product is the problem,
    # so Google now calls the same function Meta does rather than a local
    # lookalike. The glyph carries the direction for a colourblind reader and
    # in forced colours mode, which the sentence version did not.
    def delta(now, before, flip=False, neutral=False):
        if not before:
            return ""
        return _delta(now, before, days,
                      good=None if neutral else ("down" if flip else "up"))

    # Round 198 (Jefe, Oct 9, the Performance redesign): the tiles follow
    # the metric's color on every platform (perf_view), three main tiles and
    # a smaller second row. ROAS shows only when the conversion values are
    # real money, never a lead account's placeholder.
    pv = _perf_view()
    _default_act = str(default_action or "").strip()[:200]
    _default_act = "" if _default_act == GADS_ALL else _default_act   # the count Setup's goal is for
    p_conv = (act_prev or 0.0) if act else float(prev.get("conv") or 0)
    cpa_word = f"Cost per {html.escape(conv_label.lower()) if act else 'conversion'}"
    cpa_now = (tot["cost"] / conv_total) if (conv_total and not mixed) else None
    tiles = "<div class='tiles pv-main'>"
    if mixed:
        tiles += pv.tile("spend", "Spend, per currency", "<br>".join(_cur_money(spend_by[c], c) for c in curs),
                         "Never added across currencies")
    else:
        tiles += pv.tile("spend", "Spend", m_tile(tot["cost"]),
                         chip=delta(tot["cost"], p_cost, neutral=True) if p_cost else "")
    tiles += pv.tile("conv", html.escape(conv_label), f"{conv_total:,.0f}",
                     chip=delta(conv_total, p_conv) if p_conv else "")
    if not mixed:
        tiles += pv.tile("cpa", cpa_word, _per(tot["cost"], conv_total),
                         chip=(delta(tot["cost"] / conv_total, p_cost / p_conv, flip=True)
                               if conv_total and p_conv and p_cost else "")
                         # review r198 S2: the goal is for the result Setup
                         # names, so it shows only on the default count
                         + (pv.target_chip(cpa_now, target, m_unit) if act == _default_act else ""))
    tiles += "</div><div class='tiles pv-more'>"
    tiles += pv.tile("clicks", "Clicks", f"{tot['clk']:,.0f}", small=True)
    tiles += pv.tile("clicks", "CTR", _rate(tot["clk"], tot["imp"]) if tot["imp"] else "No data",
                     "clicks over impressions" if tot["imp"] else "no impressions in this window", small=True)
    # Values belong to the platform's own conversions, whichever is counted.
    _real_val = pv.real_values(camps, lambda r: float(r.get("conv") or 0))
    _leads_mode = mode == "leads"   # round 418 (section 8 round 5): no value or ROAS for a Leads client
    if tot["val"] and not mixed and not _leads_mode:
        tiles += pv.tile("value", "Conversion value", m_tile(tot["val"]),
                         (f"{tot['val'] / tot['cost']:.2f} ROAS" if tot["cost"] and _real_val else
                          "a fixed value per conversion, so no return on spend is shown" if not _real_val else ""),
                         small=True)
    tiles += "</div>"
    if mixed:
        tiles += (f"<p class='foot gx-mixed'>These {brand} accounts report in {html.escape(cur_words)}. Money is "
                  "shown per currency and never added across them, so this board has no total spend, cost per "
                  + ("conversion. " if _leads_mode else "conversion, conversion value or return on spend. ")
                  # Round 419 (review T418-1): Leads mode shows neither, so it names neither.
                  + "Each campaign below is in its own account's currency.</p>")
    elif not p_cost and compare == "prev":
        tiles += ("<p class='foot'>No prior window comparison: the previous "
                  f"{days} days have no recorded spend to compare against.</p>")

    rows_html = ""
    details_html = ""
    def camp_conv(r):
        # The chosen action per campaign, matched by the campaign's name (the
        # action rows carry the name, not the id); Google's column otherwise.
        return act_by_camp.get(str(r.get("name") or ""), 0.0) if act else float(r.get("conv") or 0)
    maxima = {k: max((float(r.get(k) or 0) for r in camps), default=0)
              for k in ("cost", "imp", "clk")}
    maxima["conv"] = max((camp_conv(r) for r in camps), default=0)
    for index, r in enumerate(camps):
        conv = camp_conv(r)
        cost, imp, clk, value = (float(r.get(k) or 0) for k in ("cost", "imp", "clk", "val"))
        if mixed:
            # Each campaign in its own account's currency (round 130).
            r_cur = str(r.get("cur") or "").upper()
            m = lambda v, _c=r_cur: _display_money(v, _c) if _c else "Currency not recorded"  # noqa: E731
            _per = lambda c_, n_, _m=m: _m(c_ / n_) if n_ else "&mdash;"  # noqa: E731
        name = html.escape(str(r.get("name") or "Unnamed campaign"), quote=True)
        status = html.escape(pv.status_words(r.get("st")))   # round 199: Budget paused, not Budgetpaused
        channel = html.escape(str(r.get("ch") or "Unknown").replace("_", " ").title())
        tid = f"gads-campaign-{index}"
        metrics = [("Spend", m(cost)), ("Impressions", f"{imp:,.0f}"),
                   ("Clicks", f"{clk:,.0f}"), ("CTR", _rate(clk, imp)),
                   (html.escape(conv_label), f"{conv:,.2f}".rstrip("0").rstrip(".")),
                   (f"Cost per {html.escape(conv_label.lower()) if act else 'conversion'}", _per(cost, conv)),
                   ("Conversion value", m(value)),
                   ("ROAS", f"{value / cost:.2f}×" if cost else "&mdash;")]
        if not _real_val:   # round 198: no return on spend on placeholder values
            metrics = [x for x in metrics if x[0] != "ROAS"]
        if _leads_mode:     # round 418
            metrics = [x for x in metrics if x[0] not in ("Conversion value", "ROAS")]
        details_html += (f"<template id='{tid}'><p class='small'>{status} · {channel} · "
                         f"{start.isoformat()} to {end.isoformat()}</p><div class='ov-grid'>"
                         + "".join(tile(label, val) for label, val in metrics)
                         + (f"</div><p class='scope'>{brand} attributed conversions. These are separate from "
                            "the leads your CRM confirms.</p></template>" if _leads_mode else
                            f"</div><p class='scope'>{brand} attributed conversions and conversion value. "
                            "These are separate from confirmed customer orders and revenue.</p></template>"))
        def heat(key, val):
            # Round 198b (redesign F): each column shades in its metric's color.
            pct = (4 + 22 * val / maxima[key]) if maxima[key] else 0
            role = {"cost": "spend", "imp": "imp", "clk": "clicks", "conv": "conv"}[key]
            return f" style='background:color-mix(in srgb,var(--m-{role}) {pct:.0f}%,transparent)'"
        rows_html += pv.campaign_row(
            name=name, status=str(r.get("st") or "Unknown"), channel=channel, tid=tid,
            cells=(f"<td{heat('cost', cost)}>{m(cost)}</td>"
                   f"<td{heat('imp', imp)}>{imp:,.0f}</td>"
                   f"<td{heat('clk', clk)}>{clk:,.0f}</td>"
                   f"<td>{_rate(clk, imp)}</td>"
                   f"<td{heat('conv', conv)}>{format(conv, ',.2f').rstrip('0').rstrip('.')}</td>"),
            cost=cost, conv=conv, tot_cost=0.0 if mixed else tot["cost"], tot_conv=conv_total,
            per=_per(cost, conv), target=target if (act == _default_act and not mixed) else None,
            lost_b=pv.lost_share(r.get("lost_b"), r.get("elig_b")),
            lost_r=pv.lost_share(r.get("lost_r"), r.get("elig_r")), cid=str(r.get("campaign_id") or ""))
    # Round 12 (the Loom): the campaign card is the working surface --
    # name search and status filter, scoped to the rows actually loaded.
    # Presentation only; every number and rule above is unchanged.
    table = (
        "<div class='card' data-gx-campaigns>"
        f"<div class='card-head'><h2>Campaign performance</h2>"
        f"<span class='small'>{len(camps)} campaign{'s' if len(camps) != 1 else ''}</span></div>"
        "<div class='toolbar'>"
        "<input type='search' id='gx-campaign-search' placeholder='Search campaigns' "
        "aria-label='Search campaigns'>"
        "<select id='gx-campaign-status' aria-label='Filter by status'>"
        "<option value='all'>All statuses</option><option value='enabled'>Enabled</option>"
        "<option value='paused'>Paused</option></select></div>"
        "<p class='small' data-gx-noresults hidden>No loaded campaign matches the filter.</p>"
        "<div style='overflow-x:auto'><table class='tbl'>"
        "<thead><tr><th>Campaign</th><th>Spend</th><th>Impressions</th><th>Clicks</th>"
        f"<th>CTR</th><th>{html.escape(conv_label)}</th><th>Cost each</th>"
        "<th title='Share of the window&#39;s spend against share of its conversions'>Spend vs results</th>"
        "<th title='Impression share lost to budget and to ad rank, where the platform reports it'>"
        "Lost to budget / rank</th></tr></thead>"
        f"<tbody>{rows_html}</tbody></table></div>"
        "<p class='foot'>CTR is clicks over impressions for the window. A cost per "
        "conversion is shown only where conversions exist. Spend vs results sets each campaign's share of the "
        "spend against its share of the results, and flags one that takes far more of the money than it "
        "returns. Impression share lost is weighted by the impressions each day was eligible for; "
        "Not reported means the platform did not report it for that campaign."
        + (f" {html.escape(act)} is counted per campaign by the campaign's name, as {who} records it on "
           f"each conversion action." if act else "") + "</p></div>")

    m = lambda v: _display_money(v, cur)  # noqa: E731 - the board's own currency again after the rows
    _per = (lambda cost, n: m_unit(cost / n) if n else "&mdash;")  # noqa: E731
    # Round 198b (redesign G): the search terms become "Where the money
    # went": what is working and what is leaking, from the same read (its
    # top 25 by spend). Leaking rows link to the Search terms page, where
    # a negative is a reviewed draft, never a write from here.
    try:
        _terms_rows = f_terms.result()
    except Exception:  # noqa: BLE001 - terms are an extra, never the report's hostage
        _terms_rows = []
    terms = pv.money_went(
        _terms_rows, money=m_unit, target=target if (_default_act == "" and not mixed) else None,
        avg_cpa=(tot["cost"] / tot["conv"]) if (tot["conv"] and not mixed) else None,
        link=terms_link, link_label="Review on Search terms", mixed=mixed,
        why_mixed=(f"Spend is not shown: the accounts report in {cur_words}, and a search term row does not "
                   "say which." if mixed else ""))

    # 2026-09-14 (Jefe): "there is no receipt in the board". Meta has carried
    # its provenance since the beginning and Google never did, which made the
    # Google numbers the only ones on the product a client had to take on
    # faith. Same shape as Meta's: what the figure is made of, where it came
    # from, the window it covers, and the currency, which is the one place the
    # code belongs now that the tiles show a symbol.
    _gads_src = (f"{brand}, daily at campaign level, synced 5:00 AM PT" if tbl == "gads" else
                 f"{brand}, daily at campaign level, read each morning with an hourly read of today")
    _gads_cur = (f"Figures are in {html.escape(cur_words)}, each campaign in its own account's currency; money "
                 f"is never added across currencies." if mixed else
                 f"Figures are in {html.escape(cur)}." if cur
                 else "This account reports no currency.")
    receipt = (
        "<details class='gx-receipt'><summary><svg class='pv-ico' viewBox='0 0 16 16' width='14' height='14' "
        "aria-hidden='true' focusable='false' fill='none' stroke='currentColor' stroke-width='1.4' "
        "stroke-linecap='round' stroke-linejoin='round'><path d='M4 1.5h8v13l-2-1.2-2 1.2-2-1.2-2 1.2z'/>"
        "<path d='M6 5h4M6 8h4M6 11h2'/></svg>How these numbers are made</summary>"
        "<div class='rc'>"
        f"<div class='rc-f'>Spend is the sum of recorded campaign cost. "
        f"Conversions are {who}'s own recorded conversion actions, not a "
        f"count we derive. Cost per conversion is spend divided by those "
        f"conversions.</div>"
        f"<div class='rc-s'>{_gads_src}</div>"
        f"<div class='rc-w'>{start.isoformat()} to {end.isoformat()}, "
        f"all campaigns. {_gads_cur}</div>"
        "<div class='rc-note'>A campaign with no recorded conversions shows "
        "no cost per conversion rather than a zero, because dividing by "
        "nothing is not a result.</div>"
        "</div></details>")
    # The Meta layout (Jefe): the chosen metric per day beside the path to
    # results, and the conversion picker above both.
    daily, daily_err = _got(f_daily, [])
    metric = metric if metric in dict(GADS_TREND_METRICS) else "spend"
    col = {"spend": "cost", "clicks": "clk", "impressions": "imp"}
    series = []
    for r in daily:
        d = str(r.get("d") or "")
        if not d:
            continue
        if metric == "conversions":
            v = act_by_day.get(d, 0.0) if act else float(r.get("conv") or 0)
        else:
            v = float(r.get(col[metric]) or 0)
        series.append((d, v))
    mlabel = conv_label if metric == "conversions" else dict(GADS_TREND_METRICS)[metric]
    links = links or {}
    pills = ("<span class='track' style='margin-left:auto'>" + "".join(
        f"<a class='rangepill{' active' if mid == metric else ''}' href='{html.escape(links.get(mid, '#'), quote=True)}'>"
        f"{html.escape(conv_label) if mid == 'conversions' else lbl}</a>"
        for mid, lbl in GADS_TREND_METRICS) + "</span>") if links else ""
    if mixed and metric == "spend":
        chart = (f"<p class='muted'>Spend per day is not drawn: these accounts report in {html.escape(cur_words)}, "
                 "and a day's spend in different currencies is not one number. Pick another metric above.</p>")
    elif len(series) >= 2:
        chart = _trend_svg(series, metric, html.escape(mlabel))
    else:
        chart = ("<p class='muted'>" + (f"The daily rows could not be read just now ({html.escape(daily_err)})."
                 if daily_err else "Fewer than two recorded days in this window, so there is no line to draw.")
                 + "</p>")
    _role = pv.METRIC_ROLE.get(metric, "spend")
    trend_card = (f"<div class='card pv-trend' data-metric='{_role}'>"
                  "<div style='display:flex;align-items:center;flex-wrap:wrap;gap:10px'>"
                  f"<h3 style='margin:0'>{html.escape(mlabel)} per day</h3>{pills}</div>{chart}</div>")
    # Round 198 (redesign E): the funnel replaces "The path to results",
    # which repeated the tiles. Each step adds its rate and how the rate
    # moved; customers join from the CRM when one is connected.
    path_card = ""   # filled after the CRM read below
    form, notes = "", []
    if actions and form_action:
        opts = (f"<option value='{GADS_ALL}'{'' if act else ' selected'}>Conversions, {who}'s primary actions "
                f"&middot; {tot['conv']:,.0f}</option>")
        extra = [(act, 0.0, "")] if act and act not in known else []
        for a_name, n, cat in extra + actions:
            pretty = a_name[:60] + (f" ({cat.replace('_', ' ').lower()})" if cat and cat != "UNKNOWN" else "")
            opts += (f"<option value='{html.escape(a_name, quote=True)}'{' selected' if a_name == act else ''}>"
                     f"{html.escape(pretty)} &middot; {n:,.0f}</option>")
        form = (f"<div class='rangebar'><form method='get' action='{html.escape(form_action, quote=True)}' "
                f"class='rangeform gx-conv-pick'>{hidden}<div class='ctl-field'>"
                f"<label class='ctl-label' for='ctl-gact'>Conversion</label>"
                f"<select id='ctl-gact' name='gact' onchange='this.form.requestSubmit()' aria-label='Conversion'>"
                f"{opts}</select></div><noscript><button class='rangego'>Go</button></noscript></form></div>")
        if not action and act and act == default_action:
            notes.append(f"Counting <b>{html.escape(act)}</b>, this client's saved default. Any conversion in the "
                         f"list recomputes the board; Settings keeps the default.")
    elif actions_err:
        notes.append(f"The conversion actions could not be read just now ({html.escape(actions_err)}); the board "
                     f"counts {who}'s Conversions column.")
    if act_note:
        notes.append(act_note)
    picker = form + "".join(f"<p class='foot'>{n}</p>" for n in notes)
    head = (f"<div class='card gx-gads-results'><h2>Account results</h2>{{verdict}}"
            f"<p class='muted'>{start.isoformat()} to {end.isoformat()}, from the campaigns "
            f"this account ran. Conversions are {who}'s own recorded conversion actions"
            + (f"; this board counts {html.escape(act)}" if act else "") + ".</p>"
            f"{tiles}{receipt}</div>")
    inspector = ("<dialog class='gx-drawer' id='gx-inspect' aria-labelledby='gx-inspect-title'>"
                 "<div class='gx-modal-head'><h2 id='gx-inspect-title' data-gx-title>Campaign</h2>"
                 "<button type='button' class='gx-icon-btn' data-gx-close aria-label='Close inspector'>"
                 "&times;</button></div><div class='gx-drawer-body'></div></dialog>")
    # Round 159: the side by side card, the truth first.
    try:
        _daily_rows = f_daily.result()
    except Exception:  # noqa: BLE001 - the trend card already says so
        _daily_rows = []
    _trend = [(str(r.get("d")), {"spend": float(r.get("cost") or 0)}) for r in _daily_rows]
    ga4_n, ga4_err = None, ""
    try:
        _g = f_ga4.result()
        if _g and int(_g[0].get("n") or 0) > 0 and _g[0].get("ke") not in (None, ""):
            ga4_n = float(_g[0]["ke"])
    except Exception as e:  # noqa: BLE001 - a GA4 read that fails hides its slot
        ga4_err = type(e).__name__
    crm, crm_err = None, ""
    try:
        crm = f_crm.result()
    except Exception as e:  # noqa: BLE001 - a failed read is not "no CRM" (TR-159-1)
        crm_err = type(e).__name__
    witnesses = render_truth_card(
        brand=brand, tbl=tbl, platform_label=conv_label, platform_n=conv_total,
        ga4_n=ga4_n, ga4_err=ga4_err, crm=crm, trend=_trend, sot=sot, crm_err=crm_err)
    if witnesses:
        # Round 198 (redesign C): the gap as a percent and what it means.
        # Only against GA4, which reads this platform's own paid clicks; the
        # CRM is every channel and already has its count gap (review r198 S1).
        _gap = pv.truth_gap(conv_total, ga4_n, brand, "GA4") if ga4_n is not None else ""
        if _gap and witnesses.endswith("</div>"):
            witnesses = witnesses[:-len("</div>")] + _gap + "</div>"
    elif not ga4_err and not crm_err:
        # Fix 8: the truth check shows on every search platform, and says
        # what would fill it when there is nothing to compare yet.
        witnesses = pv.truth_empty(brand=brand, platform_label=conv_label, platform_n=conv_total,
                                   pairs=" or ".join(TRUTH_GA4_SOURCES.get(tbl, ())))
    path_card = pv.funnel(imp=tot["imp"], clk=tot["clk"], conv=conv_total, conv_label=conv_label,
                          prev=({"imp": prev.get("imp"), "clk": prev.get("clk"), "conv": p_conv} if prev else None),
                          crm_total=float(crm.get("total") or 0) if crm else None,
                          crm_label=str((crm or {}).get("label") or "confirmed results"),
                          note=f"{who} counts under its own conversion settings. This is not a matched customer "
                               "journey.")
    perf = f"<div class='mv5-grid gx-gads-perf'>{trend_card}{path_card}</div>"
    # Redesign A: the verdict line, from the numbers above and the lead
    # factor in diagnose.py; it never invents a cause.
    _diag = None
    if prev and not mixed:
        try:
            _dg = _diagnose_mod()
            _diag = _dg.decompose(
                {"spend": tot["cost"], "impressions": tot["imp"], "clicks": tot["clk"], "results": conv_total},
                {"spend": p_cost, "impressions": prev.get("imp"), "clicks": prev.get("clk"), "results": p_conv})
        except Exception:  # noqa: BLE001 - the verdict says only what moved
            _diag = None
    _vtext = pv.verdict(conv_label=conv_label, conv=conv_total, prev_conv=p_conv if prev else None,
                        spend=None if mixed else tot["cost"], prev_spend=p_cost if prev else None,
                        money=m_unit, camps=camps, conv_of=camp_conv, cpa_label=cpa_word.lower(), diag=_diag)
    head = head.replace("{verdict}", f"<p class='pv-verdict' data-pv-verdict>{_vtext}</p>", 1)
    return picker + head + witnesses + perf + table + terms + details_html + inspector


def _meta_objective_words(raw) -> str:
    """OUTCOME_LEADS reads Leads; LINK_CLICKS reads Link clicks."""
    t = str(raw or "").strip().upper()
    if not t:
        return "Objective not recorded"
    t = t[len("OUTCOME_"):] if t.startswith("OUTCOME_") else t
    t = t.replace("_", " ").strip().lower()
    return (t[:1].upper() + t[1:]) if t else "Objective not recorded"


def render_meta_perf(data: dict | None, cfg: dict | None = None, opts: dict | None = None) -> str:
    """Round 332 (Meta 1c, slice 1): Meta's Performance page on the shared
    perf_view skeleton (the verdict, tiles by metric color, the funnel and
    the campaign table Google Ads and Microsoft Ads draw), in Meta's words:
    results, cost per result, link clicks, landing page views, frequency.

    Pure over a fetch_meta result: nothing here reads anything. Money is the
    Meta tab's (meta_money_of): one currency in that currency, several never
    added, unverified held. The goal applies only under the client's default
    result, as on the tab."""
    if not data or not data.get("current"):
        return ("<div class='card'><p class='muted'>Campaign data is syncing; "
                "this page fills in after the next daily run.</p></div>")
    pv = _perf_view()
    cfg, opts = cfg or {}, opts or {}
    cur, pri = data.get("current") or {}, data.get("prior") or {}
    window = int(data.get("window") or 0)
    cmp_mode = opts.get("cmp") if opts.get("cmp") in ("prev", "off") else "prev"
    ra = data.get("ra") or ""
    rlabel = (_action_label(ra, data.get("cc_names") or {}) if ra
              else (str(opts.get("result_label") or "Results").strip() or "Results"))
    rplural = rlabel + ("" if rlabel.lower().endswith("s") else "s")
    esc = html.escape
    money = meta_money_of(data, opts.get("meta_currency", ""))
    if money.held:
        return money.hold_card("Meta performance for these dates")
    curs = [c for c in (data.get("currencies") or []) if c]
    mixed = len(curs) > 1
    cur_words = " and ".join([", ".join(curs[:-1]), curs[-1]]) if mixed else ""
    spend_by = data.get("spend_by_currency") or {}
    camp_curs = data.get("campaign_currencies") or {}

    def big(v):
        return money(v, ",.0f")

    def unit(v):
        return money(v, ",.2f")

    f = lambda d, k: float((d or {}).get(k) or 0)  # noqa: E731
    spend, res = f(cur, "spend"), f(cur, "results")
    imp, lck, lpv = f(cur, "impressions"), f(cur, "link_clicks"), f(cur, "lpv")
    use_prev = cmp_mode == "prev" and bool(pri)
    p_spend, p_res = f(pri, "spend"), f(pri, "results")

    def dl(now, before, good="up"):
        if not use_prev or not before:
            return ""
        return _delta(now, before, window, good=good)

    goal = _f_or_none((cfg.get("primary_kpi") or {}).get("goal_cost"))
    goal_ok = bool(goal and goal > 0 and data.get("ra_is_default")) and not mixed
    cpr = (spend / res) if (res and not mixed) else None
    p_cpr = (p_spend / p_res) if (p_res and p_spend) else None
    rl = esc(rlabel.lower())
    cpr_word = f"Cost per {rl}"
    # Round 332 review: the window is the one the page asked for, never dates from the data.
    when = _meta_perf_span(opts.get("start") or data.get("start"), opts.get("end") or data.get("end"))

    # The verdict: perf_view's sentences, then the goal in plain words.
    camps = [c for c in (data.get("campaigns") or []) if (c.get("spend") or 0) > 0]
    vtext = pv.verdict(conv_label=rplural, conv=res, prev_conv=p_res if use_prev else None,
                       spend=None if mixed else spend, prev_spend=p_spend if use_prev else None,
                       money=unit, camps=camps,
                       conv_of=lambda r: float(r.get("results") or 0), cpa_label=f"cost per {rl}")
    # Round 332 review: mid sentence the result word is lower case on this
    # page ("553 leads", "1 lead"); perf_view's own wording is unchanged.
    _head = f"{pv._n(res)} {esc(rplural)} "   # noqa: SLF001 - the same number format
    if vtext.startswith(_head):
        vtext = f"{pv._n(res)} {esc((rlabel if res == 1 else rplural).lower())} " + vtext[len(_head):]  # noqa: SLF001
    if mixed:
        vtext += f" Spend is in {esc(cur_words)}, shown per currency and never added."
    if goal_ok and cpr is not None:
        # Round 332 review: the cost per result is said once. When the
        # sentence above already names it, the goal joins that sentence.
        amount, side = unit(cpr), ("under" if cpr <= goal else "over")
        # Only after the cost clause ("held at X", "to X"), never the spend.
        at = max(vtext.rfind(f"held at {amount}"), vtext.rfind(f" to {amount}"))
        if at >= 0:
            at = vtext.index(amount, at)
            vtext = vtext[:at + len(amount)] + f", {side} the {unit(goal)} goal" + vtext[at + len(amount):]
        else:
            vtext += f" Cost per {rl} is {amount}, {side} the {unit(goal)} goal."
    elif goal_ok and not res:
        vtext += f" No {esc(rplural.lower())} yet against a goal of {unit(goal)} each."
    verdict = f"<p class='pv-verdict' data-pv-verdict>{vtext}</p>"

    # The tiles: three that say whether the money worked, then the rest.
    tiles = "<div class='tiles pv-main'>"
    if mixed:
        tiles += pv.tile("spend", "Spend, per currency",
                         "<br>".join(_cur_money(spend_by.get(c, 0.0), c) for c in curs),
                         "Never added across currencies")
    else:
        tiles += pv.tile("spend", "Spend", big(spend), chip=dl(spend, p_spend, good=None))
    tiles += pv.tile("conv", esc(rplural), f"{res:,.0f}", chip=dl(res, p_res))
    if not mixed:
        chip = dl(cpr, p_cpr, good="down") if (cpr is not None and p_cpr) else ""
        if goal_ok:
            chip += pv.target_chip(cpr, goal, unit)
        tiles += pv.tile("cpa", cpr_word, unit(cpr) if cpr is not None else "No results",
                         "" if cpr is not None else f"no {esc(rplural.lower())} in this window", chip=chip)
    tiles += "</div><div class='tiles pv-more'>"
    tiles += pv.tile("clicks", "Link clicks", f"{lck:,.0f}", chip=dl(lck, f(pri, "link_clicks")), small=True)
    tiles += pv.tile("imp", "Impressions", f"{imp:,.0f}", chip=dl(imp, f(pri, "impressions")), small=True)
    # Round 420 (section 8 round 4): message conversations for a Leads client,
    # beside the result and never added to it, as on the Meta tab.
    _msgs = data.get("messages") or {}
    if (_leads_mode(cfg) and (_msgs.get("current") or _msgs.get("prior"))
            and _canonical_action(str(data.get("ra") or "")) != "messaging_started"):
        _mc, _mp = float(_msgs.get("current") or 0), float(_msgs.get("prior") or 0)
        tiles += pv.tile("conv", "Message conversations", f"{_mc:,.0f}",
                         "started from the ads, as Meta reports them; not added to the result",
                         chip=dl(_mc, _mp), small=True)
    exact = (data.get("exact") or {}).get("current") or {}
    if _f_or_none(exact.get("frequency")):
        tiles += pv.tile("imp", "Frequency", f"{float(exact['frequency']):.2f}",
                         "impressions per person reached, one account read for the window", small=True)
    # ROAS by the tab's rule: purchase value from sales objective campaigns,
    # over those campaigns' spend; never blended with lead campaigns.
    sales = [c for c in camps if any(w in str(c.get("objective") or "").upper() for w in ("SALES", "PURCHASE"))]
    s_spend = sum(float(c.get("spend") or 0) for c in sales)
    s_val = sum(float(c.get("purchase_value") or 0) for c in sales)
    if s_val > 0 and s_spend >= 100 and not mixed and not _leads_mode(cfg):   # round 414
        tiles += pv.tile("value", "ROAS", f"{s_val / s_spend:.2f}",
                         f"purchase value {big(s_val)} over spend, sales campaigns only", small=True)
    tiles += "</div>"
    if not mixed:
        tiles += money.note()
    if use_prev and spend > 0 and not mixed and p_spend < 0.25 * spend:
        tiles += ("<p class='foot'>The prior period had little or no spend, so these changes measure against "
                  "almost nothing.</p>")

    # The funnel: Meta's four stages; landing page views only when tracked.
    prev = ({"imp": f(pri, "impressions"), "clk": f(pri, "link_clicks"), "conv": p_res, "mid": f(pri, "lpv")}
            if use_prev else None)
    mid = ({"label": "Landing page views", "value": lpv, "words": "of link clicks reached the page",
            "role": "clicks"} if lpv > 0 else None)
    funnel = pv.funnel(imp=imp, clk=lck, conv=res, conv_label=rplural, prev=prev, clk_label="Link clicks",
                       mid=mid, conv_words=("of landing page views led to a result" if mid
                                            else "of link clicks led to a result"),
                       note="Meta counts results under its own attribution settings. This is not a matched "
                            "customer journey.")

    # The campaign table: perf_view's row, with frequency and Meta's status.
    hi = {k: max((float(c.get(k) or 0) for c in camps), default=0.0)
          for k in ("spend", "impressions", "link_clicks", "results")}

    def heat(key, val):
        if not hi[key]:
            return ""
        role = {"spend": "spend", "impressions": "imp", "link_clicks": "clicks", "results": "conv"}[key]
        return f" style='background:color-mix(in srgb,var(--m-{role}) {4 + 22 * val / hi[key]:.0f}%,transparent)'"

    # Round 332 review: a column is drawn only when the read carries it for
    # at least one campaign; a column of "Not reported" on every row is noise.
    has_status = any(str(c.get("effective_status") or c.get("status") or "").strip() for c in camps)
    has_freq = any((_f_or_none(c.get("reach")) or 0) > 0 or (_f_or_none(c.get("frequency")) or 0) > 0
                   for c in camps)
    rows_html, details = "", ""
    for i, c in enumerate(camps):
        c_sp, c_imp, c_lck, c_res = (float(c.get(k) or 0) for k in ("spend", "impressions", "link_clicks", "results"))
        reach = _f_or_none(c.get("reach"))
        freq = f"{c_imp / reach:.2f}" if (reach and reach > 0 and c_imp) else None
        if freq is None and (_f_or_none(c.get("frequency")) or 0) > 0:
            freq = f"{float(c['frequency']):.2f}"
        sp_td, each = big(c_sp), (unit(c_sp / c_res) if c_res else "No results")
        if mixed:
            own = camp_curs.get(c.get("name")) or {}
            if len(own) == 1:
                (_oc, _ov), = own.items()
                sp_td = _cur_money(c_sp, _oc)
                each = _cur_money(c_sp / c_res, _oc) if c_res else "No results"
            else:
                sp_td, each = ("Not added" if own else "Currency not recorded"), "Not added"
        name = esc(str(c.get("name") or "Unnamed campaign"), quote=True)
        objective = esc(_meta_objective_words(c.get("objective")))
        status = str(c.get("effective_status") or c.get("status") or "Not reported")
        tid = f"meta-campaign-{i}"
        details += (f"<template id='{tid}'><p class='small'>"
                    + (f"{esc(pv.status_words(status))} &middot; " if has_status else "") + f"{objective} "
                    f"&middot; {when}</p><div class='ov-grid'>"
                    + "".join(f"<div class='tile'><div class='t-label'>{lbl}</div><div class='t-value'>{val}</div></div>"
                              for lbl, val in (("Spend", sp_td), ("Impressions", f"{c_imp:,.0f}"),
                                               ("Link clicks", f"{c_lck:,.0f}"),
                                               ("Frequency", freq or "Not reported"),
                                               (esc(rplural), f"{c_res:,.0f}"), (cpr_word, each))
                              if lbl != "Frequency" or has_freq)
                    + "</div><p class='scope'>Meta attributed results under the ad account's own settings."
                      "</p></template>")
        rows_html += pv.campaign_row(
            name=name, status=status, channel=objective, tid=tid,
            cells=(f"<td{'' if mixed else heat('spend', c_sp)}>{sp_td}</td>"
                   f"<td{heat('impressions', c_imp)}>{c_imp:,.0f}</td>"
                   f"<td{heat('link_clicks', c_lck)}>{c_lck:,.0f}</td>"
                   + ((f"<td data-freq>{freq}</td>" if freq else "<td class='muted' data-freq>Not reported</td>")
                      if has_freq else "")
                   + f"<td{heat('results', c_res)}>{c_res:,.0f}</td>"),
            cost=c_sp, conv=c_res, tot_cost=0.0 if mixed else spend, tot_conv=res, per=each,
            target=goal if goal_ok else None, lost_b=None, lost_r=None, lost=False, chip=has_status)
    if camps:
        table = ("<div class='card' data-meta-campaigns><div class='card-head'><h2>Campaign performance</h2>"
                 f"<span class='small'>{len(camps)} campaign{'s' if len(camps) != 1 else ''}</span></div>"
                 "<div style='overflow-x:auto'><table class='tbl'><thead><tr><th>Campaign</th><th>Spend</th>"
                 "<th>Impressions</th><th>Link clicks</th>"
                 + ("<th title='Impressions per person reached over the window'>Frequency</th>" if has_freq else "")
                 + 
                 f"<th>{esc(rplural)}</th><th>Cost each</th>"
                 "<th title='Share of the window&#39;s spend against share of its results'>Spend vs results</th>"
                 f"</tr></thead><tbody>{rows_html}</tbody></table></div>"
                 f"<p class='foot'>Campaigns with spend in the window. The {esc(rplural)} column counts the "
                 f"{esc(rlabel)} result for every campaign.</p></div>")
    else:
        table = "<div class='card'><p class='muted'>No campaign had spend in this window.</p></div>"
    inspector = ("<dialog class='gx-drawer' id='gx-inspect' aria-labelledby='gx-inspect-title'>"
                 "<div class='gx-modal-head'><h2 id='gx-inspect-title' data-gx-title>Campaign</h2>"
                 "<button type='button' class='gx-icon-btn' data-gx-close aria-label='Close inspector'>"
                 "&times;</button></div><div class='gx-drawer-body'></div></dialog>") if camps else ""
    scope = (f", campaign {esc(str(data.get('camp')))}" if data.get("camp") else ", all campaigns")
    mixed_note = (f"<p class='foot meta-mixed'>These Meta ad accounts report in {esc(cur_words)}. Money is shown "
                  "per currency and never added across them, so there is no total spend"
                  # Round 455: a Leads client sees no ROAS (round 414), so the note names none.
                  + (" or cost per result here.</p>" if _leads_mode(cfg) else
                     ", cost per result or return on spend here.</p>") if mixed else "")
    head = ("<div class='card gx-gads-results' data-meta-perf><h2>Account results</h2>" + verdict
            + f"<p class='muted' data-meta-window>{when}{scope}. Dates in the ad account's "
              f"time zone; {esc(rplural)} are Meta's own count under the account's attribution settings.</p>"
            + mixed_note + tiles + "</div>")
    # Round 333: the daily trend (the tab's own card) and the Meta vs GA4
    # frame (the tab's lazy section), between the tiles and the funnel.
    trend_card = ""
    t = opts.get("trend")
    if isinstance(t, dict):
        metric = t.get("metric") if t.get("metric") in dict(META_TREND_METRICS) else "spend"
        mlabel = esc(rplural) if metric == "results" else dict(META_TREND_METRICS)[metric]
        trend_card = ("<div class='meta-perf-trend' data-meta-trend><style>.meta-perf-trend .track{display:flex;"
                      "flex-wrap:wrap;gap:4px;max-width:100%}.meta-perf-trend .rangepill{white-space:nowrap}</style>"
                      + meta_trend_card(data.get("trend") or [], metric, mlabel, esc(rplural), t.get("links") or {},
                                        t.get("marks") or [], cur_words if mixed else "",
                                        mark_href=t.get("mark_href") or "", mark_sep=", ") + "</div>")
    lens = opts.get("dual_lens") or ""
    if lens:
        # Round 333: the frame keeps its height only while it loads.
        lens = ("<div class='meta-perf-lens'><style>.meta-perf-lens turbo-frame[complete]{min-height:0 !important}"
                "</style>" + lens + "</div>")
    # Round 335 (Meta 2, slice 2): Where the money went, the lazy frame
    # (meta_money_card on its own request) between the table and the changes.
    # Round 337 (Meta 2, the expected line, slice 2): against what we
    # expected, a lazy frame (meta_expected_card) right under the verdict.
    return (head + (opts.get("expected") or "") + trend_card + lens + funnel + table + (opts.get("money") or "")
            + (opts.get("changes") or "") + details + inspector)


# Round 335 (Meta 2, slice 2): one read for Where the money went. Ad sets
# with spend in the window (the top 40 by spend), with Meta's default
# result per ad set and every action type's count per ad set, as flat rows
# so the page picks the result fetch_meta resolves without waiting on it.
# The action counts are not narrowed to one action type for that reason:
# the result is known only after fetch_meta resolves it. They are bounded by
# the 40 ad sets. Review R335-3: the order breaks ties by id, so both uses of
# `a` keep the same 40.
_META_MONEY_SQL = '''
WITH a AS (
  SELECT adset_id, ANY_VALUE(adset_name) AS adset_name, ANY_VALUE(campaign_name) AS campaign_name,
    UPPER(IFNULL(ANY_VALUE(currency), '')) AS cur, SUM(spend) AS spend, SUM(primary_conversions) AS n
  FROM `{p}.meta_adsets`
  WHERE client_slug=@slug AND date BETWEEN @start AND @end AND (@camp = '' OR campaign_name = @camp)
  GROUP BY adset_id HAVING SUM(spend) > 0
  ORDER BY spend DESC, adset_id LIMIT 40
),
l AS (
  SELECT adset_id, action_type, SUM(actions) AS n
  FROM `{p}.meta_actions_ads`
  WHERE client_slug=@slug AND date BETWEEN @start AND @end AND (@camp = '' OR campaign_name = @camp)
    AND adset_id IN (SELECT adset_id FROM a)
  GROUP BY adset_id, action_type HAVING n > 0
)
SELECT 'a' AS kind, adset_id, adset_name, campaign_name, cur, spend, n, CAST(NULL AS STRING) AS action_type FROM a
UNION ALL
SELECT 'l' AS kind, adset_id, CAST(NULL AS STRING), CAST(NULL AS STRING), CAST(NULL AS STRING),
  CAST(NULL AS FLOAT64), n, action_type FROM l
'''


def fetch_meta_money(slug: str, token: str, start, end, camp: str = "") -> list:
    """Round 335: the ad sets for Where the money went, one read, every
    value a parameter. Raises when the read fails (the caller leaves the
    card out)."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    return _rows(_META_MONEY_SQL.format(p=p), _meta_cur_params(slug, start, end, camp), token)


def meta_money_rows(rows, ra: str = "") -> list:
    """The read's flat rows as ad sets: {"id", "name", "campaign", "cur",
    "spend", "results"}. Results are the resolved result's count per ad set
    (`ra`), or Meta's default result when nothing is resolved, the rule the
    campaign page's ad set table keeps."""
    sets, acts = {}, {}
    for r in rows or []:
        r = r or {}
        aid = str(r.get("adset_id") or "")
        if not aid:
            continue
        try:
            n = float(r.get("n") or 0)
        except (TypeError, ValueError):
            n = 0.0
        if r.get("kind") == "a":
            try:
                sp = float(r.get("spend") or 0)
            except (TypeError, ValueError):
                sp = 0.0
            sets[aid] = {"id": aid, "name": str(r.get("adset_name") or ""),
                         "campaign": str(r.get("campaign_name") or ""), "cur": _norm_cur(r.get("cur")),
                         "spend": sp, "default": n}
        elif r.get("kind") == "l" and ra and str(r.get("action_type") or "") == ra:
            acts[aid] = acts.get(aid, 0.0) + n
    out = []
    for aid, a in sets.items():
        if a["spend"] <= 0:
            continue
        a = dict(a)
        a["results"] = acts.get(aid, 0.0) if ra else a.pop("default")
        a.pop("default", None)
        out.append(a)
    out.sort(key=lambda a: -a["spend"])
    return out


def meta_money_went(rows, *, ra: str, unit, rlabel: str, rplural: str, goal, avg, mixed: bool,
                    cur_words: str = "", href=None) -> str:
    """Round 335: perf_view's Where the money went card over Meta's ad sets,
    in Meta's words. Mixed currencies: counts only, never money. `href(ad
    set)` gives a leaking row its link (the campaign page scoped to it)."""
    pv = _perf_view()
    sets = meta_money_rows(rows, ra)
    if not sets:
        return ""
    codes = {a["cur"] for a in sets if a["cur"]}
    mixed = mixed or len(codes) > 1
    # Review R335-2: a label that is already plural ("Results", "Qualified
    # Signups") reads as "result" in the sentence, never "a cost per results".
    one, many = ((rlabel.lower(), rplural.lower()) if rlabel != rplural else ("result", "results"))
    terms = []
    for a in sets:
        t = {"term": a["name"] or "Unnamed ad set", "cost": a["spend"], "conv": a["results"],
             "sub": f"in {a['campaign']}" if a["campaign"] else ""}
        if callable(href):
            try:
                t["href"], t["link_label"] = href(a), "Open the ad set"
            except Exception:  # noqa: BLE001 - a row without its link, never no card
                pass
        terms.append(t)
    words = {"lead": "Ad sets, by what their spend returned.", "one": one, "many": many,
             "bar": f"the {unit(goal)} goal" if goal else ""}
    why = (f"Spend is not shown: these ad sets report in {cur_words or ' and '.join(sorted(codes))}, "
           "and money is never added across currencies." if mixed else "")
    return pv.money_went(terms, money=unit, target=None if mixed else goal,
                         avg_cpa=None if mixed else avg, mixed=mixed, why_mixed=why, words=words)


def meta_money_card(data: dict | None, adsets, cfg: dict | None = None, opts: dict | None = None) -> str:
    """Round 335: Where the money went for Meta's Performance page, from the
    same fetch_meta result the page draws (on the frame's request the read
    cache answers it) and the ad set read. The result, its word, the money,
    the goal and the account average are worked out exactly as
    render_meta_perf works them out; nothing is taken from the address."""
    if not data or not data.get("current") or not isinstance(adsets, list):
        return ""
    cfg, opts = cfg or {}, opts or {}
    ra = str(data.get("ra") or "")
    rlabel = (_action_label(ra, data.get("cc_names") or {}) if ra
              else (str(opts.get("result_label") or "Results").strip() or "Results"))
    rplural = rlabel + ("" if rlabel.lower().endswith("s") else "s")
    money = meta_money_of(data, opts.get("meta_currency", ""))
    if money.held:
        return ""
    curs = [c for c in (data.get("currencies") or []) if c]
    mixed = len(curs) > 1
    cur_words = " and ".join([", ".join(curs[:-1]), curs[-1]]) if mixed else ""
    cur = data.get("current") or {}
    spend, res = float(cur.get("spend") or 0), float(cur.get("results") or 0)
    goal = _f_or_none((cfg.get("primary_kpi") or {}).get("goal_cost"))
    goal_ok = bool(goal and goal > 0 and data.get("ra_is_default")) and not mixed
    cpr = (spend / res) if (res and not mixed) else None
    return meta_money_went(adsets, ra=ra, unit=lambda v: money(v, ",.2f"), rlabel=rlabel, rplural=rplural,
                           goal=goal if goal_ok else None, avg=cpr, mixed=mixed, cur_words=cur_words,
                           href=opts.get("adset_href"))


# Round 337 (Meta 2, the expected line, slice 2): the nightly job's rows
# (src/expected.py, meta_expected) for the window, one small read.
_META_EXPECTED_SQL = ("SELECT CAST(date AS STRING) AS d, metric, expected, lo, hi, engine, "
                      "CAST(made_on AS STRING) AS made_on FROM `{p}.meta_expected` "
                      "WHERE client_slug = @slug AND date BETWEEN @start AND @end")
EXPECTED_STALE_DAYS = 7


def fetch_meta_expected(slug: str, token: str, start, end) -> list:
    """Round 337: the expected rows for the window, every value a parameter.
    Raises when the read fails (the caller says so in its frame)."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    try:
        return _rows(_META_EXPECTED_SQL.format(p=p), [_p("slug", slug), _p("start", start, "DATE"),
                                                      _p("end", end, "DATE")], token)
    except Exception as exc:  # noqa: BLE001
        # Before the nightly job's first run the table does not exist: that
        # is "nothing expected yet", not a failed read.
        if "Not found: Table" in str(exc) and "meta_expected" in str(exc):   # review R337-3: the house form
            return []
        raise


def meta_expected_card(data: dict | None, rows, opts: dict | None = None, today=None) -> str:
    """Round 337: actual against what was expected for the window's days, in
    Meta's words, from the same fetch_meta result the page draws and the
    nightly rows. Only days that have both an actual and an expected value
    count, on both sides. Results only under the client's default result
    (the forecast is of that result); spend only in one currency. Rows made
    more than EXPECTED_STALE_DAYS days ago are not used. "" when there is
    nothing to say; the frame then says why."""
    import datetime as _dt
    if not data or not data.get("current") or not isinstance(rows, list):
        return ""
    opts = opts or {}
    today = today or _dt.date.today()
    ra = str(data.get("ra") or "")
    rlabel = (_action_label(ra, data.get("cc_names") or {}) if ra
              else (str(opts.get("result_label") or "Results").strip() or "Results"))
    rplural = rlabel + ("" if rlabel.lower().endswith("s") else "s")
    money = meta_money_of(data, opts.get("meta_currency", ""))
    mixed = len([c for c in (data.get("currencies") or []) if c]) > 1
    esc = html.escape
    exp, engines, made = {}, set(), set()
    for r in rows:
        r = r or {}
        try:
            made_on = _dt.date.fromisoformat(str(r.get("made_on") or "")[:10])
            day = str(r.get("d") or "")[:10]
            _dt.date.fromisoformat(day)
            vals = tuple(float(r.get(k)) for k in ("expected", "lo", "hi"))
        except (TypeError, ValueError):
            continue
        if (today - made_on).days > EXPECTED_STALE_DAYS or not all(math.isfinite(v) and v >= 0 for v in vals):
            continue
        if str(r.get("metric")) in ("spend", "results"):
            exp[(str(r.get("metric")), day)] = vals
            engines.add(str(r.get("engine") or ""))
            made.add(made_on)
    actual = {}
    for day, bag in data.get("trend") or []:
        iso = day.isoformat() if hasattr(day, "isoformat") else str(day)[:10]
        actual[iso] = bag or {}
    window_days = len(actual)
    metrics = []
    if not (money.held or mixed):
        metrics.append(("spend", "Spend", lambda v: money(v, ",.0f")))
    # Review T420-3: the nightly forecast was made from stored results that
    # count purchases first before round 420, so a lead family fallback is not
    # compared against it.
    _fc_same = bool(data.get("ra_is_default")) and not data.get("ra_fallback")
    if _fc_same:
        # Review R337-1: a small count keeps one decimal, so a gap never reads as "16 against 16".
        metrics.append(("results", rplural, lambda v: f"{v:,.0f}" if v >= 10 or abs(v - round(v)) < 0.05 else f"{v:,.1f}"))
    lines, gaps, covered = [], [], 0
    for metric, word, fmt in metrics:
        days = sorted(d for d in actual if (metric, d) in exp and d < today.isoformat())
        if not days:
            continue
        covered = max(covered, len(days))
        a = sum(float(actual[d].get(metric) or 0) for d in days)
        e, lo, hi = (sum(exp[(metric, d)][i] for d in days) for i in range(3))
        verb = "was" if metric == "spend" else "were"
        if lo <= a <= hi:
            said = f"{esc(word)} {verb} within what we expected: {fmt(a)} against {fmt(e)} expected"
        elif e > 0 and round(abs(a - e) / e * 100) == 0:
            said = f"{esc(word)} {verb} about what we expected: {fmt(a)} against {fmt(e)} expected"
        elif e > 0:
            pct = (a - e) / e * 100
            said = (f"{esc(word)} {verb} {abs(pct):.0f}% {'below' if pct < 0 else 'above'} what we expected: "
                    f"{fmt(a)} against {fmt(e)} expected")
        else:
            said = f"{esc(word)} came to {fmt(a)} where none {'was' if metric == 'spend' else 'were'} expected"
        lines.append(f"<li data-exp-metric='{metric}' data-exp-side='"
                     f"{'in' if lo <= a <= hi else ('low' if a < lo else 'high')}'>{said} "
                     f"<span class='muted'>(range {fmt(lo)} to {fmt(hi)})</span>.</li>")
        if metric == "results":
            # The day furthest under its own range, by weekday, as the plan
            # words it ("below what we expected for a Tuesday").
            worst = None
            for d in days:
                av = float(actual[d].get(metric) or 0)
                ev, lv, _hv = exp[(metric, d)]
                if av < lv and ev > 0 and fmt(av) != fmt(ev):
                    short = (ev - av) / ev
                    if worst is None or short > worst[0]:
                        worst = (short, d, av, ev)
            if worst:
                wd = _dt.date.fromisoformat(worst[1])
                gaps.append(f"The furthest under was {wd:%A}, {wd:%b} {wd.day}: {fmt(worst[2])} "
                            f"{esc((rlabel if worst[2] == 1 else rplural).lower())} against {fmt(worst[3])} "
                            f"expected for that {wd:%A}.")
    if not lines:
        return ""
    eng = ("Prophet" if engines == {"prophet"} else "the weekday model" if engines == {"weekday"}
           else "Prophet and the weekday model")
    notes = []
    if covered < window_days:
        notes.append(f"Expected values cover {covered} of the window's {window_days} days with data; the other "
                     f"days are left out of both sides.")
    if data.get("ra_fallback"):
        notes.append(f"{esc(rplural)} are not compared: this account records its leads under another name, "
                     f"and the forecast was made before they were counted that way.")
    elif not data.get("ra_is_default"):
        notes.append(f"The forecast is of the client's default result, so {esc(rplural.lower())} are not "
                     f"compared.")
    if money.held or mixed:
        notes.append("Spend is not compared: these ad accounts report in more than one currency.")
    last = max(made)
    return ("<div class='card pv-expected' data-pv-expected><h2>Against what we expected</h2>"
            "<ul style='margin:6px 0 0;padding-left:18px;display:grid;gap:4px'>" + "".join(lines) + "</ul>"
            + "".join(f"<p class='small' data-exp-gap>{g}</p>" for g in gaps)
            + f"<p class='foot'>Each day's expected value was made by {eng} from the days before it, in the "
              f"nightly job (last made {last:%b} {last.day}). The range adds each day's own range, so it is wide."
            + (" " + " ".join(notes) if notes else "") + "</p></div>")


def _meta_perf_span(start, end) -> str:
    """'Sep 16 to Oct 13, 2026', the date control's way of naming a window."""
    import datetime as _dt
    try:
        a = start if isinstance(start, _dt.date) else _dt.date.fromisoformat(str(start))
        b = end if isinstance(end, _dt.date) else _dt.date.fromisoformat(str(end))
    except (TypeError, ValueError):
        return html.escape(f"{start} to {end}")
    first = f"{a:%b} {a.day}" + ("" if a.year == b.year else f", {a.year}")
    return f"{first} to {b:%b} {b.day}, {b.year}"


def _f_or_none(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def _leads_mode(cfg) -> bool:
    """Round 414 (section 8 round 4): True when the client's effective
    measurement mode (portal/measurement_mode.py) is Leads. A client that
    never chose, or a config without the field, reads as Revenue."""
    try:
        import measurement_mode as module
    except ImportError:
        from portal import measurement_mode as module
    return module.effective((cfg or {}).get("measurement_mode")) == module.LEADS


def _perf_view():
    try:
        import perf_view as module
    except ImportError:
        from portal import perf_view as module
    return module


def _diagnose_mod():
    try:
        import diagnose as module
    except ImportError:
        from portal import diagnose as module
    return module


# Round 159 (docket T1): the GA4 source / medium pairs that are this
# platform's paid clicks. Auto tagged Google Ads arrives as google / cpc;
# Microsoft Ads with auto tagging as bing / cpc (microsoft / cpc when a
# client tags by hand). Lower case, compared lower case.
TRUTH_GA4_SOURCES = {
    "gads": ("google / cpc",),
    "msads": ("bing / cpc", "microsoft / cpc"),
}


def _truth_mod():
    try:
        import truth as module
    except ImportError:
        from portal import truth as module
    return module


def render_truth_card(*, brand: str, tbl: str, platform_label: str, platform_n: float,
                      ga4_n, ga4_err: str, crm: dict | None, trend: list, sot: dict | None,
                      crm_err: str = "") -> str:
    """The platform, GA4 and the CRM side by side, the truth first.

    The card exists only when there is something to set the platform's count
    against (GA4 or the CRM), as on Meta. A source with no rows is absent,
    never a zero. The truth tile leads and is marked; when the chosen truth
    has nothing for the window the card says so and promotes nobody.
    """
    if (ga4_n is None and not crm and not crm_err and not ga4_err
            and _truth_mod().saved_choice(sot) == "auto"):
        return ""
    tr = _truth_mod().resolve(sot, bool(crm))
    if crm_err and _truth_mod().saved_choice(sot) in ("auto", "crm"):
        # TR-159-1: a CRM read that failed is not a CRM with no rows. When the
        # CRM is (or may be) the truth, the truth is unavailable here and no
        # other source is promoted in its place.
        tr = {"source": "crm", "missing": True,
              "why": f"The CRM could not be read just now ({crm_err}), so the truth is unavailable here. "
                     "No other source is promoted in its place."}
    src = tr["source"]
    pairs = " or ".join(TRUTH_GA4_SOURCES.get(tbl, ()))

    def tile(key, label, value, sub):
        mark = key == src
        cls = "tile truth-lead" if mark else "tile"
        lead = "Source of truth &middot; " if mark else ""
        flag = ' data-truth="1"' if mark else ""   # kept outside the f-string: Python 3.10 and 3.11 parse it
        return (f"<div class='{cls}' data-truth-slot='{key}'{flag}>"
                f"<div class='t-label'>{lead}{label}</div><div class='t-value'>{value}</div>"
                f"<div class='muted' style='font-size:.75rem'>{sub}</div></div>")

    slots = {
        "pixel": tile("pixel", f"{html.escape(brand)} {html.escape(platform_label.lower())}",
                      f"{platform_n:,.0f}", "the platform's own attribution window and settings"),
    }
    if ga4_n is not None:
        slots["ga4"] = tile("ga4", "GA4 key events", f"{ga4_n:,.0f}",
                            f"on {html.escape(pairs)} sessions, GA4's own model")
    elif src == "ga4":
        # TR-159-2: a pinned GA4 with nothing to show still holds the lead.
        slots["ga4"] = tile("ga4", "GA4 key events", "Absent",
                            (f"GA4 could not be read just now ({html.escape(ga4_err)})" if ga4_err
                             else f"no GA4 rows on {html.escape(pairs)} sessions for this window: absent, not zero"))
    if crm:
        cov = crm_coverage(crm, trend)
        lbl = html.escape(crm.get("label") or "confirmed results")
        if not cov["spend_days"]:
            # TR-159-3: no spending days (or no daily rows) leaves nothing to join.
            note = "no spending days in this window to join by date"
        elif cov["covers"]:
            _d = "day" if cov["spend_days"] == 1 else "days"
            note = (f"joined by date &middot; the one spending day answered" if cov["spend_days"] == 1
                    else f"joined by date &middot; all {cov['spend_days']} spending {_d} answered")
        else:
            note = (f"joined by date &middot; <b>{cov['answered']} of {cov['spend_days']}</b> spending days "
                    f"answered; the other {cov['unknown']} are outside what the CRM covers, so they are "
                    "absent, not zero")
        slots["crm"] = tile("crm", "Your CRM", f"{float(crm.get('total') or 0):,.0f}", f"{lbl}<br>{note}")
    elif crm_err:
        slots["crm"] = tile("crm", "Your CRM", "Unavailable",
                            f"the CRM could not be read just now ({html.escape(crm_err)})")
    elif src == "crm":
        slots["crm"] = tile("crm", "Your CRM", "Absent",
                            "no CRM rows for this window: absent, not zero")
    order = [src] + [k for k in ("pixel", "ga4", "crm") if k != src]
    tiles = "".join(slots[k] for k in order if k in slots)
    gap = ""
    if src == "crm" and crm and platform_n:
        diff = platform_n - float(crm.get("total") or 0)
        gap = (f" {html.escape(brand)} counts {abs(diff):,.0f} {'more' if diff > 0 else 'fewer'} than your CRM "
               "for this window." if diff else f" {html.escape(brand)} and your CRM agree for this window.")
    names = [n for n, k in ((brand, "pixel"), ("GA4", "ga4"), ("your CRM", "crm")) if k in slots]
    heading = "Results: " + " vs ".join(names)
    ga4_note = (f" GA4 could not be read just now ({html.escape(ga4_err)}), so its slot is hidden."
                if ga4_err and src != "ga4" else "")
    parts = [f"{html.escape(brand)} reports what it attributes under the account's own window"]
    if "ga4" in slots:
        parts.append("GA4 counts key events by session source under its own model")
    if "crm" in slots:
        parts.append("the CRM counts what the client's own system confirmed and cannot see an ad")
    foot = (f"{html.escape(tr['why'])}{gap} " + "; ".join(parts) + ". These answer different questions and are "
            f"not added together.{ga4_note} Configure sets which one is the truth.")
    return (f"<div class='card gx-truth' data-truth-card data-truth-source='{src}'>"
            f"<h2>{html.escape(heading)}</h2><div class='tiles'>{tiles}</div>"
            f"<p class='foot'>{foot}</p></div>")


def fetch_sessions_by_channel(slug: str, token: str, start, end, overrides: dict | None = None,
                              evidence: dict | None = None) -> dict:
    """{channel key: {'sessions', 'key_events'}} from GA4's traffic rows,
    each source and medium read through channelmap. Round 164: through
    channel_rules and the client's own changes, the same reading as the
    GA4 tab's By channel table."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    rows = _rows(
        f"SELECT sessionDefaultChannelGroup AS g, sessionSourceMedium AS sm, SUM(sessions) AS s, SUM(keyEvents) AS k "
        f"FROM `{p}.ga4_traffic` WHERE client_slug=@slug AND date BETWEEN @start AND @end GROUP BY 1, 2",
        [_p("slug", slug), _p("start", start, "DATE"), _p("end", end, "DATE")], token)
    out: dict = {}
    if callable(evidence):  # a read running beside this one (app.py measurement)
        try:
            evidence = evidence()
        except Exception:  # noqa: BLE001 - the rules then lean on the tags alone
            evidence = None
    ctx = _crules.context([(*_crules.split_pair(r.get("sm")), r.get("s")) for r in rows], evidence)
    for r in rows:
        src, med = _crules.split_pair(r.get("sm"))
        key, _o, _v = _crules.resolve(src, med, r.get("g") or "", ctx, overrides)
        g = out.setdefault(key, {"sessions": 0.0, "key_events": 0.0})
        g["sessions"] += float(r.get("s") or 0)
        g["key_events"] += float(r.get("k") or 0)
    return out


def _display_money(value, currency: str, places=None) -> str:
    """On screen money: the currency's symbol rather than its code. Receipts
    and billing keep _cur_money, which spells the code out."""
    try:
        from measurement_v2 import money_display as _md  # container layout
    except ImportError:  # pragma: no cover
        from portal.measurement_v2 import money_display as _md  # repo layout
    try:
        return _md(value, (currency or "").upper(), places=places)
    except Exception:  # noqa: BLE001
        return "&mdash;"


def _cur_money(value, currency: str) -> str:
    """Money in a named currency at its own scale; never a bare dollar sign
    on money whose currency is not known."""
    try:
        from measurement_v2 import money as _m  # container layout
    except ImportError:  # pragma: no cover
        from portal.measurement_v2 import money as _m  # repo layout
    try:
        return _m(value, (currency or "").upper())
    except Exception:  # noqa: BLE001
        return "&mdash;"


# ------------------------------------------------------------ Meta money (round 132)
# Jefe, Sep 27 2026: "who cares about currency, it should just be based on
# how the ad account is or at the client account". Every screen that shows
# Meta money writes it in the ad account's own currency: the one the rows
# recorded (the meta_* tables carry it), else the client's recorded Meta
# currency (the store field meta_currency), else the bare number with the
# words "currency not recorded" once per view. Never a guessed dollar sign.
# A view that holds two currencies shows each on its own and never adds
# them (round 131's render_meta rule, used everywhere). One account in USD
# renders byte for byte as before: the dollar sign and the same format.

CURRENCY_NOT_RECORDED = ("Currency not recorded for this ad account, so its amounts are shown as numbers "
                         "without a currency symbol.")


def _norm_cur(code) -> str:
    """A three letter currency code, upper case, or ""."""
    text = str(code or "").strip().upper()
    return text if re.fullmatch(r"[A-Z]{3}", text) else ""


def _code_money(value, code: str) -> str:
    """Money with its currency code, as _cur_money writes it. A code
    measurement_v2 has no scale for keeps its figure beside the code (two
    decimals) rather than losing it."""
    shown = _cur_money(value, code)
    if shown == "&mdash;" or "unavailable" in shown.lower():
        try:
            return f"{code} {float(value):,.2f}"
        except (TypeError, ValueError):
            return "&mdash;"
    return shown


def money_in(value, cur, spec: str = ",.0f") -> str:
    """One amount in its ad account's currency: USD keeps the dollar sign in
    the format the screen always used (spec), another recorded currency is
    written with its code (_code_money), and a currency not recorded is the
    bare number (the view says so once, MetaMoney.note)."""
    code = _norm_cur(cur)
    if code == "USD":
        return f"${value:{spec}}"
    if code:
        return _code_money(value, code)
    return f"{value:{spec}}"


# Round 133 (Codex R131-C03, taken where money can mix). One Meta ad account
# reports in one currency, so a client that reads one account has one
# currency by construction (Jefe, Sep 27: "based on how the ad account is or
# at the client account"): an unread, blank or empty currency read changes
# nothing there, and round 132's fallback (the rows' code, else the recorded
# currency, else bare numbers) stands. A client that reads more than one
# Meta account (or whose record cannot say) is where totals could add two
# currencies: there, money is shown only when the window's currencies were
# read, every row with spend had one, and a window with spend returned some.
# Otherwise the money is held and the view says why, in words.

CURRENCY_HELD_UNREAD = ("This client reads more than one Meta ad account, and the currencies they reported for "
                        "these dates could not be read, so their spend could be added across currencies. Money is "
                        "not shown until they are read. Refresh the page to try again.")
CURRENCY_HELD_UNRECORDED = ("This client reads more than one Meta ad account, and some of the spend in these dates "
                            "has no recorded currency, so it could be added across currencies. Money is not shown "
                            "for these dates. Choose other dates, or have these days collected again.")
HELD = "<span class='muted cur-held'>Not shown</span>"


class MetaCur(str):
    """The client's recorded Meta currency, as the text it always was, that
    also says whether the client reads more than one Meta ad account
    (can_mix). A plain text in its place cannot say, so it counts as can mix:
    a view never assumes one account it was not told of."""
    can_mix = True

    def __new__(cls, code="", can_mix: bool = True):
        out = super().__new__(cls, str(code or ""))
        out.can_mix = bool(can_mix)
        return out


def _meta_act(value) -> str:
    text = str(value or "").strip().lower()
    return text[4:] if text.startswith("act_") else text


def meta_can_mix(client) -> bool:
    """Does this client read more than one Meta ad account? The primary
    (meta_ad_account_id) and the others on the record (meta_accounts, the
    flat form round 130 added). A record that cannot be read, or an other
    accounts entry that is not a record (the round 131 poison marker), says
    yes: the only safe reading of "cannot tell"."""
    if not isinstance(client, dict):
        return True
    extra = client.get("meta_accounts")
    if extra is None:
        extra = []
    if not isinstance(extra, (list, tuple)):
        return True
    ids = {a for a in (_meta_act(client.get("meta_ad_account_id")),) if a}
    for e in extra:
        if not isinstance(e, dict) or any(str(k).startswith("!") for k in e):
            return True
        a = _meta_act(e.get("ad_account_id"))
        if a:
            ids.add(a)
    return len(ids) > 1


def meta_cur_of(client) -> MetaCur:
    """The recorded Meta currency and the account count, for the views."""
    c = client if isinstance(client, dict) else {}
    return MetaCur(str(c.get("meta_currency") or ""), meta_can_mix(client))


class MetaMoney:
    """How one view writes Meta money (round 132): in the one currency its
    rows recorded, else the client's recorded Meta currency, else as bare
    numbers with one note. With two or more currencies the view is mixed:
    money is never added across them and each amount carries its own code.

    Round 133: held (every amount "Not shown", note() says why) when the
    client can mix currencies (recorded.can_mix, see MetaCur) and the
    currencies are not verified: codes None (the read failed), a code that
    is blank (a row with no recorded currency), or verified=False from a
    caller that knows more (a window with spend whose read returned none)."""

    def __init__(self, codes=None, recorded: str = "", verified: bool | None = None):
        raw = None if codes is None else list(codes)
        found = sorted({c for c in (_norm_cur(x) for x in (raw or [])) if c})
        if verified is None:
            verified = raw is not None and all(_norm_cur(x) for x in raw)
        self.can_mix = bool(getattr(recorded, "can_mix", True))
        self.held = self.can_mix and not verified
        self.unread = raw is None
        self.codes = [] if self.held else found
        self.mixed = len(self.codes) > 1
        self.unit = "" if self.held else (found[0] if len(found) == 1 else ("" if found else _norm_cur(recorded)))
        self.missing = False

    @property
    def words(self) -> str:
        """The codes in words: "MXN and USD"."""
        c = self.codes
        if len(c) > 1:
            return " and ".join([", ".join(c[:-1]), c[-1]])
        return c[0] if c else ""

    def __call__(self, value, spec: str = ",.0f", cur=None) -> str:
        if self.held:
            return HELD
        code = _norm_cur(cur) if cur else ""
        if self.mixed:
            if not code:
                self.missing = True
                return f"{value:{spec}}"
            return _code_money(value, code)
        code = code or self.unit
        if not code:
            self.missing = True
        elif self.unit and code != self.unit:
            return _code_money(value, code)  # a row in another currency than the view's
        return money_in(value, code, spec)

    def per_currency(self, by: dict | None, sep: str = "<br>") -> str:
        """Each currency's amount on its own, never added: "MXN 700.00<br>USD 1,100.00"."""
        return sep.join(_code_money(v, c) for c, v in sorted((by or {}).items()) if _norm_cur(c))

    def note(self) -> str:
        """The one line a view shows when an amount had no recorded currency,
        or (round 133) why its money is held."""
        if self.held:
            return f"<p class='foot cur-note cur-held-note'>{self.why}</p>"
        return f"<p class='foot cur-note'>{CURRENCY_NOT_RECORDED}</p>" if self.missing else ""

    @property
    def why(self) -> str:
        return CURRENCY_HELD_UNREAD if self.unread else CURRENCY_HELD_UNRECORDED

    def hold_card(self, what: str = "This view") -> str:
        """A whole view held (round 133): its heading and why, nothing else."""
        return ("<div class='card warn cur-held-card' role='status'><b>Currency could not be verified</b>"
                f"<p>{html.escape(what)} is not shown. {self.why}</p></div>")


def meta_money_of(data: dict | None, recorded: str = "") -> MetaMoney:
    """MetaMoney for a fetch_meta result: verified when the currency read
    answered, no row with spend lacked a currency, and a window with spend
    returned at least one. A result without the currencies key (a fixture
    from before round 131; fetch_meta always sets it) renders as before."""
    data = data or {}
    if "currencies" not in data:
        return MetaMoney([], recorded, verified=True)
    codes = data.get("currencies")
    try:
        spent = float(((data.get("current") or {}).get("spend")) or 0) > 0
    except (TypeError, ValueError):
        spent = True
    verified = codes is not None and not data.get("currency_unknown") and (bool(codes) or not spent)
    return MetaMoney(codes, recorded, verified=verified)


# The per currency read round 131 added to fetch_meta, shared: one small
# read of the currencies Meta recorded in a window, per campaign.
_META_CUR_SQL = ("SELECT campaign_name AS c, UPPER(IFNULL(currency, '')) AS cur, SUM(spend) AS s "
                 "FROM `{p}.meta_campaigns` "
                 "WHERE client_slug=@slug AND date BETWEEN @start AND @end "
                 "AND (@camp = '' OR campaign_name = @camp) GROUP BY c, cur")


def _meta_cur_params(slug: str, start, end, camp: str = "") -> list:
    return [_p("slug", slug), _p("start", start, "DATE"), _p("end", end, "DATE"), _p("camp", camp or "")]


def _meta_cur_parse(rows) -> dict:
    """{"codes": sorted codes, "by": {code: spend}, "by_camp": {name: {code: spend}},
    "unknown": a row had no currency, "verified": no such row and at least one code}."""
    by, by_camp = {}, {}
    unknown = False
    for r in rows or []:
        code = _norm_cur((r or {}).get("cur"))
        if not code:
            unknown = True  # round 133: a row with no currency is not proof of one
            continue
        try:
            s = float(r.get("s") or 0)
        except (TypeError, ValueError):
            s = 0.0
        by[code] = by.get(code, 0.0) + s
        cc = by_camp.setdefault(str(r.get("c") or ""), {})
        cc[code] = cc.get(code, 0.0) + s
    return {"codes": sorted(by), "by": by, "by_camp": by_camp, "unknown": unknown,
            "verified": not unknown and bool(by)}


def meta_split_money(split: dict | None, recorded: str = "") -> MetaMoney:
    """MetaMoney for a view that reads meta_currency_split: verified when
    the read answered with at least one code and no row lacked one. A view
    asks money.held only once it knows it has rows of its own (an empty
    window shows nothing either way)."""
    if split is None:
        return MetaMoney(None, recorded)
    return MetaMoney(split.get("codes"), recorded, verified=bool(split.get("verified")))


def meta_currency_split(slug: str, token: str, start, end, camp: str = "") -> dict | None:
    """The currencies Meta recorded for this client in the window (one
    campaign when named), with the spend of each; None when the read failed
    (the view then falls back to the client's recorded currency)."""
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    try:
        return _meta_cur_parse(_rows(_META_CUR_SQL.format(p=p), _meta_cur_params(slug, start, end, camp), token))
    except Exception:  # noqa: BLE001 - an unread currency is not recorded, never guessed
        return None


def _v2_by_channel(outcomes: dict | None, model: str, kind: str) -> dict:
    """{channel: {n, minor, customers, new_customers, currency, ...}} for one
    kind under one model from the collector's version 2 outcomes; rows in
    several currencies for one channel are kept apart under
    'channel|currency' keys by the caller that needs money."""
    out: dict = {}
    for r in ((outcomes or {}).get("models") or {}).get(model, {}).get(kind, []) or []:
        ch = r.get("channel") or "unassigned"
        cur = (r.get("currency") or "").upper()
        key = ch if not cur else f"{ch}|{cur}"
        out[key] = r
    return out


def render_insights(slug: str, base: str, start, end, model: str, spend: dict | None, spend_state: str,
                    sessions: dict | None, sessions_state: str, outcomes: dict | None, outcomes_state: str,
                    won_label: str = "Confirmed", connected: dict | None = None, confirmed: dict | None = None,
                    credit_url: str = "") -> str:
    """The Measurement page (round 4t: fed by measurement_v2.fetch_spend,
    per platform per currency; the collector's version 2 outcomes with
    durable erasures applied; the client's aggregate import with its
    coverage). base is the tab URL the model pills keep the window on.
    Every state that is not a read says so in the cell; a ratio is shown
    only over reads in one currency."""
    try:
        from measurement_v2 import MINOR_SCALES
    except ImportError:
        from portal.measurement_v2 import MINOR_SCALES
    model = model if model in dict(INSIGHT_MODELS) else "first"
    connected = connected or {}
    spend = spend or {}
    amounts = spend.get("amounts") or []
    spend_ok = spend_state in ("ok", "partial") and bool(amounts)
    sessions = sessions or {}
    ok = outcomes_state == "ok"
    conf = _v2_by_channel(outcomes, model, "confirmed_people") if ok else {}
    sign = _v2_by_channel(outcomes, model, "signup") if ok else {}
    orders = _v2_by_channel(outcomes, model, "orders") if ok else {}
    totals = (outcomes or {}).get("totals") or {} if ok else {}
    lifetime = totals.get("lifetime") or []
    wl = html.escape(won_label or "Confirmed")
    wl_pl = wl if wl.lower().endswith("s") else (wl + " results" if wl.lower() in ("confirmed", "converted", "approved") else wl + "s")

    def n(v):
        return f"{v:,.0f}"

    # spend per platform: one currency, or 'mixed' (no ratio then)
    plat_spend: dict = {}
    for a in amounts:
        d = plat_spend.setdefault(a["platform"], {})
        d[a["currency"]] = d.get(a["currency"], 0.0) + float(a["amount"])
    plat_cur = {p_: (next(iter(d)) if len(d) == 1 else "mixed") for p_, d in plat_spend.items()}

    def spend_cell(plat):
        if not plat:
            return "<span class='muted'>&mdash;</span>"
        src = next((x for x in spend.get("sources", []) if x.get("id") == plat), {})
        if plat not in plat_spend:
            st = src.get("status", "unavailable")
            return ("<span class='muted' title='the platform has no rows for these dates'>no rows</span>" if st == "unavailable" and "No report rows" in (src.get("detail") or "")
                    else "<span class='muted'>not connected</span>" if st == "not_connected" else "unavailable")
        return " &middot; ".join(_cur_money(v, c_) for c_, v in sorted(plat_spend[plat].items()))

    keys = []
    for plat in ("meta", "gads"):
        if connected.get(plat) or plat in plat_spend:
            keys.append(PLATFORM_CHANNEL[plat])
    mentioned = set(sessions) | {k.split("|")[0] for k in list(conf) + list(sign) + list(orders)}
    for k, _l in _chan.CHANNELS + [("unassigned", "Unassigned")]:
        if k not in keys and k in mentioned:
            keys.append(k)

    def count_of(d, ch):
        return sum(int(v.get("n") or 0) for kk, v in d.items() if kk.split("|")[0] == ch)

    def money_of(d, ch, field="minor"):
        by: dict = {}
        for kk, v in d.items():
            if kk.split("|")[0] == ch:
                cur = (v.get("currency") or "").upper() or "UNKNOWN"
                by[cur] = by.get(cur, 0) + int(v.get(field) or 0)
        return by

    def money_cells(by: dict, denom: dict | None = None):
        if not by:
            return "&mdash;"
        parts = []
        for cur, minor in sorted(by.items()):
            if cur not in MINOR_SCALES:
                parts.append("currency unknown")
                continue
            scale = 10 ** MINOR_SCALES[cur]
            value = minor / scale
            if denom is not None:
                dv = denom.get(cur)
                parts.append(_cur_money(value / dv, cur) if dv else "&mdash;")
            else:
                parts.append(_cur_money(value, cur))
        return " &middot; ".join(parts)

    rows_html = ""
    unav = "unavailable"
    for k in keys:
        plat = next((pl for pl, ch in PLATFORM_CHANNEL.items() if ch == k), None)
        se = sessions.get(k, {}).get("sessions") if sessions_state == "ok" else None
        c_ = count_of(conf, k) if ok else None
        s_ = count_of(sign, k) if ok else None
        o_ = count_of(orders, k) if ok else None
        rev = money_of(orders, k) if ok else {}
        new_c = sum(int(v.get("new_customers") or 0) for kk, v in orders.items() if kk.split("|")[0] == k) if ok else None
        cur = plat_cur.get(plat) if plat else None
        sp = plat_spend.get(plat, {}).get(cur) if (plat and cur and cur != "mixed") else None
        cac = _cur_money(sp / c_, cur) if (sp is not None and c_) else ("&mdash;" if not plat or not c_ or cur != "mixed" else "mixed currencies")
        ncac = _cur_money(sp / new_c, cur) if (sp is not None and new_c) else "&mdash;"
        mer = (f"{(rev.get(cur, 0) / (10 ** MINOR_SCALES[cur])) / sp:.2f}" if (sp and cur in rev and cur in MINOR_SCALES) else "&mdash;") if plat else "&mdash;"
        aov = money_cells(rev, {c2: count_of({kk: v for kk, v in orders.items() if (v.get('currency') or '').upper() == c2}, k) for c2 in rev}) if rev else "&mdash;"
        rows_html += (f"<tr><td><b>{html.escape('Unassigned' if k == 'unassigned' else _chan.label(k))}</b></td>"
                      f"<td class='p-num'>{spend_cell(plat)}</td>"
                      f"<td class='p-num'>{n(se) if se is not None else (unav if sessions_state != 'ok' else '0')}</td>"
                      f"<td class='p-num'>{n(s_) if s_ is not None else unav}</td>"
                      f"<td class='p-num'>{n(c_) if c_ is not None else unav}</td>"
                      f"<td class='p-num'>{cac}</td>"
                      f"<td class='p-num'>{n(o_) if o_ is not None else unav}</td>"
                      f"<td class='p-num'>{n(new_c) if new_c is not None else unav}</td>"
                      f"<td class='p-num'>{ncac}</td>"
                      f"<td class='p-num'>{money_cells(rev) if ok else unav}</td>"
                      f"<td class='p-num'>{aov}</td>"
                      f"<td class='p-num'>{mer}</td></tr>")
    # totals across channels (overall rows from the collector, independent of the model)
    tot_conf = sum(int(r.get("n") or 0) for r in totals.get("confirmed_people", [])) if ok else None
    tot_sign = sum(int(r.get("n") or 0) for r in totals.get("signup", [])) if ok else None
    tot_orders_rows = totals.get("orders", []) if ok else []
    tot_orders = sum(int(r.get("n") or 0) for r in tot_orders_rows) if ok else None
    tot_new = sum(int(r.get("new_customers") or 0) for r in tot_orders_rows) if ok else None
    tot_rev = {}
    for r in tot_orders_rows:
        cur = (r.get("currency") or "").upper() or "UNKNOWN"
        tot_rev[cur] = tot_rev.get(cur, 0) + int(r.get("minor") or 0)
    tot_spend: dict = {}
    for a in amounts:
        tot_spend[a["currency"]] = tot_spend.get(a["currency"], 0.0) + float(a["amount"])
    one_cur = next(iter(tot_spend)) if len(tot_spend) == 1 else None
    blended_cac = _cur_money(tot_spend[one_cur] / tot_conf, one_cur) if (one_cur and tot_conf) else "&mdash;"
    new_cac = _cur_money(tot_spend[one_cur] / tot_new, one_cur) if (one_cur and tot_new) else "&mdash;"
    mer_all = (f"{(tot_rev.get(one_cur, 0) / (10 ** MINOR_SCALES[one_cur])) / tot_spend[one_cur]:.2f}" if (one_cur in MINOR_SCALES and tot_spend[one_cur] and one_cur in tot_rev) else "&mdash;")
    aov_all = money_cells(tot_rev, {c2: sum(int(r.get("n") or 0) for r in tot_orders_rows if (r.get("currency") or "").upper() == c2) for c2 in tot_rev}) if tot_rev else "&mdash;"
    ltv_by = {(r.get("currency") or "").upper() or "UNKNOWN": int(r.get("minor") or 0) for r in lifetime}
    ltv_cust = {(r.get("currency") or "").upper() or "UNKNOWN": int(r.get("customers") or 0) for r in lifetime}
    ltv_all = money_cells(ltv_by, ltv_cust) if ltv_by else "&mdash;"
    no_orders = ok and not tot_orders
    spend_total = " &middot; ".join(_cur_money(v, c_) for c_, v in sorted(tot_spend.items())) if tot_spend else ("unavailable" if spend_state != "not_connected" else "no platform connected")
    imported = confirmed or {}
    imp_val = (f"{imported['total']:,}" if imported.get("total") is not None else "unavailable")
    imp_detail = html.escape(str(imported.get("detail") or "the client's aggregate import"))
    tiles = [
        ("Spend", spend_total, "the connected platforms' own rows, summed, per currency"),
        (wl_pl, n(tot_conf) if tot_conf is not None else unav, "the client's own records, in the window, with erasures applied"),
        ("Blended CAC", blended_cac, f"spend over {wl_pl.lower()}, one currency"),
        ("New customer CAC", new_cac, "spend over customers whose first paid order is in the window"),
        ("Revenue", money_cells(tot_rev) if tot_rev else ("unavailable" if not ok else _cur_money(0, one_cur or "USD")),
         "eligible orders placed in the window, net of recorded refunds" if not no_orders else "no orders are confirmed for this client"),
        ("MER", mer_all, "revenue over spend, every platform, one currency"),
        ("AOV", aov_all, "revenue over orders, per currency"),
        ("Revenue per customer to date", ltv_all, "every eligible order the window's customers ever placed, over those customers"),
        (f"{wl_pl} imported", imp_val, imp_detail),
    ]
    tile_html = "<div class='tiles'>" + "".join(
        f"<div class='tile'><div class='t-label'>{t}</div><div class='t-value'>{v}</div><div class='t-sub muted'>{d}</div></div>"
        for t, v, d in tiles) + "</div>"
    pills = "".join(
        f"<a class='rangepill{' active' if k == model else ''}' href='{base}&model={k}'>{html.escape(lab)}</a>"
        for k, lab in INSIGHT_MODELS)
    head = ("<tr><th>Channel</th><th class='p-num'>Spend</th><th class='p-num'>Sessions</th><th class='p-num'>Signups observed</th>"
            f"<th class='p-num'>{wl_pl}</th><th class='p-num'>CAC</th><th class='p-num'>Orders</th><th class='p-num'>New customers</th>"
            "<th class='p-num'>New customer CAC</th><th class='p-num'>Revenue</th><th class='p-num'>AOV</th><th class='p-num'>MER</th></tr>")
    tot_row = (f"<tr class='pl-total'><td><b>All channels</b></td><td class='p-num'>{spend_total}</td>"
               f"<td class='p-num'>{n(sum(v['sessions'] for v in sessions.values())) if sessions_state == 'ok' else unav}</td>"
               f"<td class='p-num'>{n(tot_sign) if tot_sign is not None else unav}</td>"
               f"<td class='p-num'>{n(tot_conf) if tot_conf is not None else unav}</td>"
               f"<td class='p-num'>{blended_cac}</td>"
               f"<td class='p-num'>{n(tot_orders) if tot_orders is not None else unav}</td>"
               f"<td class='p-num'>{n(tot_new) if tot_new is not None else unav}</td>"
               f"<td class='p-num'>{new_cac}</td>"
               f"<td class='p-num'>{money_cells(tot_rev) if ok else unav}</td>"
               f"<td class='p-num'>{aov_all}</td><td class='p-num'>{mer_all}</td></tr>")
    notes = [
        f"Spend is each connected platform's own campaign rows for {start} to {end}, per currency. Sessions are GA4's, credited to the session's own source and grouped by channel. "
        f"Signups observed are the tag's; {wl_pl.lower()} and orders are the client's own records with durable erasures applied. Each record is read by channel under the model chosen above, "
        f"from that person's own touches on or before the outcome (first click: the first visit held; last click at signup: the visit the signup was sent from; last marketing touch: the latest visit that named a source); "
        f"a record with no such touch is unassigned and stays in every total.",
        "Spend and outcomes meet by channel, never by person: CAC is a channel's spend over its confirmed results, new customer CAC is spend over customers whose first paid order is in the window, "
        "MER is revenue over spend, AOV is revenue over orders, and revenue per customer to date is every eligible order the window's customers ever placed over those customers. "
        "A ratio is shown only over reads in one currency; a channel with no spend has no CAC or MER. Nothing here is modelled; a figure that could not be read says unavailable, "
        "and a client with no confirmed orders has no revenue figures until orders are confirmed.",
    ]
    states = []
    for src in spend.get("sources", []):
        if src.get("status") in ("unavailable",) and src.get("id") in plat_spend:
            continue
        if src.get("status") == "unavailable" and src.get("id") in ("meta", "gads") and connected.get(src.get("id")):
            states.append(f"{html.escape(src.get('label', src.get('id')))} spend: {html.escape(src.get('detail') or 'unavailable')}")
    if sessions_state != "ok":
        states.append(f"sessions {html.escape(sessions_state)}")
    if outcomes_state != "ok":
        states.append(f"the client's records {html.escape(outcomes_state)}")
    if states:
        notes.insert(0, "Reads that did not answer: " + "; ".join(states) + ". A failed read is never a zero.")
    credit = (f"<a class='rangego' href='{html.escape(credit_url, quote=True)}'>Conversion credit &#8599;</a>" if credit_url else "")
    return (f"<div class='card mm-insights'><div style='display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap'>"
            f"<div><div class='eyebrow'>Measurement</div><h2 style='margin:4px 0 8px'>What every connection adds up to</h2></div>{credit}</div>"
            f"<div style='display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:0 0 12px'><span class='muted' style='font-size:.8rem'>Credit by</span>{pills}</div>"
            f"{tile_html}<div style='overflow-x:auto'><table class='pages'><thead>{head}</thead><tbody>{rows_html}{tot_row}</tbody></table></div>"
            + "".join(f"<p class='foot'>{x}</p>" for x in notes) + "</div>")


# ============================================================================
# FOLLOW UP READS (round 132, pass 3, WS-D: L08)
# ============================================================================
# The Brain's scheduled pass follows a funnel leak on the same numbers the GA4
# funnel shows, so the leak it follows is the leak the page names. Reads only:
# nothing here renders, and nothing here changes what any page draws.

_LATEST_TABLES = ("ga4_traffic", "ga4_key_events_by_channel", "ga4_landing_pages", "meta_campaigns",
                  "meta_adsets", "meta_ads", "meta_actions", "meta_actions_ads", "meta_placements",
                  "meta_placements_actions")


def latest_days(slug: str, token: str, tables, start, end) -> dict | None:
    """The last day each table holds for this client inside the window,
    {table: "YYYY-MM-DD" or None}, in one read; None when the read failed
    (unknown, never "complete")."""
    names = [t for t in tables if t in _LATEST_TABLES]
    if not names:
        return {}
    p = f"{GCP_PROJECT}.{BQ_DATASET}"
    sql = " UNION ALL ".join(
        f"SELECT '{t}' AS t, CAST(MAX(date) AS STRING) AS hi FROM `{p}.{t}` "
        f"WHERE client_slug=@slug AND date BETWEEN @start AND @end" for t in names)
    try:
        rows = _rows(sql, [_p("slug", slug), _p("start", start, "DATE"), _p("end", end, "DATE")], token)
    except Exception:  # noqa: BLE001 - an unread coverage is unknown
        return None
    out = {t: None for t in names}
    for r in rows or []:
        if r.get("t") in out:
            out[r["t"]] = str(r.get("hi") or "")[:10] or None
    return out


def funnel_totals(tree: dict) -> tuple:
    """Site totals from the channel tree: (sessions, engaged sessions,
    {event: count}). Every group adds to the site once."""
    sessions = sum(float((g or {}).get("sessions") or 0) for g in (tree.get("groups") or {}).values())
    engaged = sum(float((g or {}).get("engaged") or 0) for g in (tree.get("groups") or {}).values())
    events: dict = {}
    for evs in (tree.get("ev_group") or {}).values():
        for name, v in (evs or {}).items():
            events[name] = events.get(name, 0.0) + float(v or 0)
    return sessions, engaged, events


def leak_inputs(slug: str, token: str, start, end, cfg: dict | None, mmap: list | None = None) -> dict:
    """What _leaks reads, for one window: the channel tree, the resolved
    funnel plan, the site steps and the ranked leaks. {"state": "complete",
    ...} or {"state": "unavailable", "why"} when the tree could not be read."""
    tree = fetch_funnel(slug, token, start, end)
    if not tree:
        return {"state": "unavailable", "why": "The funnel by channel could not be read for these dates."}
    sessions, engaged, events = funnel_totals(tree)
    plans = _resolve_funnel(cfg or {}, events, None, tree, None, mmap)
    top = _steps(plans, sessions, engaged, events)
    return {"state": "complete", "tree": tree, "plans": plans, "top": top, "leaks": _leaks(plans, top, tree),
            "start": str(start), "end": str(end)}


def group_stage(tree: dict | None, group: str | None, prev_plan: dict, cur_plan: dict) -> dict:
    """One channel group's step rate under a fixed step definition (the site
    when group is None): {"prev", "value", "rate"}, None where the tree did
    not record the step (unavailable, never zero)."""
    none = {"prev": None, "value": None, "rate": None}
    if not tree or not prev_plan or not cur_plan:
        return none
    if group is None:
        sessions, engaged, events = funnel_totals(tree)
    else:
        g = (tree.get("groups") or {}).get(group)
        if not g:
            return none
        sessions, engaged = float(g.get("sessions") or 0), float(g.get("engaged") or 0)
        events = (tree.get("ev_group") or {}).get(group, {})
    a, b = _steps([dict(prev_plan), dict(cur_plan)], sessions, engaged, events)
    if a["missing"] or b["missing"] or not a["value"]:
        return {"prev": a["value"], "value": b["value"], "rate": None}
    return {"prev": a["value"], "value": b["value"], "rate": b["value"] / a["value"]}
