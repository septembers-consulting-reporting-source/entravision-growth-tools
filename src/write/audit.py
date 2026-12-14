"""Write audit log.

Sits next to run_log in the same dataset and answers a different question.
run_log says whether data arrived. write_log says what this system changed in
a client's account, when, on whose authority, and what Google said back.

Two rules that make it worth having:

  1. Refused attempts are logged too. "Nothing happened" and "a guard stopped
     something expensive" look identical in an account and must not look
     identical here.

  2. The change log entry is written by the same call that makes the change.
     The reporting doctrine rests on the client change log explaining why
     numbers moved. A system that can alter campaigns without recording why
     would quietly destroy the thing that makes the reports good.
"""

from __future__ import annotations

import datetime as dt
import json

from google.cloud import bigquery

from .. import config, load_bq

TABLE = "write_log"

SCHEMA = [
    bigquery.SchemaField("ts", "TIMESTAMP", mode="REQUIRED"),
    bigquery.SchemaField("run_id", "STRING"),
    bigquery.SchemaField("client_slug", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("customer_id", "STRING"),
    bigquery.SchemaField("action", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("status", "STRING", mode="REQUIRED"),  # DRY_RUN | VALIDATED | VALIDATE_ERROR | APPLIED | REFUSED | ERROR | UNKNOWN
    bigquery.SchemaField("budget_micros", "INT64"),
    bigquery.SchemaField("resource_names", "STRING"),  # JSON array of what Google created
    bigquery.SchemaField("payload", "STRING"),         # the exact mutate body sent
    bigquery.SchemaField("message", "STRING"),
    bigquery.SchemaField("actor", "STRING"),           # who or what triggered it
]


def ensure_table() -> None:
    """Idempotent. Called from /setup alongside the read tables."""
    full = f"{config.GCP_PROJECT}.{config.BQ_DATASET}.{TABLE}"
    table = bigquery.Table(full, schema=SCHEMA)
    table.time_partitioning = bigquery.TimePartitioning(field="ts")
    table.clustering_fields = ["client_slug", "action"]
    load_bq.bq().create_table(table, exists_ok=True)


# Round 123 (Codex's round 122 review, F03): a row the warehouse refuses, or
# a warehouse that cannot be reached, used to vanish here, and with it the
# timeline mark of a change that really happened in the account. Such a row
# is now kept in Firestore under its own id and sent again by the Brain's
# scheduled pass (replay) until the warehouse takes it. The platform write is
# never repeated: only its record is.
OUTBOX = "write_audit_outbox"
REPLAY_LIMIT = 50
MAX_TRIES = 20
# Firestore holds a document up to 1 MiB; the kept copy's payload is cut
# before that, and says so.
KEEP_PAYLOAD = 600_000


def _table() -> str:
    return f"{config.GCP_PROJECT}.{config.BQ_DATASET}.{TABLE}"


def _refused(errors) -> str:
    """The warehouse's own words for a refused row, or "" when it took it."""
    if not errors:
        return ""
    try:
        bits = []
        for e in errors:
            for x in (e or {}).get("errors") or []:
                bits.append(f"{x.get('reason') or ''} {x.get('message') or ''}".strip())
        return ("; ".join(b for b in bits if b) or "refused")[:500]
    except AttributeError:
        return str(errors)[:500]


def _insert(row: dict, row_id: str) -> str:
    """One row into write_log. "" when the warehouse took it, else why."""
    try:
        client = load_bq.bq()
        try:
            got = client.insert_rows_json(_table(), [row], row_ids=[row_id])
        except TypeError:  # a client without row ids (a test double): the row still goes
            got = client.insert_rows_json(_table(), [row])
        return _refused(got)
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {str(exc)[:300]}"


def _db():
    from .. import store
    return store.db()


def _keep(row: dict, row_id: str, why: str, db=None) -> None:
    """The row the warehouse did not take, kept to be sent again. When even
    Firestore cannot take it, the row goes to the service's log, the last
    place it can still be found. Never raises."""
    kept = dict(row)
    if len(str(kept.get("payload") or "")) > KEEP_PAYLOAD:
        kept["payload"] = json.dumps({"cut": True, "head": str(kept["payload"])[:KEEP_PAYLOAD]})
    try:
        (db or _db()).collection(OUTBOX).document(row_id).set({
            "row": kept, "why": why[:500], "tries": 1, "state": "waiting",
            "kept_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")})
    except Exception as exc:  # noqa: BLE001
        import sys
        lost = dict(kept, payload=str(kept.get("payload") or "")[:2000])
        print(json.dumps({"write_audit_unkept": lost, "why": why[:300],
                          "store": type(exc).__name__}), file=sys.stderr)


def record(*, run_id: str, client_slug: str, customer_id: str, action: str,
           status: str, budget_micros: int = 0, resource_names=None,
           payload=None, message: str = "", actor: str = "system", row_id: str = "") -> None:
    """Never raises. An audit failure must not mask the write result it is
    describing, and a write that already happened must still be reportable:
    a row the warehouse refuses or cannot take is kept and sent again
    (replay), never dropped.

    Round 149: `row_id` names a row that may be written more than once (a
    closing row the Brain writes again after a crash): the warehouse's
    insert id and the kept copy's document id are both that name, so a
    second write of the same row is deduplicated by the warehouse (best
    effort) and lands on the same kept document."""
    try:
        import uuid
        row_id = str(row_id or "")[:120] or uuid.uuid4().hex
        row = {
            "ts": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "run_id": run_id,
            "client_slug": client_slug,
            "customer_id": customer_id,
            "action": action,
            "status": status,
            "budget_micros": int(budget_micros or 0),
            "resource_names": json.dumps(resource_names or []),
            "payload": json.dumps(payload or {})[:900_000],
            "message": (message or "")[:2000],
            "actor": actor,
        }
    except Exception:  # noqa: BLE001 - audit must never take down a write
        return
    why = _insert(row, row_id)
    if why:
        _keep(row, row_id, why)


def replay(limit: int = REPLAY_LIMIT, db=None) -> dict:
    """Send kept rows to write_log again, oldest first. A row the warehouse
    takes is removed from the outbox; one it refuses again keeps its reason
    and its count, and after MAX_TRIES it is left as stuck, still kept, for
    a person to read. The same row id goes with every try, so a row the
    warehouse took just before an error is not doubled while its id is
    remembered. Returns {"sent", "waiting", "stuck"}. Never raises."""
    out = {"sent": 0, "waiting": 0, "stuck": 0}
    try:
        db = db or _db()
        held = [(s.id, s.to_dict() or {}) for s in db.collection(OUTBOX).stream()]
    except Exception as exc:  # noqa: BLE001
        return dict(out, error=type(exc).__name__)
    if not held:
        return out
    held.sort(key=lambda x: str(x[1].get("kept_at") or ""))
    for row_id, doc in held:
        if doc.get("state") == "stuck":
            out["stuck"] += 1
            continue
        if out["sent"] + out["waiting"] >= limit:
            out["waiting"] += 1
            continue
        why = _insert(dict(doc.get("row") or {}), row_id)
        ref = db.collection(OUTBOX).document(row_id)
        if not why:
            out["sent"] += 1
            try:
                ref.delete()
            except Exception:  # noqa: BLE001 - sent again next pass; a mark is keyed by the row, never doubled
                pass
            continue
        tries = int(doc.get("tries") or 1) + 1
        try:
            ref.set(dict(doc, why=why[:500], tries=tries, state="stuck" if tries >= MAX_TRIES else "waiting"))
        except Exception:  # noqa: BLE001 - tried again on the next pass
            pass
        out["stuck" if tries >= MAX_TRIES else "waiting"] += 1
    return out


def change_log_line(action: str, client_slug: str, detail: str) -> str:
    """The plain English line that belongs in the client's change log doc.

    Written in the change log's own voice: what changed, when, and why, with
    no tool names. Paste target is the dated entries section, newest first.
    """
    today = dt.date.today().isoformat()
    return f"{today}: {detail} (created paused, awaiting review)"
