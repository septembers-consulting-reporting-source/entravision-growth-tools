"""Custom connector storage and loader (TapClicks parity P1a.1).

One BigQuery table holds every custom connector row for every agency.
A load is always scoped to one agency and one connector id, so it can
never touch crm_conversions, Shopify or any native source on the same
dates (the CSV import's replace_date_range deletes by client and date
only and must not be reused here).

This module is pure Python plus an injected executor, so it runs and
tests without BigQuery. The executor needs two methods:
    query(sql, params) -> list of dict rows (a scripted query job)
    load(table, rows) -> None (a batch load job that replaces the table,
        never a streaming insert)
    drop(table) -> None (drops a stage this load created)
src/custom_connector_bq.py is the BigQuery one.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import re
import uuid
from dataclasses import dataclass, field

TABLE = "custom_connector_rows"
STAGE_PREFIX = TABLE + "__stage_"  # one stage per attempt, dropped after
_DATASET = re.compile(r"^([a-z][a-z0-9-]{4,29}\.)?[A-Za-z0-9_]{1,1024}$")
TEXT_SLOTS = 10
METRIC_SLOTS = 20

ROLES = ("date", "client", "campaign", "text", "metric", "currency", "ignore")
METRIC_TYPES = ("number", "money", "percent")
AGGREGATIONS = ("sum", "average", "latest")
MODES = ("replace", "append")
MAX_ROWS = 200_000

SCHEMA = (
    [
        ("agency", "STRING"),
        ("connector_id", "STRING"),
        ("date", "DATE"),
        ("account_name", "STRING"),
        ("campaign_name", "STRING"),
    ]
    + [(f"t{i}", "STRING") for i in range(1, TEXT_SLOTS + 1)]
    + [(f"m{i}", "FLOAT64") for i in range(1, METRIC_SLOTS + 1)]
    + [
        ("currency", "STRING"),
        ("file_hash", "STRING"),
        ("loaded_at", "TIMESTAMP"),
    ]
)

_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_CUR = re.compile(r"^[A-Z]{3}$")
_TSLOT = re.compile(r"^t([1-9]|10)$")
_MSLOT = re.compile(r"^m([1-9]|1[0-9]|20)$")
_THOUSANDS = re.compile(r"^\d{1,3}(,\d{3})+(\.\d+)?$")


def _check_dataset(dataset):
    if not _DATASET.match(dataset or ""):
        raise ValueError("dataset name is not valid")


def ddl(dataset: str) -> str:
    _check_dataset(dataset)
    cols = ",\n  ".join(f"{n} {t}" for n, t in SCHEMA)
    return (
        f"CREATE TABLE IF NOT EXISTS `{dataset}.{TABLE}` (\n  {cols}\n)\n"
        "PARTITION BY date\nCLUSTER BY agency, connector_id"
    )


@dataclass
class Column:
    header: str
    role: str
    label: str = ""
    metric_type: str = "number"
    aggregation: str = "sum"
    slot: str = ""


@dataclass
class Mapping:
    connector_id: str
    columns: list = field(default_factory=list)
    currency: str = ""  # fixed currency, used when no currency column

    def headers(self):
        return [c.header for c in self.columns]


def file_hash(data: bytes) -> str:
    return hashlib.sha256(data or b"").hexdigest()


def assign_slots(mapping: Mapping) -> Mapping:
    """Give each text and metric column a stable slot in mapping order.
    A slot already set is kept, so a saved mapping never moves columns."""
    used = {c.slot for c in mapping.columns if c.slot}
    t = (f"t{i}" for i in range(1, TEXT_SLOTS + 1))
    m = (f"m{i}" for i in range(1, METRIC_SLOTS + 1))
    for c in mapping.columns:
        if c.slot:
            continue
        pool = t if c.role == "text" else m if c.role == "metric" else None
        if pool is None:
            continue
        for s in pool:
            if s not in used:
                c.slot = s
                used.add(s)
                break
    return mapping


def validate_mapping(mapping: Mapping) -> list:
    """Plain sentences for every problem; empty means the mapping is usable."""
    out = []
    if not _ID.match(mapping.connector_id or ""):
        out.append("The connector id is not valid.")
    roles = [c.role for c in mapping.columns]
    for c in mapping.columns:
        if c.role not in ROLES:
            out.append(f"Column {c.header!r} has an unknown role.")
    if roles.count("date") != 1:
        out.append("Pick exactly one date column.")
    for one in ("client", "campaign", "currency"):
        if roles.count(one) > 1:
            out.append(f"Pick at most one {one} column.")
    if roles.count("metric") == 0:
        out.append("Pick at least one metric column.")
    if roles.count("metric") > METRIC_SLOTS:
        out.append(f"A connector holds at most {METRIC_SLOTS} metrics.")
    if roles.count("text") > TEXT_SLOTS:
        out.append(f"A connector holds at most {TEXT_SLOTS} text columns.")
    heads = [c.header for c in mapping.columns]
    if len(set(heads)) != len(heads):
        out.append("Two columns have the same name.")
    has_money = False
    for c in mapping.columns:
        if c.role != "metric":
            continue
        if c.metric_type not in METRIC_TYPES:
            out.append(f"Column {c.header!r} has an unknown metric type.")
        if c.aggregation not in AGGREGATIONS:
            out.append(f"Column {c.header!r} has an unknown way to add up.")
        has_money = has_money or c.metric_type == "money"
    if has_money and "currency" not in roles:
        if not _CUR.match(mapping.currency or ""):
            out.append("Money metrics need a currency column or one currency for the connector.")
    for c in mapping.columns:
        if not c.slot:
            continue
        if c.role == "ignore":
            ok = bool(_TSLOT.match(c.slot) or _MSLOT.match(c.slot))  # a reserved slot
        else:
            pat = _TSLOT if c.role == "text" else _MSLOT if c.role == "metric" else None
            ok = bool(pat and pat.match(c.slot))
        if not ok:
            out.append(f"Column {c.header!r} has a slot that does not fit its role.")
    slots = [c.slot for c in mapping.columns if c.slot]
    if len(set(slots)) != len(slots):
        out.append("Two columns share a slot.")
    return out


def header_check(mapping: Mapping, headers) -> dict:
    """Compare a new file's headers with the saved mapping.
    Missing mapped columns hold the whole file; new columns are reported."""
    want = [c.header for c in mapping.columns if c.role != "ignore"]
    have = [str(h).strip() for h in headers]
    missing = [h for h in want if h not in have]
    added = [h for h in have if h not in {c.header for c in mapping.columns}]
    ok = not missing
    msg = ""
    if missing:
        msg = (
            "This file was held because these columns changed or are missing: "
            + ", ".join(missing)
            + ". Nothing was loaded and nothing was removed."
        )
    return {"ok": ok, "missing": missing, "added": added, "message": msg}




def parse_number(raw):
    """Signed number, or None when the cell is blank or not a number.
    Accepts commas, currency marks, a trailing percent and (123) negatives."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        v = float(raw)
        return v if v == v and v not in (float("inf"), float("-inf")) else None
    s = str(raw).strip()
    if not s:
        return None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1]
    s = re.sub(r"[\s$€£¥%]", "", s)
    if "," in s:
        body = s[1:] if s.startswith("-") else s
        if not _THOUSANDS.match(body):
            return None
        s = s.replace(",", "")
    if s.startswith("-"):
        neg, s = (not neg), s[1:]
    if not re.fullmatch(r"\d+(\.\d+)?|\.\d+", s):
        return None
    v = float(s)
    return -v if neg else v


