from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from config.settings import Settings
from tplus_datahub.chanjet.response_parser import (
    extract_current_page,
    extract_pagination_totals,
    extract_rows,
    has_rows_container,
    raise_if_api_error,
)
from tplus_datahub.core.exceptions import ChanjetAPIError
from tplus_datahub.core.logger import get_logger
from tplus_datahub.core.utils import now_timestamp
from tplus_datahub.storage.raw_writer import save_raw_response


DEFAULT_DISABLED_FILTERS = (("0", "enabled", "False"), ("1", "disabled", "True"))


def paginate_query(
    *,
    client: Any,
    endpoint: str,
    module_name: str,
    settings: Settings,
    base_payload: dict[str, Any] | None = None,
    timestamp: str | None = None,
    page_size: int | None = None,
    strict_pagination: bool = False,
) -> list[Any]:
    logger = get_logger(f"tplus_datahub.{module_name}")
    # 不传就沿用全局默认，其他模块行为不变；只有重查询接口（BOM）需要单独压小。
    page_size = page_size or settings.default_page_size
    page_index = 1
    rows_all: list[Any] = []
    run_timestamp = timestamp or now_timestamp()
    expected_total_count: int | None = None
    expected_total_pages: int | None = None
    seen_identities: set[tuple[str, ...]] = set()

    while True:
        param = dict(base_payload or {})
        param["PageIndex"] = page_index
        param["PageSize"] = page_size
        payload = {"param": param}

        response = client.post(endpoint, payload)
        save_raw_response(module_name, page_index, response, settings.data_root, run_timestamp)
        if strict_pagination:
            raise_if_api_error(response, endpoint=endpoint)
            if not has_rows_container(response):
                raise ChanjetAPIError(
                    f"第 {page_index} 页响应缺少有效列表结构",
                    endpoint=endpoint,
                )
            current_page = extract_current_page(response)
            if current_page is not None and current_page != page_index:
                raise ChanjetAPIError(
                    f"请求第 {page_index} 页，T+ 返回第 {current_page} 页",
                    endpoint=endpoint,
                )
            total_count, total_pages = extract_pagination_totals(response)
            expected_total_count = _consistent_total(expected_total_count, total_count, "总行数", endpoint)
            expected_total_pages = _consistent_total(expected_total_pages, total_pages, "总页数", endpoint)

        rows = extract_rows(response)
        logger.info("第 %s 页：获取 %s 条", page_index, len(rows))
        if strict_pagination:
            _record_page_identities(rows, seen_identities, page_index, endpoint)
        rows_all.extend(rows)

        reached_reported_end = strict_pagination and expected_total_pages is not None and page_index >= expected_total_pages
        if len(rows) < page_size or reached_reported_end:
            if strict_pagination:
                if expected_total_count is not None and len(rows_all) != expected_total_count:
                    raise ChanjetAPIError(
                        f"分页行数不符：声明 {expected_total_count} 条，实际取得 {len(rows_all)} 条",
                        endpoint=endpoint,
                    )
                if expected_total_pages is not None and (
                    page_index < expected_total_pages or (expected_total_pages == 0 and rows)
                ):
                    raise ChanjetAPIError(
                        f"分页页数不符：声明 {expected_total_pages} 页，第 {page_index} 页提前结束",
                        endpoint=endpoint,
                    )
            break
        page_index += 1

    return rows_all


def _consistent_total(previous: int | None, current: int | None, label: str, endpoint: str) -> int | None:
    if current is None:
        return previous
    if previous is not None and current != previous:
        raise ChanjetAPIError(f"分页期间{label}从 {previous} 变为 {current}", endpoint=endpoint)
    return current


def _record_page_identities(rows: list[Any], seen: set[tuple[str, ...]], page: int, endpoint: str) -> None:
    for row in rows:
        if not isinstance(row, Mapping):
            raise ChanjetAPIError(f"第 {page} 页含无效 BOM 记录", endpoint=endpoint)
        identifier = str(row.get("ID") or row.get("id") or "").strip()
        code = str(row.get("Code") or row.get("code") or "").strip()
        version = str(row.get("Version") or row.get("version") or "").strip()
        if not identifier and not code:
            raise ChanjetAPIError(f"第 {page} 页含缺少编码与 ID 的 BOM", endpoint=endpoint)
        identity = (identifier, code, version)
        if identity in seen:
            raise ChanjetAPIError(f"第 {page} 页含重复 BOM，拒绝发布不完整分页", endpoint=endpoint)
        seen.add(identity)


def paginate_query_disabled_variants(
    *,
    client: Any,
    endpoint: str,
    module_name: str,
    settings: Settings,
    timestamp: str | None = None,
    annotate_missing_disabled: bool = False,
    dedupe_key_fields: tuple[str, ...] = ("ID", "Code"),
    extra_payload: dict[str, Any] | None = None,
    page_size: int | None = None,
    strict_pagination: bool = False,
) -> list[Any]:
    run_timestamp = timestamp or now_timestamp()
    rows_all: list[Any] = []

    for disabled_value, suffix, disabled_label in DEFAULT_DISABLED_FILTERS:
        rows = paginate_query(
            client=client,
            endpoint=endpoint,
            module_name=module_name,
            settings=settings,
            base_payload={**(extra_payload or {}), "Disabled": disabled_value},
            timestamp=f"{run_timestamp}_{suffix}",
            page_size=page_size,
            strict_pagination=strict_pagination,
        )
        if annotate_missing_disabled:
            rows = [_with_disabled_status(row, disabled_label) for row in rows]
        rows_all.extend(rows)

    return _dedupe_rows(rows_all, dedupe_key_fields)


def _with_disabled_status(row: Any, disabled_label: str) -> Any:
    if not isinstance(row, Mapping):
        return row
    copied = dict(row)
    if copied.get("Disabled") in (None, ""):
        copied["Disabled"] = disabled_label
    return copied


def _dedupe_rows(rows: list[Any], key_fields: tuple[str, ...]) -> list[Any]:
    seen: set[tuple[Any, ...]] = set()
    deduped: list[Any] = []
    for row in rows:
        key = _row_key(row, key_fields)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)
    return deduped


def _row_key(row: Any, key_fields: tuple[str, ...]) -> tuple[Any, ...]:
    if isinstance(row, Mapping):
        values = tuple(row.get(field) for field in key_fields)
        if any(value not in (None, "") for value in values):
            return ("fields", *values)
    return ("raw", repr(row))
