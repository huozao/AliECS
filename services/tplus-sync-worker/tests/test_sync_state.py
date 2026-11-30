import unittest

from tplus_datahub.jobs.sync_state import build_snapshot_diff, snapshot_bom_rows


class SyncStateTests(unittest.TestCase):
    def test_snapshot_bom_rows_is_order_independent(self):
        left = snapshot_bom_rows(
            [
                {"Code": "B", "Version": "V1", "BOMChilds": [{"Code": "C2"}]},
                {"Code": "A", "Version": "V1", "BOMChilds": [{"Code": "C1"}]},
            ]
        )
        right = snapshot_bom_rows(
            [
                {"Code": "A", "Version": "V1", "BOMChilds": [{"Code": "C1"}]},
                {"Code": "B", "Version": "V1", "BOMChilds": [{"Code": "C2"}]},
            ]
        )

        self.assertEqual(2, left["row_count"])
        self.assertEqual(left["snapshot_hash"], right["snapshot_hash"])

    def test_build_snapshot_diff_returns_none_for_identical_snapshots(self):
        snapshot = {"id": 1, "row_count": 2, "snapshot_hash": "abc"}

        self.assertIsNone(build_snapshot_diff(previous=snapshot, current=snapshot))

    def test_build_snapshot_diff_summarizes_changed_snapshot(self):
        diff = build_snapshot_diff(
            previous={"id": 1, "row_count": 2, "snapshot_hash": "abc"},
            current={"id": 2, "row_count": 3, "snapshot_hash": "def"},
        )
        self.assertIsNotNone(diff)
        assert diff is not None
        self.assertEqual("informational", diff["status"])
        self.assertEqual(1, diff["diff_json"]["row_count_delta"])
        self.assertFalse(diff["diff_json"]["classification"]["needs_review"])

    def test_build_snapshot_diff_includes_bom_item_level_changes(self):
        previous = snapshot_bom_rows(
            [
                {
                    "Code": "HYD-4197PC",
                    "Name": "HYD-4197PC珠光红",
                    "Version": "2026-06-03F",
                    "Disabled": "0",
                    "BOMChilds": [
                        {"ID": "1", "Code": "10001024", "Name": "340钛白粉", "RequiredQuantity": 0.04, "Unit": {"Name": "kg"}},
                    ],
                }
            ]
        )
        current = snapshot_bom_rows(
            [
                {
                    "Code": "HYD-4197PC",
                    "Name": "HYD-4197PC珠光红",
                    "Version": "2026-06-03F",
                    "Disabled": "0",
                    "BOMChilds": [
                        {"ID": "1", "Code": "10001024", "Name": "340钛白粉", "RequiredQuantity": 0.05, "Unit": {"Name": "kg"}},
                        {"ID": "2", "Code": "90016", "Name": "L-EG红", "RequiredQuantity": 0.206, "Unit": {"Name": "kg"}},
                    ],
                }
            ]
        )
        previous["id"] = 27
        current["id"] = 28

        diff = build_snapshot_diff(previous=previous, current=current)

        self.assertIsNotNone(diff)
        assert diff is not None
        detail = diff["diff_json"]
        self.assertEqual(1, detail["added_count"])
        self.assertEqual(0, detail["removed_count"])
        self.assertEqual(1, detail["changed_count"])
        self.assertEqual("90016", detail["added"][0]["child_code"])
        self.assertEqual("10001024", detail["changed"][0]["key"]["child_code"])
        self.assertIn("quantity", detail["changed"][0]["changed_fields"])


    def test_toggling_disabled_is_a_field_change_not_remove_add(self):
        previous = snapshot_bom_rows(
            [{"Code": "P1", "Name": "成品1", "Version": "V1", "Disabled": "0",
              "BOMChilds": [{"ID": "1", "Code": "C1", "Name": "料1", "RequiredQuantity": 1, "Unit": {"Name": "kg"}}]}]
        )
        current = snapshot_bom_rows(
            [{"Code": "P1", "Name": "成品1", "Version": "V1", "Disabled": "1",
              "BOMChilds": [{"ID": "1", "Code": "C1", "Name": "料1", "RequiredQuantity": 1, "Unit": {"Name": "kg"}}]}]
        )
        previous["id"], current["id"] = 1, 2
        diff = build_snapshot_diff(previous=previous, current=current)
        assert diff is not None
        detail = diff["diff_json"]
        self.assertEqual(0, detail["added_count"])
        self.assertEqual(0, detail["removed_count"])
        self.assertEqual(1, detail["changed_count"])
        self.assertIn("disabled", detail["changed"][0]["changed_fields"])


    def _snap(self, rows, sid):
        s = snapshot_bom_rows(rows)
        s["id"] = sid
        return s

    def test_qty_change_needs_review(self):
        prev = self._snap([{"Code": "P", "Version": "V", "Disabled": "0",
            "BOMChilds": [{"ID": "1", "Code": "C", "RequiredQuantity": 1}]}], 1)
        cur = self._snap([{"Code": "P", "Version": "V", "Disabled": "0",
            "BOMChilds": [{"ID": "1", "Code": "C", "RequiredQuantity": 2}]}], 2)
        diff = build_snapshot_diff(previous=prev, current=cur)
        c = diff["diff_json"]["classification"]
        self.assertEqual(1, c["qty_changed"])
        self.assertTrue(c["needs_review"])
        self.assertEqual("needs_review", diff["status"])

    def test_material_add_needs_review(self):
        prev = self._snap([{"Code": "P", "Version": "V", "Disabled": "0",
            "BOMChilds": [{"ID": "1", "Code": "C1", "RequiredQuantity": 1}]}], 1)
        cur = self._snap([{"Code": "P", "Version": "V", "Disabled": "0",
            "BOMChilds": [{"ID": "1", "Code": "C1", "RequiredQuantity": 1},
                          {"ID": "2", "Code": "C2", "RequiredQuantity": 1}]}], 2)
        c = build_snapshot_diff(previous=prev, current=cur)["diff_json"]["classification"]
        self.assertEqual(1, c["material_changed"])
        self.assertTrue(c["needs_review"])

    def test_bom_deletion_needs_review(self):
        prev = self._snap([{"Code": "P", "Version": "V", "Disabled": "0",
            "BOMChilds": [{"ID": "1", "Code": "C", "RequiredQuantity": 1}]}], 1)
        cur = self._snap([], 2)
        c = build_snapshot_diff(previous=prev, current=cur)["diff_json"]["classification"]
        self.assertEqual(1, c["bom_deleted"])
        self.assertTrue(c["needs_review"])

    def test_status_and_cosmetic_changes_are_informational(self):
        prev = self._snap([{"Code": "P", "Name": "旧名", "Version": "V", "Disabled": "0", "IsDefaultBom": "1",
            "BOMChilds": [{"ID": "1", "Code": "C", "Name": "料", "RequiredQuantity": 1, "Unit": {"Name": "kg"}}]}], 1)
        cur = self._snap([{"Code": "P", "Name": "新名", "Version": "V", "Disabled": "1", "IsDefaultBom": "0",
            "BOMChilds": [{"ID": "1", "Code": "C", "Name": "料改名", "RequiredQuantity": 1, "Unit": {"Name": "g"}}]}], 2)
        diff = build_snapshot_diff(previous=prev, current=cur)
        c = diff["diff_json"]["classification"]
        self.assertEqual(0, c["qty_changed"])
        self.assertEqual(0, c["material_changed"])
        self.assertEqual(0, c["bom_deleted"])
        self.assertFalse(c["needs_review"])
        self.assertEqual("informational", diff["status"])

    def test_new_bom_is_informational(self):
        prev = self._snap([], 1)
        cur = self._snap([{"Code": "P", "Version": "V", "Disabled": "0",
            "BOMChilds": [{"ID": "1", "Code": "C", "RequiredQuantity": 1}]}], 2)
        c = build_snapshot_diff(previous=prev, current=cur)["diff_json"]["classification"]
        self.assertEqual(1, c["bom_added"])
        self.assertFalse(c["needs_review"])