def parse_date(raw):
    if isinstance(raw, _dt.datetime):
        return raw.date()
    if isinstance(raw, _dt.date):
        return raw
    s = str(raw or "").strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
        try:
            return _dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def build_rows(agency, mapping: Mapping, headers, records, fhash, now=None):
    """Turn file records (lists in header order) into table rows.
    Returns (rows, held) where held is a list of (line number, reason)."""
    if not _ID.match(agency or ""):
        raise ValueError("agency id is not valid")
    probs = validate_mapping(mapping)
    if probs:
        raise ValueError(" ".join(probs))
    chk = header_check(mapping, headers)
    if not chk["ok"]:
        raise ValueError(chk["message"])
    assign_slots(mapping)
    if any(c.role in ("text", "metric") and not c.slot for c in mapping.columns):   # audit SRC01-6
        raise ValueError("This connector has no room left for another column of that kind.")
    idx = {str(h).strip(): i for i, h in enumerate(headers)}
    now = now or _dt.datetime.now(_dt.timezone.utc)
    records = list(records)
    if len(records) > MAX_ROWS:
        raise ValueError(f"A file can hold at most {MAX_ROWS:,} rows. Nothing was loaded.")
    rows, held = [], []
    for n, rec in enumerate(records, start=2):
        def cell(h):
            i = idx.get(h)
            return rec[i] if i is not None and i < len(rec) else None
        row = {k: None for k, _ in SCHEMA}
        row.update(agency=agency, connector_id=mapping.connector_id,
                   file_hash=fhash, loaded_at=now.isoformat())
        reason = ""
        for c in mapping.columns:
            v = cell(c.header)
            if c.role == "date":
                d = parse_date(v)
                if d is None:
                    reason = f"{c.header} is not a date"
                else:
                    row["date"] = d.isoformat()
            elif c.role == "client":
                row["account_name"] = (str(v).strip() if v is not None else "") or None
            elif c.role == "campaign":
                row["campaign_name"] = (str(v).strip() if v is not None else "") or None
            elif c.role == "currency":
                cur = str(v or "").strip().upper()
                if cur and not _CUR.match(cur):
                    reason = reason or f"{c.header} is not a currency code"
                row["currency"] = cur or None
            elif c.role == "text":
                row[c.slot] = (str(v).strip() if v is not None else "") or None
            elif c.role == "metric":
                blank = v is None or str(v).strip() == ""
                num = None if blank else parse_number(v)
                if not blank and num is None:
                    reason = reason or f"{c.header} is not a number"
                row[c.slot] = num
        if row["currency"] is None and mapping.currency:
            row["currency"] = mapping.currency
        if any(c.role == "metric" and c.metric_type == "money" for c in mapping.columns):
            if not row["currency"]:
                reason = reason or "the row has no currency"
        if reason:
            held.append((n, reason))
        else:
            rows.append(row)
    return rows, held


