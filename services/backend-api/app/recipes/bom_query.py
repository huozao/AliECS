from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import uuid
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import pandas as pd
try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


logger = logging.getLogger(__name__)

SHEET_MATERIAL = "物料清单"
SHEET_COMPONENT = "子件明细"
SHEET_DETAIL = "父件子件明细"
DETAIL_SHEET = "父件子件明细_提取"
SUMMARY_SHEET = "版本父件分组合计"
HUMAN_SHEET = "配方表_人眼版"
MATRIX_SHEET = "横向对比_矩阵"
COST_HEADERS = [
    "子件编码",
    "子件名称",
    "规格型号",
    "单位",
    "数量",
    "比例",
    "系统单价",
    "系统分价",
    "当下价格",
    "当下分价",
    "模拟数量",
    "模拟比例",
    "模拟分价",
]
COST_GROUPS = [
    ("原配方", 1, 8, "FFEAF7F0", "FF00674E"),
    ("当下成本", 9, 10, "FFFFEBE0", "FFD83B12"),
    ("模拟与结果", 11, 13, "FFF1EEFF", "FF4030A8"),
]

OUTPUT_COLUMNS = [
    "版本号_子件",
    "父件编码",
    "子件编码",
    "父件名称",
    "子件名称",
    "规格型号_子件",
    "计量单位_子件",
    "需用数量",
    "比例",
    "系统单价",
    "默认BOM",
    "停用",
]

HISTORY_META_COLUMNS = [
    "修订ID",
    "修订号",
    "历史状态",
    "是否历史",
    "发现时间",
    "变更类型",
    "归档时间",
    "源端未见时间",
    "同步批次",
]

HISTORY_STATUS_LABELS = {
    "current": "现行",
    "disabled": "停用",
    "superseded": "已被替换",
    "missing": "源端未见",
}

PRICE_COLUMNS = [
    "系统单价",
    "材料单价",
    "存货单价",
    "最新成本",
    "参考成本",
    "成本单价",
    "含税单价",
    "单价",
]

CUSTOM_COLUMNS_ORDER = [
    "版本号_子件",
    "父件编码",
    "子件编码",
    "父件名称",
    "子件名称",
    "规格型号_子件",
    "计量单位_子件",
    "需用数量",
    "系统单价",
    "生产数量_子件",
    "比例",
    "规格型号_父件",
    "创建时间",
    "标准用量",
    "版本号_父件",
    "存货图片",
    "备注",
    "子件BOM",
    "子件默认BOM",
    "损耗率%",
    "预出仓库编码",
    "预出仓库",
    "倒冲料",
    "材料倒冲方式",
    "计量单位_父件",
    "生产数量_父件",
    "生产车间编码",
    "生产车间",
    "预入仓库编码",
    "预入仓库",
    "默认BOM",
    "成品率%",
    "停用",
]

SKIP_CHILD_CODES = {"30008", "30004", "90011", "30009", "90024", "03000012", "3000011", "0300001"}
PACKAGING_NAME_KEYWORDS = ("包装袋", "吨袋", "袋子")
COLOR_PACK_NAME_KEYWORDS = ("色粉包",)
# ⚠️ 旧写法 `SKIP_RATIO_UNITS = {"条", "个"}`（黑名单枚举非质量单位）自 2026-08-20 起确认会静默失效：
# 单位「份」的色粉包不在名单里，被错误算进某本成品 BOM 的比例分母（101.5，应为 100.5），
# 8 个 kg 子件的比例全被压低约 1%，页面不报任何异常。这是同一个坑第二次（第一次是 HYD-0601 新包装袋）。
# 新判据见下方 MASS_UNITS 白名单：只有可换算成质量的单位进分母，新出现的包装类单位自动排除。
GRAM_UNITS = {"克", "g", "G", "gram", "grams"}
KG_UNITS = {"kg", "KG", "Kg", "kG", "千克", "公斤"}
# 「吨」故意不进白名单：_cost_quantity() 只有克→千克的换算因子，放进来会算错一个数量级；
# 排除并告警比算错安全。真出现「吨」时由 _warn_unknown_units 的日志提醒人来加换算。
MASS_UNITS = GRAM_UNITS | KG_UNITS
# 已知的非质量单位，仅用于告警去噪，不参与判定。
KNOWN_NON_MASS_UNITS = {"条", "个", "份"}
TEXT_COLUMNS = {
    "版本号",
    "版本号_子件",
    "版本号_父件",
    "父件编码",
    "父件编码_子件",
    "父件编码_父件",
    "子件编码",
    "父件名称",
    "子件名称",
    "规格型号",
    "规格型号_子件",
    "规格型号_父件",
    "计量单位",
    "计量单位_子件",
    "计量单位_父件",
    "存货图片",
    "备注",
    "子件BOM",
    "子件默认BOM",
    "预出仓库编码",
    "预出仓库",
    "材料倒冲方式",
    "生产车间编码",
    "生产车间",
    "预入仓库编码",
    "预入仓库",
}


@dataclass(frozen=True)
class RecipeQueryResult:
    source_path: Path
    query_text: str
    codes: list[str]
    detail: pd.DataFrame
    summary: pd.DataFrame
    default_bom: str
    include_disabled: bool
    include_history: bool = False

    @property
    def match_count(self) -> int:
        return len(self.detail)

    @property
    def recipe_count(self) -> int:
        if self.detail.empty:
            return 0
        key_cols = ["版本号_子件", "父件编码"]
        if "修订ID" in self.detail.columns:
            key_cols = ["版本号_子件", "父件编码", "修订ID"]
        return len(self.detail[key_cols].drop_duplicates())

    @property
    def history_ids(self) -> list[int]:
        if self.detail.empty or "修订ID" not in self.detail.columns:
            return []
        ids: list[int] = []
        seen: set[int] = set()
        for raw in self.detail["修订ID"].tolist():
            text = normalize_cell(raw)
            if text.isdigit():
                val = int(text)
                if val not in seen:
                    seen.add(val)
                    ids.append(val)
        return ids

    def preview_rows(self, limit: int = 20) -> list[dict[str, object]]:
        preview = self.detail.head(max(limit, 1)).copy()
        return preview.where(pd.notna(preview), "").to_dict("records")


def normalize_cell(value) -> str:
    if pd.isna(value):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def parse_codes_text(text: str | None) -> list[str]:
    if not text:
        return []
    return [item for item in re.split(r"[\s,，;；、]+", text.strip()) if item]


def flatten_codes(values: Iterable[str] | None) -> list[str]:
    result: list[str] = []
    for value in values or []:
        result.extend(parse_codes_text(value))
    return list(dict.fromkeys(result))


def locate_recipe_source(*, include_active: bool = False) -> Path:
    # 默认始终用 worker 最新产出的全量导出（与 health 时间线「同步 #N」一致），不再被
    # 人工激活的「活动 BOM」目录劫持——复核仅作记录/告警，不阻断 formula 查询。
    # include_active 仅供需要"上次激活快照"的特殊路径显式开启。
    configured_path = os.getenv("RECIPE_BOM_INPUT_PATH", "").strip()
    if configured_path:
        path = Path(configured_path)
        if path.is_file():
            return path
        raise FileNotFoundError(f"RECIPE_BOM_INPUT_PATH 不存在：{path}")

    if include_active:
        active_dir = Path(os.getenv("RECIPE_ACTIVE_BOM_DIR", "/app/recipe-active-bom"))
        active_files = _matching_recipe_files(active_dir, ["bom_*.xlsx", "*bom*.xlsx", "*物料清单*.xlsx"])
        if active_files:
            return max(active_files, key=lambda path: path.stat().st_mtime)

    input_dir = Path(os.getenv("RECIPE_BOM_INPUT_DIR", "/app/tplus-output/excel"))
    patterns = flatten_codes([os.getenv("RECIPE_BOM_INPUT_GLOB", "*物料清单合并*.xlsx;*bom*.xlsx;*物料清单*.xlsx")])
    files = _matching_recipe_files(input_dir, patterns)
    if not files:
        raise FileNotFoundError(f"未找到 BOM 输入文件：{input_dir} / {patterns}")
    return max(files, key=lambda path: path.stat().st_mtime)


