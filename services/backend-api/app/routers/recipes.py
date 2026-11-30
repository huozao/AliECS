"""配方域：配方查询、成本核算、BOM同步请求、查询结果导出下载与缓存预热。"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid

from contextlib import closing
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.core import _conn, require_login, require_permission
from app.business_audit import sha256_file, write_business_audit
from app.recipes.bom_query import (
    CHILD_SEARCH_LIMIT,
    calculate_recipe_costs,
    export_path_for_id,
    load_detail_from_workbook,
    locate_recipe_source,
    new_export_path,
    query_recipe_workbook,
    recipe_cost_export_filename,
    recipe_export_dir,
    recipe_raw_export_filename,
    save_recipe_cost_workbook,
    save_recipe_human_workbook,
    save_recipe_workbook,
    search_child_items,
)
from app.recipes.compare_export import compare_export_filename, save_compare_workbook
from app.recipes.price_lookup import latest_purchase_prices, latest_sales_prices


router = APIRouter()

_ALLOWED_DEFAULT_BOM_VALUES = {"", "1", "0", "all", "全部", "none", "不筛选", "disabled", "enabled", "history", "all_history", "with_history"}
_HISTORY_SCOPE_VALUES = {"history", "all_history", "with_history"}


class RecipeQueryRequest(BaseModel):
    query: str = Field(min_length=1, max_length=100)
    default_bom: str = "all"
    include_disabled: bool = True
    include_history: bool = False
    history_ids: list[int] = Field(default_factory=list, max_length=500)
    # 按子件反查：非空时 query 只作展示/文件名，匹配改成「先按子件编码精确定位配方版本，再取整本配方」。
    # 不复用 query 文本传父件编码：query 是子串匹配（HYD-419 会带出 HYD-4197）且只有 100 字符。
    child_codes: list[str] = Field(default_factory=list, max_length=500)
    child_match: str = Field(default="any", pattern="^(any|all)$")


class ChildSearchRequest(BaseModel):
    keyword: str = Field(min_length=1, max_length=100)
    default_bom: str = "all"
    include_disabled: bool = True
    include_history: bool = False


class RecipeCostRequest(RecipeQueryRequest):
    manual_prices: dict[str, float | None] = Field(default_factory=dict)
    simulated_quantities: dict[str, float] = Field(default_factory=dict)


class ManualPricePatchItem(BaseModel):
    scope_type: str = Field(pattern="^(material|sales|other_cost)$")
    scope_key: str = Field(min_length=1, max_length=200)
    price: float | None = Field(default=None, ge=0)


class ManualPricesPatchRequest(BaseModel):
    items: list[ManualPricePatchItem] = Field(default_factory=list, max_length=2000)


class CompareCell(BaseModel):
    ratio: float | None = None
    qty: float | None = None
    delta: float | None = None
    is_new: bool = False


class CompareVersion(BaseModel):
    label: str = Field(max_length=200)
    code: str = Field(default="", max_length=100)
    version: str = Field(default="", max_length=100)
    is_base: bool = False
    is_target: bool = False
    history_id: int | None = None
    revision: int | None = None
    is_history: bool = False
    history_status: str = Field(default="", max_length=40)
    discovered_at: str | None = Field(default=None, max_length=80)


class CompareRow(BaseModel):
    status: str = Field(max_length=20)
    item_code: str = Field(max_length=100)
    item_name: str = Field(default="", max_length=200)
    spec: str = Field(default="", max_length=200)
    unit: str = Field(default="", max_length=40)
    code_warn: bool = False
    cells: list[CompareCell | None]


class CompareExportRequest(BaseModel):
    """对比表导出：前端把呈现态原样传来，后端只渲染 xlsx（对比逻辑唯一事实源在前端）。"""

    query: str = Field(default="", max_length=100)
    filter_label: str = Field(default="全部", max_length=20)
    file_id: str | None = Field(default=None, max_length=64)
    default_bom: str = Field(default="all", max_length=40)
    include_history: bool = False
    versions: list[CompareVersion] = Field(min_length=1, max_length=60)
    rows: list[CompareRow] = Field(max_length=5000)
    view: dict[str, bool] = Field(default_factory=dict)


def _has_db_configured() -> bool:
    return bool(os.getenv("DATABASE_URL", "").strip())


def _resolve_live_user(user: dict[str, Any]) -> dict[str, Any]:
    """当 token 带 uid 且配置了数据库时，实时读取用户启用状态与最新 RBAC 角色/权限，使撤销权限立即生效。"""
    uid = user.get("uid", user.get("id"))
    if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0 and _has_db_configured():
        try:
            with closing(_conn()) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT status, is_admin FROM users WHERE id = %s", (uid,))
                    row = cur.fetchone()
                    if not row or row[0] != "active":
                        raise HTTPException(status_code=403, detail="当前功能不可用。")
                    is_admin = bool(row[1])
                    cur.execute(
                        """
                        SELECT r.code
                        FROM roles r
                        JOIN user_roles ur ON ur.role_id = r.id
                        WHERE ur.user_id = %s
                        ORDER BY r.id
                        """,
                        (uid,),
                    )
                    roles = [r[0] for r in cur.fetchall()]
                    cur.execute(
                        """
                        SELECT DISTINCT p.code
                        FROM permissions p
                        JOIN role_permissions rp ON rp.permission_id = p.id
                        JOIN user_roles ur ON ur.role_id = rp.role_id
                        WHERE ur.user_id = %s
                        ORDER BY p.code
                        """,
                        (uid,),
                    )
                    permissions = [p[0] for p in cur.fetchall()]
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=503, detail="权限校验服务暂不可用。") from exc

        if is_admin and "admin" not in roles:
            roles.append("admin")
        if is_admin and "admin.access" not in permissions:
            permissions.append("admin.access")
        resolved = dict(user)
        resolved["roles"] = roles
        resolved["permissions"] = permissions
        return resolved
    return user


def _has_permission(user: dict[str, Any], permission: str) -> bool:
    roles = user.get("roles", [])
    permissions = user.get("permissions", [])
    return "admin" in roles or "admin.access" in permissions or permission in permissions


def _can_read_recipe_history(user: dict[str, Any]) -> bool:
    enabled = os.getenv("RECIPE_HISTORY_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
    return enabled and _has_permission(user, "formula.history.read")


def _require_recipe_history(user: dict[str, Any]) -> None:
    if not _can_read_recipe_history(user):
        raise HTTPException(status_code=403, detail="当前功能不可用。")


def _require_live_permission(permission: str, user: dict[str, Any]) -> dict[str, Any]:
    live_user = _resolve_live_user(user)
    return require_permission(permission, live_user)


def _validate_default_bom(value: str | None) -> str:
    normalized = str(value or "").strip()
    if normalized.lower() not in _ALLOWED_DEFAULT_BOM_VALUES:
        raise HTTPException(status_code=400, detail="不支持的 BOM 范围参数。")
    return normalized


def _is_history_scope_value(value: str | None) -> bool:
    return str(value or "").strip().lower() in _HISTORY_SCOPE_VALUES


def _wants_history_access(
    *,
    default_bom: str | None = None,
    include_history: bool = False,
    history_ids: list[int] | None = None,
) -> bool:
    return bool(include_history or _is_history_scope_value(default_bom) or (history_ids and len(history_ids) > 0))


def _owner_identity(user: dict[str, Any]) -> tuple[int | None, str]:
    uid = user.get("uid", user.get("id"))
    owner_uid = int(uid) if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0 else None
    owner_sub = str(user.get("username") or user.get("sub") or "").strip()
    return owner_uid, owner_sub


def _assert_context_owner(context: dict[str, Any], user: dict[str, Any]) -> None:
    cur_uid, cur_sub = _owner_identity(user)
    ctx_uid = context.get("owner_uid")
    ctx_sub = str(context.get("owner_sub") or "").strip()
    if ctx_uid is not None:
        if cur_uid != int(ctx_uid):
            raise HTTPException(status_code=403, detail="当前功能不可用。")
    elif ctx_sub:
        if cur_sub != ctx_sub:
            raise HTTPException(status_code=403, detail="当前功能不可用。")


def _tplus_bom_sync_request_dir() -> Path:
    return Path(os.getenv("TPLUS_BOM_SYNC_REQUEST_DIR", "/tmp/aliecs-tplus-sync-requests"))


def _create_tplus_bom_sync_request(requested_by: str | None) -> dict[str, Any]:
    request_dir = _tplus_bom_sync_request_dir()
    request_dir.mkdir(parents=True, exist_ok=True)
    request_id = uuid.uuid4().hex
    payload = {
        "id": request_id,
        "provider": "chanjet",
        "module": "bom",
        "mode": "manual_bom_full_include_disabled",
        "include_disabled": True,
        "requested_by": requested_by or "",
        "requested_at": int(time.time()),
    }
    (request_dir / f"{request_id}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return {"id": request_id, "status": "pending", "mode": payload["mode"]}


# 查询结果导出文件延迟生成：查询时只记录上下文，用户真正点「下载原始明细」时才写 xlsx
# （save_recipe_workbook 约 2.3s，绝大多数查询并不会下载，没必要每次都写）。
# 同时持久化到 {file_id}.meta.json，绑定用户、权限标记与冻结修订 ID，防止进程重启丢约束或查后同步篡改。
_RECIPE_QUERY_CONTEXT: dict[str, dict[str, object]] = {}
_RECIPE_QUERY_CONTEXT_MAX = 256


def _meta_path_for_id(file_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", file_id):
        raise ValueError("invalid file id")
    return recipe_export_dir() / f"{file_id}.meta.json"


def _remember_recipe_query(
    file_id: str,
    body: RecipeQueryRequest,
    *,
    user: dict[str, Any],
    include_history: bool,
    history_ids: list[int],
) -> None:
    owner_uid, owner_sub = _owner_identity(user)
    ctx: dict[str, object] = {
        "owner_uid": owner_uid,
        "owner_sub": owner_sub,
        "query": body.query,
        "default_bom": body.default_bom,
        "include_disabled": body.include_disabled,
        "include_history": include_history,
        "history_ids": list(history_ids),
        "child_codes": list(body.child_codes),
        "child_match": body.child_match,
    }
    _RECIPE_QUERY_CONTEXT[file_id] = ctx
    while len(_RECIPE_QUERY_CONTEXT) > _RECIPE_QUERY_CONTEXT_MAX:
        _RECIPE_QUERY_CONTEXT.pop(next(iter(_RECIPE_QUERY_CONTEXT)))
    try:
        _meta_path_for_id(file_id).write_text(json.dumps(ctx, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _load_recipe_query_context(file_id: str) -> dict[str, object] | None:
    ctx = _RECIPE_QUERY_CONTEXT.get(file_id)
    if ctx is not None:
        return ctx
    meta_path = _meta_path_for_id(file_id)
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                _RECIPE_QUERY_CONTEXT[file_id] = loaded
                return loaded
        except Exception:
            return None
    return None


def _latest_bom_sync_run() -> dict[str, Any] | None:
    """产出当前 BOM 文件的那次同步：最近一次成功产出 bom 的 run（scheduled_full 或手动 bom）。
    若全量任务中个别非 BOM 边缘模块报错，只要 BOM 自身成功导出，依然关联该次实际产出 run。任何异常降级为 None。"""
    try:
        with closing(_conn()) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, module, mode, status, finished_at, detail_json
                    FROM integration_sync_runs
                    WHERE provider = 'chanjet'
                      AND (
                          status = 'success'
                          OR (
                              detail_json IS NOT NULL
                              AND NOT (COALESCE(detail_json->'failed_modules', '[]'::jsonb) ? 'bom')
                              AND EXISTS (
                                  SELECT 1 FROM jsonb_array_elements_text(COALESCE(detail_json->'export_files', '[]'::jsonb)) AS f
                                  WHERE f LIKE 'bom_%.xlsx'
                              )
                          )
                      )
                      AND module IN ('all', 'bom')
                    ORDER BY finished_at DESC NULLS LAST, id DESC
                    LIMIT 1
                    """
                )
                row = cur.fetchone()
                if not row:
                    return None
                run_status = row[3]
                # 若 BOM 模块自身成功产出，前台呈现的 BOM 来源状态为 success
                if run_status != "success":
                    run_status = "success"
                return {
                    "id": row[0],
                    "module": row[1],
                    "mode": row[2],
                    "status": run_status,
                    "finished_at": str(row[4]) if row[4] else None,
                }
    except Exception:
        return None


