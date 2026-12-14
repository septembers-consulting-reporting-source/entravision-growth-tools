"""Round 299: custom connector storage and loader (TapClicks P1a.1)."""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src import custom_connector as cc  # noqa: E402


class FakeBQ:
    """Holds rows for several tables in memory and runs only the
    statements custom_connector issues, so a test can prove which
    rows a load touches."""

    def __init__(self):
        self.tables = {}
        self.statements = []

    def seed(self, table, rows):
        self.tables.setdefault(table, []).extend(dict(r) for r in rows)

    fail_load = False

    def load(self, table, rows):
        self.statements.append(("LOAD", table, None))
        if self.fail_load:
            raise RuntimeError("load job failed")
        self.tables[table] = [dict(r) for r in rows]
        self.last_loaded = [dict(r) for r in rows]

    def drop(self, table):
        self.statements.append(("DROP", table, None))
        self.tables.pop(table, None)

    def query(self, sql, params):
        self.statements.append(("QUERY", sql, dict(params)))
        if sql.startswith("DECLARE"):
            assert "BEGIN TRANSACTION" in sql and "COMMIT TRANSACTION" in sql
            live = sql.split("INSERT INTO `")[1].split("`")[0]
            stage = sql.split(" FROM `")[-1].split("`")[0]
            gone = 0
            if "DELETE FROM" in sql:
                assert sql.split("DELETE FROM `")[1].split("`")[0] == live
                dsql = sql.split("DELETE FROM")[1].split(";")[0]
                gone = self.query("DELETE FROM" + dsql, params)[0]["deleted"]
                self.statements.pop()
                if "SET deleted = @@row_count" not in sql:
                    gone = 0
            moved = [{k: v for k, v in r.items() if k != "load_id"}
                     for r in self.tables.get(stage, [])
                     if r.get("agency") == params["agency"]
                     and r.get("connector_id") == params["connector_id"]]
            self.tables.setdefault(live, []).extend(moved)
            return [{"deleted": gone}]
        name = sql.split("`")[1]
        rows = self.tables.get(name, [])
        if sql.startswith("DELETE"):
            keep, gone = [], 0
            for r in rows:
                hit = (r.get("agency") == params["agency"]
                       and ("connector_id = @connector_id" not in sql
                            or r.get("connector_id") == params["connector_id"])
                       and params["start"] <= r.get("date") <= params["end"])
                if hit:
                    gone += 1
                else:
                    keep.append(r)
            self.tables[name] = keep
            return [{"deleted": gone}]
        if sql.startswith("SELECT COUNT"):
            n = sum(1 for r in rows
                    if r.get("agency") == params["agency"]
                    and r.get("connector_id") == params["connector_id"]
                    and r.get("file_hash") in params["hashes"])
            return [{"n": n}]
        raise AssertionError("unexpected statement " + sql)


def three_col():
    return cc.Mapping("partner-x", [
        cc.Column("Date", "date"),
        cc.Column("Account", "client"),
        cc.Column("Spend", "metric", metric_type="money"),
    ], currency="USD")


def ten_col():
    return cc.Mapping("partner-y", [
        cc.Column("Day", "date"),
        cc.Column("Advertiser", "client"),
        cc.Column("Campaign", "campaign"),
        cc.Column("Market", "text"),
        cc.Column("Format", "text"),
        cc.Column("Cur", "currency"),
        cc.Column("Cost", "metric", metric_type="money"),
        cc.Column("Imps", "metric"),
        cc.Column("Clicks", "metric"),
        cc.Column("CTR", "metric", metric_type="percent", aggregation="average"),
    ])


HEAD3 = ["Date", "Account", "Spend"]
REC3 = [["2026-03-01", "Acme", "$1,200.50"], ["2026-03-02", "Acme", "300"]]

HEAD10 = ["Day", "Advertiser", "Campaign", "Market", "Format", "Cur",
          "Cost", "Imps", "Clicks", "CTR"]