def _matching_recipe_files(input_dir: Path, patterns: Iterable[str]) -> list[Path]:
    if not input_dir.exists():
        return []
    files: list[Path] = []
    for pattern in patterns:
        files.extend(path for path in input_dir.glob(pattern) if path.is_file() and not path.name.startswith("~$"))
    return files


def recipe_export_dir() -> Path:
    path = Path(os.getenv("RECIPE_EXPORT_DIR", "/tmp/aliecs-recipe-exports"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def new_export_path() -> tuple[str, Path]:
    file_id = uuid.uuid4().hex
    return file_id, recipe_export_dir() / f"{file_id}.xlsx"


def export_path_for_id(file_id: str, *, variant: str = "") -> Path:
    """variant 用于同一 file_id 的不同导出形态（如 human 单表版），与全量导出分开缓存。"""
    if not re.fullmatch(r"[a-f0-9]{32}", file_id):
        raise ValueError("invalid file id")
    suffix = f"_{variant}" if variant else ""
    return recipe_export_dir() / f"{file_id}{suffix}.xlsx"


def _normalize_key(series: pd.Series) -> pd.Series:
    return series.astype(str).str.strip()


def _read_recipe_sheet(workbook: pd.ExcelFile, sheet_name: str) -> pd.DataFrame:
    return pd.read_excel(
        workbook,
        sheet_name=sheet_name,
        dtype={column: str for column in TEXT_COLUMNS},
    )


def merge_frames(df_component: pd.DataFrame, df_material: pd.DataFrame) -> pd.DataFrame:
    component = df_component.copy()
    material = df_material.copy()

    if "版本号" in component.columns:
        component = component.rename(columns={"版本号": "版本号_子件"})
    if "版本号" in material.columns:
        material = material.rename(columns={"版本号": "版本号_父件"})

    component["_merge_parent_code"] = _normalize_key(component["父件编码"])
    material["_merge_parent_code"] = _normalize_key(material["父件编码"])

    if "版本号_子件" in component.columns and "版本号_父件" in material.columns:
        component["_merge_version"] = _normalize_key(component["版本号_子件"])
        material["_merge_version"] = _normalize_key(material["版本号_父件"])
        merged = pd.merge(
            component,
            material,
            on=["_merge_parent_code", "_merge_version"],
            how="left",
            suffixes=("_子件", "_父件"),
        )
    else:
        merged = pd.merge(component, material, on="_merge_parent_code", how="left", suffixes=("_子件", "_父件"))

    merged = merged.drop(columns=[c for c in ["_merge_parent_code", "_merge_version"] if c in merged.columns])
    if "父件编码_子件" in merged.columns:
        merged["父件编码"] = merged["父件编码_子件"]
        merged = merged.drop(columns=[c for c in ["父件编码_子件", "父件编码_父件"] if c in merged.columns])
    return merged


def _warn_unknown_units(unit: pd.Series) -> None:
    """遇到既不是质量单位、也不在已知非质量单位里的写法就叫一声。

    这是白名单方案唯一的兜底：T+ 若改用未覆盖的质量写法（如「KGS」），比例会静默塌成空，
    只有这条日志能在有人发现之前先叫出来。
    """
    quiet = MASS_UNITS | KNOWN_NON_MASS_UNITS | {"", "nan", "None"}
    unknown = sorted({value for value in unit.dropna().unique() if value not in quiet})
    if unknown:
        logger.warning("BOM 出现未识别的计量单位（不参与比例分母，如属质量单位请补进 MASS_UNITS）：%s", unknown)


def _is_color_pack_child(child_name: str) -> bool:
    name = normalize_cell(child_name)
    return bool(name) and any(keyword in name for keyword in COLOR_PACK_NAME_KEYWORDS)


def _is_packaging_child(child_code: str, child_name: str) -> bool:
    if _is_color_pack_child(child_name):
        return False
    code = normalize_cell(child_code)
    if code in SKIP_CHILD_CODES:
        return True
    name = normalize_cell(child_name)
    return bool(name) and any(keyword in name for keyword in PACKAGING_NAME_KEYWORDS)


def compute_ratio_series(df: pd.DataFrame) -> pd.Series:
    qty = pd.to_numeric(df.get("需用数量"), errors="coerce")
    # 缺列时给空字符串 Series 而不是裸 str：裸 str 没有 .isin，下一行会直接 AttributeError
    # （2026-08-20 前就存在的隐性崩溃，缺「计量单位_子件」列的 BOM 会整批查询失败）。
    unit = df.get("计量单位_子件").astype(str).str.strip() if "计量单位_子件" in df.columns else pd.Series("", index=df.index, dtype="object")
    qty_kg = qty.where(~unit.isin(GRAM_UNITS), qty / 1000)
    child = df.get("子件编码").astype(str).str.strip() if "子件编码" in df.columns else pd.Series("", index=df.index, dtype="object")
    child_name = df.get("子件名称").astype(str).str.strip() if "子件名称" in df.columns else pd.Series("", index=df.index, dtype="object")
    skip_name_mask = pd.Series(False, index=df.index, dtype="bool")
    for keyword in PACKAGING_NAME_KEYWORDS + COLOR_PACK_NAME_KEYWORDS:
        skip_name_mask |= child_name.str.contains(keyword, na=False, regex=False)
    mask = qty_kg.notna() & (~child.isin(SKIP_CHILD_CODES)) & (~skip_name_mask)
    # 判据反转（黑名单→白名单）会把降级方向一并翻转：旧写法下「缺单位列」＝不排除任何行，
    # 新写法下同一个位置若不加这层 if 就变成排除所有行、整批配方比例全空。缺列必须保持不过滤。
    if "计量单位_子件" in df.columns:
        _warn_unknown_units(unit)
        mass = unit.isin(MASS_UNITS)
        if mass.any():
            mask &= mass
        else:
            # 整列没有一个质量单位＝单位列大概率解析异常；此时按单位过滤会让全部比例变空，
            # 降级为不按单位过滤（与反转前行为一致），并留下 ERROR 便于定位。
            logger.error("BOM 计量单位列没有任何质量单位，已跳过按单位过滤：%s", sorted(set(unit.dropna().unique()))[:20])
    group_key = (
        df.get("版本号_子件").astype(str).str.strip().fillna("")
        .str.cat(df.get("父件编码").astype(str).str.strip().fillna(""), sep="||")
    )
    if "修订ID" in df.columns:
        group_key = group_key.str.cat(df.get("修订ID").astype(str).str.strip().fillna(""), sep="||")
    denom = qty_kg.where(mask, 0).groupby(group_key).transform("sum")
    return (qty_kg / denom).where(mask & (denom > 0))


def _dedup_items(df: pd.DataFrame) -> pd.DataFrame:
    keys = ["版本号_子件", "父件编码", "子件编码"]
    if "修订ID" in df.columns:
        keys = ["修订ID", "版本号_子件", "父件编码", "子件编码"]
    if any(key not in df.columns for key in keys):
        return df
    tmp = df[keys].astype(str).apply(lambda series: series.str.strip())
    return df.loc[~tmp.duplicated(subset=keys, keep="first")].copy()


def _detail_from_merged(merged: pd.DataFrame, *, include_history_cols: bool = False) -> pd.DataFrame:
    columns = [column for column in CUSTOM_COLUMNS_ORDER if column in merged.columns]
    columns.extend(column for column in PRICE_COLUMNS if column in merged.columns and column not in columns)
    if include_history_cols:
        columns.extend(column for column in HISTORY_META_COLUMNS if column in merged.columns and column not in columns)
    aligned = merged.reindex(columns=columns).copy()
    if "比例" not in aligned.columns:
        aligned["比例"] = compute_ratio_series(aligned)
    aligned = _dedup_items(aligned)
    text_fields = ["版本号_子件", "父件编码", "子件编码", "父件名称", "子件名称", "规格型号_子件", "计量单位_子件", "默认BOM", "停用"]
    if include_history_cols:
        text_fields.extend(["修订ID", "修订号", "历史状态", "发现时间", "变更类型", "归档时间", "源端未见时间", "同步批次"])
    for column in text_fields:
        if column not in aligned.columns:
            aligned[column] = ""
        aligned[column] = aligned[column].map(normalize_cell)
    if include_history_cols:
        if "是否历史" not in aligned.columns:
            aligned["是否历史"] = False
        aligned["是否历史"] = aligned["是否历史"].map(lambda v: bool(v) if isinstance(v, bool) else str(v).strip().lower() in {"1", "true", "是"})
    aligned["需用数量"] = pd.to_numeric(aligned.get("需用数量"), errors="coerce")
    aligned["比例"] = pd.to_numeric(aligned.get("比例"), errors="coerce")
    aligned["系统单价"] = _first_numeric_column(aligned, PRICE_COLUMNS)
    target_cols = list(OUTPUT_COLUMNS) + (list(HISTORY_META_COLUMNS) if include_history_cols else [])
    return aligned.reindex(columns=target_cols)


def _first_numeric_column(df: pd.DataFrame, columns: list[str]) -> pd.Series:
    values = pd.Series([pd.NA] * len(df), index=df.index, dtype="object")
    for column in columns:
        if column not in df.columns:
            continue
        numeric = pd.to_numeric(df[column], errors="coerce")
        values = values.where(values.notna(), numeric)
    return pd.to_numeric(values, errors="coerce")


def file_content_signature(path: Path) -> str:
    """文件内容 md5；解析很慢的 xlsx 用它做缓存 key，内容不变即复用。"""
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# 按文件内容签名缓存已解析的 BOM 明细。openpyxl 解析整本 xlsx 约 3s，且
# /query 与 /cost 会各解析一次、T+ 每小时产出的文件常逐字节相同，故缓存收益很大。
_DETAIL_CACHE: dict[str, pd.DataFrame] = {}
# 串行化冷解析：/query 与 /cost 接口会并行命中同一文件，冷解析在机器 CPU 突发时达
# 9~17s，两个线程同时解析会让 CPU/内存翻倍、更易一起 504。加锁后并发只解析一次、共享结果。
_DETAIL_LOCK = threading.Lock()


def load_detail_from_workbook(input_path: Path) -> pd.DataFrame:
    signature = file_content_signature(input_path)
    cached = _DETAIL_CACHE.get(signature)
    if cached is not None:
        return cached
    with _DETAIL_LOCK:
        cached = _DETAIL_CACHE.get(signature)  # 拿到锁后复检，避免并发重复解析
        if cached is not None:
            return cached
        detail = _load_detail_from_workbook_uncached(input_path)
        _DETAIL_CACHE.clear()  # 只保留最新一份，限制内存
        _DETAIL_CACHE[signature] = detail
        return detail


def _load_detail_from_workbook_uncached(input_path: Path) -> pd.DataFrame:
    with pd.ExcelFile(input_path) as workbook:
        sheet_names = set(workbook.sheet_names)
        if SHEET_DETAIL in sheet_names:
            return _detail_from_merged(_read_recipe_sheet(workbook, SHEET_DETAIL))
        if {SHEET_MATERIAL, SHEET_COMPONENT}.issubset(sheet_names):
            material = _read_recipe_sheet(workbook, SHEET_MATERIAL)
            component = _read_recipe_sheet(workbook, SHEET_COMPONENT)
            return _detail_from_merged(merge_frames(component, material))
    raise ValueError(f"工作簿缺少 {SHEET_DETAIL}，或缺少 {SHEET_MATERIAL}/{SHEET_COMPONENT}。")


def _is_all_filter(value: str | None) -> bool:
    return normalize_cell(value).lower() in {"", "all", "全部", "none", "不筛选"}


def _extract_recipe_identifier(parent_name: str, parent_code: str) -> str:
    for text in [normalize_cell(parent_name), normalize_cell(parent_code)]:
        for pattern in [r"0*(\d{3,4})", r"[A-Za-z\-]*0*(\d{3,4})"]:
            match = re.search(pattern, text)
            if match:
                return match.group(1).lstrip("0")
    return ""


def _query_match_mask(detail: pd.DataFrame, keywords: list[str]) -> pd.Series:
    """向量化的配方匹配掩码，替代逐行 apply（1956 行约 1.3s → 几十 ms）。"""
    if detail.empty:
        return pd.Series([], dtype=bool)
    parent_code = detail["父件编码"].map(normalize_cell)
    parent_name = detail["父件名称"].map(normalize_cell)
    identifier = pd.Series(
        [_extract_recipe_identifier(name, code) for name, code in zip(parent_name, parent_code)],
        index=detail.index,
    )
    mask = pd.Series(False, index=detail.index)
    for keyword in keywords:
        text = normalize_cell(keyword)
        if not text:
            continue
        normalized_number = text.lstrip("0")
        hit = parent_code.str.contains(text, regex=False, na=False) | parent_name.str.contains(text, regex=False, na=False)
        if normalized_number:
            hit = hit | (identifier == normalized_number)
        mask = mask | hit
    return mask


def build_group_summary(detail: pd.DataFrame) -> pd.DataFrame:
    has_history = "修订ID" in detail.columns
    columns = ["版本号_子件", "父件编码", "父件名称", "明细行数", "需用数量合计", "比例合计", "停用"]
    if has_history:
        columns.extend(["修订ID", "修订号", "历史状态", "发现时间"])
    if detail.empty:
        return pd.DataFrame(columns=columns)
    group_cols = ["版本号_子件", "父件编码", "修订ID"] if has_history else ["版本号_子件", "父件编码"]
    agg_spec: dict[str, tuple[str, str]] = {
        "父件名称": ("父件名称", "first"),
        "明细行数": ("子件编码", "size"),
        "需用数量合计": ("需用数量", "sum"),
        "比例合计": ("比例", "sum"),
        "停用": ("停用", "first"),
    }
    if has_history:
        agg_spec["修订号"] = ("修订号", "first")
        agg_spec["历史状态"] = ("历史状态", "first")
        agg_spec["发现时间"] = ("发现时间", "first")
    return (
        detail.groupby(group_cols, as_index=False, dropna=False)
        .agg(**agg_spec)
        .sort_values(["停用", "版本号_子件", "父件编码"], kind="stable")
        .reindex(columns=columns)
    )


# 按子件反查时候选列表的上限：关键字太泛（比如「粉」）会命中上千个子件，
# 一次全塞给前端既卡页面也没法选，超出就截断并让前端提示细化关键字。
CHILD_SEARCH_LIMIT = 200

# 拼接版本键用的分隔符：取不可能出现在编码/版本号里的控制字符，避免 "A"+"1" 与 "A1"+"" 撞键。
_VERSION_KEY_SEP = chr(31)


def _apply_scope_filter(detail: pd.DataFrame, default_bom: str | None, include_disabled: bool) -> pd.DataFrame:
    """默认BOM / 停用两个范围过滤。按子件反查和按父件查询共用，避免两条入口的范围口径漂移。"""
    if not _is_all_filter(default_bom):
        wanted = normalize_cell(default_bom)
        detail = detail[detail["默认BOM"].map(normalize_cell) == wanted]
    if not include_disabled and "停用" in detail.columns:
        detail = detail[detail["停用"].map(normalize_cell).isin({"", "0", "否", "False", "false"})]
    return detail


def _version_keys(detail: pd.DataFrame) -> pd.Series:
    """配方版本的唯一键＝父件编码 + 版本号（历史模式下叠加修订ID）；同一版本不同修订必须分开算。"""
    base = detail["父件编码"].map(normalize_cell) + _VERSION_KEY_SEP + detail["版本号_子件"].map(normalize_cell)
    if "修订ID" in detail.columns:
        rev_id = detail["修订ID"].map(normalize_cell)
        return base + _VERSION_KEY_SEP + rev_id
    return base


def _nested_text(row: Mapping[str, Any], key: str, nested_key: str) -> str:
    value = row.get(key)
    if isinstance(value, Mapping):
        return normalize_cell(value.get(nested_key))
    return ""


def _boolish_flag(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    lowered = normalize_cell(value).lower()
    if lowered in {"1", "true", "是", "yes"}:
        return "1"
    if lowered in {"0", "false", "否", "no", ""}:
        return "0"
    return normalize_cell(value)


def _fmt_iso_dt(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value).strip()


def _history_rows_to_detail(rows: list[tuple[Any, ...]]) -> pd.DataFrame:
    """将数据库 tplus_bom_history 行集展开为包含独立比例和历史元数据的明细 DataFrame。"""
    merged_rows: list[dict[str, Any]] = []
    for (
        hist_id,
        bom_code,
        bom_name,
        bom_version,
        revision,
        raw_json,
        change_type,
        is_active,
        lifecycle_status,
        source_sync_run_id,
        discovered_at,
        archived_at,
        missing_since,
    ) in rows:
        raw = raw_json if isinstance(raw_json, Mapping) else {}
        parent_code = normalize_cell(raw.get("Code") or raw.get("code") or bom_code)
        parent_name = normalize_cell(raw.get("Name") or raw.get("name") or bom_name)
        version = normalize_cell(raw.get("Version") or raw.get("version") or bom_version)
        default_bom = _boolish_flag(raw.get("IsDefaultBom") if "IsDefaultBom" in raw else raw.get("is_default_bom"))
        disabled = _boolish_flag(raw.get("Disabled") if "Disabled" in raw else raw.get("disabled"))
        status = normalize_cell(lifecycle_status) or ("disabled" if disabled == "1" else ("current" if is_active else "superseded"))
        is_history = status in {"superseded", "missing"} or (not bool(is_active))
        if not is_history and status in {"current", "disabled"}:
            disabled = "1" if status == "disabled" else "0"
        discovered_str = _fmt_iso_dt(discovered_at)
        archived_str = _fmt_iso_dt(archived_at)
        missing_str = _fmt_iso_dt(missing_since)
        children = raw.get("BOMChilds") or raw.get("BOMChildDTOs") or []
        if not isinstance(children, list) or not children:
            continue
        for child in children:
            if not isinstance(child, Mapping):
                continue
            inv = child.get("Inventory") if isinstance(child.get("Inventory"), Mapping) else {}
            child_code = normalize_cell(child.get("Code") or inv.get("Code"))
            child_name = normalize_cell(child.get("Name") or inv.get("Name"))
            child_spec = normalize_cell(child.get("Specification") or inv.get("Specification"))
            unit_name = _nested_text(child, "Unit", "Name") or normalize_cell(child.get("UnitName") or child.get("Unit"))
            qty = child.get("RequiredQuantity") if child.get("RequiredQuantity") is not None else child.get("Quantity")
            merged_rows.append(
                {
                    "版本号_子件": version,
                    "父件编码": parent_code,
                    "子件编码": child_code,
                    "父件名称": parent_name,
                    "子件名称": child_name,
                    "规格型号_子件": child_spec,
                    "计量单位_子件": unit_name,
                    "需用数量": qty,
                    "系统单价": child.get("SystemPrice") or child.get("Price"),
                    "默认BOM": default_bom,
                    "停用": disabled,
                    "修订ID": str(hist_id),
                    "修订号": str(revision if revision is not None else 1),
                    "历史状态": status,
                    "是否历史": bool(is_history),
                    "发现时间": discovered_str,
                    "变更类型": normalize_cell(change_type),
                    "归档时间": archived_str,
                    "源端未见时间": missing_str,
                    "同步批次": str(source_sync_run_id) if source_sync_run_id is not None else "",
                }
            )
    if not merged_rows:
        return pd.DataFrame(columns=list(OUTPUT_COLUMNS) + list(HISTORY_META_COLUMNS))
    return _detail_from_merged(pd.DataFrame(merged_rows), include_history_cols=True)


def load_history_detail_from_db(*, history_ids: list[int] | None = None) -> pd.DataFrame:
    """从数据库读取 tplus_bom_history（只读历史与现行修订全集，或指定的冻结 history_ids）。"""
    if psycopg is None:
        return pd.DataFrame(columns=list(OUTPUT_COLUMNS) + list(HISTORY_META_COLUMNS))
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        return pd.DataFrame(columns=list(OUTPUT_COLUMNS) + list(HISTORY_META_COLUMNS))
    if history_ids is not None and len(history_ids) == 0:
        return pd.DataFrame(columns=list(OUTPUT_COLUMNS) + list(HISTORY_META_COLUMNS))
    try:
        with closing(psycopg.connect(database_url, connect_timeout=3)) as conn:
            with conn.cursor() as cur:
                base_sql = """
                    SELECT id, bom_code, bom_name, bom_version, revision, raw_json,
                           change_type, is_active, lifecycle_status, source_sync_run_id,
                           discovered_at, archived_at, missing_since
                    FROM tplus_bom_history
                """
                if history_ids:
                    cur.execute(
                        base_sql + " WHERE id = ANY(%s) ORDER BY bom_code ASC, bom_version ASC, revision DESC, id DESC",
                        (list(history_ids),),
                    )
                else:
                    cur.execute(base_sql + " ORDER BY bom_code ASC, bom_version ASC, revision DESC, id DESC")
                rows = cur.fetchall()
    except Exception:
        return pd.DataFrame(columns=list(OUTPUT_COLUMNS) + list(HISTORY_META_COLUMNS))
    return _history_rows_to_detail(rows)


def load_detail_with_history(
    input_path: Path | None,
    *,
    history_ids: list[int] | None = None,
) -> pd.DataFrame:
    """加载历史范围明细：若指定冻结 history_ids 则仅按只读历史 ID 还原，不重读最新导出；
    否则合并 DB 历史与当前工作簿，按当前有效记录去重。"""
    if history_ids:
        return load_history_detail_from_db(history_ids=history_ids)

    db_detail = load_history_detail_from_db()
    if input_path is not None and input_path.is_file():
        cur_raw = load_detail_from_workbook(input_path).copy()
    else:
        cur_raw = pd.DataFrame(columns=OUTPUT_COLUMNS)

    if not cur_raw.empty:
        cur_df = cur_raw.copy()
        cur_df["修订ID"] = ""
        cur_df["修订号"] = ""
        cur_df["历史状态"] = cur_df["停用"].map(
            lambda v: "disabled" if normalize_cell(v) not in {"", "0", "否", "False", "false"} else "current"
        )
        cur_df["是否历史"] = False
        cur_df["发现时间"] = ""
        cur_df["变更类型"] = ""
        cur_df["归档时间"] = ""
        cur_df["源端未见时间"] = ""
        cur_df["同步批次"] = ""
        cur_df = cur_df.reindex(columns=list(OUTPUT_COLUMNS) + list(HISTORY_META_COLUMNS))
    else:
        cur_df = pd.DataFrame(columns=list(OUTPUT_COLUMNS) + list(HISTORY_META_COLUMNS))

    if db_detail.empty:
        return cur_df
    if cur_df.empty:
        return db_detail

    # 当前表与 DB 现行记录去重：已在 DB 中有对应现行/停用历史行 (is_history=False) 的 (父件编码, 版本号) 不重复从 Excel 展示
    active_db = db_detail[~db_detail["是否历史"].astype(bool)]
    active_pairs = set(
        zip(
            active_db["父件编码"].map(normalize_cell),
            active_db["版本号_子件"].map(normalize_cell),
        )
    )
    if active_pairs:
        cur_pairs = [
            (normalize_cell(p), normalize_cell(v)) in active_pairs
            for p, v in zip(cur_df["父件编码"], cur_df["版本号_子件"])
        ]
        cur_df = cur_df[~pd.Series(cur_pairs, index=cur_df.index)].copy()

    if cur_df.empty:
        return db_detail
    combined = pd.concat([db_detail, cur_df], ignore_index=True)
    return combined.reindex(columns=list(OUTPUT_COLUMNS) + list(HISTORY_META_COLUMNS))


def search_child_items(
    input_path: Path | None,
    keyword: str,
    default_bom: str | None = "all",
    include_disabled: bool = True,
    limit: int = CHILD_SEARCH_LIMIT,
    *,
    include_history: bool = False,
) -> tuple[list[dict[str, object]], bool]:
    """按关键字在子件编码/名称里找候选子件，返回 (候选列表, 是否被截断)。

    只做候选罗列，不做反查——反查是用户勾选确认之后由 query_recipe_workbook 走 child_codes 完成的。
    """
    base_detail = (
        load_detail_with_history(input_path)
        if include_history
        else load_detail_from_workbook(input_path)
    )
    effective_default = "all" if normalize_cell(default_bom).lower() in {"history", "all_history", "with_history"} else default_bom
    detail = _apply_scope_filter(base_detail, effective_default, include_disabled)
    terms = [normalize_cell(term).lower() for term in parse_codes_text(keyword)]
    terms = [term for term in terms if term]
    if detail.empty or not terms:
        return [], False

    code = detail["子件编码"].map(normalize_cell)
    name = detail["子件名称"].map(normalize_cell)
    lower_code, lower_name = code.str.lower(), name.str.lower()
    mask = pd.Series(False, index=detail.index)
    for term in terms:
        mask = mask | lower_code.str.contains(term, regex=False, na=False) | lower_name.str.contains(term, regex=False, na=False)

    hit = detail[mask]
    if hit.empty:
        return [], False
    keys = _version_keys(hit)
    grouped: dict[str, dict[str, object]] = {}
    for child_code, child_name, spec, unit, version_key in zip(
        code[mask], name[mask],
        hit["规格型号_子件"].map(normalize_cell), hit["计量单位_子件"].map(normalize_cell),
        keys,
    ):
        item = grouped.get(child_code)
        if item is None:
            item = {"child_code": child_code, "child_name": child_name, "spec": spec, "unit": unit, "_keys": set()}
            grouped[child_code] = item
        if not item["child_name"]:
            item["child_name"] = child_name
        if not item["spec"]:
            item["spec"] = spec
        if not item["unit"]:
            item["unit"] = unit
        item["_keys"].add(version_key)

    items = [
        {"child_code": item["child_code"], "child_name": item["child_name"], "spec": item["spec"],
         "unit": item["unit"], "recipe_count": len(item["_keys"])}
        for item in grouped.values()
    ]
    items.sort(key=lambda item: (-int(item["recipe_count"]), str(item["child_code"])))
    truncated = len(items) > limit
    return items[:limit], truncated


def _filter_by_child_codes(detail: pd.DataFrame, child_codes: list[str], child_match: str) -> pd.DataFrame:
    """按子件反查：先定位含这些子件的配方版本，再把明细收敛到这些版本（整本配方都要，不只命中行）。

    子件编码走精确匹配，不能复用 _query_match_mask 的子串匹配——
    子串会让 `HYD-419` 连带命中 `HYD-4197`，反查结果就多出用户没选的配方。
    """
    wanted = {normalize_cell(code) for code in child_codes}
    wanted.discard("")
    if not wanted:
        return detail.iloc[0:0]
    child = detail["子件编码"].map(normalize_cell)
    keys = _version_keys(detail)
    hit = child.isin(wanted)
    if not hit.any():
        return detail.iloc[0:0]
    if normalize_cell(child_match).lower() == "all":
        covered = (
            pd.DataFrame({"key": keys[hit], "child": child[hit]})
            .groupby("key")["child"].nunique()
        )
        matched_keys = set(covered[covered >= len(wanted)].index)
    else:
        matched_keys = set(keys[hit])
    return detail[keys.isin(matched_keys)]


def query_recipe_workbook(
    input_path: Path | None,
    query_text: str,
    default_bom: str | None = "all",
    include_disabled: bool = True,
    child_codes: list[str] | None = None,
    child_match: str = "any",
    *,
    include_history: bool = False,
    history_ids: list[int] | None = None,
) -> RecipeQueryResult:
    use_history = bool(include_history or history_ids or normalize_cell(default_bom).lower() in {"history", "all_history", "with_history"})
    if history_ids:
        raw_detail = load_detail_with_history(None, history_ids=history_ids)
        # 冻结 history_ids 模式：直接锁定查出的历史修订集，不再按现行范围或新版本过滤淘汰
        detail = raw_detail.copy()
    elif use_history:
        effective_default = "all" if normalize_cell(default_bom).lower() in {"history", "all_history", "with_history"} else default_bom
        detail = _apply_scope_filter(load_detail_with_history(input_path), effective_default, include_disabled)
    else:
        detail = _apply_scope_filter(load_detail_from_workbook(input_path), default_bom, include_disabled)

    selected_children = [normalize_cell(code) for code in (child_codes or [])]
    selected_children = [code for code in selected_children if code]
    if not history_ids:
        if selected_children:
            # 反查模式：query_text 只是候选关键字，用于审计和文件名，不参与匹配。
            codes = selected_children
            detail = _filter_by_child_codes(detail, selected_children, child_match).copy()
        else:
            codes = parse_codes_text(query_text)
            keywords = codes or [query_text]
            detail = detail[_query_match_mask(detail, keywords)].copy()
    else:
        codes = selected_children or parse_codes_text(query_text)

    if use_history and not detail.empty and "修订号" in detail.columns:
        detail = detail.copy()
        detail["_sort_active"] = detail["是否历史"].map(lambda v: 1 if bool(v) else 0)
        detail["_sort_rev"] = pd.to_numeric(detail["修订号"], errors="coerce").fillna(0)
        detail = detail.sort_values(
            ["父件编码", "_sort_active", "版本号_子件", "_sort_rev"],
            ascending=[True, True, True, False],
            kind="stable",
        ).drop(columns=["_sort_active", "_sort_rev"])

    summary = build_group_summary(detail)
    return RecipeQueryResult(
        source_path=input_path or Path("tplus_bom_history"),
        query_text=query_text,
        codes=codes,
        detail=detail,
        summary=summary,
        default_bom=default_bom or "all",
        include_disabled=include_disabled,
        include_history=use_history,
    )


def _cost_quantity(quantity: object, unit: object) -> float:
    value = _float_or_zero(quantity)
    if normalize_cell(unit) in GRAM_UNITS:
        return value / 1000
    return value


def _float_or_zero(value: object) -> float:
    # 纯 float() 强转替代 per-scalar `pd.Series([x])+to_numeric`：语义一致（不可解析/NaN→0），
    # 但不再在 iterrows 循环里为每个标量新建 Series（全量核算 ~115s → 亚秒）。
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if numeric != numeric else numeric


def _normalized_float_mapping(values: dict[str, float] | None) -> dict[str, float]:
    result: dict[str, float] = {}
    for key, value in (values or {}).items():
        numeric = float(value)
        if numeric < 0:
            raise ValueError("simulated quantities must be non-negative")
        result[normalize_cell(key)] = numeric
    return result


def _ratio_excluded(child_code: str, unit: str, child_name: str = "") -> bool:
    # 与 compute_ratio_series 同一套判据：只有非包装/非色粉包的质量单位子件进分母（模拟比例的分母也走这里）。
    return _is_color_pack_child(child_name) or _is_packaging_child(child_code, child_name) or unit not in MASS_UNITS


def _safe_manual_prices(values: dict[str, float] | None) -> dict[str, float]:
    result: dict[str, float] = {}
    for key, value in (values or {}).items():
        if value is None or value == "":
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if numeric != numeric or numeric < 0:
            continue
        code = normalize_cell(key)
        if code:
            result[code] = numeric
    return result


def calculate_recipe_costs(
    result: RecipeQueryResult,
    manual_prices: dict[str, float] | None = None,
    simulated_quantities: dict[str, float] | None = None,
    purchase_prices: dict[str, dict[str, object]] | None = None,
    sales_prices: dict[str, dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    manual_prices = _safe_manual_prices(manual_prices)
    simulated_quantities = _normalized_float_mapping(simulated_quantities)
    # 子件编码 -> 最新采购价 / 父件成品编码 -> 最新销售价（含税单价 + 单据日期）
    purchase_prices = {normalize_cell(key): value for key, value in (purchase_prices or {}).items()}
    sales_prices = {normalize_cell(key): value for key, value in (sales_prices or {}).items()}
    recipes: list[dict[str, object]] = []
    if result.detail.empty:
        return recipes

    has_history_col = "修订ID" in result.detail.columns
    group_cols = ["版本号_子件", "父件编码", "修订ID"] if has_history_col else ["版本号_子件", "父件编码"]
    seen_base_keys: set[str] = set()
    for group_key, group in result.detail.groupby(group_cols, sort=False, dropna=False):
        if has_history_col:
            version, parent_code, raw_hist_id = group_key
        else:
            version, parent_code = group_key
            raw_hist_id = ""
        lines: list[dict[str, object]] = []
        system_total = 0.0
        current_total = 0.0
        simulated_total = 0.0
        group = group.reset_index(drop=True)
        base_denom = 0.0
        simulated_denom = 0.0
        for _, row in group.iterrows():
            child_code = normalize_cell(row.get("子件编码"))
            child_name = normalize_cell(row.get("子件名称"))
            unit = normalize_cell(row.get("计量单位_子件"))
            quantity = _float_or_zero(row.get("需用数量"))
            simulated_quantity = simulated_quantities.get(child_code, quantity)
            if not _ratio_excluded(child_code, unit, child_name):
                base_denom += _cost_quantity(quantity, unit)
                simulated_denom += _cost_quantity(simulated_quantity, unit)

        for _, row in group.iterrows():
            child_code = normalize_cell(row.get("子件编码"))
            child_name = normalize_cell(row.get("子件名称"))
            unit = normalize_cell(row.get("计量单位_子件"))
            quantity = _float_or_zero(row.get("需用数量"))
            cost_quantity = _cost_quantity(row.get("需用数量"), unit)
            excluded = _ratio_excluded(child_code, unit, child_name)
            cost_by_batch = excluded and _is_packaging_child(child_code, child_name)
            # 系统单价优先取该子件的最新采购含税单价；无采购记录才回退 BOM 自带系统单价。
            system_price = _float_or_zero(row.get("系统单价"))
            system_price_date = None
            purchase_record = purchase_prices.get(child_code)
            if purchase_record and purchase_record.get("price"):
                system_price = float(purchase_record["price"])
                system_price_date = purchase_record.get("date") or None
            manual_price = manual_prices.get(child_code)
            current_price = system_price if manual_price is None else float(manual_price)
            simulated_quantity = simulated_quantities.get(child_code, quantity)
            if cost_by_batch:
                # 包装袋/吨袋不进原料占比分母，但按「(数量 × 单价) ÷ 整锅主料总重(kg)」分摊进每 kg 成本。
                ratio_value = 0.0
                simulated_ratio = 0.0
                system_amount = (quantity * system_price / base_denom) if base_denom > 0 else 0.0
                current_amount = (quantity * current_price / base_denom) if base_denom > 0 else 0.0
                simulated_amount = (simulated_quantity * current_price / simulated_denom) if simulated_denom > 0 else 0.0
            elif excluded:
                # 色粉包及其他非质量单位排除项不计比例也不计成本。
                ratio_value = 0.0
                simulated_ratio = 0.0
                system_amount = 0.0
                current_amount = 0.0
                simulated_amount = 0.0
            else:
                # 主料分价按「比例 × 单价」计（不是数量 × 单价）。
                ratio_value = _float_or_zero(row.get("比例"))
                system_amount = ratio_value * system_price
                current_amount = ratio_value * current_price
                simulated_ratio = (_cost_quantity(simulated_quantity, unit) / simulated_denom) if simulated_denom > 0 else 0.0
                simulated_amount = simulated_ratio * current_price
            system_total += system_amount
            current_total += current_amount
            simulated_total += simulated_amount
            lines.append(
                {
                    "child_code": child_code,
                    "child_name": child_name,
                    "spec": normalize_cell(row.get("规格型号_子件")),
                    "unit": unit,
                    "quantity": quantity,
                    "cost_quantity": cost_quantity,
                    "excluded": excluded,
                    "cost_by_batch": cost_by_batch,
                    "cost_unit_factor": (1.0 / 1000 if unit in GRAM_UNITS else 1.0),
                    "ratio": ratio_value,
                    "system_price": system_price,
                    "system_price_date": system_price_date,
                    "current_price": current_price,
                    "system_amount": system_amount,
                    "current_amount": current_amount,
                    "simulated_quantity": simulated_quantity,
                    "simulated_ratio": simulated_ratio,
                    "simulated_amount": simulated_amount,
                    "manual_price_applied": manual_price is not None,
                    "disabled": normalize_cell(row.get("停用")),
                }
            )

        first = group.iloc[0]
        # 成品（父件编码）的最新销售含税单价 + 单据日期，用于对比表展示。
        sales_record = sales_prices.get(normalize_cell(parent_code))
        sales_price = float(sales_record["price"]) if sales_record and sales_record.get("price") else None
        sales_price_date = (sales_record.get("date") or None) if sales_record else None
        p_code = normalize_cell(parent_code)
        ver_str = normalize_cell(version)
        hist_text = normalize_cell(raw_hist_id)
        hist_id = int(hist_text) if hist_text.isdigit() else None
        rev_text = normalize_cell(first.get("修订号")) if has_history_col else ""
        rev_num = int(rev_text) if rev_text.isdigit() else None
        hist_status = normalize_cell(first.get("历史状态")) if has_history_col else ""
        is_hist = bool(first.get("是否历史")) if has_history_col else False
        discovered_at = (normalize_cell(first.get("发现时间")) or None) if has_history_col else None
        change_type = normalize_cell(first.get("变更类型")) if has_history_col else ""
        archived_at = (normalize_cell(first.get("归档时间")) or None) if has_history_col else None
        missing_since = (normalize_cell(first.get("源端未见时间")) or None) if has_history_col else None
        run_text = normalize_cell(first.get("同步批次")) if has_history_col else ""
        source_run_id = int(run_text) if run_text.isdigit() else None

        base_recipe_key = f"{p_code}::{ver_str}"
        if hist_id is not None and (is_hist or result.include_history or base_recipe_key in seen_base_keys):
            recipe_key = f"{base_recipe_key}::h:{hist_id}"
        else:
            recipe_key = base_recipe_key
            seen_base_keys.add(base_recipe_key)

        recipe_obj: dict[str, object] = {
            "key": recipe_key,
            "parent_code": p_code,
            "parent_name": normalize_cell(first.get("父件名称")),
            "version": ver_str,
            "disabled": normalize_cell(first.get("停用")),
            "system_total": system_total,
            "current_total": current_total,
            "simulated_total": simulated_total,
            "sales_price": sales_price,
            "sales_price_date": sales_price_date,
            "lines": lines,
        }
        if has_history_col:
            recipe_obj.update(
                {
                    "history_id": hist_id,
                    "revision": rev_num,
                    "history_status": hist_status,
                    "is_history": is_hist,
                    "discovered_at": discovered_at,
                    "change_type": change_type,
                    "archived_at": archived_at,
                    "missing_since": missing_since,
                    "source_sync_run_id": source_run_id,
                }
            )
        recipes.append(recipe_obj)
    return recipes


def _safe_sheet_title(raw: object, used: set[str]) -> str:
    title = re.sub(r"[\[\]:*?/\\]", " ", normalize_cell(raw)).strip() or "配方"
    title = re.sub(r"\s+", " ", title)[:31] or "配方"
    candidate = title
    index = 2
    while candidate in used:
        suffix = f"_{index}"
        candidate = f"{title[:31 - len(suffix)]}{suffix}"
        index += 1
    used.add(candidate)
    return candidate


def _safe_filename_part(value: object, *, max_len: int = 42) -> str:
    text = normalize_cell(value)
    text = re.sub(r'[\\/:*?"<>|\r\n\t]+', "-", text)
    text = re.sub(r"\s+", "", text).strip(" .-_")
    return text[:max_len] or "未命名"


def recipe_raw_export_filename(query_text: str | None, *, human_only: bool = False, now: datetime | None = None) -> str:
    """原始明细下载文件名：带上查询的编码，便于辨认查的是什么。
    多编码用空格连接（原分隔符 , ， ; ； 、 不适合文件名）；去掉文件系统非法字符。"""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    codes = parse_codes_text(query_text or "")
    cleaned = [re.sub(r'[\\/:*?"<>|\r\n\t]+', "", code).strip() for code in codes]
    label = re.sub(r"\s+", " ", " ".join(part for part in cleaned if part)).strip()[:80]
    prefix = "配方查询_人眼版" if human_only else "配方查询"
    return f"{prefix}_{label or '全部'}_{stamp}.xlsx"


def recipe_cost_export_filename(
    recipes: list[dict[str, object]],
    query_text: str,
    *,
    now: datetime | None = None,
) -> str:
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    if len(recipes) == 1:
        recipe = recipes[0]
        parts = [
            "配方核算",
            _safe_filename_part(recipe.get("parent_name")),
            _safe_filename_part(recipe.get("parent_code")),
            _safe_filename_part(recipe.get("version"), max_len=18),
            stamp,
        ]
    else:
        parts = ["配方核算", _safe_filename_part(query_text), f"{len(recipes)}个配方", stamp]
    return "_".join(part for part in parts if part) + ".xlsx"


def _style_cost_header(cell, fill: str, font_color: str) -> None:
    cell.fill = PatternFill("solid", fgColor=fill)
    cell.font = Font(bold=True, color=font_color)
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def save_recipe_cost_workbook(output_path: Path, recipes: list[dict[str, object]]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    default_sheet = wb.active
    wb.remove(default_sheet)

    used_titles: set[str] = set()
    for recipe in recipes:
        rev_tag = f" R{recipe['revision']}" if recipe.get("revision") is not None and (recipe.get("is_history") or recipe.get("history_id")) else ""
        title = _safe_sheet_title(f"{recipe.get('parent_name') or recipe.get('parent_code')} {recipe.get('version')}{rev_tag}", used_titles)
        ws = wb.create_sheet(title)
        for group_title, start_col, end_col, fill, font_color in COST_GROUPS:
            ws.merge_cells(start_row=1, start_column=start_col, end_row=1, end_column=end_col)
            for col in range(start_col, end_col + 1):
                _style_cost_header(ws.cell(1, col), fill, font_color)
                _style_cost_header(ws.cell(2, col, COST_HEADERS[col - 1]), fill, font_color)
            ws.cell(1, start_col, group_title)
        for line in recipe.get("lines", []):
            ws.append(
                [
                    line.get("child_code"),
                    line.get("child_name"),
                    line.get("spec"),
                    line.get("unit"),
                    line.get("quantity"),
                    line.get("ratio"),
                    line.get("system_price"),
                    line.get("system_amount"),
                    line.get("current_price"),
                    line.get("current_amount"),
                    line.get("simulated_quantity"),
                    line.get("simulated_ratio"),
                    line.get("simulated_amount"),
                ]
            )
        ws.append(
            [
                "汇总",
                "",
                "",
                "",
                sum(float(line.get("quantity") or 0) for line in recipe.get("lines", [])),
                sum(float(line.get("ratio") or 0) for line in recipe.get("lines", [])),
                "—",
                recipe.get("system_total"),
                "—",
                recipe.get("current_total"),
                sum(float(line.get("simulated_quantity") or 0) for line in recipe.get("lines", [])),
                sum(float(line.get("simulated_ratio") or 0) for line in recipe.get("lines", [])),
                recipe.get("simulated_total"),
            ]
        )
        total_row = ws.max_row
        for cell in ws[total_row]:
            cell.fill = PatternFill("solid", fgColor="FFF8F2E6")
            cell.font = Font(bold=True)
        ws.freeze_panes = "A3"
        ws.auto_filter.ref = f"A2:M{total_row}"
        widths = [14, 24, 16, 8, 10, 11, 10, 10, 10, 10, 10, 11, 10]
        for index, width in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(index)].width = width
        for row in ws.iter_rows(min_row=3, max_row=total_row, min_col=1, max_col=13):
            for cell in row:
                cell.alignment = Alignment(horizontal="right", vertical="center", wrap_text=True)
            row[0].alignment = Alignment(horizontal="left", vertical="center")
            row[1].alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
            row[2].alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
            row[3].alignment = Alignment(horizontal="left", vertical="center")
        # 0 / 0.000 / 0.000% 一律显示为「—」（保留数值，仅显示），与页面一致
        money_fmt = '0.000;-0.000;"—"'
        ratio_fmt = '0.000%;-0.000%;"—"'
        qty_fmt = '0.######;-0.######;"—"'
        for row in range(3, total_row + 1):
            ws.cell(row, 5).number_format = qty_fmt
            ws.cell(row, 6).number_format = ratio_fmt
            ws.cell(row, 11).number_format = qty_fmt
            ws.cell(row, 12).number_format = ratio_fmt
            for col in (7, 8, 9, 10, 13):
                ws.cell(row, col).number_format = money_fmt
        _apply_range_border(ws)
        ws.sheet_view.showGridLines = False

    if not recipes:
        ws = wb.create_sheet("核算结果")
        ws.append(COST_HEADERS)
        _style_header(ws[1])
    wb.save(output_path)


def _style_title(cell, fill: str = "FF1F2937") -> None:
    cell.fill = PatternFill("solid", fgColor=fill)
    cell.font = Font(bold=True, color="FFFFFFFF", size=14)
    cell.alignment = Alignment(horizontal="center", vertical="center")


def _style_header(row_cells, fill: str = "FF374151") -> None:
    for cell in row_cells:
        cell.fill = PatternFill("solid", fgColor=fill)
        cell.font = Font(bold=True, color="FFFFFFFF")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _thin_border() -> Border:
    side = Side(style="thin", color="FFD1D5DB")
    return Border(left=side, right=side, top=side, bottom=side)


def _apply_range_border(ws) -> None:
    border = _thin_border()
    for row in ws.iter_rows():
        for cell in row:
            cell.border = border


def _recipe_label(row: pd.Series) -> str:
    base = f"{row['父件名称']} | 父件编码：{row['父件编码']} | 版本：{row['版本号_子件']}"
    rev = normalize_cell(row.get("修订号")) if "修订号" in row else ""
    if rev:
        status_code = normalize_cell(row.get("历史状态"))
        status_zh = HISTORY_STATUS_LABELS.get(status_code, status_code or "未知")
        disc = normalize_cell(row.get("发现时间")) or "未知"
        base += f" | 修订 R{rev}（{status_zh} · 发现：{disc}）"
    return base


def _write_human_review_sheet(wb, detail: pd.DataFrame, codes: list[str]) -> None:
    ws = wb.create_sheet(HUMAN_SHEET, 0)
    ws.merge_cells("A1:I1")
    ws["A1"] = "物料清单配方表"
    _style_title(ws["A1"])
    ws.merge_cells("A2:I2")
    ws["A2"] = f"筛选编号：{'、'.join(codes) if codes else '全部'} | 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    ws["A2"].fill = PatternFill("solid", fgColor="FFE5E7EB")
    ws["A2"].alignment = Alignment(horizontal="center", vertical="center")

    current_row = 4
    if detail.empty:
        ws.merge_cells(start_row=current_row, start_column=1, end_row=current_row, end_column=9)
        ws.cell(current_row, 1).value = "没有筛选到配方"
        ws.cell(current_row, 1).alignment = Alignment(horizontal="center")
    else:
        group_cols = ["版本号_子件", "父件编码", "修订ID"] if "修订ID" in detail.columns else ["版本号_子件", "父件编码"]
        for _, group in detail.groupby(group_cols, sort=False, dropna=False):
            group = group.reset_index(drop=True)
            ws.merge_cells(start_row=current_row, start_column=1, end_row=current_row, end_column=9)
            ws.cell(current_row, 1).value = _recipe_label(group.iloc[0])
            ws.cell(current_row, 1).fill = PatternFill("solid", fgColor="FFE5E7EB")
            ws.cell(current_row, 1).font = Font(bold=True)
            current_row += 1
            headers = ["序号", "子件编码", "子件名称", "规格型号", "单位", "需用数量", "比例", "默认BOM", "停用"]
            for col, value in enumerate(headers, 1):
                ws.cell(current_row, col).value = value
            _style_header(ws[current_row])
            first_data_row = current_row + 1
            current_row += 1
            for idx, row in group.iterrows():
                values = [
                    idx + 1,
                    row["子件编码"],
                    row["子件名称"],
                    row["规格型号_子件"],
                    row["计量单位_子件"],
                    row["需用数量"],
                    row["比例"],
                    row["默认BOM"],
                    row["停用"],
                ]
                for col, value in enumerate(values, 1):
                    ws.cell(current_row, col).value = value
                current_row += 1
            last_data_row = current_row - 1
            ws.cell(current_row, 1).value = "合计"
            ws.cell(current_row, 6).value = f"=SUM(F{first_data_row}:F{last_data_row})"
            ws.cell(current_row, 7).value = f"=SUM(G{first_data_row}:G{last_data_row})"
            for col in range(1, 10):
                ws.cell(current_row, col).fill = PatternFill("solid", fgColor="FFFFF7ED")
                ws.cell(current_row, col).font = Font(bold=True)
            current_row += 2

    for col, width in {"A": 8, "B": 18, "C": 28, "D": 20, "E": 10, "F": 13, "G": 13, "H": 10, "I": 10}.items():
        ws.column_dimensions[col].width = width
    for row in range(1, ws.max_row + 1):
        ws.cell(row, 6).number_format = "0.0000"
        ws.cell(row, 7).number_format = "0.00%"
    _apply_range_border(ws)
    for row in ws.iter_rows():
        for cell in row:
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.freeze_panes = "A4"
    ws.sheet_view.showGridLines = False


def _write_matrix_sheet(wb, detail: pd.DataFrame) -> None:
    ws = wb.create_sheet(MATRIX_SHEET, 1)
    ws.merge_cells("A1:H1")
    ws["A1"] = "配方横向对比矩阵"
    _style_title(ws["A1"])
    if detail.empty:
        ws.append(["无数据"])
        return

    data = detail.copy()
    if "修订号" in data.columns:
        rev_suffix = data["修订号"].map(lambda v: f" [R{normalize_cell(v)}]" if normalize_cell(v) else "")
        data["配方"] = (
            data["父件名称"].astype(str) + "\n" + data["父件编码"].astype(str) + "\n" + data["版本号_子件"].astype(str) + rev_suffix
        )
    else:
        data["配方"] = data["父件名称"].astype(str) + "\n" + data["父件编码"].astype(str) + "\n" + data["版本号_子件"].astype(str)
    recipes = list(dict.fromkeys(data["配方"].tolist()))
    headers = ["子件编码", "子件名称"]
    for recipe in recipes:
        headers.extend([f"{recipe}(需用数量)", f"{recipe}(比例)"])
    headers.append("出现配方数")
    ws.append(headers)
    _style_header(ws[2])

    for (child_code, child_name), group in data.groupby(["子件编码", "子件名称"], sort=False, dropna=False):
        row = [child_code, child_name]
        present = 0
        by_recipe = {recipe: item for recipe, item in group.groupby("配方", sort=False)}
        for recipe in recipes:
            if recipe in by_recipe:
                item = by_recipe[recipe]
                row.extend([item["需用数量"].sum(), item["比例"].sum()])
                present += 1
            else:
                row.extend(["-", "-"])
        row.append(present)
        ws.append(row)

    ws.column_dimensions["A"].width = 16
    ws.column_dimensions["B"].width = 26
    for col in range(3, ws.max_column + 1):
        ws.column_dimensions[get_column_letter(col)].width = 16
    _apply_range_border(ws)
    for row in ws.iter_rows():
        for cell in row:
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for row in range(3, ws.max_row + 1):
        for col in range(4, ws.max_column + 1, 2):
            ws.cell(row, col).number_format = "0.00%"
    ws.freeze_panes = "C3"
    ws.sheet_view.showGridLines = False


def save_recipe_human_workbook(output_path: Path, result: RecipeQueryResult) -> None:
    """只写「配方表_人眼版」单工作表（前端下载菜单的人眼版选项）。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    wb.remove(wb.active)
    _write_human_review_sheet(wb, result.detail, result.codes)
    wb.save(output_path)


def save_recipe_workbook(output_path: Path, result: RecipeQueryResult) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        result.detail.to_excel(writer, sheet_name=DETAIL_SHEET, index=False)
        result.summary.to_excel(writer, sheet_name=SUMMARY_SHEET, index=False)

    wb = load_workbook(output_path)
    _write_human_review_sheet(wb, result.detail, result.codes)
    _write_matrix_sheet(wb, result.detail)
    for ws in wb.worksheets:
        if ws.title in {HUMAN_SHEET, MATRIX_SHEET}:
            continue
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        _style_header(ws[1])
        for column_cells in ws.columns:
            max_len = max(len(str(cell.value or "")) for cell in column_cells)
            ws.column_dimensions[get_column_letter(column_cells[0].column)].width = min(max(max_len + 2, 10), 35)
        _apply_range_border(ws)
        for row in ws.iter_rows():
            for cell in row:
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.sheet_view.showGridLines = False
    wb.save(output_path)