class AssembleCurrentFullBomTests(unittest.TestCase):
    def test_dedupes_by_code_version_prefers_latest_seen(self):
        from tplus_datahub.jobs.sync_state import assemble_current_full_bom
        rows = [
            ({"Code": "P", "Version": "V", "Disabled": "1", "BOMChilds": []}, "2026-06-24 09:00"),
            ({"Code": "P", "Version": "V", "Disabled": "0", "BOMChilds": [{"Code": "C"}]}, "2026-06-24 10:00"),
            ({"Code": "Q", "Version": "V", "Disabled": "0", "BOMChilds": []}, "2026-06-24 08:00"),
        ]
        full = assemble_current_full_bom(_FakeBomRecordsConn(rows))
        codes = sorted((r["Code"], r["Version"], r["Disabled"]) for r in full)
        self.assertEqual([("P", "V", "0"), ("Q", "V", "0")], codes)


class MarkMissingRecordsTests(unittest.TestCase):
    def test_full_sync_prunes_records_not_in_batch(self):
        from tplus_datahub.jobs.sync_state import _mark_missing_records
        cur = _RecordingCursor()
        _mark_missing_records(cur, "scheduled_full", [{"record_key": "a"}, {"record_key": "b"}])
        self.assertEqual(1, len(cur.calls))
        sql, params = cur.calls[0]
        self.assertIn("missing_since = NOW()", sql)
        self.assertIn("record_key <> ALL", sql)
        self.assertEqual((["a", "b"],), params)

    def test_full_bom_mode_also_prunes(self):
        from tplus_datahub.jobs.sync_state import _mark_missing_records
        cur = _RecordingCursor()
        _mark_missing_records(cur, "full_bom", [{"record_key": "a"}])
        self.assertEqual(1, len(cur.calls))

    def test_incremental_does_not_prune(self):
        from tplus_datahub.jobs.sync_state import _mark_missing_records
        cur = _RecordingCursor()
        _mark_missing_records(cur, "incremental", [{"record_key": "a"}])
        self.assertEqual([], cur.calls)

    def test_empty_batch_does_not_prune(self):
        from tplus_datahub.jobs.sync_state import _mark_missing_records
        cur = _RecordingCursor()
        _mark_missing_records(cur, "scheduled_full", [])
        self.assertEqual([], cur.calls)