# ── 配方/价格缓存预热 ──────────────────────────────────────────────
_RECIPE_WARM_INTERVAL = max(15, int(os.getenv("RECIPE_CACHE_WARM_INTERVAL", "45")))


def warm_recipe_caches() -> None:
    try:
        load_detail_from_workbook(locate_recipe_source())
    except Exception:
        pass
    try:
        latest_purchase_prices()
        latest_sales_prices()
    except Exception:
        pass


def _recipe_cache_warm_loop() -> None:
    while True:
        warm_recipe_caches()
        time.sleep(_RECIPE_WARM_INTERVAL)


@router.on_event("startup")
def _start_recipe_cache_warmer() -> None:
    if os.getenv("RECIPE_CACHE_WARM", "1") != "1":
        return
    threading.Thread(target=_recipe_cache_warm_loop, name="recipe-cache-warmer", daemon=True).start()


def _optional_recipe_source(*, allow_missing_when_history: bool = False) -> Path | None:
    try:
        return locate_recipe_source()
    except FileNotFoundError:
        if allow_missing_when_history and _has_db_configured():
            return None
        raise


@router.get("/v1/recipes/capabilities")
def recipe_capabilities(user: dict[str, Any] = Depends(require_login)) -> dict[str, Any]:
    live_user = _resolve_live_user(user)
    return {
        "can_read": _has_permission(live_user, "formula.read"),
        "can_read_history": _can_read_recipe_history(live_user),
        "can_calculate_cost": _has_permission(live_user, "formula.cost.calculate"),
    }


