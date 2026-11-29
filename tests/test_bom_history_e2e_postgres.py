from __future__ import annotations

from io import BytesIO
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import pandas as pd
import psycopg
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from psycopg.types.json import Jsonb


REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO_ROOT / "db" / "migrations"
BACKEND_ROOT = REPO_ROOT / "services" / "backend-api"
WORKER_ROOT = REPO_ROOT / "services" / "tplus-sync-worker"
WORKER_SRC = WORKER_ROOT / "src"

TEST_DB_URL = os.getenv("BOM_HISTORY_TEST_DATABASE_URL", "").strip()


def _apply_sql_migrations(db_url: str, *, up_to: str | None = None, from_version: str | None = None) -> None:
    sql_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    with psycopg.connect(db_url, autocommit=True) as conn:
        for path in sql_files:
            name = path.name
            if from_version is not None and name < from_version:
                continue
            if up_to is not None and name > up_to:
                continue
            sql = path.read_text(encoding="utf-8")
            with conn.cursor() as cur:
                cur.execute(sql)


def _bom_payload(code: str, name: str, version: str, qty_a: float, *, child_code: str = "M001", child_name: str = "合成树脂", disabled: str = "False", is_default: str = "True", bom_id: int = 1001, extra_children: list[dict] | None = None) -> dict:
    children = [
        {"Code": child_code, "Name": child_name, "Specification": "S1", "RequiredQuantity": qty_a, "Unit": {"Name": "kg"}},
        {"Code": "M002", "Name": "合成助剂", "Specification": "S2", "RequiredQuantity": 100 - qty_a, "Unit": {"Name": "kg"}},
    ]
    if extra_children:
        children.extend(extra_children)
    return {
        "ID": bom_id,
        "Code": code,
        "Name": name,
        "Version": version,
        "ProduceQuantity": 100,
        "IsDefaultBom": is_default,
        "Disabled": disabled,
        "Unit": {"Name": "kg"},
        "BOMChilds": children,
    }


