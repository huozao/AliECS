from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

try:
    from psycopg.types.json import Jsonb
except Exception:  # pragma: no cover
    Jsonb = lambda value: value  # type: ignore


def attach_legacy_ref(platform_run_id: int, legacy_run_id: int) -> None:
    from tplus_datahub.jobs import sync_job_platform

    sync_job_platform.attach_legacy_ref(platform_run_id, legacy_run_id)


def snapshot_bom_rows(rows: list[Any]) -> dict[str, Any]:
    raw_records = _json_safe(rows)
    normalized = [_normalize_row(row) for row in raw_records]
    normalized.sort(key=lambda row: row["record_key"])
    items = _extract_bom_items(raw_records)
    items.sort(key=lambda item: item["record_key"])
    snapshot_hash = _stable_hash(normalized)
    return {
        "row_count": len(rows),
        "snapshot_hash": snapshot_hash,
        "records": normalized,
        "raw_records": raw_records,
        "items": items,
    }


def build_snapshot_diff(previous: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any] | None:
    if previous is None or previous.get("snapshot_hash") == current.get("snapshot_hash"):
        return None
    previous_count = int(previous.get("row_count") or 0)
    current_count = int(current.get("row_count") or 0)
    classification = classify_bom_changes(previous.get("items") or [], current.get("items") or [])
    needs_review = bool(classification["needs_review"])
    return {
        "status": "needs_review" if needs_review else "informational",
        "severity": "warning" if needs_review else "info",
        "summary": f"BOM full snapshot changed: rows {previous_count} -> {current_count}",
        "diff_json": {
            "previous_snapshot_id": previous.get("id"),
            "current_snapshot_id": current.get("id"),
            "previous_hash": previous.get("snapshot_hash"),
            "current_hash": current.get("snapshot_hash"),
            "previous_row_count": previous_count,
            "current_row_count": current_count,
            "row_count_delta": current_count - previous_count,
            "classification": {k: classification[k] for k in (
                "qty_changed", "material_changed", "bom_deleted", "bom_added",
                "status_changed", "cosmetic_changed", "needs_review")},
            "added": classification.get("added", []),
            "removed": classification.get("removed", []),
            "changed": classification.get("changed", []),
            "added_count": classification.get("added_count", 0),
            "removed_count": classification.get("removed_count", 0),
            "changed_count": classification.get("changed_count", 0),
        },
    }


@dataclass
class FullBomSnapshotResult:
    full_rows: list[Any]
    full_snapshot_id: int | None = None
    diff_summary: dict[str, Any] | None = None
    aborted_empty: bool = False


def upsert_and_snapshot_full_bom(
    fetched_rows: list[Any],
    *,
    mode: str,
    source_json: dict[str, Any] | None = None,
    complete_full: bool | None = None,
) -> FullBomSnapshotResult:
    """upsert 抓到的行 → 从 DB 拼全量 → 写全量快照 → 与上一份全量快照分类 diff →
    有变化即写 reconciliation 明细。返回用于导出的全量行(无 DB 时非增量回退 fetched_rows)。"""
    is_full_mode = mode in _FULL_SYNC_MODES
    allow_prune = bool(is_full_mode if complete_full is None else (is_full_mode and complete_full))

    if psycopg is None:
        if not is_full_mode:
            return FullBomSnapshotResult(full_rows=fetched_rows)
        return FullBomSnapshotResult(full_rows=fetched_rows)
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        return FullBomSnapshotResult(full_rows=fetched_rows)

    with closing(psycopg.connect(database_url, connect_timeout=3)) as conn:
        if is_full_mode and not fetched_rows:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM tplus_bom_records WHERE missing_since IS NULL")
                active_count = int(cur.fetchone()[0] or 0)
            if active_count > 0:
                raise RuntimeError(
                    f"T+ 全量同步返回异常空结果（库内仍有 {active_count} 条有效 BOM），已中止更新并保留上一批有效视图"
                )
            full_rows = assemble_current_full_bom(conn)
            return FullBomSnapshotResult(full_rows=full_rows, aborted_empty=True)

        normalized = [_normalize_row(r) for r in fetched_rows]
        with conn.cursor() as cur:
            changed_ids, seen_ids = _upsert_tplus_bom_records(cur, normalized)
            missing_ids: list[int] = []
            if allow_prune and normalized:
                missing_ids = _mark_missing_records_with_history(cur, mode, normalized)

        full_rows = assemble_current_full_bom(conn)
        snapshot = snapshot_bom_rows(full_rows)
        source = dict(source_json or {})
        source.update(
            {
                "mode": mode,
                "complete_full": allow_prune,
                "snapshot_hash": snapshot["snapshot_hash"],
                "records": snapshot["raw_records"],
                "items": snapshot["items"],
            }
        )
        previous = _latest_full_snapshot(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO integration_sync_snapshots(provider, module, mode, row_count, snapshot_hash, source_json)
                VALUES ('chanjet', 'bom', %s, %s, %s, %s) RETURNING id
                """,
                (mode, snapshot["row_count"], snapshot["snapshot_hash"], Jsonb(source)),
            )
            snapshot["id"] = int(cur.fetchone()[0])
            _attach_snapshot_evidence(
                cur,
                snapshot_id=snapshot["id"],
                changed_history_ids=changed_ids,
                seen_history_ids=seen_ids,
                missing_history_ids=missing_ids,
            )
            diff = build_snapshot_diff(previous, snapshot)
            # 只要内容有变化就落一条明细（needs_review 与否只体现在 status/severity），
            # 否则页面上「本次变化」的详情只有被判需复核的那几次才看得到。
            if diff is not None:
                cur.execute(
                    """
                    INSERT INTO integration_reconciliation_diffs(
                        provider, module, status, severity, summary, diff_json,
                        full_snapshot_id, incremental_snapshot_id)
                    VALUES ('chanjet', 'bom', %s, %s, %s, %s, %s, NULL)
                    """,
                    (diff["status"], diff["severity"], diff["summary"], Jsonb(diff["diff_json"]), snapshot["id"]),
                )
        diff_summary = diff["diff_json"]["classification"] if diff is not None else None
        conn.commit()
        return FullBomSnapshotResult(
            full_rows=full_rows,
            full_snapshot_id=snapshot["id"],
            diff_summary=diff_summary,
        )


def record_tplus_sync_run_if_configured(
    *,
    module: str,
    mode: str,
    status: str,
    row_count: int = 0,
    exit_code: int | None = None,
    detail_json: dict[str, Any] | None = None,
    error_json: dict[str, Any] | None = None,
    platform_run_id: int | None = None,
) -> int | None:
    if psycopg is None:
        return None
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        return None
    try:
        with closing(psycopg.connect(database_url, connect_timeout=3)) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO integration_sync_runs(
                        provider, module, mode, status, finished_at, row_count,
                        exit_code, detail_json, error_json
                    )
                    VALUES ('chanjet', %s, %s, %s, NOW(), %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        module,
                        mode,
                        status,
                        row_count,
                        exit_code,
                        Jsonb(detail_json or {}),
                        Jsonb(error_json or {}),
                    ),
                )
                run_id = int(cur.fetchone()[0])
            conn.commit()
    except Exception:
        return None
    full_snapshot_id = (detail_json or {}).get("full_snapshot_id")
    if full_snapshot_id is not None:
        try:
            attach_sync_run_to_bom_evidence(run_id, int(full_snapshot_id))
        except Exception:  # noqa: BLE001 - legacy run 已提交，证据关联 fail-open
            print("[tplus] bom sync run evidence attach failed")
    if platform_run_id is not None:
        try:
            attach_legacy_ref(platform_run_id, run_id)
        except Exception:  # noqa: BLE001 - legacy run 已提交，平台挂接必须 fail-open
            print("[tplus] sync platform legacy attach failed")
    return run_id


def _latest_full_snapshot(conn: Any) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, row_count, snapshot_hash, source_json
            FROM integration_sync_snapshots
            WHERE provider = 'chanjet'
              AND module = 'bom'
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """
        )
        row = cur.fetchone()
    if not row:
        return None
    source = _json_value(row[3])
    return {
        "id": row[0],
        "row_count": row[1],
        "snapshot_hash": row[2],
        "items": source.get("items") or _extract_bom_items(source.get("records") or []),
    }