@router.post("/v1/recipes/query")
def recipe_query(request: Request, body: RecipeQueryRequest, user: dict[str, Any] = Depends(require_login)) -> dict[str, Any]:
    live_user = _require_live_permission("formula.read", user)
    _validate_default_bom(body.default_bom)
    use_history = _wants_history_access(
        default_bom=body.default_bom,
        include_history=body.include_history,
        history_ids=body.history_ids,
    )
    if use_history:
        _require_recipe_history(live_user)
    try:
        source_path = _optional_recipe_source(allow_missing_when_history=use_history)
        result = _query_for(body, source_path)
        file_id, _output_path = new_export_path()
        frozen_history_ids = list(body.history_ids) if body.history_ids else (result.history_ids if use_history else [])
        _remember_recipe_query(
            file_id,
            body,
            user=live_user,
            include_history=use_history,
            history_ids=frozen_history_ids,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="BOM 输入文件未找到") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"配方查询失败：{type(exc).__name__}") from exc

    response = {
        "query": body.query,
        "source_file": source_path.name if source_path is not None else "tplus_bom_history",
        "source_sync": _latest_bom_sync_run(),
        "match_count": result.match_count,
        "recipe_count": result.recipe_count,
        "default_bom": result.default_bom,
        "include_disabled": result.include_disabled,
        "include_history": use_history,
        "history_ids": frozen_history_ids,
        "file_id": file_id,
        "download_url": f"/v1/recipes/download/{file_id}",
        "preview": result.preview_rows(limit=5000),
    }
    write_business_audit(
        user=live_user, request=request, action="formula.query", resource_type="formula",
        query={"query": body.query, "default_bom": body.default_bom, "include_disabled": body.include_disabled,
               "include_history": use_history, "history_ids": frozen_history_ids,
               "child_codes": list(body.child_codes), "child_match": body.child_match},
        result_count=result.recipe_count,
    )
    return response