REC10 = [
    ["03/01/2026", "Acme", "Brand", "US", "Video", "usd", "10", "1,000", "20", "2%"],
    ["03/01/2026", "Beta", "Promo", "UK", "Display", "GBP", "8", "500", "5", "1%"],
]


class Mapping(unittest.TestCase):
    def test_valid_three_and_ten(self):
        self.assertEqual(cc.validate_mapping(three_col()), [])
        self.assertEqual(cc.validate_mapping(ten_col()), [])

    def test_needs_one_date(self):
        m = three_col()
        m.columns[0].role = "text"
        self.assertIn("Pick exactly one date column.", cc.validate_mapping(m))

    def test_money_needs_currency(self):
        m = three_col()
        m.currency = ""
        self.assertTrue(any("currency" in p for p in cc.validate_mapping(m)))

    def test_bad_type_and_aggregation(self):
        m = three_col()
        m.columns[2].metric_type = "weird"
        m.columns[2].aggregation = "max"
        p = cc.validate_mapping(m)
        self.assertEqual(len(p), 2)

    def test_connector_id_refuses_injection(self):
        m = three_col()
        m.connector_id = "x' OR 1=1"
        self.assertIn("The connector id is not valid.", cc.validate_mapping(m))

    def test_slot_must_fit_role(self):
        for role, slot in (("text", "date"), ("text", "m1"), ("metric", "t2"),
                           ("metric", "file_hash"), ("metric", "m21"), ("ignore", "date")):
            m = three_col()
            m.columns[2].role, m.columns[2].slot = role, slot
            self.assertTrue(any("slot" in p for p in cc.validate_mapping(m)), slot)

    def test_ignored_column_may_keep_its_slot(self):
        m = three_col()
        m.columns.append(cc.Column("Old", "ignore", slot="m7"))
        self.assertEqual(cc.validate_mapping(m), [])

    def test_slots_stable(self):
        m = cc.assign_slots(ten_col())
        slots = {c.header: c.slot for c in m.columns}
        self.assertEqual(slots["Market"], "t1")
        self.assertEqual(slots["Cost"], "m1")
        self.assertEqual(slots["CTR"], "m4")
        m.columns.insert(6, cc.Column("Reach", "metric"))
        cc.assign_slots(m)
        self.assertEqual({c.header: c.slot for c in m.columns}["Cost"], "m1")
        self.assertEqual({c.header: c.slot for c in m.columns}["Reach"], "m5")


class Numbers(unittest.TestCase):
    def test_signed(self):
        self.assertEqual(cc.parse_number("-12.5"), -12.5)
        self.assertEqual(cc.parse_number("(40)"), -40.0)
        self.assertEqual(cc.parse_number("$1,234"), 1234.0)
        self.assertEqual(cc.parse_number("3%"), 3.0)
        self.assertEqual(cc.parse_number(7), 7.0)

    def test_not_numbers(self):
        self.assertEqual(cc.parse_number("-1,234,567.5"), -1234567.5)
        for v in ("abc", "1.2.3", "", None, True, float("nan"), "--5", "1,5", "12,34"):
            self.assertIsNone(cc.parse_number(v), v)

    def test_dates(self):
        self.assertEqual(str(cc.parse_date("03/02/2026")), "2026-03-02")
        self.assertEqual(str(cc.parse_date("2026-03-02")), "2026-03-02")
        self.assertIsNone(cc.parse_date("March 2"))