def assemble_current_full_bom(conn: Any) -> list[Any]:
    """从 tplus_bom_records 取未失踪记录，按 (Code,Version) 去重(取 last_seen 最新)，返回原始行列表。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT raw_json, last_seen_at
            FROM tplus_bom_records
            WHERE missing_since IS NULL
            ORDER BY last_seen_at ASC NULLS FIRST
            """
        )
        rows = cur.fetchall()
    by_key: dict[tuple[str, str], Any] = {}
    for raw, _seen in rows:
        record = raw if isinstance(raw, Mapping) else {}
        key = (str(record.get("Code") or record.get("code") or ""),
               str(record.get("Version") or record.get("version") or ""))
        by_key[key] = record  # ASC 排序 → 后写覆盖=最新 last_seen 胜出
    return list(by_key.values())


# 全量同步模式：本批应代表 T+ 当前全部 BOM，可据此剪枝失踪记录。增量(只抓单条)不可。
_FULL_SYNC_MODES = {"scheduled_full", "full_bom"}


def _mark_missing_records(cur: Any, mode: str, normalized: list[dict[str, Any]]) -> None:
    """全量同步把"本批未出现的活跃记录"标记 missing_since=NOW()——改名/删除的 BOM 不再
    泄漏到导出(原先 missing_since 从不被设置 → 僵尸记录永久残留)。
    增量模式批次是部分的，空批次(全量异常返回0行)也跳过，二者都不剪枝以防误清空。"""
    if mode not in _FULL_SYNC_MODES or not normalized:
        return
    cur.execute(
        "WITH missing_rec AS ("
        "UPDATE tplus_bom_records SET missing_since = NOW() "
        "WHERE missing_since IS NULL AND record_key <> ALL(%s) "
        "RETURNING history_id, missing_since"
        ") "
        "UPDATE tplus_bom_history h "
        "SET is_active = FALSE, "
        "    lifecycle_status = 'missing', "
        "    missing_since = COALESCE(h.missing_since, m.missing_since), "
        "    archived_at = COALESCE(h.archived_at, m.missing_since) "
        "FROM missing_rec m "
        "WHERE h.id = m.history_id",
        ([record["record_key"] for record in normalized],),
    )


def _mark_missing_records_with_history(cur: Any, mode: str, normalized: list[dict[str, Any]]) -> list[int]:
    """在真实 DB 上执行全量剪枝，并同步清理未关联到现行记录的孤立 is_active 历史，返回被标 missing 的 history_id 列表。"""
    if mode not in _FULL_SYNC_MODES or not normalized:
        return []
    keys = [record["record_key"] for record in normalized]
    cur.execute(
        """
        WITH missing_rec AS (
            UPDATE tplus_bom_records
            SET missing_since = NOW()
            WHERE missing_since IS NULL AND record_key <> ALL(%s)
            RETURNING history_id, missing_since
        ),
        updated_linked AS (
            UPDATE tplus_bom_history h
            SET is_active = FALSE,
                lifecycle_status = 'missing',
                missing_since = COALESCE(h.missing_since, m.missing_since),
                archived_at = COALESCE(h.archived_at, m.missing_since)
            FROM missing_rec m
            WHERE h.id = m.history_id
            RETURNING h.id
        ),
        orphan_active AS (
            UPDATE tplus_bom_history h
            SET is_active = FALSE,
                lifecycle_status = 'missing',
                missing_since = COALESCE(h.missing_since, NOW()),
                archived_at = COALESCE(h.archived_at, NOW())
            WHERE h.is_active = TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM tplus_bom_records r
                  WHERE r.missing_since IS NULL AND r.history_id = h.id
              )
            RETURNING h.id
        )
        SELECT id FROM updated_linked
        UNION
        SELECT id FROM orphan_active
        """,
        (keys,),
    )
    return [int(row[0]) for row in cur.fetchall() if row and row[0] is not None]


def _attach_snapshot_evidence(
    cur: Any,
    *,
    snapshot_id: int,
    changed_history_ids: list[int],
    seen_history_ids: list[int],
    missing_history_ids: list[int],
) -> None:
    if changed_history_ids:
        cur.execute(
            """
            UPDATE tplus_bom_history
            SET source_snapshot_id = COALESCE(source_snapshot_id, %s),
                last_seen_snapshot_id = %s
            WHERE id = ANY(%s)
            """,
            (snapshot_id, snapshot_id, changed_history_ids),
        )
    if seen_history_ids:
        cur.execute(
            """
            UPDATE tplus_bom_history
            SET last_seen_snapshot_id = %s
            WHERE id = ANY(%s)
            """,
            (snapshot_id, seen_history_ids),
        )
    if missing_history_ids:
        cur.execute(
            """
            UPDATE tplus_bom_history
            SET missing_snapshot_id = COALESCE(missing_snapshot_id, %s)
            WHERE id = ANY(%s)
            """,
            (snapshot_id, missing_history_ids),
        )
        cur.execute(
            """
            UPDATE tplus_bom_records
            SET missing_snapshot_id = COALESCE(missing_snapshot_id, %s)
            WHERE history_id = ANY(%s) AND missing_since IS NOT NULL
            """,
            (snapshot_id, missing_history_ids),
        )