@router.post("/v1/recipes/children/search")
def recipe_children_search(request: Request, body: ChildSearchRequest, user: dict[str, Any] = Depends(require_login)) -> dict[str, Any]:
    """按关键字罗列候选子件，供用户勾选后反查配方。只出候选，不出配方——反查在 /v1/recipes/query 用 child_codes 完成。"""
    live_user = _require_live_permission("formula.read", user)
    _validate_default_bom(body.default_bom)
    use_history = _wants_history_access(default_bom=body.default_bom, include_history=body.include_history)
    if use_history:
        _require_recipe_history(live_user)
    try:
        source_path = _optional_recipe_source(allow_missing_when_history=use_history)
        items, truncated = search_child_items(
            source_path,
            keyword=body.keyword,
            default_bom=body.default_bom,
            include_disabled=body.include_disabled,
            include_history=use_history,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="BOM 输入文件未找到") from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"子件查询失败：{type(exc).__name__}") from exc

    write_business_audit(
        user=live_user, request=request, action="formula.children.search", resource_type="formula",
        query={"keyword": body.keyword, "default_bom": body.default_bom, "include_disabled": body.include_disabled, "include_history": use_history},
        result_count=len(items),
    )
    return {
        "keyword": body.keyword,
        "source_file": source_path.name if source_path is not None else "tplus_bom_history",
        "item_count": len(items),
        "truncated": truncated,
        "limit": CHILD_SEARCH_LIMIT,
        "include_history": use_history,
        "items": items,
    }