class _RecordingCursor:
    def __init__(self):
        self.calls = []
    def execute(self, sql, params=None):
        self.calls.append((sql, params))


class _FakeBomRecordsConn:
    def __init__(self, rows):
        self._rows = rows
    def cursor(self):
        return _FakeBomRecordsCursor(self._rows)
    def close(self):
        pass


class _FakeBomRecordsCursor:
    def __init__(self, rows):
        self._rows = rows
        self._out = []
    def __enter__(self):
        return self
    def __exit__(self, *_):
        pass
    def execute(self, sql, params=None):
        self._out = [(raw, seen) for raw, seen in self._rows]
    def fetchall(self):
        return self._out


if __name__ == "__main__":
    unittest.main()

class InventoryRecordTests(unittest.TestCase):
    def test_inventory_record_key_uses_code(self):
        from tplus_datahub.jobs.sync_state import _inventory_record_key
        self.assertEqual("HYD-8201", _inventory_record_key({"Code": "HYD-8201", "Name": "HYD-8201紫"}))
        self.assertNotEqual("", _inventory_record_key({}))

    def test_upsert_inventory_records_issues_insert(self):
        from tplus_datahub.jobs.sync_state import upsert_inventory_records
        executed = []

        class FakeCur:
            def execute(self, sql, params):
                executed.append((sql, params))

        record = {"record_key": "HYD-8201", "record_hash": "h", "raw": {"Code": "HYD-8201"}}
        upsert_inventory_records(FakeCur(), [record])
        self.assertIn("tplus_inventory_records", executed[0][0])
        self.assertEqual("HYD-8201", executed[0][1][0])

    def test_mark_missing_inventory_respects_full_sync_modes(self):
        from tplus_datahub.jobs.sync_state import mark_missing_inventory_records
        called = []

        class FakeCur:
            def execute(self, sql, params):
                called.append(sql)

        mark_missing_inventory_records(FakeCur(), "incremental", [{"record_key": "A"}])
        self.assertEqual([], called)
        mark_missing_inventory_records(FakeCur(), "scheduled_full", [{"record_key": "A"}])
        self.assertEqual(1, len(called))

    def test_calculate_bom_business_hash_ignores_loss_and_yield_rate(self):
        from tplus_datahub.jobs.sync_state import calculate_bom_business_hash
        bom_a = {
            "Code": "HYD-9522F",
            "Version": "V1",
            "YieldRate": 1.0,
            "LossRate": 0.05,
            "BOMChilds": [{"Code": "C1", "RequiredQuantity": 1.5, "Unit": {"Name": "kg"}}],
        }
        bom_b = {
            "Code": "HYD-9522F",
            "Version": "V1",
            "YieldRate": 0.98,
            "LossRate": 0.12,
            "BOMChilds": [{"Code": "C1", "RequiredQuantity": 1.5, "Unit": {"Name": "kg"}}],
        }
        self.assertEqual(calculate_bom_business_hash(bom_a), calculate_bom_business_hash(bom_b))

    def test_calculate_bom_business_hash_ignores_child_ordering(self):
        from tplus_datahub.jobs.sync_state import calculate_bom_business_hash
        bom_a = {
            "Code": "HYD-9522F",
            "Version": "V1",
            "BOMChilds": [
                {"Code": "C2", "RequiredQuantity": 2.0, "Unit": {"Name": "kg"}},
                {"Code": "C1", "RequiredQuantity": 1.0, "Unit": {"Name": "kg"}},
            ],
        }
        bom_b = {
            "Code": "HYD-9522F",
            "Version": "V1",
            "BOMChilds": [
                {"Code": "C1", "RequiredQuantity": 1.0, "Unit": {"Name": "kg"}},
                {"Code": "C2", "RequiredQuantity": 2.0, "Unit": {"Name": "kg"}},
            ],
        }
        self.assertEqual(calculate_bom_business_hash(bom_a), calculate_bom_business_hash(bom_b))

    def test_compute_bom_diff_detects_precision_update(self):
        from tplus_datahub.jobs.sync_state import compute_bom_diff
        old_bom = {
            "Code": "HYD-9522F",
            "Version": "260826 100份200g",
            "BOMChilds": [
                {"Code": "20004", "Name": "炭黑100B", "RequiredQuantity": 0.06, "Unit": {"Name": "kg"}},
                {"Code": "900017", "Name": "L-8730绿", "RequiredQuantity": 0.04, "Unit": {"Name": "kg"}},
            ],
        }
        new_bom = {
            "Code": "HYD-9522F",
            "Version": "260826 100份200g",
            "BOMChilds": [
                {"Code": "20004", "Name": "炭黑100B", "RequiredQuantity": 0.064, "Unit": {"Name": "kg"}},
                {"Code": "900017", "Name": "L-8730绿", "RequiredQuantity": 0.044, "Unit": {"Name": "kg"}},
            ],
        }
        diff_items, change_type, notes = compute_bom_diff(old_bom, new_bom)
        self.assertEqual("PRECISION_UPDATE", change_type)
        self.assertEqual(2, len(diff_items))
        self.assertIn("高精度", notes)
        self.assertEqual("0.004", diff_items[0]["diff"])