def attach_sync_run_to_bom_evidence(
    run_id: int,
    snapshot_id: int | None,
    *,
    conn: Any | None = None,
) -> None:
    """将 integration_sync_runs.id 关联到本次同步产生/观察/标记未见的 BOM 历史与当前记录。"""
    if not snapshot_id or psycopg is None:
        return
    if conn is None:
        database_url = os.getenv("DATABASE_URL", "").strip()
        if not database_url:
            return
        with closing(psycopg.connect(database_url, connect_timeout=3)) as owned_conn:
            attach_sync_run_to_bom_evidence(run_id, snapshot_id, conn=owned_conn)
            owned_conn.commit()
        return

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE tplus_bom_history
            SET source_sync_run_id = COALESCE(source_sync_run_id, %s)
            WHERE source_snapshot_id = %s
            """,
            (run_id, snapshot_id),
        )
        cur.execute(
            """
            UPDATE tplus_bom_history
            SET last_seen_sync_run_id = %s
            WHERE last_seen_snapshot_id = %s
            """,
            (run_id, snapshot_id),
        )
        cur.execute(
            """
            UPDATE tplus_bom_history
            SET missing_sync_run_id = COALESCE(missing_sync_run_id, %s)
            WHERE missing_snapshot_id = %s
            """,
            (run_id, snapshot_id),
        )
        cur.execute(
            """
            UPDATE tplus_bom_records r
            SET last_sync_run_id = %s
            FROM tplus_bom_history h
            WHERE r.history_id = h.id
              AND h.last_seen_snapshot_id = %s
            """,
            (run_id, snapshot_id),
        )
        cur.execute(
            """
            UPDATE tplus_bom_records
            SET missing_sync_run_id = COALESCE(missing_sync_run_id, %s)
            WHERE missing_snapshot_id = %s
            """,
            (run_id, snapshot_id),
        )


def calculate_bom_business_hash(raw: Any) -> str:
    """计算配方核心业务特征指纹（排除成品率、损耗率、制单/审核时间等系统元数据）。"""
    if not isinstance(raw, Mapping):
        return _stable_hash(raw)

    code = str(raw.get("Code") or raw.get("code") or "").strip()
    version = str(raw.get("Version") or raw.get("version") or "").strip()
    try:
        produce_qty = str(Decimal(str(raw.get("ProduceQuantity") or 100)).normalize())
    except Exception:
        produce_qty = "100"

    children_raw = raw.get("BOMChildDTOs") or raw.get("BOMChilds") or []
    normalized_children = []
    if isinstance(children_raw, list):
        for ch in children_raw:
            if not isinstance(ch, Mapping):
                continue
            inv = ch.get("Inventory") or {}
            c_code = str(ch.get("Code") or inv.get("Code") or "").strip()
            u = ch.get("Unit") or {}
            u_name = str(ch.get("UnitName") or (u.get("Name") if isinstance(u, Mapping) else u) or "kg").strip()
            req_qty = ch.get("RequiredQuantity") if ch.get("RequiredQuantity") is not None else ch.get("Quantity")
            try:
                qty_str = str(Decimal(str(req_qty if req_qty is not None else 0)).normalize())
            except Exception:
                qty_str = str(req_qty)
            normalized_children.append({
                "code": c_code,
                "qty": qty_str,
                "unit": u_name,
            })
    normalized_children.sort(key=lambda x: x["code"])

    payload = {
        "code": code,
        "version": version,
        "produce_quantity": produce_qty,
        "children": normalized_children,
    }
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def compute_bom_diff(old_raw: Any, new_raw: Any) -> tuple[list[dict[str, Any]], str, str]:
    """比对新老配方的子件差异，返回 (diff_items, change_type, notes)。"""
    old_raw = old_raw if isinstance(old_raw, Mapping) else {}
    new_raw = new_raw if isinstance(new_raw, Mapping) else {}

    def extract_child_map(raw: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        result = {}
        children = raw.get("BOMChildDTOs") or raw.get("BOMChilds") or []
        if isinstance(children, list):
            for ch in children:
                if not isinstance(ch, Mapping):
                    continue
                inv = ch.get("Inventory") or {}
                c_code = str(ch.get("Code") or inv.get("Code") or "").strip()
                c_name = str(ch.get("Name") or inv.get("Name") or "").strip()
                u = ch.get("Unit") or {}
                u_name = str(ch.get("UnitName") or (u.get("Name") if isinstance(u, Mapping) else u) or "kg").strip()
                req_qty = ch.get("RequiredQuantity") if ch.get("RequiredQuantity") is not None else ch.get("Quantity")
                try:
                    q_dec = Decimal(str(req_qty if req_qty is not None else 0)).normalize()
                except Exception:
                    q_dec = Decimal(0)
                result[c_code] = {"code": c_code, "name": c_name, "unit": u_name, "qty": q_dec}
        return result

    old_map = extract_child_map(old_raw)
    new_map = extract_child_map(new_raw)

    diff_items = []
    all_codes = sorted(set(old_map.keys()) | set(new_map.keys()))

    has_added = False
    has_removed = False
    has_qty_change = False
    only_precision_tweak = True

    for c_code in all_codes:
        in_old = c_code in old_map
        in_new = c_code in new_map
        if not in_old and in_new:
            has_added = True
            only_precision_tweak = False
            item_new = new_map[c_code]
            diff_items.append({
                "child_code": c_code,
                "child_name": item_new["name"],
                "unit": item_new["unit"],
                "action": "ADDED",
                "old_qty": None,
                "new_qty": str(item_new["qty"]),
                "diff": str(item_new["qty"]),
            })
        elif in_old and not in_new:
            has_removed = True
            only_precision_tweak = False
            item_old = old_map[c_code]
            diff_items.append({
                "child_code": c_code,
                "child_name": item_old["name"],
                "unit": item_old["unit"],
                "action": "REMOVED",
                "old_qty": str(item_old["qty"]),
                "new_qty": None,
                "diff": str(-item_old["qty"]),
            })
        else:
            item_old = old_map[c_code]
            item_new = new_map[c_code]
            if item_old["qty"] == item_new["qty"] and item_old["unit"] == item_new["unit"]:
                continue
            delta = item_new["qty"] - item_old["qty"]
            if delta == 0 and item_old["unit"] == item_new["unit"]:
                continue
            has_qty_change = True
            is_precision = abs(delta) < Decimal("0.05")
            if not is_precision:
                only_precision_tweak = False
            diff_items.append({
                "child_code": c_code,
                "child_name": item_new["name"] or item_old["name"],
                "unit": item_new["unit"],
                "action": "MODIFIED",
                "old_qty": str(item_old["qty"]),
                "new_qty": str(item_new["qty"]),
                "diff": str(delta),
            })

    if not diff_items:
        return [], "NONE", "无实质差异"

    if has_added or has_removed:
        change_type = "CHILD_COMPOSITION_CHANGED"
        notes = "检测到配方子件组成变更（新增或删减子件）"
    elif has_qty_change:
        if only_precision_tweak:
            change_type = "PRECISION_UPDATE"
            notes = "检测到配方子件高精度小数更新"
        else:
            change_type = "QUANTITY_MODIFIED"
            notes = "检测到配方子件需用数量调整"
    else:
        change_type = "METADATA_CHANGED"
        notes = "检测到基础生产数量或单位调整"

    return diff_items, change_type, notes


def _bool_flag(raw: Mapping[str, Any], *keys: str) -> bool:
    for key in keys:
        if key in raw:
            val = raw.get(key)
            if isinstance(val, bool):
                return val
            return str(val or "").strip().lower() in {"1", "true", "是", "yes"}
    return False


def _bom_lifecycle_status(raw: Mapping[str, Any]) -> str:
    return "disabled" if _bool_flag(raw, "Disabled", "disabled") else "current"


def _bom_status_changed(old_raw: Any, new_raw: Any) -> tuple[bool, str]:
    old_map = old_raw if isinstance(old_raw, Mapping) else {}
    new_map = new_raw if isinstance(new_raw, Mapping) else {}
    old_disabled = _bool_flag(old_map, "Disabled", "disabled")
    new_disabled = _bool_flag(new_map, "Disabled", "disabled")
    old_default = _bool_flag(old_map, "IsDefaultBom", "is_default_bom")
    new_default = _bool_flag(new_map, "IsDefaultBom", "is_default_bom")
    parts: list[str] = []
    if old_disabled != new_disabled:
        parts.append(f"停用状态：{'停用' if old_disabled else '启用'} → {'停用' if new_disabled else '启用'}")
    if old_default != new_default:
        parts.append(f"默认BOM：{'是' if old_default else '否'} → {'是' if new_default else '否'}")
    return bool(parts), "；".join(parts)


def _bom_key_parts(raw: Mapping[str, Any]) -> tuple[str, str, str, int | None]:
    code = str(raw.get("Code") or raw.get("code") or "").strip()
    name = str(raw.get("Name") or raw.get("name") or "").strip()
    version = str(raw.get("Version") or raw.get("version") or "").strip()
    tplus_id = raw.get("ID") if raw.get("ID") is not None else raw.get("id")
    parsed_id: int | None = None
    if tplus_id is not None:
        try:
            parsed_id = int(tplus_id)
        except Exception:
            parsed_id = None
    return code, name, version, parsed_id


def _upsert_tplus_bom_records(cur: Any, records: list[dict[str, Any]]) -> tuple[list[int], list[int]]:
    """按 (Code, Version) 事务级串行锁维护不可变历史修订与当前生效视图，返回 (changed_ids, seen_ids)。"""
    changed_ids: list[int] = []
    seen_ids: list[int] = []

    def _sort_key(record: dict[str, Any]) -> tuple[str, str, str]:
        raw = record["raw"] if isinstance(record["raw"], Mapping) else {}
        code, _name, version, _id = _bom_key_parts(raw)
        return (code, version, record["record_key"])

    for record in sorted(records, key=_sort_key):
        raw = record["raw"] if isinstance(record["raw"], Mapping) else {}
        rec_key = record["record_key"]
        rec_hash = record["record_hash"]
        code, name, version, tplus_id = _bom_key_parts(raw)
        new_b_hash = calculate_bom_business_hash(raw)
        target_status = _bom_lifecycle_status(raw)

        # 事务级咨询锁保证同 (bom_code, bom_version) 的并发同步严格串行，防止重复 revision 或多条 is_active
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"tplus_bom:{code}\x1f{version}",))

        cur.execute(
            """
            SELECT id, revision, business_hash, raw_json, is_active, lifecycle_status, missing_since
            FROM tplus_bom_history
            WHERE bom_code = %s AND bom_version = %s
            ORDER BY is_active DESC, revision DESC, id DESC
            LIMIT 1
            """,
            (code, version),
        )
        latest_hist = cur.fetchone()

        cur.execute(
            """
            SELECT COALESCE(MAX(revision), 0)
            FROM tplus_bom_history
            WHERE bom_code = %s AND bom_version = %s
            """,
            (code, version),
        )
        max_rev = int(cur.fetchone()[0] or 0)

        cur.execute(
            """
            SELECT record_key, business_hash, current_revision, history_id, raw_json, missing_since
            FROM tplus_bom_records
            WHERE (record_key = %s)
               OR (
                   COALESCE(NULLIF(BTRIM(raw_json->>'Code'), ''), NULLIF(BTRIM(raw_json->>'code'), ''), '') = %s
                   AND COALESCE(NULLIF(BTRIM(raw_json->>'Version'), ''), NULLIF(BTRIM(raw_json->>'version'), ''), '') = %s
               )
            ORDER BY (record_key = %s) DESC, (missing_since IS NULL) DESC, last_seen_at DESC NULLS LAST
            LIMIT 1
            """,
            (rec_key, code, version, rec_key),
        )
        existing_rec = cur.fetchone()

        if latest_hist is None and existing_rec is None:
            # 分支 1：从未出现过的全新版本，首次建档 rev=1
            cur.execute(
                """
                INSERT INTO tplus_bom_history (
                    bom_code, bom_name, bom_version, tplus_bom_id,
                    revision, business_hash, raw_json, change_type,
                    diff_summary, notes, is_active, lifecycle_status,
                    created_at, discovered_at, last_seen_at, record_key
                ) VALUES (
                    %s, %s, %s, %s,
                    1, %s, %s, 'INITIAL',
                    '[]'::jsonb, '首次同步入库', TRUE, %s,
                    NOW(), NOW(), NOW(), %s
                ) RETURNING id
                """,
                (code, name, version, tplus_id, new_b_hash, Jsonb(raw), target_status, rec_key),
            )
            hist_id = int(cur.fetchone()[0])
            changed_ids.append(hist_id)
            _upsert_bom_record_row(
                cur,
                rec_key=rec_key,
                rec_hash=rec_hash,
                raw=raw,
                b_hash=new_b_hash,
                revision=1,
                hist_id=hist_id,
                code=code,
                version=version,
            )
            continue

        # 准备旧基准（兼容仅存于 0065 前旧表且 history_id 为空的情况）
        if latest_hist is not None:
            old_hist_id = int(latest_hist[0])
            old_b_hash = str(latest_hist[2] or "")
            old_raw = latest_hist[3] if isinstance(latest_hist[3], Mapping) else {}
            hist_is_active = bool(latest_hist[4])
            hist_status = str(latest_hist[5] or "")
            hist_missing_since = latest_hist[6]
        else:
            old_hist_id = None
            old_b_hash = str(existing_rec[1] or "")
            old_raw = existing_rec[4] if isinstance(existing_rec[4], Mapping) else {}
            hist_is_active = existing_rec[5] is None
            hist_status = "missing" if existing_rec[5] is not None else _bom_lifecycle_status(old_raw)
            hist_missing_since = existing_rec[5]

        rec_is_missing = existing_rec is not None and existing_rec[5] is not None and not hist_is_active
        effective_old_hash = old_b_hash if old_b_hash else calculate_bom_business_hash(old_raw)
        content_changed = effective_old_hash != new_b_hash
        status_changed, status_note = _bom_status_changed(old_raw, raw)

        # 检查是否属于「曾经源端未见，如今重新出现」
        was_missing = (hist_status == "missing") or (hist_missing_since is not None and not hist_is_active) or rec_is_missing

        if hist_is_active and not was_missing and not content_changed and not status_changed and old_hist_id is not None:
            # 分支 2：完全无实质变动，幂等心跳刷新（若回填旧行曾留空 business_hash 则顺手补全）
            cur.execute(
                """
                UPDATE tplus_bom_history
                SET last_seen_at = NOW(),
                    business_hash = CASE WHEN COALESCE(business_hash, '') = '' THEN %s ELSE business_hash END,
                    record_key = %s
                WHERE id = %s
                """,
                (new_b_hash, rec_key, old_hist_id),
            )
            seen_ids.append(old_hist_id)
            _upsert_bom_record_row(
                cur,
                rec_key=rec_key,
                rec_hash=rec_hash,
                raw=raw,
                b_hash=new_b_hash,
                revision=int(latest_hist[1] or 1),
                hist_id=old_hist_id,
                code=code,
                version=version,
            )
            continue

        # 分支 3：发生实质变更、状态变更、或缺失后重新出现 → 只读保留旧历史，追加新修订
        diff_items, diff_change_type, diff_notes = compute_bom_diff(old_raw, raw)
        if was_missing:
            change_type = "REAPPEARED"
            if content_changed and diff_items:
                notes = f"源端未见后以变更内容重新出现（{diff_notes}）"
            elif status_changed and status_note:
                notes = f"源端未见后重新出现（{status_note}）"
            else:
                notes = "源端未见后以原内容重新出现"
        elif content_changed and diff_items:
            change_type = diff_change_type
            notes = f"{diff_notes}（{status_note}）" if status_changed and status_note else diff_notes
        elif status_changed:
            change_type = "STATUS_CHANGED"
            notes = f"状态变更：{status_note}"
        else:
            # 例如 0065 前 old_b_hash 失配但实际内容无差异且状态未变：不产生无意义修订
            if old_hist_id is not None and hist_is_active:
                cur.execute(
                    """
                    UPDATE tplus_bom_history
                    SET last_seen_at = NOW(),
                        business_hash = %s,
                        record_key = %s
                    WHERE id = %s
                    """,
                    (new_b_hash, rec_key, old_hist_id),
                )
                seen_ids.append(old_hist_id)
                _upsert_bom_record_row(
                    cur,
                    rec_key=rec_key,
                    rec_hash=rec_hash,
                    raw=raw,
                    b_hash=new_b_hash,
                    revision=int(latest_hist[1] or 1),
                    hist_id=old_hist_id,
                    code=code,
                    version=version,
                )
                continue
            change_type = diff_change_type
            notes = diff_notes

        next_rev = max_rev + 1

        # 如果前驱并非「源端未见」（它是现行/停用版本被新修订取代），将旧历史标记为已被替换
        if old_hist_id is not None and not was_missing:
            cur.execute(
                """
                UPDATE tplus_bom_history
                SET is_active = FALSE,
                    lifecycle_status = 'superseded',
                    archived_at = COALESCE(archived_at, NOW())
                WHERE id = %s
                """,
                (old_hist_id,),
            )

        # 插入不可变新修订；若因为某些孤立历史导致仍有同 code+version 的 is_active=TRUE，先统一收敛
        cur.execute(
            """
            UPDATE tplus_bom_history
            SET is_active = FALSE,
                lifecycle_status = CASE WHEN lifecycle_status = 'missing' THEN 'missing' ELSE 'superseded' END,
                archived_at = COALESCE(archived_at, NOW())
            WHERE bom_code = %s AND bom_version = %s AND is_active = TRUE
            """,
            (code, version),
        )

        cur.execute(
            """
            INSERT INTO tplus_bom_history (
                bom_code, bom_name, bom_version, tplus_bom_id,
                revision, business_hash, raw_json, change_type,
                diff_summary, notes, is_active, lifecycle_status,
                previous_history_id, created_at, discovered_at, last_seen_at, record_key
            ) VALUES (
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, TRUE, %s,
                %s, NOW(), NOW(), NOW(), %s
            ) RETURNING id
            """,
            (
                code,
                name,
                version,
                tplus_id,
                next_rev,
                new_b_hash,
                Jsonb(raw),
                change_type,
                Jsonb(diff_items),
                notes,
                target_status,
                old_hist_id,
                rec_key,
            ),
        )
        new_hist_id = int(cur.fetchone()[0])
        changed_ids.append(new_hist_id)

        if old_hist_id is not None and not was_missing:
            cur.execute(
                "UPDATE tplus_bom_history SET superseded_by_id = %s WHERE id = %s AND superseded_by_id IS NULL",
                (new_hist_id, old_hist_id),
            )

        _upsert_bom_record_row(
            cur,
            rec_key=rec_key,
            rec_hash=rec_hash,
            raw=raw,
            b_hash=new_b_hash,
            revision=next_rev,
            hist_id=new_hist_id,
            code=code,
            version=version,
        )

    return changed_ids, seen_ids


def _upsert_bom_record_row(
    cur: Any,
    *,
    rec_key: str,
    rec_hash: str,
    raw: Mapping[str, Any],
    b_hash: str,
    revision: int,
    hist_id: int,
    code: str,
    version: str,
) -> None:
    """原子更新或插入 tplus_bom_records，确保同 (Code, Version) 只有当前 record_key 保持 missing_since IS NULL。"""
    cur.execute(
        """
        UPDATE tplus_bom_records
        SET missing_since = COALESCE(missing_since, NOW())
        WHERE missing_since IS NULL
          AND record_key <> %s
          AND COALESCE(NULLIF(BTRIM(raw_json->>'Code'), ''), NULLIF(BTRIM(raw_json->>'code'), ''), '') = %s
          AND COALESCE(NULLIF(BTRIM(raw_json->>'Version'), ''), NULLIF(BTRIM(raw_json->>'version'), ''), '') = %s
        """,
        (rec_key, code, version),
    )
    cur.execute(
        """
        INSERT INTO tplus_bom_records (
            record_key, record_hash, raw_json, last_seen_at, missing_since,
            business_hash, current_revision, history_id, missing_snapshot_id, missing_sync_run_id
        ) VALUES (
            %s, %s, %s, NOW(), NULL,
            %s, %s, %s, NULL, NULL
        )
        ON CONFLICT (record_key) DO UPDATE
        SET record_hash = EXCLUDED.record_hash,
            raw_json = EXCLUDED.raw_json,
            last_seen_at = NOW(),
            missing_since = NULL,
            business_hash = EXCLUDED.business_hash,
            current_revision = EXCLUDED.current_revision,
            history_id = EXCLUDED.history_id,
            missing_snapshot_id = NULL,
            missing_sync_run_id = NULL
        """,
        (rec_key, rec_hash, Jsonb(raw), b_hash, revision, hist_id),
    )


def backfill_bom_history(conn: Any | None = None) -> dict[str, int]:
    """显式幂等回填：补全尚未建历史或缺失 business_hash 的存量记录，保留既有历史行与主键 ID。"""
    if conn is None:
        if psycopg is None:
            return {"inserted": 0, "hashed": 0, "linked": 0}
        database_url = os.getenv("DATABASE_URL", "").strip()
        if not database_url:
            return {"inserted": 0, "hashed": 0, "linked": 0}
        with closing(psycopg.connect(database_url, connect_timeout=3)) as owned_conn:
            stats = backfill_bom_history(owned_conn)
            owned_conn.commit()
            return stats

    inserted = 0
    hashed = 0
    linked = 0
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.record_key, r.business_hash, r.raw_json, r.last_sync_run_id, r.last_seen_at, r.missing_since, r.history_id
            FROM tplus_bom_records r
            LEFT JOIN tplus_bom_history h ON h.id = r.history_id
            WHERE r.history_id IS NULL OR h.id IS NULL
            ORDER BY (r.missing_since IS NULL) DESC, r.last_seen_at DESC NULLS LAST, r.record_key ASC
            """
        )
        for rec_key, rec_b_hash, raw, last_run_id, last_seen_at, missing_since, _ in cur.fetchall():
            raw_map = raw if isinstance(raw, Mapping) else {}
            code, name, version, tplus_id = _bom_key_parts(raw_map)
            b_hash = str(rec_b_hash or "").strip() or calculate_bom_business_hash(raw_map)
            cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"tplus_bom:{code}\x1f{version}",))
            cur.execute(
                """
                SELECT id, revision FROM tplus_bom_history
                WHERE bom_code = %s AND bom_version = %s
                ORDER BY is_active DESC, revision DESC, id DESC
                LIMIT 1
                """,
                (code, version),
            )
            existing = cur.fetchone()
            if existing is None:
                is_active = missing_since is None
                status = "missing" if missing_since is not None else _bom_lifecycle_status(raw_map)
                cur.execute(
                    """
                    INSERT INTO tplus_bom_history (
                        bom_code, bom_name, bom_version, tplus_bom_id,
                        revision, business_hash, raw_json, change_type,
                        diff_summary, notes, is_active, lifecycle_status,
                        created_at, archived_at, discovered_at, last_seen_at,
                        missing_since, last_seen_sync_run_id, record_key
                    ) VALUES (
                        %s, %s, %s, %s,
                        1, %s, %s, 'INITIAL',
                        '[]'::jsonb, '系统升级无损回填基线', %s, %s,
                        COALESCE(%s, NOW()), %s, NULL, %s,
                        %s, %s, %s
                    ) RETURNING id, revision
                    """,
                    (
                        code, name, version, tplus_id,
                        b_hash, Jsonb(raw_map), is_active, status,
                        last_seen_at, missing_since, last_seen_at,
                        missing_since, last_run_id, rec_key,
                    ),
                )
                hist_id, hist_rev = cur.fetchone()
                inserted += 1
            else:
                hist_id, hist_rev = int(existing[0]), int(existing[1])
            cur.execute(
                """
                UPDATE tplus_bom_records
                SET history_id = %s, current_revision = %s,
                    business_hash = CASE WHEN COALESCE(business_hash, '') = '' THEN %s ELSE business_hash END
                WHERE record_key = %s
                """,
                (hist_id, hist_rev, b_hash, rec_key),
            )
            linked += 1

        cur.execute("SELECT id, raw_json FROM tplus_bom_history WHERE COALESCE(business_hash, '') = ''")
        for hist_id, raw in cur.fetchall():
            b_hash = calculate_bom_business_hash(raw)
            cur.execute("UPDATE tplus_bom_history SET business_hash = %s WHERE id = %s", (b_hash, hist_id))
            cur.execute(
                "UPDATE tplus_bom_records SET business_hash = %s WHERE history_id = %s AND COALESCE(business_hash, '') = ''",
                (b_hash, hist_id),
            )
            hashed += 1

    return {"inserted": inserted, "hashed": hashed, "linked": linked}