def _query_for(body: RecipeQueryRequest, source_path: Path | None):
    """三个入口（查询/成本/成本导出）共用的一次查询，参数各写一份必然漏传 child_codes / history_ids。"""
    use_history = _wants_history_access(
        default_bom=body.default_bom,
        include_history=body.include_history,
        history_ids=body.history_ids,
    )
    return query_recipe_workbook(
        source_path,
        query_text=body.query,
        default_bom=body.default_bom,
        include_disabled=body.include_disabled,
        child_codes=body.child_codes,
        child_match=body.child_match,
        include_history=use_history,
        history_ids=list(body.history_ids) if body.history_ids else None,
    )


def _recipe_price_maps() -> tuple[dict[str, dict[str, object]], dict[str, dict[str, object]]]:
    """最新采购/销售价格映射；任何读取异常都降级为空，不影响成本核算。"""
    try:
        return latest_purchase_prices(), latest_sales_prices()
    except Exception:
        return {}, {}


def _empty_manual_price_store() -> dict[str, dict[str, dict[str, object]]]:
    return {"material": {}, "sales": {}, "other_cost": {}}


def _load_db_manual_prices() -> dict[str, dict[str, dict[str, object]]]:
    """从 Postgres 读取团队共享的手动价格；未配置 DATABASE_URL 或缺表时优雅降级为空。"""
    store = _empty_manual_price_store()
    if not os.getenv("DATABASE_URL", "").strip():
        return store
    try:
        with closing(_conn()) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT scope_type, scope_key, price, updated_by, updated_at
                    FROM formula_manual_prices
                    """
                )
                rows = cur.fetchall()
    except Exception:
        return store
    for scope_type, scope_key, price, updated_by, updated_at in rows:
        if scope_type not in store or not scope_key or price is None:
            continue
        store[scope_type][str(scope_key)] = {
            "price": float(price),
            "updated_by": str(updated_by or ""),
            "updated_at": updated_at.isoformat() if updated_at else "",
        }
    return store


def _save_db_manual_prices(items: list[ManualPricePatchItem], *, updated_by: str) -> int:
    if not items or not os.getenv("DATABASE_URL", "").strip():
        return 0
    changed = 0
    with closing(_conn()) as conn:
        with conn.cursor() as cur:
            for item in items:
                key = item.scope_key.strip()
                if not key:
                    continue
                if item.price is None:
                    cur.execute(
                        "DELETE FROM formula_manual_prices WHERE scope_type = %s AND scope_key = %s",
                        (item.scope_type, key),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO formula_manual_prices (scope_type, scope_key, price, updated_by, updated_at)
                        VALUES (%s, %s, %s, %s, NOW())
                        ON CONFLICT (scope_type, scope_key) DO UPDATE
                        SET price = EXCLUDED.price,
                            updated_by = EXCLUDED.updated_by,
                            updated_at = NOW()
                        """,
                        (item.scope_type, key, float(item.price), updated_by),
                    )
                changed += 1
        conn.commit()
    return changed