def covers(rows):
    ds = [r["date"] for r in rows if r.get("date")]
    return (min(ds), max(ds)) if ds else (None, None)


def publish(executor, dataset, agency, connector_id, rows, held, mode="replace",
            start=None, end=None):
    """Write rows for one agency and one connector, all or nothing.

    The rows first go to a stage of their own (one per attempt, named
    by agency, connector and a random id, as src/load_bq._publish does)
    through a batch load job. One BigQuery transaction then deletes
    this connector's range (replace) and moves the staged rows in, and
    the stage is dropped whatever happens. A failed load or a failed
    transaction leaves the live table unchanged.

    replace: refused while any row of the file is held, since the
    delete would drop that date's older data. The range defaults to
    the dates the file covers; a row outside the range is refused.
    append: a file already loaded (same file hash) changes nothing.
    Every statement is scoped by agency and connector_id."""
    if mode not in MODES:
        raise ValueError("mode must be replace or append")
    if not _ID.match(agency or "") or not _ID.match(connector_id or ""):
        raise ValueError("agency or connector id is not valid")
    _check_dataset(dataset)
    for r in rows:
        if r.get("agency") != agency or r.get("connector_id") != connector_id:
            raise ValueError("a row belongs to another agency or connector")
    lo, hi = covers(rows)
    start = start or lo
    end = end or hi
    if mode == "replace" and held:
        return receipt(agency, connector_id, mode, start, end, 0, 0,
                       f"{len(held)} rows were held, so nothing was replaced. "
                       "Fix those rows and load the file again.", held=len(held))
    if mode == "replace" and not (start and end):
        return receipt(agency, connector_id, mode, None, None, 0, 0,
                       "No dated rows, so nothing changed.", held=len(held or []))
    if mode == "replace":
        for r in rows:
            if not (start <= r["date"] <= end):
                raise ValueError("a row falls outside the range being replaced")
    if not rows:
        return receipt(agency, connector_id, mode, start, end, 0, 0,
                       "No rows to load, so nothing changed.", held=len(held or []))
    table = f"`{dataset}.{TABLE}`"
    attempt = uuid.uuid4().hex  # never reused, so no two attempts share a stage
    safe = re.sub(r"[^a-z0-9_]", "_", f"{agency}_{connector_id}")
    stage = f"{dataset}.{STAGE_PREFIX}{safe}_{attempt[:12]}"
    hashes = sorted({r["file_hash"] for r in rows if r.get("file_hash")})
    if mode == "append" and hashes:
        seen = executor.query(
            f"SELECT COUNT(1) AS n FROM {table} WHERE agency = @agency "
            "AND connector_id = @connector_id AND file_hash IN UNNEST(@hashes)",
            {"agency": agency, "connector_id": connector_id, "hashes": hashes},
        )
        if seen and int(seen[0].get("n") or 0) > 0:
            return receipt(agency, connector_id, mode, start, end, 0, 0,
                           "This file was already loaded, so nothing changed.", held=len(held or []))
    cols = ", ".join(n for n, _ in SCHEMA)
    delete = ""
    if mode == "replace":
        delete = (
            f"DELETE FROM {table} WHERE agency = @agency "
            "AND connector_id = @connector_id "
            "AND date BETWEEN @start AND @end;\n"
            "SET deleted = @@row_count;\n"
        )
    script = (
        "DECLARE deleted INT64 DEFAULT 0;\n"
        "BEGIN TRANSACTION;\n"
        + delete +
        f"INSERT INTO {table} ({cols}) SELECT {cols} FROM `{stage}` "
        "WHERE agency = @agency AND connector_id = @connector_id"
        + (" AND date BETWEEN @start AND @end" if mode == "replace" else "") + ";\n"
        "COMMIT TRANSACTION;\n"
        "SELECT deleted AS deleted;"
    )
    params = {"agency": agency, "connector_id": connector_id}
    if mode == "replace":
        params.update(start=start, end=end)
    try:
        keys = [n for n, _ in SCHEMA]
        executor.load(stage, [{k: r.get(k) for k in keys} for r in rows])
        res = executor.query(script, params)
    finally:
        try:
            executor.drop(stage)
        except Exception:  # noqa: BLE001 - the stage also expires on its own
            pass
    deleted = int((res[0].get("deleted") if res else 0) or 0)
    return receipt(agency, connector_id, mode, start, end, len(rows), deleted, "", held=len(held or []))


def receipt(agency, connector_id, mode, start, end, inserted, deleted, note, held=0):
    return {
        "held": held,
        "source": f"custom:{connector_id}",
        "agency": agency,
        "connector_id": connector_id,
        "mode": mode,
        "covers": [start, end],
        "inserted": inserted,
        "deleted": deleted,
        "note": note,
        "ok": not note,
    }
