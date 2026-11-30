-- Migration 0070: tplus_price_tables
-- Description:
-- 1) 采购/销售价格全量历史明细表 (tplus_price_history) 与最新生效兜底表 (tplus_latest_prices)，
--    支持 T+ 价格按单据日期增量同步并永久沉淀历史价格兜底；
-- 2) 成本核算手动价格持久化表 (formula_manual_prices)，团队全局共享手填采购价/销售价/其他综合成本。

CREATE TABLE IF NOT EXISTS tplus_price_history (
    id BIGSERIAL PRIMARY KEY,
    price_type TEXT NOT NULL CHECK (price_type IN ('purchase', 'sales')),
    record_key TEXT NOT NULL,
    item_code TEXT NOT NULL,
    item_name TEXT NOT NULL DEFAULT '',
    specification TEXT NOT NULL DEFAULT '',
    unit_name TEXT NOT NULL DEFAULT '',
    voucher_date DATE,
    voucher_code TEXT NOT NULL DEFAULT '',
    partner_code TEXT NOT NULL DEFAULT '',
    partner_name TEXT NOT NULL DEFAULT '',
    tax_price NUMERIC(18, 6),
    price NUMERIC(18, 6),
    quantity NUMERIC(18, 6),
    raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (price_type, record_key)
);

CREATE INDEX IF NOT EXISTS idx_tplus_price_history_type_item_date
    ON tplus_price_history (price_type, item_code, voucher_date DESC NULLS LAST);

CREATE INDEX IF NOT EXISTS idx_tplus_price_history_type_date
    ON tplus_price_history (price_type, voucher_date DESC NULLS LAST);

CREATE TABLE IF NOT EXISTS tplus_latest_prices (
    price_type TEXT NOT NULL CHECK (price_type IN ('purchase', 'sales')),
    item_code TEXT NOT NULL,
    item_name TEXT NOT NULL DEFAULT '',
    specification TEXT NOT NULL DEFAULT '',
    unit_name TEXT NOT NULL DEFAULT '',
    latest_price NUMERIC(18, 6) NOT NULL,
    price_date DATE,
    voucher_code TEXT NOT NULL DEFAULT '',
    partner_name TEXT NOT NULL DEFAULT '',
    history_id BIGINT REFERENCES tplus_price_history(id) ON DELETE SET NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (price_type, item_code)
);

CREATE INDEX IF NOT EXISTS idx_tplus_latest_prices_type
    ON tplus_latest_prices (price_type);

CREATE TABLE IF NOT EXISTS formula_manual_prices (
    scope_type TEXT NOT NULL CHECK (scope_type IN ('material', 'sales', 'other_cost')),
    scope_key TEXT NOT NULL,
    price NUMERIC(18, 6) NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (scope_type, scope_key)
);