def _merged_manual_material_prices(
    db_store: dict[str, dict[str, dict[str, object]]],
    request_prices: dict[str, float | None],
) -> dict[str, float]:
    merged: dict[str, float] = {
        key: float(meta["price"])
        for key, meta in (db_store.get("material") or {}).items()
        if meta.get("price") is not None
    }
    for key, value in (request_prices or {}).items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = float(value)
    return merged


@router.get("/v1/recipes/manual-prices")
def get_recipe_manual_prices(user: dict[str, Any] = Depends(require_login)) -> dict[str, Any]:
    _require_live_permission("formula.cost.calculate", user)
    return {"manual_prices_store": _load_db_manual_prices()}


@router.put("/v1/recipes/manual-prices")
def put_recipe_manual_prices(
    request: Request,
    body: ManualPricesPatchRequest,
    user: dict[str, Any] = Depends(require_login),
) -> dict[str, Any]:
    live_user = _require_live_permission("formula.cost.calculate", user)
    actor = str(live_user.get("username") or live_user.get("sub") or "")
    try:
        updated = _save_db_manual_prices(body.items, updated_by=actor)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"手动价格保存失败：{type(exc).__name__}") from exc
    write_business_audit(
        user=live_user,
        request=request,
        action="formula.cost.manual_prices.update",
        resource_type="formula",
        result_count=updated,
        detail={"scopes": sorted({item.scope_type for item in body.items})},
    )
    return {"updated": updated, "manual_prices_store": _load_db_manual_prices()}


@router.post("/v1/recipes/cost")
def recipe_cost(request: Request, body: RecipeCostRequest, user: dict[str, Any] = Depends(require_login)) -> dict[str, Any]:
    live_user = _require_live_permission("formula.cost.calculate", user)
    _validate_default_bom(body.default_bom)
    use_history = _wants_history_access(
        default_bom=body.default_bom,
        include_history=body.include_history,
        history_ids=body.history_ids,
    )
    if use_history:
        _require_recipe_history(live_user)
    try:
        source_path = _optional_recipe_source(allow_missing_when_history=use_history)
        result = _query_for(body, source_path)
        purchase_prices, sales_prices = _recipe_price_maps()
        db_manual = _load_db_manual_prices()
        merged_manual = _merged_manual_material_prices(db_manual, body.manual_prices)
        recipes = calculate_recipe_costs(
            result,
            manual_prices=merged_manual,
            simulated_quantities=body.simulated_quantities,
            purchase_prices=purchase_prices,
            sales_prices=sales_prices,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="BOM 输入文件未找到") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"配方成本核算失败：{type(exc).__name__}") from exc

    frozen_history_ids = list(body.history_ids) if body.history_ids else (result.history_ids if use_history else [])
    response = {
        "query": body.query,
        "source_file": source_path.name if source_path is not None else "tplus_bom_history",
        "recipe_count": len(recipes),
        "default_bom": result.default_bom,
        "include_disabled": result.include_disabled,
        "include_history": use_history,
        "history_ids": frozen_history_ids,
        "cost_price_basis": "current_latest",
        "manual_price_count": len(merged_manual),
        "simulated_quantity_count": len(body.simulated_quantities),
        "manual_prices_store": db_manual,
        "recipes": recipes,
    }
    write_business_audit(
        user=live_user, request=request, action="formula.cost.calculate", resource_type="formula",
        query={"query": body.query, "default_bom": body.default_bom, "include_disabled": body.include_disabled,
               "include_history": use_history, "history_ids": frozen_history_ids},
        result_count=len(recipes), detail={"manual_price_count": len(merged_manual), "simulated_quantity_count": len(body.simulated_quantities)},
    )
    return response