class Rows(unittest.TestCase):
    def test_three_columns(self):
        rows, held = cc.build_rows("ag1", three_col(), HEAD3, REC3, "h1")
        self.assertEqual(held, [])
        self.assertEqual(rows[0]["m1"], 1200.5)
        self.assertEqual(rows[0]["currency"], "USD")
        self.assertEqual(rows[0]["account_name"], "Acme")
        self.assertEqual(set(rows[0]), {n for n, _ in cc.SCHEMA})

    def test_ten_columns_keep_each_currency(self):
        rows, held = cc.build_rows("ag1", ten_col(), HEAD10, REC10, "h2")
        self.assertEqual(held, [])
        self.assertEqual([r["currency"] for r in rows], ["USD", "GBP"])
        self.assertEqual(rows[0]["t1"], "US")
        self.assertEqual(rows[0]["m2"], 1000.0)

    def test_renamed_column_holds_file(self):
        head = ["Date", "Account name", "Spend"]
        chk = cc.header_check(three_col(), head)
        self.assertFalse(chk["ok"])
        self.assertEqual(chk["missing"], ["Account"])
        self.assertIn("Nothing was loaded", chk["message"])
        with self.assertRaises(ValueError):
            cc.build_rows("ag1", three_col(), head, REC3, "h")

    def test_bad_cells_held_not_zeroed(self):
        rec = [["2026-03-01", "Acme", "n/a"], ["nope", "Acme", "5"],
               ["2026-03-03", "Acme", ""]]
        rows, held = cc.build_rows("ag1", three_col(), HEAD3, rec, "h")
        self.assertEqual([n for n, _ in held], [2, 3])
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["m1"])

    def test_too_many_rows_refused_whole(self):
        old = cc.MAX_ROWS
        cc.MAX_ROWS = 1
        try:
            with self.assertRaises(ValueError):
                cc.build_rows("ag1", three_col(), HEAD3, REC3, "h")
        finally:
            cc.MAX_ROWS = old

    def test_money_row_without_currency_held(self):
        m = ten_col()
        rec = [list(REC10[0])]
        rec[0][5] = ""
        rows, held = cc.build_rows("ag1", m, HEAD10, rec, "h")
        self.assertEqual(rows, [])
        self.assertEqual(held[0][1], "the row has no currency")


