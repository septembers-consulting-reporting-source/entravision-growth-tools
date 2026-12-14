"""The BigQuery executor for src/custom_connector.publish (P1a.2).

Batch load jobs only (never a streaming insert, so a stage can be
deleted and dropped at once), typed query parameters, and a stage that
expires on its own if a worker dies before it is dropped. The Google
client is imported when a call needs it, never when the module loads
(rounds 116 and 127: the Mac's suite stubs `google`).
"""

from __future__ import annotations

import datetime as dt

from . import custom_connector as cc

STAGE_HOURS = 6


def _type_of(name, value):
    if isinstance(value, (list, tuple)):
        return "ARRAY"
    if name in ("start", "end"):
        return "DATE"
    if isinstance(value, bool):
        return "BOOL"
    if isinstance(value, int):
        return "INT64"
    if isinstance(value, float):
        return "FLOAT64"
    return "STRING"


def query_parameters(params):
    """Typed parameters for a dict of plain values (lists of strings
    become ARRAY<STRING>; start and end are dates)."""
    from google.cloud import bigquery
    out = []
    for name in sorted(params):
        value = params[name]
        kind = _type_of(name, value)
        if kind == "ARRAY":
            out.append(bigquery.ArrayQueryParameter(name, "STRING", [str(v) for v in value]))
        elif kind == "DATE":
            out.append(bigquery.ScalarQueryParameter(name, "DATE", dt.date.fromisoformat(str(value))))
        else:
            out.append(bigquery.ScalarQueryParameter(name, kind, value))
    return out


def schema():
    from google.cloud import bigquery
    return [bigquery.SchemaField(n, t) for n, t in cc.SCHEMA]


class BigQueryExecutor:
    def __init__(self, client):
        self.client = client

    def load(self, table, rows):
        from google.cloud import bigquery
        if not table.split(".")[-1].startswith(cc.STAGE_PREFIX):
            raise ValueError("loads go only to this connector's own stage")
        self.client.load_table_from_json(
            list(rows), table,
            job_config=bigquery.LoadJobConfig(
                schema=schema(),
                write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE),
        ).result()
        try:
            t = self.client.get_table(table)
            t.expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=STAGE_HOURS)
            self.client.update_table(t, ["expires"])
        except Exception:  # noqa: BLE001 - best effort; the drop follows
            pass

    def query(self, sql, params):
        from google.cloud import bigquery
        job = self.client.query(
            sql, job_config=bigquery.QueryJobConfig(query_parameters=query_parameters(params)))
        return [dict(r.items()) for r in job.result()]

    def drop(self, table):
        if not table.split(".")[-1].startswith(cc.STAGE_PREFIX):
            raise ValueError("only a stage this load created is dropped")
        self.client.query(f"DROP TABLE IF EXISTS `{table}`").result()

    def ensure_table(self, dataset):
        self.client.query(cc.ddl(dataset)).result()
