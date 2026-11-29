-- migration: atomic
-- Migration 0068: tplus_bom_history_lifecycle
-- Description: 无损厘清 T+ BOM 历史生命周期（现行/停用/源端未见/已被替换）、修复未关联/重复修订/回填遗留，并补全同步证据字段与并发约束

BEGIN;

ALTER TABLE tplus_bom_history
    ADD COLUMN IF NOT EXISTS lifecycle_status TEXT NOT NULL DEFAULT 'current',
    ADD COLUMN IF NOT EXISTS discovered_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS missing_since TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS previous_history_id BIGINT REFERENCES tplus_bom_history(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS superseded_by_id BIGINT REFERENCES tplus_bom_history(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS source_snapshot_id BIGINT REFERENCES integration_sync_snapshots(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS last_seen_snapshot_id BIGINT REFERENCES integration_sync_snapshots(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS last_seen_sync_run_id BIGINT REFERENCES integration_sync_runs(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS missing_snapshot_id BIGINT REFERENCES integration_sync_snapshots(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS missing_sync_run_id BIGINT REFERENCES integration_sync_runs(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS record_key TEXT;

ALTER TABLE tplus_bom_records
    ADD COLUMN IF NOT EXISTS missing_sync_run_id BIGINT REFERENCES integration_sync_runs(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS missing_snapshot_id BIGINT REFERENCES integration_sync_snapshots(id) ON DELETE SET NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'chk_tplus_bom_history_lifecycle_status'
          AND conrelid = 'tplus_bom_history'::regclass
    ) THEN
        ALTER TABLE tplus_bom_history
            ADD CONSTRAINT chk_tplus_bom_history_lifecycle_status
            CHECK (lifecycle_status IN ('current', 'disabled', 'superseded', 'missing'));
    END IF;
END
$$;

DO $$
DECLARE
    rec RECORD;
    dup_grp RECORD;
    hist_id BIGINT;
    hist_rev INTEGER;
    max_rev INTEGER;
    target_status TEXT;
    keep_rec_key TEXT;
    code_val TEXT;
    name_val TEXT;
    ver_val TEXT;
    tplus_id_val BIGINT;
BEGIN
    -- 1. 仅对存在重复 revision 或非正 revision 的 (bom_code, bom_version) 分组重排编号；
    --    完全保留所有历史行和主键 id，不修改原本无重复、无异常的修订序号。
    FOR dup_grp IN
        SELECT bom_code, bom_version
        FROM tplus_bom_history
        GROUP BY bom_code, bom_version
        HAVING COUNT(*) <> COUNT(DISTINCT revision)
            OR MIN(revision) <= 0
    LOOP
        -- 先避让到负区间，避免更新过程中触发潜在序号碰撞
        UPDATE tplus_bom_history h
        SET revision = -seq.rn
        FROM (
            SELECT id, ROW_NUMBER() OVER (
                ORDER BY GREATEST(COALESCE(revision, 1), 1) ASC, created_at ASC, id ASC
            ) AS rn
            FROM tplus_bom_history
            WHERE bom_code = dup_grp.bom_code AND bom_version = dup_grp.bom_version
        ) seq
        WHERE h.id = seq.id;

        UPDATE tplus_bom_history
        SET revision = -revision
        WHERE bom_code = dup_grp.bom_code AND bom_version = dup_grp.bom_version AND revision < 0;
    END LOOP;

    -- 2. 若 0065 之前存量导致同一 (Code, Version) 在 tplus_bom_records 有多条 missing_since IS NULL 的记录，
    --    保留 last_seen_at 最新的一条（与 assemble_current_full_bom 语义一致），其余多余行标为 missing_since，
    --    确保当前表与历史表 is_active=true 一一对应、升级前后当前输出一致。
    FOR rec IN
        SELECT
            COALESCE(NULLIF(BTRIM(raw_json->>'Code'), ''), NULLIF(BTRIM(raw_json->>'code'), ''), '') AS code,
            COALESCE(NULLIF(BTRIM(raw_json->>'Version'), ''), NULLIF(BTRIM(raw_json->>'version'), ''), '') AS ver
        FROM tplus_bom_records
        WHERE missing_since IS NULL
        GROUP BY 1, 2
        HAVING COUNT(*) > 1
    LOOP
        SELECT r.record_key INTO keep_rec_key
        FROM tplus_bom_records r
        WHERE r.missing_since IS NULL
          AND COALESCE(NULLIF(BTRIM(r.raw_json->>'Code'), ''), NULLIF(BTRIM(r.raw_json->>'code'), ''), '') = rec.code
          AND COALESCE(NULLIF(BTRIM(r.raw_json->>'Version'), ''), NULLIF(BTRIM(r.raw_json->>'version'), ''), '') = rec.ver
        ORDER BY r.last_seen_at DESC NULLS LAST, r.record_key DESC
        LIMIT 1;

        UPDATE tplus_bom_records r
        SET missing_since = COALESCE(r.last_seen_at, NOW())
        WHERE r.missing_since IS NULL
          AND r.record_key <> keep_rec_key
          AND COALESCE(NULLIF(BTRIM(r.raw_json->>'Code'), ''), NULLIF(BTRIM(r.raw_json->>'code'), ''), '') = rec.code
          AND COALESCE(NULLIF(BTRIM(r.raw_json->>'Version'), ''), NULLIF(BTRIM(r.raw_json->>'version'), ''), '') = rec.ver;
    END LOOP;

    -- 3. 为 tplus_bom_records 中尚无合法 history_id 的记录无损关联或回填历史行
    --    （优先现行记录绑定已有 is_active 历史；照顾 0065 之前积累的现行和 missing_since 有值条目；discovered_at 未知保持 NULL）
    FOR rec IN
        SELECT r.record_key, r.record_hash, r.business_hash, r.raw_json,
               r.last_sync_run_id, r.last_seen_at, r.missing_since, r.history_id
        FROM tplus_bom_records r
        LEFT JOIN tplus_bom_history h ON h.id = r.history_id
        WHERE r.history_id IS NULL OR h.id IS NULL
        ORDER BY (r.missing_since IS NULL) DESC, r.last_seen_at DESC NULLS LAST, r.record_key ASC
    LOOP
        code_val := COALESCE(NULLIF(BTRIM(rec.raw_json->>'Code'), ''), NULLIF(BTRIM(rec.raw_json->>'code'), ''), '');
        name_val := COALESCE(NULLIF(BTRIM(rec.raw_json->>'Name'), ''), NULLIF(BTRIM(rec.raw_json->>'name'), ''), '');
        ver_val := COALESCE(NULLIF(BTRIM(rec.raw_json->>'Version'), ''), NULLIF(BTRIM(rec.raw_json->>'version'), ''), '');
        tplus_id_val := NULL;
        IF COALESCE(NULLIF(BTRIM(rec.raw_json->>'ID'), ''), NULLIF(BTRIM(rec.raw_json->>'id'), ''), '') ~ '^[0-9]+$' THEN
            tplus_id_val := COALESCE(NULLIF(BTRIM(rec.raw_json->>'ID'), ''), NULLIF(BTRIM(rec.raw_json->>'id'), ''))::BIGINT;
        END IF;

        hist_id := NULL;
        hist_rev := NULL;

        -- 先尝试关联到尚未被其他 tplus_bom_records 占用的同业务版本历史行
        IF rec.missing_since IS NULL THEN
            SELECT h.id, h.revision INTO hist_id, hist_rev
            FROM tplus_bom_history h
            WHERE h.bom_code = code_val
              AND h.bom_version = ver_val
              AND NOT EXISTS (
                  SELECT 1 FROM tplus_bom_records r2
                  WHERE r2.history_id = h.id AND r2.record_key <> rec.record_key
              )
            ORDER BY h.is_active DESC,
                     (NULLIF(rec.business_hash, '') IS NOT NULL AND h.business_hash = rec.business_hash) DESC,
                     h.revision DESC,
                     h.id DESC
            LIMIT 1;
        ELSE
            SELECT h.id, h.revision INTO hist_id, hist_rev
            FROM tplus_bom_history h
            WHERE h.bom_code = code_val
              AND h.bom_version = ver_val
              AND NOT EXISTS (
                  SELECT 1 FROM tplus_bom_records r2
                  WHERE r2.history_id = h.id AND r2.record_key <> rec.record_key
              )
            ORDER BY (h.missing_since IS NOT NULL) DESC,
                     (NULLIF(rec.business_hash, '') IS NOT NULL AND h.business_hash = rec.business_hash) DESC,
                     h.revision DESC,
                     h.id DESC
            LIMIT 1;
        END IF;

        IF hist_id IS NULL THEN
            SELECT COALESCE(MAX(revision), 0) + 1 INTO max_rev
            FROM tplus_bom_history
            WHERE bom_code = code_val AND bom_version = ver_val;

            target_status := CASE
                WHEN rec.missing_since IS NOT NULL THEN 'missing'
                WHEN lower(COALESCE(rec.raw_json->>'Disabled', rec.raw_json->>'disabled', '')) IN ('1', 'true', '是', 'yes') THEN 'disabled'
                ELSE 'current'
            END;

            INSERT INTO tplus_bom_history (
                bom_code, bom_name, bom_version, tplus_bom_id,
                revision, business_hash, raw_json, change_type,
                diff_summary, notes, is_active, source_sync_run_id,
                created_at, archived_at, lifecycle_status,
                discovered_at, last_seen_at, missing_since,
                last_seen_sync_run_id, record_key
            ) VALUES (
                code_val, name_val, ver_val, tplus_id_val,
                max_rev, COALESCE(rec.business_hash, ''), COALESCE(rec.raw_json, '{}'::jsonb), 'INITIAL',
                '[]'::jsonb, '系统升级无损回填基线', (rec.missing_since IS NULL), NULL,
                COALESCE(rec.last_seen_at, NOW()), rec.missing_since, target_status,
                NULL, rec.last_seen_at, rec.missing_since,
                rec.last_sync_run_id, rec.record_key
            )
            RETURNING id, revision INTO hist_id, hist_rev;
        END IF;

        UPDATE tplus_bom_records
        SET history_id = hist_id,
            current_revision = hist_rev
        WHERE record_key = rec.record_key;
    END LOOP;

    -- 4. 对齐所有 records 的 current_revision 与 history_id
    UPDATE tplus_bom_records r
    SET current_revision = h.revision
    FROM tplus_bom_history h
    WHERE r.history_id = h.id
      AND r.current_revision IS DISTINCT FROM h.revision;

    -- 5. 先将全部历史行 is_active 复位为 FALSE，再仅将现行 (missing_since IS NULL) 记录指向的那唯一历史行置 TRUE，
    --    彻底消除未关联到当前记录的孤立 is_active 历史，避免局部唯一约束冲突。
    UPDATE tplus_bom_history
    SET is_active = FALSE
    WHERE is_active = TRUE;

    UPDATE tplus_bom_history h
    SET is_active = TRUE,
        missing_since = NULL,
        archived_at = NULL,
        superseded_by_id = NULL,
        last_seen_at = COALESCE(h.last_seen_at, r.last_seen_at),
        last_seen_sync_run_id = COALESCE(h.last_seen_sync_run_id, r.last_sync_run_id),
        record_key = COALESCE(h.record_key, r.record_key),
        lifecycle_status = CASE
            WHEN lower(COALESCE(r.raw_json->>'Disabled', r.raw_json->>'disabled', '')) IN ('1', 'true', '是', 'yes') THEN 'disabled'
            ELSE 'current'
        END
    FROM tplus_bom_records r
    WHERE r.missing_since IS NULL
      AND r.history_id = h.id;

    -- 6. 厘清其余非现行历史行：区分「已被替换 (superseded)」与「源端未见 (missing)」
    WITH ordered AS (
        SELECT
            h.id,
            h.bom_code,
            h.bom_version,
            h.is_active,
            LEAD(h.id) OVER (PARTITION BY h.bom_code, h.bom_version ORDER BY h.revision ASC, h.id ASC) AS next_id,
            LEAD(h.created_at) OVER (PARTITION BY h.bom_code, h.bom_version ORDER BY h.revision ASC, h.id ASC) AS next_created_at
        FROM tplus_bom_history h
    ),
    rec_missing AS (
        SELECT DISTINCT ON (history_id)
            history_id, missing_since, last_seen_at, last_sync_run_id, record_key
        FROM tplus_bom_records
        WHERE history_id IS NOT NULL
        ORDER BY history_id, (missing_since IS NULL) DESC, last_seen_at DESC NULLS LAST
    )
    UPDATE tplus_bom_history h
    SET lifecycle_status = CASE
            WHEN h.missing_since IS NOT NULL AND h.superseded_by_id IS NULL THEN 'missing'
            WHEN o.next_id IS NOT NULL THEN 'superseded'
            ELSE 'missing'
        END,
        superseded_by_id = CASE
            WHEN h.missing_since IS NOT NULL AND h.superseded_by_id IS NULL THEN NULL
            WHEN o.next_id IS NOT NULL THEN COALESCE(h.superseded_by_id, o.next_id)
            ELSE NULL
        END,
        missing_since = CASE
            WHEN h.missing_since IS NOT NULL AND h.superseded_by_id IS NULL THEN h.missing_since
            WHEN o.next_id IS NOT NULL THEN h.missing_since
            ELSE COALESCE(h.missing_since, rm.missing_since, h.archived_at)
        END,
        archived_at = CASE
            WHEN h.missing_since IS NOT NULL AND h.superseded_by_id IS NULL THEN COALESCE(h.archived_at, h.missing_since)
            WHEN o.next_id IS NOT NULL THEN COALESCE(h.archived_at, o.next_created_at)
            ELSE COALESCE(h.archived_at, h.missing_since, rm.missing_since)
        END,
        last_seen_at = COALESCE(h.last_seen_at, rm.last_seen_at),
        last_seen_sync_run_id = COALESCE(h.last_seen_sync_run_id, rm.last_sync_run_id),
        record_key = COALESCE(h.record_key, rm.record_key)
    FROM ordered o
    LEFT JOIN rec_missing rm ON rm.history_id = o.id
    WHERE h.id = o.id
      AND h.is_active = FALSE;

    -- 7. 诚实处理 discovered_at：仅对真实同步写入（非回填基线）的历史行保留其同步创建时刻为发现时间；
    --    seed 回填及升级回填的历史行保留 NULL（未知），绝不将 last_seen_at 或升级时刻伪造成发现日期或源端修改日期。
    UPDATE tplus_bom_history
    SET discovered_at = CASE
        WHEN COALESCE(notes, '') IN ('系统增量升级初始基线版本', '系统升级无损回填基线') THEN NULL
        WHEN source_sync_run_id IS NOT NULL OR source_snapshot_id IS NOT NULL THEN COALESCE(discovered_at, created_at)
        WHEN COALESCE(notes, '') IN (
            '首次同步入库',
            '检测到配方子件组成变更（新增或删减子件）',
            '检测到配方子件高精度小数更新',
            '检测到配方子件需用数量调整',
            '检测到基础生产数量或单位调整'
        ) THEN COALESCE(discovered_at, created_at)
        ELSE discovered_at
    END
    WHERE discovered_at IS NULL
       OR COALESCE(notes, '') IN ('系统增量升级初始基线版本', '系统升级无损回填基线');
END
$$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_tplus_bom_history_code_ver_rev
    ON tplus_bom_history (bom_code, bom_version, revision);

CREATE UNIQUE INDEX IF NOT EXISTS uq_tplus_bom_history_code_ver_active
    ON tplus_bom_history (bom_code, bom_version)
    WHERE is_active;

CREATE INDEX IF NOT EXISTS idx_tplus_bom_history_lifecycle
    ON tplus_bom_history (lifecycle_status, bom_code, bom_version);

CREATE INDEX IF NOT EXISTS idx_tplus_bom_history_snapshot
    ON tplus_bom_history (source_snapshot_id)
    WHERE source_snapshot_id IS NOT NULL;

COMMIT;