@unittest.skipUnless(TEST_DB_URL, "BOM_HISTORY_TEST_DATABASE_URL not configured")
class BomHistoryPostgresE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_sys_path = list(sys.path)
        self._old_env = dict(os.environ)
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

        # 重建全新干净 schema，隔离每次测试
        with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;")

    def tearDown(self) -> None:
        self._tmp.cleanup()
        for name in list(sys.modules):
            if name in {"app", "tplus_datahub", "config"} or name.startswith(("app.", "tplus_datahub.", "config.")):
                del sys.modules[name]
        os.environ.clear()
        os.environ.update(self._old_env)
        sys.path[:] = self._old_sys_path

    def _use_worker(self):
        for name in list(sys.modules):
            if name in {"app", "tplus_datahub", "config"} or name.startswith(("app.", "tplus_datahub.", "config.")):
                del sys.modules[name]
        sys.path[:] = [str(WORKER_SRC), str(WORKER_ROOT), *self._old_sys_path]
        os.environ["DATABASE_URL"] = TEST_DB_URL
        os.environ["TPLUS_OUTPUT_DIR"] = str(self.tmp_path / "tplus-output")
        os.environ["TPLUS_DATA_DIR"] = str(self.tmp_path / "tplus-data")
        os.environ["CHANJET_APP_KEY"] = "test-key"
        os.environ["CHANJET_APP_SECRET"] = "test-secret"
        os.environ["CHANJET_OPEN_TOKEN"] = "test-token"

    def _use_backend(self, bom_path: Path):
        for name in list(sys.modules):
            if name in {"app", "tplus_datahub", "config"} or name.startswith(("app.", "tplus_datahub.", "config.")):
                del sys.modules[name]
        sys.path[:] = [str(BACKEND_ROOT), *self._old_sys_path]
        os.environ["DATABASE_URL"] = TEST_DB_URL
        os.environ["AUTH_TOKEN_SECRET"] = "test-bom-history-e2e-secret-32chars"
        os.environ["RECIPE_BOM_INPUT_PATH"] = str(bom_path)
        os.environ["RECIPE_EXPORT_DIR"] = str(self.tmp_path / "exports")
        os.environ["RECIPE_CACHE_WARM"] = "0"

    def test_01_upgrade_0065_dirty_data_idempotent_and_preserves_ids_and_current_output(self) -> None:
        _apply_sql_migrations(TEST_DB_URL, up_to="0067_notify_recovery_card_receipts.sql")
        self._use_worker()
        from tplus_datahub.jobs.sync_state import (
            assemble_current_full_bom,
            backfill_bom_history,
            calculate_bom_business_hash,
            upsert_and_snapshot_full_bom,
        )

        raw_cur = _bom_payload("SYN-CUR", "现行配方", "V1", 80, bom_id=10)
        raw_dis = _bom_payload("SYN-DIS", "停用配方", "V1", 70, disabled="True", is_default="False", bom_id=11)
        raw_miss = _bom_payload("SYN-MISS", "源端已失踪", "V1", 60, bom_id=12)
        raw_pre65 = _bom_payload("SYN-PRE65", "0065前老记录", "V1", 75, bom_id=13)
        raw_dup_old = _bom_payload("SYN-DUP", "重复修订", "V1", 50, bom_id=14)
        raw_dup_new = _bom_payload("SYN-DUP", "重复修订", "V1", 55, bom_id=14)

        with psycopg.connect(TEST_DB_URL) as conn:
            with conn.cursor() as cur:
                # 1) 造重复 revision=1 的历史行（id=1, id=2）与未关联到当前记录的孤立 is_active=TRUE 历史（id=3）
                cur.execute(
                    """
                    INSERT INTO tplus_bom_history (bom_code, bom_name, bom_version, tplus_bom_id, revision, business_hash, raw_json, change_type, notes, is_active, created_at)
                    VALUES
                        ('SYN-DUP', '重复修订', 'V1', 14, 1, %s, %s, 'INITIAL', '系统增量升级初始基线版本', TRUE, '2026-10-01T00:00:00Z'),
                        ('SYN-DUP', '重复修订', 'V1', 14, 1, %s, %s, 'QUANTITY_MODIFIED', '首次同步入库', TRUE, '2026-10-02T00:00:00Z'),
                        ('SYN-ORPHAN', '孤立历史', 'V1', 15, 1, 'h-orphan', %s, 'INITIAL', '首次同步入库', TRUE, '2026-10-03T00:00:00Z')
                    RETURNING id
                    """,
                    (
                        calculate_bom_business_hash(raw_dup_old), Jsonb(raw_dup_old),
                        calculate_bom_business_hash(raw_dup_new), Jsonb(raw_dup_new),
                        Jsonb(_bom_payload("SYN-ORPHAN", "孤立历史", "V1", 66, bom_id=15)),
                    ),
                )
                # 2) 造 missing_since 有值的现行表记录 + seed 后仍有 is_active=TRUE 的未对齐历史
                cur.execute(
                    """
                    INSERT INTO tplus_bom_history (bom_code, bom_name, bom_version, tplus_bom_id, revision, business_hash, raw_json, change_type, notes, is_active, created_at)
                    VALUES ('SYN-MISS', '源端已失踪', 'V1', 12, 1, %s, %s, 'INITIAL', '系统增量升级初始基线版本', TRUE, '2026-11-10T00:00:00Z')
                    RETURNING id
                    """,
                    (calculate_bom_business_hash(raw_miss), Jsonb(raw_miss)),
                )
                miss_hist_id = cur.fetchone()[0]

                # 旧 worker 只刷新了当前记录的停用标识，历史原始数据仍然是启用。
                cur.execute(
                    """
                    INSERT INTO tplus_bom_history (bom_code, bom_name, bom_version, tplus_bom_id,
                                                   business_hash, raw_json, notes)
                    VALUES ('SYN-DIS', '停用配方', 'V1', 11, %s, %s, '系统增量升级初始基线版本')
                    RETURNING id
                    """,
                    (calculate_bom_business_hash(raw_dis), Jsonb({**raw_dis, "Disabled": "False"})),
                )
                disabled_hist_id = cur.fetchone()[0]

                # 3) 插入 tplus_bom_records（含 0065 前无 history_id 的记录、停用、重复同版本、以及 missing_since 有值）
                cur.execute(
                    """
                    INSERT INTO tplus_bom_records (record_key, record_hash, raw_json, last_seen_at, missing_since, business_hash, current_revision, history_id)
                    VALUES
                        ('10|SYN-CUR|V1|False', 'rh1', %s, '2026-11-20T00:00:00Z', NULL, %s, 1, NULL),
                        ('11|SYN-DIS|V1|True', 'rh2', %s, '2026-11-20T00:00:00Z', NULL, %s, 1, %s),
                        ('12|SYN-MISS|V1|False', 'rh3', %s, '2026-11-10T00:00:00Z', '2026-11-15T00:00:00Z', %s, 1, %s),
                        ('13|SYN-PRE65|V1|False', 'rh4', %s, '2026-11-18T00:00:00Z', NULL, NULL, NULL, NULL),
                        ('14|SYN-DUP|V1|False', 'rh5', %s, '2026-11-20T00:00:00Z', NULL, %s, 1, NULL)
                    """,
                    (
                        Jsonb(raw_cur), calculate_bom_business_hash(raw_cur),
                        Jsonb(raw_dis), calculate_bom_business_hash(raw_dis), disabled_hist_id,
                        Jsonb(raw_miss), calculate_bom_business_hash(raw_miss), miss_hist_id,
                        Jsonb(raw_pre65),
                        Jsonb(raw_dup_new), calculate_bom_business_hash(raw_dup_new),
                    ),
                )
                cur.execute("SELECT id FROM tplus_bom_history ORDER BY id")
                existing_ids_before = [r[0] for r in cur.fetchall()]
            conn.commit()
            before_current = sorted((r["Code"], r["Version"], r["Disabled"]) for r in assemble_current_full_bom(conn))

        # 升级执行 0068 + 0069，并重复执行验证幂等可重入
        _apply_sql_migrations(TEST_DB_URL, from_version="0068_tplus_bom_history_lifecycle.sql")
        _apply_sql_migrations(TEST_DB_URL, from_version="0068_tplus_bom_history_lifecycle.sql")

        with psycopg.connect(TEST_DB_URL) as conn:
            after_current = sorted((r["Code"], r["Version"], r["Disabled"]) for r in assemble_current_full_bom(conn))
            self.assertEqual(before_current, after_current)

            with conn.cursor() as cur:
                cur.execute("SELECT id FROM tplus_bom_history ORDER BY id")
                all_ids_after = [r[0] for r in cur.fetchall()]
                # 保留所有历史行与历史 ID
                for old_id in existing_ids_before:
                    self.assertIn(old_id, all_ids_after)

                # 无重复 revision
                cur.execute(
                    "SELECT bom_code, bom_version FROM tplus_bom_history GROUP BY 1, 2 HAVING COUNT(*) <> COUNT(DISTINCT revision)"
                )
                self.assertEqual([], cur.fetchall())

                # 重复修订组两条都保留且按序编为 1, 2，第一条为 superseded，第二条为 current 并被 records 关联
                cur.execute(
                    "SELECT id, revision, is_active, lifecycle_status, discovered_at FROM tplus_bom_history WHERE bom_code='SYN-DUP' ORDER BY revision"
                )
                dup_rows = cur.fetchall()
                self.assertEqual(2, len(dup_rows))
                self.assertEqual([1, 2], [r[1] for r in dup_rows])
                self.assertEqual(["superseded", "current"], [r[3] for r in dup_rows])
                self.assertIsNone(dup_rows[0][4])  # seed 基线保留未知 discovered_at
                self.assertIsNotNone(dup_rows[1][4])  # 真实同步入库保留发现时间

                # 孤立历史与 missing 记录都已不再 is_active=TRUE，厘清为 missing
                cur.execute("SELECT is_active, lifecycle_status, discovered_at FROM tplus_bom_history WHERE bom_code='SYN-MISS'")
                self.assertEqual([(False, "missing", None)], cur.fetchall())
                cur.execute("SELECT is_active, lifecycle_status FROM tplus_bom_history WHERE bom_code='SYN-ORPHAN'")
                self.assertEqual([(False, "missing")], cur.fetchall())

                # 停用记录为 disabled 且 is_active=TRUE
                cur.execute("SELECT is_active, lifecycle_status, discovered_at FROM tplus_bom_history WHERE bom_code='SYN-DIS'")
                self.assertEqual([(True, "disabled", None)], cur.fetchall())

                # 0065 前记录已回填且 discovered_at 保持 NULL
                cur.execute("SELECT is_active, lifecycle_status, discovered_at, business_hash FROM tplus_bom_history WHERE bom_code='SYN-PRE65'")
                pre_row = cur.fetchone()
                self.assertEqual((True, "current", None), pre_row[:3])

            backfill_stats = backfill_bom_history(conn)
            conn.commit()
            self.assertGreaterEqual(backfill_stats["hashed"], 1)

        # 内容无变化跑全量同步：幂等不新增虚假修订（特别验证回填的 SYN-PRE65）
        snap = upsert_and_snapshot_full_bom([raw_cur, raw_dis, raw_pre65, raw_dup_new], mode="scheduled_full", complete_full=True)
        self.assertIsNotNone(snap.full_snapshot_id)
        with psycopg.connect(TEST_DB_URL) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM tplus_bom_history WHERE bom_code='SYN-PRE65'")
                self.assertEqual(1, cur.fetchone()[0])

    def test_02_sync_lifecycle_aba_reappear_incremental_empty_and_concurrency(self) -> None:
        _apply_sql_migrations(TEST_DB_URL)
        self._use_worker()
        from tplus_datahub.jobs.sync_state import (
            attach_sync_run_to_bom_evidence,
            record_tplus_sync_run_if_configured,
            upsert_and_snapshot_full_bom,
        )

        a_v1 = _bom_payload("SYN-ABA", "三次追踪料", "V1", 80, bom_id=201)
        b_v1 = _bom_payload("SYN-ABA", "三次追踪料", "V1", 75, bom_id=201)
        a_back = _bom_payload("SYN-ABA", "三次追踪料", "V1", 80, bom_id=201)
        other = _bom_payload("SYN-STAY", "常驻料", "V1", 60, bom_id=202)
        disappear = _bom_payload("SYN-GONE", "消失再现料", "V1", 50, bom_id=203)

        # 1) A 首次入库 + run 证据
        s1 = upsert_and_snapshot_full_bom([a_v1, other, disappear], mode="scheduled_full", complete_full=True)
        r1 = record_tplus_sync_run_if_configured(module="all", mode="scheduled_full", status="success", detail_json={"full_snapshot_id": s1.full_snapshot_id})
        self.assertIsNotNone(r1)

        # 2) 重跑幂等
        upsert_and_snapshot_full_bom([a_v1, other, disappear], mode="scheduled_full", complete_full=True)

        # 3) A -> B (且故意不带 disappear 走增量模式 incremental：绝不剪枝 disappear！)
        s2 = upsert_and_snapshot_full_bom([b_v1], mode="incremental", complete_full=False)
        record_tplus_sync_run_if_configured(module="bom", mode="incremental", status="success", detail_json={"full_snapshot_id": s2.full_snapshot_id})
        with psycopg.connect(TEST_DB_URL) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT is_active, lifecycle_status FROM tplus_bom_history WHERE bom_code='SYN-GONE'")
                self.assertEqual([(True, "current")], cur.fetchall())

        # 4) B -> A，同时完整全量同步不含 SYN-GONE → SYN-ABA 形成 3 条可追踪历史，SYN-GONE 标记 missing
        s3 = upsert_and_snapshot_full_bom([a_back, other], mode="scheduled_full", complete_full=True)
        r3 = record_tplus_sync_run_if_configured(module="all", mode="scheduled_full", status="success", detail_json={"full_snapshot_id": s3.full_snapshot_id})

        with psycopg.connect(TEST_DB_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT revision, change_type, is_active, lifecycle_status, superseded_by_id, source_sync_run_id, source_snapshot_id
                    FROM tplus_bom_history WHERE bom_code='SYN-ABA' ORDER BY revision
                    """
                )
                aba_rows = cur.fetchall()
                self.assertEqual(3, len(aba_rows))
                self.assertEqual([1, 2, 3], [r[0] for r in aba_rows])
                self.assertEqual(["superseded", "superseded", "current"], [r[3] for r in aba_rows])
                self.assertEqual([False, False, True], [r[2] for r in aba_rows])
                self.assertIsNotNone(aba_rows[0][4])
                self.assertIsNotNone(aba_rows[1][4])
                self.assertEqual(r1, aba_rows[0][5])
                self.assertEqual(r3, aba_rows[2][5])

                cur.execute("SELECT is_active, lifecycle_status, missing_since, missing_sync_run_id FROM tplus_bom_history WHERE bom_code='SYN-GONE'")
                gone = cur.fetchone()
                self.assertFalse(gone[0])
                self.assertEqual("missing", gone[1])
                self.assertIsNotNone(gone[2])
                self.assertEqual(r3, gone[3])

        # 5) 异常空结果全量同步：抛错且保留上一批有效视图
        with self.assertRaisesRegex(RuntimeError, "异常空结果"):
            upsert_and_snapshot_full_bom([], mode="scheduled_full", complete_full=True)

        # 6) 缺失的 SYN-GONE 重新出现（换新 ID 且内容一致）→ 新增 REAPPEARED 修订，保留原 missing 历史行只读
        disappear_reborn = _bom_payload("SYN-GONE", "消失再现料", "V1", 50, bom_id=299)
        s4 = upsert_and_snapshot_full_bom([a_back, other, disappear_reborn], mode="scheduled_full", complete_full=True)
        record_tplus_sync_run_if_configured(module="all", mode="scheduled_full", status="success", detail_json={"full_snapshot_id": s4.full_snapshot_id})

        with psycopg.connect(TEST_DB_URL) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT revision, change_type, is_active, lifecycle_status, missing_since FROM tplus_bom_history WHERE bom_code='SYN-GONE' ORDER BY revision")
                reappear_rows = cur.fetchall()
                self.assertEqual(2, len(reappear_rows))
                self.assertEqual((1, "INITIAL", False, "missing"), reappear_rows[0][:4])
                self.assertIsNotNone(reappear_rows[0][4])
                self.assertEqual((2, "REAPPEARED", True, "current"), reappear_rows[1][:4])

        # 7) 并发竞争写同一新 (Code, Version)：串行锁避免重复修订
        race_row = _bom_payload("SYN-RACE", "并发料", "V1", 90, bom_id=301)
        errors: list[Exception] = []

        def worker():
            try:
                upsert_and_snapshot_full_bom([race_row, a_back, other, disappear_reborn], mode="full_bom", complete_full=True)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], errors)
        with psycopg.connect(TEST_DB_URL) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*), MAX(revision) FROM tplus_bom_history WHERE bom_code='SYN-RACE'")
                self.assertEqual((1, 1), cur.fetchone())

    def test_03_backend_rbac_revocation_post_query_sync_and_anti_bypass_e2e(self) -> None:
        _apply_sql_migrations(TEST_DB_URL)
        self._use_worker()
        from tplus_datahub.jobs.sync_state import record_tplus_sync_run_if_configured, upsert_and_snapshot_full_bom
        from tplus_datahub.modules.bom.export_bom import export_bom
        from config.settings import load_settings

        bom_r1 = _bom_payload("SYN-E2E", "合成端到端料", "2026-V1", 80, child_code="RM-OLD", child_name="旧助剂", bom_id=401)
        bom_r2 = _bom_payload("SYN-E2E", "合成端到端料", "2026-V1", 70, child_code="RM-NEW", child_name="新助剂", bom_id=401)
        bom_miss = _bom_payload("SYN-E2E-DEL", "已删除配方", "2026-V0", 60, child_code="RM-OLD", child_name="旧助剂", bom_id=402)

        s1 = upsert_and_snapshot_full_bom([bom_r1, bom_miss], mode="scheduled_full", complete_full=True)
        record_tplus_sync_run_if_configured(module="all", mode="scheduled_full", status="success", detail_json={"full_snapshot_id": s1.full_snapshot_id})
        s2 = upsert_and_snapshot_full_bom([bom_r2], mode="scheduled_full", complete_full=True)
        record_tplus_sync_run_if_configured(module="all", mode="scheduled_full", status="success", detail_json={"full_snapshot_id": s2.full_snapshot_id})
        excel_path_v2 = export_bom(s2.full_rows, settings=load_settings(), timestamp="20261129_120000")

        # 准备用户与角色：admin, plain(仅read+cost), grant_user(授予后撤销)
        with psycopg.connect(TEST_DB_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO users(username, display_name, password_hash, is_admin, status)
                    VALUES
                        ('e2e_admin', '管理员', 'x', TRUE, 'active'),
                        ('e2e_plain', '普通配方员', 'x', FALSE, 'active'),
                        ('e2e_hist', '历史授权员', 'x', FALSE, 'active')
                    RETURNING id, username
                    """
                )
                uid_map = {uname: uid for uid, uname in cur.fetchall()}
                cur.execute("SELECT id, code FROM roles")
                role_map = {code: rid for rid, code in cur.fetchall()}
                cur.execute("SELECT id, code FROM permissions")
                perm_map = {code: pid for pid, code in cur.fetchall()}

                # admin 默认拥有 formula.history.read（由迁移 0069 授予）
                cur.execute("INSERT INTO user_roles(user_id, role_id) VALUES (%s, %s)", (uid_map["e2e_admin"], role_map["admin"]))
                # 为 plain 与 hist 分别创建独立角色便于单独撤销
                cur.execute("INSERT INTO roles(code, name) VALUES ('e2e_plain_role', '普通测试'), ('e2e_hist_role', '历史测试') RETURNING id, code")
                for rid, rcode in cur.fetchall():
                    role_map[rcode] = rid
                for perm in ("formula.read", "formula.cost.calculate"):
                    cur.execute("INSERT INTO role_permissions(role_id, permission_id) VALUES (%s, %s)", (role_map["e2e_plain_role"], perm_map[perm]))
                    cur.execute("INSERT INTO role_permissions(role_id, permission_id) VALUES (%s, %s)", (role_map["e2e_hist_role"], perm_map[perm]))
                cur.execute("INSERT INTO role_permissions(role_id, permission_id) VALUES (%s, %s)", (role_map["e2e_hist_role"], perm_map["formula.history.read"]))
                cur.execute("INSERT INTO user_roles(user_id, role_id) VALUES (%s, %s)", (uid_map["e2e_plain"], role_map["e2e_plain_role"]))
                cur.execute("INSERT INTO user_roles(user_id, role_id) VALUES (%s, %s)", (uid_map["e2e_hist"], role_map["e2e_hist_role"]))
            conn.commit()

        self._use_backend(excel_path_v2)
        from app.core import _encode_token
        from app.main import app

        client = TestClient(app)
        admin_tok = _encode_token({"uid": uid_map["e2e_admin"], "sub": "e2e_admin", "roles": ["admin"], "permissions": [], "exp": int(time.time()) + 3600})
        plain_tok = _encode_token({"uid": uid_map["e2e_plain"], "sub": "e2e_plain", "roles": ["e2e_plain_role"], "permissions": ["formula.read", "formula.cost.calculate"], "exp": int(time.time()) + 3600})
        # 注意：hist_tok payload 里带有 formula.history.read，稍后撤销 DB 权限后不换 token 直接测即时拒绝！
        hist_tok = _encode_token({"uid": uid_map["e2e_hist"], "sub": "e2e_hist", "roles": ["e2e_hist_role"], "permissions": ["formula.read", "formula.cost.calculate", "formula.history.read"], "exp": int(time.time()) + 3600})

        # 1) capabilities 准确性
        self.assertTrue(client.get("/v1/recipes/capabilities", headers={"Authorization": f"Bearer {admin_tok}"}).json()["can_read_history"])
        self.assertFalse(client.get("/v1/recipes/capabilities", headers={"Authorization": f"Bearer {plain_tok}"}).json()["can_read_history"])
        self.assertTrue(client.get("/v1/recipes/capabilities", headers={"Authorization": f"Bearer {hist_tok}"}).json()["can_read_history"])

        # 2) plain 用户即使把客户端字段剥掉去导 missing-only 版本，也被 DB 防绕过挡成 403
        stripped_compare = {
            "query": "SYN-E2E-DEL",
            "filter_label": "全部",
            "versions": [{"label": "SYN-E2E-DEL｜2026-V0", "code": "SYN-E2E-DEL", "version": "2026-V0", "is_base": True, "is_target": True}],
            "rows": [{"status": "same", "item_code": "RM-OLD", "item_name": "旧助剂", "spec": "", "unit": "kg", "cells": [{"ratio": 0.6, "qty": 60}]}],
        }
        self.assertEqual(403, client.post("/v1/recipes/compare/export", headers={"Authorization": f"Bearer {plain_tok}"}, json=stripped_compare).status_code)

        # 3) 历史授权用户查询历史（含同版本 R1/R2 及 missing），同时检查旧四项兼容
        cur_only = client.post("/v1/recipes/query", headers={"Authorization": f"Bearer {hist_tok}"}, json={"query": "SYN-E2E", "default_bom": "1"})
        self.assertEqual(200, cur_only.status_code)
        self.assertEqual(1, cur_only.json()["recipe_count"])

        hist_res = client.post("/v1/recipes/query", headers={"Authorization": f"Bearer {hist_tok}"}, json={"query": "SYN-E2E", "default_bom": "history", "include_history": True})
        self.assertEqual(200, hist_res.status_code)
        hist_data = hist_res.json()
        # SYN-E2E-DEL (1 missing) + SYN-E2E (R1 superseded + R2 current) = 3 本独立修订
        self.assertEqual(3, hist_data["recipe_count"])
        frozen_ids = hist_data["history_ids"]
        self.assertEqual(3, len(frozen_ids))
        file_id = hist_data["file_id"]
        # 先下载 human 版使其落盘缓存
        dl_human = client.get(f"/v1/recipes/download/{file_id}?sheet=human", headers={"Authorization": f"Bearer {hist_tok}"})
        self.assertEqual(200, dl_human.status_code)

        # 4) 查后新同步发生：SYN-E2E 内容再变为 R3 (RM-V3 = 55)！
        self._use_worker()
        from tplus_datahub.jobs.sync_state import upsert_and_snapshot_full_bom as worker_upsert
        from tplus_datahub.modules.bom.export_bom import export_bom as worker_export
        from config.settings import load_settings as worker_settings

        bom_r3 = _bom_payload("SYN-E2E", "合成端到端料", "2026-V1", 55, child_code="RM-V3", child_name="最新三代料", bom_id=401)
        s3 = worker_upsert([bom_r3], mode="scheduled_full", complete_full=True)
        excel_path_v3 = worker_export(s3.full_rows, settings=worker_settings(), timestamp="20261129_130000")

        self._use_backend(excel_path_v3)
        from app.main import app as app_after_sync
        client_after = TestClient(app_after_sync)

        # 查后新同步后：延迟生成全量 xlsx 与冻结 history_ids 的 cost 依然锁定原选中修订，不出现 RM-V3！
        dl_full = client_after.get(f"/v1/recipes/download/{file_id}", headers={"Authorization": f"Bearer {hist_tok}"})
        self.assertEqual(200, dl_full.status_code)
        wb = load_workbook(BytesIO(dl_full.content), data_only=True)
        detail_codes = {row[2] for row in wb["父件子件明细_提取"].iter_rows(min_row=2, values_only=True) if row[2]}
        self.assertNotIn("RM-V3", detail_codes)
        self.assertIn("RM-OLD", detail_codes)
        self.assertIn("RM-NEW", detail_codes)

        cost_res = client_after.post(
            "/v1/recipes/cost",
            headers={"Authorization": f"Bearer {hist_tok}"},
            json={"query": "SYN-E2E", "default_bom": "all", "include_history": True, "history_ids": frozen_ids},
        )
        self.assertEqual(200, cost_res.status_code)
        cost_codes = {line["child_code"] for r in cost_res.json()["recipes"] for line in r["lines"]}
        self.assertNotIn("RM-V3", cost_codes)

        # 5) 撤销 e2e_hist 的 formula.history.read 权限（旧 token 未过期）→ 全部历史入口与已缓存 file_id 立即 403！
        with psycopg.connect(TEST_DB_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM role_permissions
                    WHERE role_id = %s AND permission_id = %s
                    """,
                    (role_map["e2e_hist_role"], perm_map["formula.history.read"]),
                )
            conn.commit()

        self.assertFalse(client_after.get("/v1/recipes/capabilities", headers={"Authorization": f"Bearer {hist_tok}"}).json()["can_read_history"])
        self.assertEqual(403, client_after.post("/v1/recipes/query", headers={"Authorization": f"Bearer {hist_tok}"}, json={"query": "SYN-E2E", "include_history": True}).status_code)
        self.assertEqual(403, client_after.get(f"/v1/recipes/download/{file_id}", headers={"Authorization": f"Bearer {hist_tok}"}).status_code)
        self.assertEqual(403, client_after.get(f"/v1/recipes/download/{file_id}?sheet=human", headers={"Authorization": f"Bearer {hist_tok}"}).status_code)
        self.assertEqual(403, client_after.post("/v1/recipes/cost", headers={"Authorization": f"Bearer {hist_tok}"}, json={"query": "SYN-E2E", "history_ids": frozen_ids}).status_code)
        # 普通非历史查询依然可用
        self.assertEqual(200, client_after.post("/v1/recipes/query", headers={"Authorization": f"Bearer {hist_tok}"}, json={"query": "SYN-E2E", "default_bom": "1"}).status_code)


if __name__ == "__main__":
    unittest.main()