@router.post("/v1/recipes/cost/export")
def recipe_cost_export(request: Request, body: RecipeCostRequest, user: dict[str, Any] = Depends(require_login)) -> FileResponse:
    live_user = _require_live_permission("formula.cost.calculate", user)
    _validate_default_bom(body.default_bom)
    use_history = _wants_history_access(
        default_bom=body.default_bom,
        include_history=body.include_history,
        history_ids=body.history_ids,
    )
    if use_history:
        _require_recipe_history(live_user)
    try:
        source_path = _optional_recipe_source(allow_missing_when_history=use_history)
        result = _query_for(body, source_path)
        purchase_prices, sales_prices = _recipe_price_maps()
        db_manual = _load_db_manual_prices()
        merged_manual = _merged_manual_material_prices(db_manual, body.manual_prices)
        recipes = calculate_recipe_costs(
            result,
            manual_prices=merged_manual,
            simulated_quantities=body.simulated_quantities,
            purchase_prices=purchase_prices,
            sales_prices=sales_prices,
        )
        _file_id, output_path = new_export_path()
        save_recipe_cost_workbook(output_path, recipes)
        filename = recipe_cost_export_filename(recipes, body.query)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="BOM 输入文件未找到") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"配方成本核算导出失败：{type(exc).__name__}") from exc

    write_business_audit(
        user=live_user, request=request, action="formula.cost.export", resource_type="formula_export",
        resource_id=output_path.name, query={"query": body.query, "include_history": use_history, "history_ids": list(body.history_ids)},
        result_count=len(recipes), file_sha256=sha256_file(output_path), required=True,
    )
    return FileResponse(
        output_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=filename,
    )


def _compare_versions_require_history_in_db(versions: list[CompareVersion]) -> bool:
    """当客户端无 history 权限且剥除历史字段时，兜底核查版本是否仅存在于历史表而非当前有效表。"""
    if not _has_db_configured():
        return False
    pairs = [
        (str(v.code or "").strip(), str(v.version or "").strip())
        for v in versions
        if str(v.code or "").strip()
    ]
    if not pairs:
        return False
    try:
        with closing(_conn()) as conn:
            with conn.cursor() as cur:
                for code, ver in pairs:
                    cur.execute(
                        """
                        SELECT EXISTS(
                            SELECT 1 FROM tplus_bom_records
                            WHERE missing_since IS NULL
                              AND COALESCE(NULLIF(BTRIM(raw_json->>'Code'), ''), NULLIF(BTRIM(raw_json->>'code'), ''), '') = %s
                              AND COALESCE(NULLIF(BTRIM(raw_json->>'Version'), ''), NULLIF(BTRIM(raw_json->>'version'), ''), '') = %s
                        ) AS in_current,
                        EXISTS(
                            SELECT 1 FROM tplus_bom_history
                            WHERE bom_code = %s AND bom_version = %s
                        ) AS in_history
                        """,
                        (code, ver, code, ver),
                    )
                    row = cur.fetchone()
                    if row and (not bool(row[0])) and bool(row[1]):
                        return True
    except Exception:
        return False
    return False


