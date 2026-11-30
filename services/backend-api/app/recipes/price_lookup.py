"""最新采购/销售价格查找：
1. 优先从 Postgres 兜底表 tplus_latest_prices 读取沉淀下来的全量历史最新含税单价；
2. 同时读取共享卷（/app/tplus-output/excel）最新导出的 purchase_price_*.xlsx / sales_price_*.xlsx；
3. 按单据日期取较新者合并兜底，避免增量同步窗口缩小或单次缺失导致老物料无价格。
"""
from __future__ import annotations

import hashlib
import os
import threading
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pandas as pd

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

PURCHASE_PREFIX = "purchase_price_"
SALES_PREFIX = "sales_price_"

_CODE_COL = "存货编码"
_PRICE_COL = "含税单价"  # 价格口径：含税单价（与销售价格一致，便于直接比毛利）
_DATE_COL = "单据日期"


def _resolve_dir(export_dir: str | Path | None) -> Path:
    if export_dir is not None:
        return Path(export_dir)
    return Path(os.getenv("TPLUS_EXPORT_DIR", "/app/tplus-output/excel"))


def _latest_file(directory: Path, prefix: str) -> Path | None:
    if not directory.exists():
        return None
    files = [p for p in directory.glob(f"{prefix}*.xlsx") if p.is_file() and not p.name.startswith("~$")]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


# 按文件内容签名缓存解析结果：sales/purchase 价格 xlsx 解析约 0.6~3s，避免每次 /cost 重复解析。
_PRICE_CACHE: dict[str, dict[str, dict[str, object]]] = {}
_PRICE_LOCK = threading.Lock()  # 与 BOM 解析同理：并发只解析一次价格表，避免双重解析


def _file_content_signature(path: Path) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_latest_prices(path: Path) -> dict[str, dict[str, object]]:
    signature = _file_content_signature(path)
    cached = _PRICE_CACHE.get(signature)
    if cached is not None:
        return cached
    with _PRICE_LOCK:
        cached = _PRICE_CACHE.get(signature)  # 拿到锁后复检
        if cached is not None:
            return cached
        result = _read_latest_prices_uncached(path)
        if len(_PRICE_CACHE) >= 6:  # 采购+销售各一份，留些余量后整体清空限制内存
            _PRICE_CACHE.clear()
        _PRICE_CACHE[signature] = result
        return result


def _read_latest_prices_uncached(path: Path) -> dict[str, dict[str, object]]:
    df = pd.read_excel(path, dtype={_CODE_COL: str})
    if _CODE_COL not in df.columns or _PRICE_COL not in df.columns:
        return {}
    df = df.copy()
    df["_code"] = df[_CODE_COL].astype(str).str.strip()
    df["_price"] = pd.to_numeric(df[_PRICE_COL], errors="coerce")
    df["_dt"] = pd.to_datetime(df.get(_DATE_COL), errors="coerce")
    df = df[(df["_code"] != "") & df["_price"].notna() & (df["_price"] > 0)]
    if df.empty:
        return {}
    # 按单据日期升序（无日期排前），同编码取最后一条即「最新且含税单价>0」。
    df = df.sort_values("_dt", na_position="first", kind="stable")
    latest = df.drop_duplicates("_code", keep="last")
    result: dict[str, dict[str, object]] = {}
    for _, row in latest.iterrows():
        dt = row["_dt"]
        result[str(row["_code"])] = {
            "price": float(row["_price"]),
            "date": "" if pd.isna(dt) else dt.strftime("%Y-%m-%d"),
        }
    return result


def _read_db_latest_prices(price_type: str) -> dict[str, dict[str, object]]:
    if psycopg is None:
        return {}
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        return {}
    try:
        with closing(psycopg.connect(database_url, connect_timeout=3)) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT item_code, latest_price, price_date
                    FROM tplus_latest_prices
                    WHERE price_type = %s AND latest_price > 0
                    """,
                    (price_type,),
                )
                rows = cur.fetchall()
    except Exception:
        return {}
    result: dict[str, dict[str, object]] = {}
    for item_code, latest_price, price_date in rows:
        code = str(item_code or "").strip()
        if not code or latest_price is None:
            continue
        try:
            price_val = float(latest_price)
        except (TypeError, ValueError):
            continue
        if price_val <= 0:
            continue
        if isinstance(price_date, datetime):
            date_text = price_date.strftime("%Y-%m-%d")
        elif isinstance(price_date, date):
            date_text = price_date.strftime("%Y-%m-%d")
        else:
            date_text = str(price_date or "").strip()[:10]
        result[code] = {"price": price_val, "date": date_text}
    return result


def _merge_price_maps(
    db_prices: dict[str, dict[str, object]],
    file_prices: dict[str, dict[str, object]],
) -> dict[str, dict[str, object]]:
    if not db_prices:
        return dict(file_prices)
    merged: dict[str, dict[str, object]] = dict(db_prices)
    for code, file_entry in file_prices.items():
        existing = merged.get(code)
        if existing is None:
            merged[code] = file_entry
            continue
        file_date = str(file_entry.get("date") or "")
        existing_date = str(existing.get("date") or "")
        if file_date and (not existing_date or file_date > existing_date):
            merged[code] = file_entry
    return merged


def latest_purchase_prices(
    export_dir: str | Path | None = None,
    *,
    use_db: bool | None = None,
) -> dict[str, dict[str, object]]:
    path = _latest_file(_resolve_dir(export_dir), PURCHASE_PREFIX)
    file_prices = _read_latest_prices(path) if path else {}
    should_use_db = (export_dir is None) if use_db is None else use_db
    db_prices = _read_db_latest_prices("purchase") if should_use_db else {}
    return _merge_price_maps(db_prices, file_prices)


def latest_sales_prices(
    export_dir: str | Path | None = None,
    *,
    use_db: bool | None = None,
) -> dict[str, dict[str, object]]:
    path = _latest_file(_resolve_dir(export_dir), SALES_PREFIX)
    file_prices = _read_latest_prices(path) if path else {}
    should_use_db = (export_dir is None) if use_db is None else use_db
    db_prices = _read_db_latest_prices("sales") if should_use_db else {}
    return _merge_price_maps(db_prices, file_prices)