class Publish(unittest.TestCase):
    def setUp(self):
        self.bq = FakeBQ()
        self.crm = [{"agency": "ag1", "client": "acme", "date": "2026-03-01",
                     "source": "shopify", "value": 99.0}]
        self.bq.seed("ds.crm_conversions", self.crm)
        self.bq.seed("ds.gads_campaigns", [{"agency": "ag1", "date": "2026-03-01"}])
        self.bq.seed("ds." + cc.TABLE, [
            {"agency": "ag1", "connector_id": "other", "date": "2026-03-01",
             "file_hash": "z"},
            {"agency": "ag2", "connector_id": "partner-x", "date": "2026-03-01",
             "file_hash": "z"},
        ])

    def load(self, recs, mode="replace", h="h1"):
        rows, held = cc.build_rows("ag1", three_col(), HEAD3, recs, h)
        return cc.publish(self.bq, "ds", "ag1", "partner-x", rows, held, mode)

    def test_never_touches_other_sources(self):
        self.load(REC3)
        self.load(REC3)
        self.assertEqual(self.bq.tables["ds.crm_conversions"], self.crm)
        self.assertEqual(len(self.bq.tables["ds.gads_campaigns"]), 1)
        mine = [r for r in self.bq.tables["ds." + cc.TABLE]
                if r["connector_id"] == "partner-x" and r["agency"] == "ag1"]
        self.assertEqual(len(mine), 2)
        self.assertEqual(len(self.bq.tables["ds." + cc.TABLE]), 4)
        for kind, sql, _ in self.bq.statements:
            self.assertNotIn("crm_conversions", sql)
        script = [s for s in self.bq.statements if s[0] == "QUERY"][-1][1]
        self.assertEqual(script.count("DELETE FROM"), 1)

    def test_replace_scoped_by_agency_and_connector(self):
        self.load(REC3)
        dels = [s for s in self.bq.statements if s[0] == "QUERY" and "DELETE FROM" in s[1]]
        self.assertEqual(len(dels), 1)
        sql, params = dels[0][1], dels[0][2]
        self.assertIn("agency = @agency", sql)
        self.assertIn("connector_id = @connector_id", sql)
        self.assertEqual((params["start"], params["end"]), ("2026-03-01", "2026-03-02"))

    def test_append_refuses_same_file(self):
        r1 = self.load(REC3, "append", "same")
        r2 = self.load(REC3, "append", "same")
        self.assertEqual(r1["inserted"], 2)
        self.assertEqual(r2["inserted"], 0)
        self.assertIn("already loaded", r2["note"])

    def test_refuses_foreign_rows_and_bad_ids(self):
        rows, _ = cc.build_rows("ag1", three_col(), HEAD3, REC3, "h")
        with self.assertRaises(ValueError):
            cc.publish(self.bq, "ds", "ag2", "partner-x", rows, [])
        with self.assertRaises(ValueError):
            cc.publish(self.bq, "ds; DROP", "ag1", "partner-x", rows, [])
        with self.assertRaises(ValueError):
            cc.publish(self.bq, "ds", "ag1", "partner-x", rows, [], mode="merge")

    def test_receipt(self):
        r = self.load(REC3)
        self.assertEqual(r["source"], "custom:partner-x")
        self.assertEqual(r["covers"], ["2026-03-01", "2026-03-02"])
        self.assertTrue(r["ok"])

    def test_replace_refused_while_rows_held(self):
        rec = REC3 + [["2026-03-02", "Acme", "n/a"]]
        self.load(REC3)
        rows, held = cc.build_rows("ag1", three_col(), HEAD3, rec, "h2")
        r = cc.publish(self.bq, "ds", "ag1", "partner-x", rows, held)
        self.assertFalse(r["ok"])
        self.assertIn("1 rows were held", r["note"])
        mine = [x for x in self.bq.tables["ds." + cc.TABLE] if x["connector_id"] == "partner-x"]
        self.assertEqual(len(mine), 3)

    def test_narrow_range_refused(self):
        rows, _ = cc.build_rows("ag1", three_col(), HEAD3, REC3, "h")
        with self.assertRaises(ValueError):
            cc.publish(self.bq, "ds", "ag1", "partner-x", rows, [],
                       start="2026-03-01", end="2026-03-01")

    def test_failed_load_keeps_live_rows(self):
        self.load(REC3)
        before = list(self.bq.tables["ds." + cc.TABLE])
        self.bq.fail_load = True
        with self.assertRaises(RuntimeError):
            self.load(REC3, h="h9")
        self.assertEqual(self.bq.tables["ds." + cc.TABLE], before)

    def test_deleted_count_reported(self):
        self.load(REC3)
        self.assertEqual(self.load(REC3)["deleted"], 2)

    def test_ddl(self):
        d = cc.ddl("ds")
        self.assertIn("PARTITION BY date", d)
        self.assertIn("CLUSTER BY agency, connector_id", d)
        with self.assertRaises(ValueError):
            cc.ddl("ds`x")
        self.assertIn("`my-proj-1.ds.custom_connector_rows`", cc.ddl("my-proj-1.ds"))

    def test_stage_is_this_attempts_and_dropped(self):
        self.load(REC3)
        loads = [s[1] for s in self.bq.statements if s[0] == "LOAD"]
        drops = [s[1] for s in self.bq.statements if s[0] == "DROP"]
        self.assertEqual(loads, drops)
        self.assertTrue(loads[0].startswith("ds.custom_connector_rows__stage_ag1_partner_x_"))
        self.assertEqual([k for k in self.bq.tables if "__stage_" in k], [])
        self.load(REC3)
        self.assertNotEqual(loads[0], [s[1] for s in self.bq.statements if s[0] == "LOAD"][-1])

    def test_only_schema_columns_staged(self):
        rows, held = cc.build_rows("ag1", three_col(), HEAD3, REC3, "h")
        rows[0]["note_from_somewhere"] = "x"
        cc.publish(self.bq, "ds", "ag1", "partner-x", rows, held)
        self.assertEqual(set(self.bq.last_loaded[0]), {n for n, _ in cc.SCHEMA})

    def test_stage_dropped_when_transaction_fails(self):
        def boom(sql, params):
            raise RuntimeError("transaction failed")
        self.bq.query = boom
        with self.assertRaises(RuntimeError):
            self.load(REC3)
        self.assertTrue(any(s[0] == "DROP" for s in self.bq.statements))


if __name__ == "__main__":
    unittest.main()