@router.post("/v1/recipes/compare/export")
def recipe_compare_export(request: Request, body: CompareExportRequest, user: dict[str, Any] = Depends(require_login)) -> FileResponse:
    live_user = _require_live_permission("formula.read", user)
    _validate_default_bom(body.default_bom)

    ctx_is_history = False
    if body.file_id:
        try:
            ctx = _load_recipe_query_context(body.file_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if ctx is not None:
            _assert_context_owner(ctx, live_user)
            ctx_is_history = bool(ctx.get("include_history") or ctx.get("history_ids"))

    version_has_history_meta = any(
        v.history_id is not None
        or v.is_history
        or str(v.history_status or "").strip().lower() in {"superseded", "missing", "history"}
        or (v.revision is not None and v.revision > 1)
        or bool(str(v.discovered_at or "").strip())
        for v in body.versions
    )
    use_history = (
        body.include_history
        or _is_history_scope_value(body.default_bom)
        or ctx_is_history
        or version_has_history_meta
    )
    if not use_history and not _can_read_recipe_history(live_user):
        if _compare_versions_require_history_in_db(body.versions):
            use_history = True
    if use_history:
        _require_recipe_history(live_user)

    for row in body.rows:
        if len(row.cells) != len(body.versions):
            raise HTTPException(status_code=400, detail="行的单元格数量与版本列数不一致。")
    try:
        _file_id, output_path = new_export_path()
        save_compare_workbook(output_path, body.model_dump())
        filename = compare_export_filename(body.query)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"对比表导出失败：{type(exc).__name__}") from exc
    write_business_audit(
        user=live_user, request=request, action="formula.compare.export", resource_type="formula_export",
        resource_id=output_path.name, query={"query": body.query, "filter": body.filter_label, "include_history": use_history},
        result_count=len(body.rows), file_sha256=sha256_file(output_path), required=True,
    )
    return FileResponse(
        output_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=filename,
    )


@router.post("/v1/recipes/sync-bom")
def recipe_sync_bom(user: dict[str, Any] = Depends(require_login)) -> dict[str, Any]:
    live_user = _require_live_permission("formula.read", user)
    try:
        request = _create_tplus_bom_sync_request(live_user.get("sub"))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"BOM 同步请求创建失败：{type(exc).__name__}") from exc
    return {
        **request,
        "module": "bom",
        "include_disabled": True,
        "message": "已请求同步 T+ 物料清单 BOM；默认全量包含停用配方。",
    }


@router.get("/v1/recipes/download/{file_id}")
def recipe_download(request: Request, file_id: str, sheet: str | None = None, user: dict[str, Any] = Depends(require_login)) -> FileResponse:
    live_user = _require_live_permission("formula.read", user)
    if sheet not in (None, "", "human"):
        raise HTTPException(status_code=400, detail="不支持的 sheet 参数，目前仅支持 human。")
    human_only = sheet == "human"
    try:
        path = export_path_for_id(file_id, variant="human" if human_only else "")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    context = _load_recipe_query_context(file_id)
    if context is not None:
        _assert_context_owner(context, live_user)
        ctx_history_ids = [int(x) for x in (context.get("history_ids") or []) if str(x).isdigit()]
        ctx_use_history = bool(
            context.get("include_history")
            or _is_history_scope_value(str(context.get("default_bom") or ""))
            or ctx_history_ids
        )
        if ctx_use_history:
            _require_recipe_history(live_user)
    else:
        # 上下文缺失时不可直接放行磁盘残留文件，防止绕过用户绑定与历史权限校验
        raise HTTPException(status_code=404, detail="下载文件已过期，请重新查询后再下载。")

    if not path.is_file():
        try:
            ctx_history_ids = [int(x) for x in (context.get("history_ids") or []) if str(x).isdigit()]
            ctx_use_history = bool(
                context.get("include_history")
                or _is_history_scope_value(str(context.get("default_bom") or ""))
                or ctx_history_ids
            )
            source_path = _optional_recipe_source(allow_missing_when_history=ctx_use_history)
            result = query_recipe_workbook(
                source_path,
                query_text=str(context["query"]),
                default_bom=str(context["default_bom"]),
                include_disabled=bool(context["include_disabled"]),
                child_codes=list(context.get("child_codes") or []),
                child_match=str(context.get("child_match") or "any"),
                include_history=ctx_use_history,
                history_ids=ctx_history_ids or None,
            )
            if human_only:
                save_recipe_human_workbook(path, result)
            else:
                save_recipe_workbook(path, result)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"导出文件生成失败：{type(exc).__name__}") from exc
    filename = recipe_raw_export_filename(str(context["query"]) if context else None, human_only=human_only)
    write_business_audit(
        user=live_user, request=request, action="formula.download", resource_type="formula_export",
        resource_id=file_id, query={"sheet": "human" if human_only else "full", "include_history": bool(context.get("include_history"))},
        file_sha256=sha256_file(path), required=True,
    )
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=filename,
    )