class PaginationAndEmptyGuardTests(unittest.TestCase):
    def test_strict_pagination_rejects_business_error_payload_on_http_200(self):
        import tempfile
        from pathlib import Path
        from config.settings import Settings
        from tplus_datahub.chanjet.pagination import paginate_query
        from tplus_datahub.core.exceptions import ChanjetAPIError

        class ErrorClient:
            def post(self, _endpoint, _payload):
                return {"code": "10107", "messages": "T+ Server is not found."}

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                base_url="https://openapi.example.com",
                app_key="k",
                app_secret="s",
                open_token="t",
                default_page_size=50,
                timeout_connect=5,
                timeout_read=30,
                output_dir=str(Path(tmp) / "output"),
                data_dir=str(Path(tmp) / "data"),
            )
            with self.assertRaises(ChanjetAPIError):
                paginate_query(
                    client=ErrorClient(),
                    endpoint="/tplus/api/v2/bom/QueryPage",
                    module_name="bom",
                    settings=settings,
                    strict_pagination=True,
                )

    def test_strict_pagination_rejects_incomplete_total_count(self):
        import tempfile
        from pathlib import Path
        from config.settings import Settings
        from tplus_datahub.chanjet.pagination import paginate_query
        from tplus_datahub.core.exceptions import ChanjetAPIError

        class TruncatedClient:
            def post(self, _endpoint, payload):
                if payload["param"]["PageIndex"] == 1:
                    return {"Result": {"TotalCount": 3, "Rows": [{"Code": "P1"}, {"Code": "P2"}]}}
                return {"Result": {"TotalCount": 3, "Rows": []}}

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                base_url="https://openapi.example.com",
                app_key="k",
                app_secret="s",
                open_token="t",
                default_page_size=2,
                timeout_connect=5,
                timeout_read=30,
                output_dir=str(Path(tmp) / "output"),
                data_dir=str(Path(tmp) / "data"),
            )
            with self.assertRaises(ChanjetAPIError):
                paginate_query(
                    client=TruncatedClient(),
                    endpoint="/tplus/api/v2/bom/QueryPage",
                    module_name="bom",
                    settings=settings,
                    page_size=2,
                    strict_pagination=True,
                )

    def test_empty_full_sync_with_existing_active_db_rows_aborts_and_preserves_view(self):
        import os
        from unittest.mock import patch
        import tplus_datahub.jobs.sync_state as sync_state

        class FakeCur:
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def execute(self, _sql, _params=None):
                pass
            def fetchone(self):
                return (5,)

        class FakeConn:
            def cursor(self):
                return FakeCur()
            def close(self):
                pass

        fake_psycopg = type("Psycopg", (), {"connect": staticmethod(lambda *_a, **_kw: FakeConn())})
        with (
            patch.dict(os.environ, {"DATABASE_URL": "postgresql://example"}),
            patch.object(sync_state, "psycopg", fake_psycopg),
        ):
            with self.assertRaisesRegex(RuntimeError, "异常空结果"):
                sync_state.upsert_and_snapshot_full_bom([], mode="scheduled_full", complete_full=True)

    def test_incremental_sync_with_db_configured_refuses_export_without_snapshot(self):
        import os
        from unittest.mock import patch
        import tplus_datahub.jobs.job_sync_bom as job_sync_bom
        from tplus_datahub.jobs.sync_state import FullBomSnapshotResult

        with (
            patch.dict(os.environ, {"DATABASE_URL": "postgresql://example"}),
            patch.object(job_sync_bom, "load_settings", return_value="settings"),
            patch.object(job_sync_bom, "sync_bom", return_value=[{"Code": "P1"}]),
            patch.object(
                job_sync_bom,
                "upsert_and_snapshot_full_bom",
                return_value=FullBomSnapshotResult(full_rows=[{"Code": "P1"}], full_snapshot_id=None),
            ),
            patch.object(job_sync_bom, "export_bom") as export_mock,
        ):
            code = job_sync_bom.main(target={"code": "P1"}, mode="incremental")

        self.assertEqual(4, code)
        export_mock.assert_not_called()

    def test_status_changed_detects_disabled_and_default_transitions(self):
        from tplus_datahub.jobs.sync_state import _bom_status_changed
        changed, note = _bom_status_changed(
            {"Code": "P1", "Disabled": "False", "IsDefaultBom": "True"},
            {"Code": "P1", "Disabled": "True", "IsDefaultBom": "False"},
        )
        self.assertTrue(changed)
        self.assertIn("停用状态", note)
        self.assertIn("默认BOM", note)


