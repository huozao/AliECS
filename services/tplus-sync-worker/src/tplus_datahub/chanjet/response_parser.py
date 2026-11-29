from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tplus_datahub.core.exceptions import ChanjetAPIError

ROOT_KEYS = ("Result", "Data", "Value", "result", "data")
LIST_KEYS = ("Rows", "rows", "List", "list", "Items", "items", "Records", "records", "Data", "data")
_OK_CODES = {"0", "200", "ok", "success"}
_ERROR_MSG_KEYS = ("messages", "Messages", "message", "Message", "msg", "Msg", "error", "Error", "detail", "Detail")
_TOTAL_COUNT_KEYS = ("TotalCount", "totalCount", "RecordCount", "recordCount", "Total", "total", "TotalRows", "totalRows")
_TOTAL_PAGE_KEYS = ("TotalPage", "totalPage", "TotalPages", "totalPages", "PageCount", "pageCount", "Pages", "pages")


def extract_rows(response: Any) -> list[Any]:
    if isinstance(response, list):
        return response
    if not isinstance(response, dict):
        return []

    for key in LIST_KEYS:
        value = response.get(key)
        if isinstance(value, list):
            return value

    for key in ROOT_KEYS:
        if key in response:
            rows = extract_rows(response[key])
            if rows:
                return rows
            if response[key] == []:
                return []

    return []


def has_rows_container(response: Any) -> bool:
    """判断响应体是否包含合法的列表容器（哪怕列表为空），用于区分「正常空页」与「畸形/非列表响应」。"""
    if isinstance(response, list):
        return True
    if not isinstance(response, Mapping):
        return False
    for key in LIST_KEYS:
        if isinstance(response.get(key), list):
            return True
    for key in ROOT_KEYS:
        if key in response and has_rows_container(response[key]):
            return True
    return False


def _first_message(node: Mapping[str, Any]) -> str:
    for key in _ERROR_MSG_KEYS:
        val = node.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def raise_if_api_error(response: Any, *, endpoint: str = "") -> None:
    """识别 HTTP 200 下 T+ / 网关返回的业务错误载荷，防止被误当作空分页结束。"""
    if response is None or isinstance(response, list):
        return
    if not isinstance(response, Mapping):
        raise ChanjetAPIError(
            f"接口返回了非预期的响应类型：{type(response).__name__}",
            endpoint=endpoint,
        )

    for node in _iter_mapping_nodes(response):
        code = node.get("code") if "code" in node else node.get("Code")
        if code is not None and str(code).strip() != "":
            normalized = str(code).strip().lower()
            if normalized not in _OK_CODES:
                msg = _first_message(node) or _first_message(response) or f"错误码 {code}"
                raise ChanjetAPIError(
                    f"T+ 返回业务错误（code={code}）：{msg}",
                    endpoint=endpoint,
                    business_message=msg,
                )

        if node.get("success") is False or node.get("Success") is False:
            msg = _first_message(node) or _first_message(response) or "success=false"
            raise ChanjetAPIError(
                f"T+ 返回失败：{msg}",
                endpoint=endpoint,
                business_message=msg,
            )

        for err_key in ("error", "Error", "errors", "Errors"):
            err_val = node.get(err_key)
            if err_val not in (None, "", [], {}):
                msg = err_val if isinstance(err_val, str) else (_first_message(node) or str(err_val))
                raise ChanjetAPIError(
                    f"T+ 返回错误：{msg}",
                    endpoint=endpoint,
                    business_message=str(msg),
                )


def _iter_mapping_nodes(root: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    nodes: list[Mapping[str, Any]] = [root]
    for key in ROOT_KEYS:
        val = root.get(key)
        if isinstance(val, Mapping):
            nodes.append(val)
    return nodes


def _parse_non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 and value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def extract_pagination_totals(response: Any) -> tuple[int | None, int | None]:
    """从分页响应中提取 (total_count, total_pages)，缺失时对应返回 None。"""
    if not isinstance(response, Mapping):
        return None, None
    total_count: int | None = None
    total_pages: int | None = None
    for node in _iter_mapping_nodes(response):
        if total_count is None:
            for key in _TOTAL_COUNT_KEYS:
                parsed = _parse_non_negative_int(node.get(key))
                if parsed is not None:
                    total_count = parsed
                    break
        if total_pages is None:
            for key in _TOTAL_PAGE_KEYS:
                parsed = _parse_non_negative_int(node.get(key))
                if parsed is not None:
                    total_pages = parsed
                    break
    return total_count, total_pages


def extract_current_page(response: Any) -> int | None:
    if isinstance(response, Mapping):
        for node in _iter_mapping_nodes(response):
            for key in ("CurrentPage", "currentPage", "PageIndex", "pageIndex"):
                value = _parse_non_negative_int(node.get(key))
                if value is not None:
                    return value
    return None