def _normalize_row(row: Any) -> dict[str, Any]:
    record_key = _record_key(row)
    return {"record_key": record_key, "record_hash": _stable_hash(row), "raw": row}


def _record_key(row: Any) -> str:
    if isinstance(row, dict):
        parts = [
            row.get("ID") or row.get("id"),
            row.get("Code") or row.get("code"),
            row.get("Version") or row.get("version"),
            row.get("Disabled") or row.get("disabled"),
        ]
        if any(part not in (None, "") for part in parts):
            return "|".join("" if part is None else str(part) for part in parts)
    return _stable_hash(row)


def _stable_hash(value: Any) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _extract_bom_items(rows: list[Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for parent_index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            value = _json_safe(row)
            items.append(
                {
                    "record_key": f"raw|{parent_index}",
                    "record_hash": _stable_hash(value),
                    "parent_code": "",
                    "parent_name": "",
                    "version": "",
                    "disabled": "",
                    "child_code": "",
                    "child_name": "",
                    "unit": "",
                    "quantity": None,
                    "raw": value,
                }
            )
            continue

        children = row.get("BOMChilds")
        if not isinstance(children, list) or not children:
            item = _bom_item_from_parent_child(row, None, parent_index, 0)
            items.append(item)
            continue

        for child_index, child in enumerate(children):
            item = _bom_item_from_parent_child(row, child if isinstance(child, Mapping) else None, parent_index, child_index)
            items.append(item)
    return items


def _bom_item_from_parent_child(
    parent: Mapping[str, Any],
    child: Mapping[str, Any] | None,
    parent_index: int,
    child_index: int,
) -> dict[str, Any]:
    child_row = child or {}
    key = {
        "parent_code": _text(parent.get("Code")),
        "version": _text(parent.get("Version")),
        "disabled": _text(parent.get("Disabled")),
        "child_code": _text(child_row.get("Code")),
        "child_id": _text(child_row.get("ID") or child_row.get("Id") or child_index),
    }
    comparable = {
        "parent_code": key["parent_code"],
        "parent_name": _text(parent.get("Name")),
        "version": key["version"],
        "disabled": key["disabled"],
        "default_bom": _text(parent.get("IsDefaultBom")),
        "child_code": key["child_code"],
        "child_name": _text(child_row.get("Name")),
        "unit": _text(_nested_value(child_row, "Unit", "Name")),
        "quantity": child_row.get("RequiredQuantity"),
        "memo": _text(child_row.get("Memo")),
        "waste_rate": child_row.get("WasteRate"),
    }
    if not key["parent_code"] and not key["version"] and not key["child_code"]:
        record_key = f"raw|{parent_index}|{child_index}"
    else:
        record_key = "|".join(str(key[name]) for name in ["parent_code", "version", "child_code", "child_id"])
    return {
        "record_key": record_key,
        "record_hash": _stable_hash(comparable),
        **comparable,
    }


_STATUS_FIELDS = {"disabled", "default_bom"}


def _parent_key(item: Mapping[str, Any]) -> tuple[str, str]:
    return (str(item.get("parent_code") or ""), str(item.get("version") or ""))


def classify_bom_changes(previous_items: list[Any], current_items: list[Any]) -> dict[str, Any]:
    """把 item 级 diff 归类。needs_review 仅当: 改数值 / 增删替换原料 / 删整条 BOM。"""
    item_diff = _diff_snapshot_items(previous_items, current_items)
    prev_parents = {_parent_key(i) for i in previous_items}
    cur_parents = {_parent_key(i) for i in current_items}
    deleted_parents = prev_parents - cur_parents
    added_parents = cur_parents - prev_parents

    material_changed = 0
    for item in (item_diff.get("added") or []) + (item_diff.get("removed") or []):
        pk = _parent_key(item)
        if pk not in added_parents and pk not in deleted_parents:
            material_changed += 1

    qty_changed = 0
    status_changed = 0
    cosmetic_changed = 0
    for change in item_diff.get("changed") or []:
        fields = set(change.get("changed_fields") or [])
        if "quantity" in fields or "child_code" in fields:
            qty_changed += 1
        elif fields and fields <= _STATUS_FIELDS:
            status_changed += 1
        elif fields:
            cosmetic_changed += 1

    needs_review = qty_changed > 0 or material_changed > 0 or len(deleted_parents) > 0
    return {
        "qty_changed": qty_changed,
        "material_changed": material_changed,
        "bom_deleted": len(deleted_parents),
        "bom_added": len(added_parents),
        "status_changed": status_changed,
        "cosmetic_changed": cosmetic_changed,
        "needs_review": needs_review,
        **item_diff,
    }


def _diff_snapshot_items(previous_items: list[Any], current_items: list[Any]) -> dict[str, Any]:
    previous = _items_by_key(previous_items)
    current = _items_by_key(current_items)
    added_keys = sorted(set(current) - set(previous))
    removed_keys = sorted(set(previous) - set(current))
    common_keys = sorted(set(previous) & set(current))
    changed: list[dict[str, Any]] = []
    for key in common_keys:
        before = previous[key]
        after = current[key]
        if before.get("record_hash") == after.get("record_hash"):
            continue
        changed_fields = [
            field
            for field in ["parent_name", "version", "disabled", "default_bom", "child_name", "unit", "quantity", "memo", "waste_rate"]
            if before.get(field) != after.get(field)
        ]
        changed.append(
            {
                "key": _item_key(after),
                "changed_fields": changed_fields,
                "before": _strip_item_meta(before),
                "after": _strip_item_meta(after),
            }
        )
    return {
        "added_count": len(added_keys),
        "removed_count": len(removed_keys),
        "changed_count": len(changed),
        "added": [_strip_item_meta(current[key]) for key in added_keys[:200]],
        "removed": [_strip_item_meta(previous[key]) for key in removed_keys[:200]],
        "changed": changed[:200],
    }


def _items_by_key(items: list[Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, Mapping):
            continue
        key = _text(item.get("record_key"))
        if key:
            result[key] = dict(item)
    return result


def _strip_item_meta(item: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in item.items() if key not in {"record_key", "record_hash", "raw"}}


def _item_key(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "parent_code": item.get("parent_code") or "",
        "version": item.get("version") or "",
        "disabled": item.get("disabled") or "",
        "child_code": item.get("child_code") or "",
    }


def _nested_value(row: Mapping[str, Any], key: str, nested_key: str) -> Any:
    value = row.get(key)
    if isinstance(value, Mapping):
        return value.get(nested_key)
    return None


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _json_value(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if hasattr(value, "obj"):
        obj = getattr(value, "obj")
        return obj if isinstance(obj, dict) else {}
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))

def _inventory_record_key(row: Any) -> str:
    """存货档案按 Code 唯一；取不到 Code 时退回内容哈希，保证 upsert 键稳定。"""
    if isinstance(row, dict):
        code = row.get("Code") or row.get("code")
        if code not in (None, ""):
            return str(code)
    return _stable_hash(row)


def upsert_inventory_records(cur: Any, records: list[dict[str, Any]]) -> None:
    for record in records:
        cur.execute(
            """
            INSERT INTO tplus_inventory_records(record_key, record_hash, raw_json, last_seen_at, missing_since)
            VALUES (%s, %s, %s, NOW(), NULL)
            ON CONFLICT(record_key) DO UPDATE
            SET record_hash = EXCLUDED.record_hash,
                raw_json = EXCLUDED.raw_json,
                last_seen_at = NOW(),
                missing_since = NULL
            """,
            (record["record_key"], record["record_hash"], Jsonb(record["raw"])),
        )


def mark_missing_inventory_records(cur: Any, mode: str, records: list[dict[str, Any]]) -> None:
    if mode not in _FULL_SYNC_MODES or not records:
        return
    cur.execute(
        "UPDATE tplus_inventory_records SET missing_since = NOW() "
        "WHERE missing_since IS NULL AND record_key <> ALL(%s)",
        ([record["record_key"] for record in records],),
    )


def persist_inventory_records(fetched_rows: list[Any], *, mode: str) -> None:
    """把 T+ 存货档案落到 tplus_inventory_records，供 doc-sync 核对与页面匹配；
    失败只告警不中断同步主流程（导出照常）。"""
    if psycopg is None:
        return
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        return
    try:
        with closing(psycopg.connect(database_url, connect_timeout=3)) as conn:
            normalized = [
                {"record_key": _inventory_record_key(row), "record_hash": _stable_hash(row), "raw": row}
                for row in fetched_rows
            ]
            with conn.cursor() as cur:
                upsert_inventory_records(cur, normalized)
                mark_missing_inventory_records(cur, mode, normalized)
            conn.commit()
    except Exception as exc:  # noqa: BLE001 - 落库失败不拖垮全量同步
        print(f"[tplus] 存货主数据落库失败（跳过，导出照常）：{exc}")


_VALID_PRICE_TYPES = {"purchase", "sales"}


def _parse_voucher_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    candidate = text[:10].replace("/", "-")
    try:
        return date.fromisoformat(candidate)
    except ValueError:
        return None


def _optional_decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        dec = Decimal(str(value).strip().replace(",", ""))
    except Exception:
        return None
    if dec.is_nan() or dec.is_infinite():
        return None
    return dec


def _normalize_price_rows(price_type: str, rows: list[Any]) -> list[dict[str, Any]]:
    if price_type not in _VALID_PRICE_TYPES:
        raise ValueError(f"unsupported price_type: {price_type}")
    normalized: list[dict[str, Any]] = []
    seen_counts: dict[str, int] = {}
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        item_code = _text(row.get("存货编码") or row.get("inventoryCode") or row.get("item_code"))
        if not item_code:
            continue
        item_name = _text(row.get("存货") or row.get("inventoryName") or row.get("item_name"))
        spec = _text(row.get("规格型号") or row.get("specification"))
        unit_name = _text(row.get("计量单位") or row.get("unit1Name") or row.get("unit_name"))
        voucher_date = _parse_voucher_date(row.get("单据日期") or row.get("voucherdate") or row.get("voucher_date"))
        voucher_code = _text(
            row.get("单据编号")
            or row.get("PurchaseArrivalDTOCode")
            or row.get("saleDeliveryCode")
            or row.get("voucher_code")
        )
        partner_code = _text(row.get("供应商编码") or row.get("partnerCode") or row.get("partner_code"))
        partner_name = _text(row.get("供应商") or row.get("客户") or row.get("partnerName") or row.get("partner_name"))
        tax_price = _optional_decimal(row.get("含税单价") if "含税单价" in row else row.get("origTaxPrice"))
        unit_price = _optional_decimal(row.get("单价") if "单价" in row else row.get("origDiscountPrice"))
        quantity = _optional_decimal(row.get("数量") if "数量" in row else row.get("quantity"))

        base_identity = {
            "price_type": price_type,
            "voucher_code": voucher_code,
            "voucher_date": voucher_date.isoformat() if voucher_date else "",
            "item_code": item_code,
            "partner_code": partner_code,
            "partner_name": partner_name,
            "quantity": str(quantity.normalize()) if quantity is not None else "",
            "tax_price": str(tax_price.normalize()) if tax_price is not None else "",
        }
        base_hash = _stable_hash(base_identity)
        occ = seen_counts.get(base_hash, 0) + 1
        seen_counts[base_hash] = occ
        record_key = f"{base_hash}:{occ}" if voucher_code else _stable_hash({"row": _json_safe(dict(row)), "occ": occ})

        normalized.append(
            {
                "price_type": price_type,
                "record_key": record_key,
                "item_code": item_code,
                "item_name": item_name,
                "specification": spec,
                "unit_name": unit_name,
                "voucher_date": voucher_date,
                "voucher_code": voucher_code,
                "partner_code": partner_code,
                "partner_name": partner_name,
                "tax_price": tax_price,
                "price": unit_price,
                "quantity": quantity,
                "raw_json": _json_safe(dict(row)),
            }
        )
    return normalized


def upsert_price_records(cur: Any, price_type: str, rows: list[Any]) -> dict[str, int]:
    """把采购/销售价格明细增量沉淀到 tplus_price_history，并用有效含税单价(>0)更新 tplus_latest_prices 兜底表。"""
    normalized = _normalize_price_rows(price_type, rows)
    if not normalized:
        return {"history_upserted": 0, "latest_upserted": 0}

    latest_by_item: dict[str, tuple[tuple[date, int], dict[str, Any]]] = {}
    for index, rec in enumerate(normalized):
        cur.execute(
            """
            INSERT INTO tplus_price_history (
                price_type, record_key, item_code, item_name, specification, unit_name,
                voucher_date, voucher_code, partner_code, partner_name,
                tax_price, price, quantity, raw_json, first_seen_at, last_seen_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s, NOW(), NOW()
            )
            ON CONFLICT (price_type, record_key) DO UPDATE
            SET item_name = EXCLUDED.item_name,
                specification = EXCLUDED.specification,
                unit_name = EXCLUDED.unit_name,
                voucher_date = EXCLUDED.voucher_date,
                voucher_code = EXCLUDED.voucher_code,
                partner_code = EXCLUDED.partner_code,
                partner_name = EXCLUDED.partner_name,
                tax_price = EXCLUDED.tax_price,
                price = EXCLUDED.price,
                quantity = EXCLUDED.quantity,
                raw_json = EXCLUDED.raw_json,
                last_seen_at = NOW()
            RETURNING id
            """,
            (
                rec["price_type"],
                rec["record_key"],
                rec["item_code"],
                rec["item_name"],
                rec["specification"],
                rec["unit_name"],
                rec["voucher_date"],
                rec["voucher_code"],
                rec["partner_code"],
                rec["partner_name"],
                rec["tax_price"],
                rec["price"],
                rec["quantity"],
                Jsonb(rec["raw_json"]),
            ),
        )
        fetched = cur.fetchone()
        history_id = int(fetched[0]) if fetched and fetched[0] is not None else None
        tax_price = rec["tax_price"]
        if tax_price is not None and tax_price > 0:
            rank = (rec["voucher_date"] or date.min, index)
            prev = latest_by_item.get(rec["item_code"])
            if prev is None or rank >= prev[0]:
                candidate = dict(rec)
                candidate["history_id"] = history_id
                latest_by_item[rec["item_code"]] = (rank, candidate)

    for _rank, rec in latest_by_item.values():
        cur.execute(
            """
            INSERT INTO tplus_latest_prices (
                price_type, item_code, item_name, specification, unit_name,
                latest_price, price_date, voucher_code, partner_name, history_id, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (price_type, item_code) DO UPDATE
            SET item_name = EXCLUDED.item_name,
                specification = EXCLUDED.specification,
                unit_name = EXCLUDED.unit_name,
                latest_price = EXCLUDED.latest_price,
                price_date = EXCLUDED.price_date,
                voucher_code = EXCLUDED.voucher_code,
                partner_name = EXCLUDED.partner_name,
                history_id = EXCLUDED.history_id,
                updated_at = NOW()
            WHERE (
                EXCLUDED.price_date IS NOT NULL
                AND (tplus_latest_prices.price_date IS NULL OR EXCLUDED.price_date >= tplus_latest_prices.price_date)
            ) OR (
                EXCLUDED.price_date IS NULL AND tplus_latest_prices.price_date IS NULL
            )
            """,
            (
                rec["price_type"],
                rec["item_code"],
                rec["item_name"],
                rec["specification"],
                rec["unit_name"],
                rec["tax_price"],
                rec["voucher_date"],
                rec["voucher_code"],
                rec["partner_name"],
                rec["history_id"],
            ),
        )

    return {"history_upserted": len(normalized), "latest_upserted": len(latest_by_item)}


def fetch_latest_price_date(price_type: str) -> date | None:
    """读取库内已沉淀价格历史的最大单据日期，用于增量同步起始日期计算；无 DB 或空表时返回 None。"""
    if price_type not in _VALID_PRICE_TYPES or psycopg is None:
        return None
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        return None
    try:
        with closing(psycopg.connect(database_url, connect_timeout=3)) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT MAX(voucher_date) FROM tplus_price_history WHERE price_type = %s",
                    (price_type,),
                )
                row = cur.fetchone()
                if row and row[0] is not None:
                    return row[0].date() if isinstance(row[0], datetime) else row[0]
    except Exception:
        return None
    return None


def persist_price_records(price_type: str, fetched_rows: list[Any]) -> dict[str, int]:
    """把采购/销售价格同步结果双写入历史表与最新兜底表；失败仅打印警告，不阻断导出与主同步。"""
    if price_type not in _VALID_PRICE_TYPES or psycopg is None:
        return {"history_upserted": 0, "latest_upserted": 0}
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        return {"history_upserted": 0, "latest_upserted": 0}
    try:
        with closing(psycopg.connect(database_url, connect_timeout=3)) as conn:
            with conn.cursor() as cur:
                stats = upsert_price_records(cur, price_type, fetched_rows)
            conn.commit()
            return stats
    except Exception as exc:  # noqa: BLE001 - 落库失败不拖垮同步
        print(f"[tplus] 价格历史落库失败（{price_type}，跳过，导出照常）：{exc}")
        return {"history_upserted": 0, "latest_upserted": 0}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="T+ BOM history state utilities")
    parser.add_argument("--backfill", action="store_true", help="Idempotently backfill missing tplus_bom_history rows/hashes")
    args = parser.parse_args()
    if args.backfill:
        print(json.dumps(backfill_bom_history(), ensure_ascii=False))