class PriceSyncStateTests(unittest.TestCase):
    def test_upsert_price_records_writes_history_and_latest_with_date_guard(self):
        from datetime import date
        from decimal import Decimal
        from tplus_datahub.jobs.sync_state import upsert_price_records

        executed = []
        next_id = 10

        class FakeCur:
            def execute(self, sql, params):
                nonlocal next_id
                executed.append((sql, params))
                if "INTO tplus_price_history" in sql:
                    next_id += 1
                    self._last = (next_id,)
                else:
                    self._last = None

            def fetchone(self):
                return self._last

        rows = [
            {
                "存货编码": "RM-001",
                "存货": "树脂",
                "规格型号": "A",
                "计量单位": "kg",
                "单据日期": "2026-11-10",
                "单据编号": "PS-001",
                "供应商编码": "SUP1",
                "供应商": "甲公司",
                "含税单价": 12.5,
                "单价": 11.0,
                "数量": 100,
            },
            {
                "存货编码": "RM-001",
                "存货": "树脂",
                "规格型号": "A",
                "计量单位": "kg",
                "单据日期": "2026-11-20",
                "单据编号": "PS-002",
                "供应商编码": "SUP1",
                "供应商": "甲公司",
                "含税单价": 14.0,
                "单价": 12.4,
                "数量": 50,
            },
            {
                "存货编码": "RM-002",
                "存货": "色粉",
                "单据日期": "2026-11-22",
                "单据编号": "PS-003",
                "含税单价": 0,  # 0 元赠品/异常行进历史但不污染兜底最新有效价
                "数量": 1,
            },
        ]
        stats = upsert_price_records(FakeCur(), "purchase", rows)
        self.assertEqual({"history_upserted": 3, "latest_upserted": 1}, stats)
        history_sqls = [item for item in executed if "INTO tplus_price_history" in item[0]]
        latest_sqls = [item for item in executed if "INTO tplus_latest_prices" in item[0]]
        self.assertEqual(3, len(history_sqls))
        self.assertEqual(1, len(latest_sqls))
        latest_sql, latest_params = latest_sqls[0]
        self.assertIn("EXCLUDED.price_date >= tplus_latest_prices.price_date", latest_sql)
        self.assertEqual("RM-001", latest_params[1])
        self.assertEqual(Decimal("14.0"), latest_params[5])
        self.assertEqual(date(2026, 11, 20), latest_params[6])

