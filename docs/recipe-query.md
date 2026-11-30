# Recipe Query

The recipe query feature lets an authenticated user enter a formula code, parent item code, or parent name and generate a downloadable T+ BOM review workbook.

Troubleshooting, business-semantic pitfalls, and hot-patch steps live in `docs/runbooks/formula.md` (Chinese). This file documents the contract; that one documents the traps.

## Data Source

`backend-api` first reads the latest confirmed workbook from `RECIPE_ACTIVE_BOM_DIR`, default `/app/recipe-active-bom`. If no confirmed file exists, it falls back to the latest workbook from `RECIPE_BOM_INPUT_DIR`, default `/app/tplus-output/excel`. In local and production compose the fallback path is backed by the `tplus-sync-worker` output mounted read-only.

The source workbook may contain either:

- merged detail sheet `父件子件明细_提取`, or
- T+ export sheets `物料清单` and `子件明细`.

When querying with history scope (`include_history=true`, `default_bom="history"`, or explicit `history_ids`), `backend-api` also reads the append-only PostgreSQL archive `tplus_bom_history` (`0065_tplus_bom_history.sql` + `0068_tplus_bom_history_lifecycle.sql`) and merges active records with archived/missing revisions without duplicating the current active version.

No real source workbook belongs in Git.

## Query Behavior & Scope Contract

- `GET /v1/recipes/capabilities` requires login and returns real-time RBAC flags (`can_read`, `can_read_history`, `can_calculate_cost`).
- `POST /v1/recipes/query` requires login and `formula.read`, or admin permissions.
- Existing scope values remain unchanged when `include_history` and `history_ids` are omitted:
  - `default_bom=all` includes all current BOM versions, including disabled rows if the source workbook contains them.
  - `default_bom=1` filters to current default BOM rows.
  - `include_disabled=false` excludes rows whose `停用` value indicates disabled.
- History scope (`include_history=true`, `default_bom="history"`, or non-empty `history_ids`):
  - Requires **both** `formula.read` (or `formula.cost.calculate` on `/cost` and `/cost/export`) **and** `formula.history.read` (or admin).
  - Returns full formulas keyed by stable `修订ID` (`tplus_bom_history.id`), allowing multiple historical revisions of the same `(parent_code, version)` to coexist with independent component ratios, cost tabs, and comparison columns.
  - Exposes revision metadata (`修订ID`, `修订号`, `历史状态` in `current`/`disabled`/`superseded`/`missing`, `是否历史`, `发现时间` with empty/null preserved as unknown, `变更类型`, `同步批次`).
- Query output includes match count, recipe count, source workbook name, `include_history`, `history_ids`, preview rows, a generated `file_id`, and a download URL.

## Reverse Lookup by Child Item

Added 2026-08-24. Finding "which formulas use this raw material" is a two-step flow, not a single query.

- `POST /v1/recipes/children/search` takes `{keyword, default_bom, include_disabled, include_history}` and lists candidate child items: `child_code`, `child_name`, `spec`, `unit`, `recipe_count` (distinct version/revision pairs using it). Sorted by `recipe_count` descending, capped at `CHILD_SEARCH_LIMIT` (200) with a `truncated` flag. Requires `formula.read`, plus `formula.history.read` when history scope is requested.
- `POST /v1/recipes/query` accepts optional `child_codes: list[str]` and `child_match: "any" | "all"`. When `child_codes` is non-empty the `query` field is display-only (audit trail and export filename) and does not participate in matching.
- Child codes are matched **exactly**, never as substrings, and the result contains **whole formulas** — every line of every matching version/revision, not only the matching lines.
- `child_match="all"` requires a single formula version (or historical revision) to contain every selected child. Interchangeable materials never co-occur, so `all` returns nothing for same-family selections; see the runbook.
- `RecipeCostRequest` extends `RecipeQueryRequest`, so `/v1/recipes/cost` and `/v1/recipes/cost/export` follow the same reverse-lookup and history scope (`include_history`, `history_ids`) automatically. Historical cost is calculated against current latest purchase/sales prices for structural reference. The deferred download context (`_RECIPE_QUERY_CONTEXT` + `{file_id}.meta.json`) stores `child_codes`, `child_match`, `include_history`, `history_ids`, and the owner identity so deferred workbook generation remains stable even if a new T+ sync runs after the query.

- `POST /v1/recipes/cost` and `POST /v1/recipes/cost/export` evaluate recipe costs using `tplus_latest_prices` merged with the latest price export Excel workbooks, plus team-shared manual overrides stored in `formula_manual_prices`.
- `GET /v1/recipes/manual-prices` and `PUT /v1/recipes/manual-prices` read and persist team-shared manual prices (`material`, `sales`, `other_cost`), requiring `formula.cost.calculate`.

## Manual BOM Sync

- The homepage `手动同步配方` button calls `POST /v1/recipes/sync-bom`.
- This endpoint only creates a T+ BOM sync request file under `TPLUS_BOM_SYNC_REQUEST_DIR`; it does not run a broad full-system sync from the web request.
- `tplus-sync-worker` polls the same request directory and runs `job_sync_bom` when a request is present.
- `job_sync_bom` uses the BOM sync defaults, which query both enabled and disabled BOM rows.

## Reconciliation Active BOM

- `/health/` shows BOM snapshot differences with added, removed, and changed child rows.
- When an admin confirms a diff with the current or previous snapshot, `backend-api` creates a new active workbook named like `bom_20260606_061353.xlsx`.
- The confirmation response includes the generated filename, and later recipe queries prefer that active workbook.
- Historical diffs that are older than an accepted diff are marked `superseded`, so they no longer remain in the pending review list.

## Downloaded Workbook

`GET /v1/recipes/download/{file_id}` returns the generated workbook. The workbook includes:

- `配方表_人眼版`
- `横向对比_矩阵`
- `父件子件明细_提取`
- `版本父件分组合计`

Generated files and `.meta.json` context files are temporary runtime outputs under `RECIPE_EXPORT_DIR`.

## Security Boundary

- The API never returns local source paths, only the source file name.
- Download IDs must be service-generated 32-character hex IDs.
- All recipe endpoints enforce real-time RBAC checks against PostgreSQL when `uid` and `DATABASE_URL` are present, so revoking `formula.history.read` (or `formula.read` / `formula.cost.calculate`) takes effect immediately even for non-expired tokens or previously generated `file_id` downloads.
- Query contexts (`{file_id}.meta.json`) bind `owner_uid` / `owner_sub` and `include_history` / `history_ids`; another user cannot download the `file_id`, and `/v1/recipes/compare/export` rejects historical version metadata, missing-only DB versions, or history `file_id` contexts if the caller lacks `formula.history.read`.
- Passing `history_ids`, `include_history=true`, or `default_bom="history"` cannot be bypassed by omitting or rewriting client scope fields.
- The backend reads T+ output and `tplus_bom_history` read-only and does not call Chanjet APIs from this route.
- Manual BOM sync requests contain no Chanjet tokens or secrets.
- Do not commit generated workbooks, raw BOM data, real tokens, or local env files.

## Validation

```bash
python -m pytest -q tests/test_backend_recipes.py tests/test_recipe_query.py tests/test_recipe_price_lookup.py tests/test_formula_frontend.py tests/test_formula_core_js.py
docker compose -f local/docker-compose.local.yml config
```

Frontend contracts are asserted as string checks in `tests/test_formula_frontend.py`; pure functions in `compare-core.js` / `cost-core.js` run under node via `tests/test_formula_core_js.py`.
