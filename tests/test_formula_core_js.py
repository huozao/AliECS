from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path


FORMULA_DIR = Path(__file__).resolve().parents[1] / "services" / "public-web" / "formula"
COST_CORE = FORMULA_DIR / "cost-core.js"
COMPARE_CORE = FORMULA_DIR / "compare-core.js"

# cost-core.js / compare-core.js 都是纯计算模块（零 DOM/存储/网络），可以直接在 node 里 require 出来断言。
# 本仓没有 node 测试基建，CI 只跑 unittest——所以用 Python 驱动 node，node 不在 PATH 时跳过，
# 契约层面的兜底断言仍留在 test_formula_frontend.py。
HARNESS = r"""
const assert = require('assert');
const CostCore = require(process.argv[process.argv.length - 2]);
const CompareCore = require(process.argv[process.argv.length - 1]);
const out = [];
function check(name, fn) { fn(); out.push(name); }

// 对比表排序的共用样本：目标版本 T、基准版本 B；BAG1 是不计比例的包装袋（ratio 为 0）。
function mkRows() {
  return [
    { itemCode: 'CHG1', itemName: '沉淀硫酸钡', family: 'kg::沉淀硫', st: 'change', cells: { T: { ratio: 0.1 }, B: { ratio: 0.3 } } },
    { itemCode: 'ADD1', itemName: '钛白粉', family: 'kg::钛白粉', st: 'add', cells: { T: { ratio: 0.5 } } },
    { itemCode: 'DEL1', itemName: 'ABS树脂', family: 'kg::树脂', st: 'del', cells: { B: { ratio: 0.2 } } },
    { itemCode: 'BAG1', itemName: '有字包装袋', family: '条::有字包', st: 'same', cells: { T: { ratio: 0 }, B: { ratio: 0 } } },
  ];
}
const ratioOf = (row) => (row.cells.T ? row.cells.T.ratio : (row.cells.B ? row.cells.B.ratio : NaN));

check('profit_metrics_both_calibers', () => {
  const m = CostCore.profitMetrics({ salesPrice: 17, cost: 12.88, otherCost: 0.8 });
  assert.ok(Math.abs(m.profit - 3.32) < 1e-9);
  assert.ok(Math.abs(m.margin - 3.32 / 17) < 1e-12);
  assert.ok(Math.abs(m.markup - 3.32 / 12.88) < 1e-12);
});

check('profit_metrics_null_when_no_sales_price', () => {
  const m = CostCore.profitMetrics({ salesPrice: null, cost: 12.88, otherCost: 0 });
  assert.strictEqual(m.margin, null);
  assert.strictEqual(m.markup, null);
  assert.strictEqual(m.profit, null);
});

check('profit_metrics_zero_denominators_are_null_not_zero', () => {
  const zeroSales = CostCore.profitMetrics({ salesPrice: 0, cost: 5, otherCost: 0 });
  assert.strictEqual(zeroSales.margin, null);
  assert.ok(Math.abs(zeroSales.markup - (-1)) < 1e-12);
  const zeroCost = CostCore.profitMetrics({ salesPrice: 10, cost: 0, otherCost: 0 });
  assert.strictEqual(zeroCost.markup, null);
  assert.ok(Math.abs(zeroCost.margin - 1) < 1e-12);
});

check('profit_metrics_negative_is_kept', () => {
  const m = CostCore.profitMetrics({ salesPrice: 10, cost: 12, otherCost: 1 });
  assert.ok(m.profit < 0 && m.margin < 0);
});

check('tooltip_contains_formulas_for_all_three_calibers', () => {
  const text = CostCore.profitTooltipText({ salesPrice: 17, systemCost: 13.2, currentCost: 12.88, simulatedCost: 12.6, otherCost: 0.8 });
  ['系统毛利率', '系统加成率', '当前毛利率', '当前加成率', '模拟毛利率', '模拟加成率'].forEach((label) => assert.ok(text.includes(label), label));
  assert.ok(text.includes('其他综合成本'));
});

check('tooltip_explains_missing_sales_price', () => {
  const text = CostCore.profitTooltipText({ salesPrice: null, currentCost: 12.88, otherCost: 0 });
  assert.ok(text.includes('没有销售价记录'));
});

check('sort_compare_columns_orders_by_one_row_and_parks_missing_last', () => {
  const versions = [{ key: 'A', parentCode: 'PA' }, { key: 'B', parentCode: 'PB' }, { key: 'C', parentCode: 'PC' }];
  const rows = [{ itemCode: 'C001', itemName: '树脂', cells: { A: { ratio: 0.10, qty: 5 }, B: { ratio: 0.30, qty: 1 } } }];
  const desc = CompareCore.sortCompareColumns(versions, { rows, itemCode: 'C001', dir: 'desc', metric: 'ratio' });
  assert.deepStrictEqual(desc.map((v) => v.key), ['B', 'A', 'C']);
  const asc = CompareCore.sortCompareColumns(versions, { rows, itemCode: 'C001', dir: 'asc', metric: 'ratio' });
  // C 不含该子件，升序也不该翻到最前
  assert.deepStrictEqual(asc.map((v) => v.key), ['A', 'B', 'C']);
  // 按数量是另一套序：A 的数量更大
  const byQty = CompareCore.sortCompareColumns(versions, { rows, itemCode: 'C001', dir: 'desc', metric: 'qty' });
  assert.deepStrictEqual(byQty.map((v) => v.key), ['A', 'B', 'C']);
});

check('sort_compare_columns_is_identity_without_a_basis_row', () => {
  const versions = [{ key: 'A', parentCode: 'PA' }, { key: 'B', parentCode: 'PB' }];
  assert.deepStrictEqual(CompareCore.sortCompareColumns(versions, { rows: [], itemCode: '' }), versions);
  // 基准子件在当前表里找不到时保持原序，而不是把列清空
  assert.deepStrictEqual(CompareCore.sortCompareColumns(versions, { rows: [], itemCode: 'GONE' }), versions);
});

check('sort_compare_columns_parks_zero_ratio_rows_last', () => {
  const versions = [{ key: 'A', parentCode: 'PA' }, { key: 'B', parentCode: 'PB' }];
  // 包装袋这类不计比例的子件：cell 在但 ratio=0，正倒序都不该被翻上来
  const rows = [{ itemCode: 'BAG', itemName: '包装袋', cells: { A: { ratio: 0, qty: 1 }, B: { ratio: 0.2, qty: 1 } } }];
  const asc = CompareCore.sortCompareColumns(versions, { rows, itemCode: 'BAG', dir: 'asc', metric: 'ratio' });
  assert.deepStrictEqual(asc.map((v) => v.key), ['B', 'A']);
});

check('build_cost_matrix_unions_and_sorts', () => {
  const recipes = [
    { key: 'A', lines: [{ child_code: 'C200', child_name: '色粉', spec: '', unit: 'g' }, { child_code: 'C100', child_name: '树脂', spec: 'S', unit: 'kg' }] },
    { key: 'B', lines: [{ child_code: 'C300', child_name: '助剂', spec: 'T', unit: 'kg' }, { child_code: 'C100', child_name: '树脂', spec: 'S', unit: 'kg' }] },
    { key: 'C', lines: [{ child_code: 'ZZZ', child_name: '未选中', spec: '', unit: 'kg' }] },
  ];
  const rows = CostCore.buildCostMatrix(recipes, new Set(['A', 'B']));
  assert.deepStrictEqual(rows.map((r) => r.child_code), ['C100', 'C200', 'C300']);
  assert.deepStrictEqual(Object.keys(rows[0].cells).sort(), ['A', 'B']);
  assert.deepStrictEqual(Object.keys(rows[1].cells), ['A']);
});

check('recompute_matches_backend_formula', () => {
  const recipe = { lines: [
    { child_code: 'C100', quantity: 20, cost_unit_factor: 1, excluded: false, cost_by_batch: false, ratio: 0.8, system_price: 3, system_amount: 2.4 },
    { child_code: 'C200', quantity: 5000, cost_unit_factor: 0.001, excluded: false, cost_by_batch: false, ratio: 0.2, system_price: 4, system_amount: 0.8 },
    { child_code: 'BAG', quantity: 40, cost_unit_factor: 1, excluded: true, cost_by_batch: true, ratio: 0, system_price: 1, system_amount: 1.6 },
    { child_code: 'COLOR', quantity: 1, cost_unit_factor: 1, excluded: true, cost_by_batch: false, ratio: 0, system_price: 50, system_amount: 0 },
  ] };
  CostCore.recomputeRecipeCosts(recipe, { C100: 5, BAG: 1.5, COLOR: 99 }, { BAG: 50, COLOR: 3 });
  // 主料分母 = 20kg + 5kg = 25kg；包装袋当前分价 = 40*1.5/25 = 2.4，模拟分价 = 50*1.5/25 = 3.0；色粉包恒为 0
  assert.ok(Math.abs(recipe.current_total - (0.8 * 5 + 0.2 * 4 + 2.4)) < 1e-12);
  assert.ok(Math.abs(recipe.simulated_total - (0.8 * 5 + 0.2 * 4 + 3.0)) < 1e-12);
  const bag = recipe.lines[2];
  const color = recipe.lines[3];
  assert.strictEqual(bag.simulated_ratio, 0);
  assert.ok(Math.abs(bag.current_amount - 2.4) < 1e-12);
  assert.ok(Math.abs(bag.simulated_amount - 3.0) < 1e-12);
  assert.strictEqual(color.current_amount, 0);
  assert.strictEqual(color.simulated_amount, 0);
  assert.ok(Math.abs(recipe.lines[0].simulated_ratio - 0.8) < 1e-12);
  const tip = CostCore.profitTooltipText({ salesPrice: 10, systemCost: 4.8, currentCost: 7.2, simulatedCost: 7.8, otherCost: 0.5 });
  assert.ok(tip.includes('包装袋按锅分摊成本'));
  assert.ok(tip.includes('色粉包'));
});

check('best_worst_needs_two_distinct_values', () => {
  assert.deepStrictEqual(CostCore.bestWorstIndexes([5, 5, 5], true), { best: -1, worst: -1 });
  assert.deepStrictEqual(CostCore.bestWorstIndexes([5, null], true), { best: -1, worst: -1 });
  assert.deepStrictEqual(CostCore.bestWorstIndexes([9, 3, 7], true), { best: 1, worst: 0 });
  assert.deepStrictEqual(CostCore.bestWorstIndexes([9, 3, 7], false), { best: 0, worst: 1 });
});

check('sort_default_groups_by_status', () => {
  const rows = mkRows();
  const order = CompareCore.sortCompareRows(rows, { sortKey: 'default', ratioOf }).map((r) => r.itemCode);
  assert.deepStrictEqual(order, ['ADD1', 'DEL1', 'CHG1', 'BAG1']);
});

check('sort_by_code_and_reverse', () => {
  const rows = mkRows();
  const asc = CompareCore.sortCompareRows(rows, { sortKey: 'code', ratioOf }).map((r) => r.itemCode);
  const desc = CompareCore.sortCompareRows(rows, { sortKey: 'code', sortDir: 'desc', ratioOf }).map((r) => r.itemCode);
  assert.deepStrictEqual(asc, [...asc].sort());
  assert.deepStrictEqual(desc, [...asc].reverse());
});

check('sort_by_ratio_keeps_zero_ratio_rows_last_in_both_directions', () => {
  // 回归：包装袋等不计比例的行 ratio 是 0（numberFromCell 把空值转 0）而不是 NaN。
  // 只判 isFinite 会把它们当成「占比 0」排进队列，倒序时翻到最前。
  const rows = mkRows();
  const asc = CompareCore.sortCompareRows(rows, { sortKey: 'ratio', ratioOf }).map((r) => r.itemCode);
  const desc = CompareCore.sortCompareRows(rows, { sortKey: 'ratio', sortDir: 'desc', ratioOf }).map((r) => r.itemCode);
  assert.strictEqual(asc[asc.length - 1], 'BAG1');
  assert.strictEqual(desc[desc.length - 1], 'BAG1');
  assert.strictEqual(asc[0], 'ADD1');       // 0.5 最大
  assert.strictEqual(desc[0], 'CHG1');      // 0.1 最小
});

check('sort_by_ratio_falls_back_to_base_when_missing_in_target', () => {
  // 目标里被删掉的物料若没有回落，会全掉到最后，比例排序就看不出它原来占多少
  const rows = mkRows();
  const order = CompareCore.sortCompareRows(rows, { sortKey: 'ratio', ratioOf }).map((r) => r.itemCode);
  assert.ok(order.indexOf('DEL1') < order.indexOf('CHG1'));
});

check('sort_by_family_groups_replaceable_items', () => {
  const rows = mkRows();
  const order = CompareCore.sortCompareRows(rows, { sortKey: 'family', ratioOf }).map((r) => r.itemCode);
  assert.strictEqual(order.length, 4);
  assert.ok(order.indexOf('BAG1') === 0 || order.indexOf('BAG1') === 3);
});

check('history_revisions_use_stable_history_id_and_keep_active_default_as_base', () => {
  const rawRows = [
    { '父件编码': 'SYN-1', '父件名称': '合成料', '版本号_子件': 'V1', '子件编码': 'C1', '子件名称': '主料', '规格型号_子件': 'S', '计量单位_子件': 'kg', '需用数量': 9, '比例': 0.9, '默认BOM': '1', '停用': '0', '修订ID': '101', '修订号': '1', '历史状态': 'superseded', '是否历史': true, '发现时间': '' },
    { '父件编码': 'SYN-1', '父件名称': '合成料', '版本号_子件': 'V1', '子件编码': 'C1', '子件名称': '主料', '规格型号_子件': 'S', '计量单位_子件': 'kg', '需用数量': 8, '比例': 0.8, '默认BOM': '1', '停用': '0', '修订ID': '102', '修订号': '2', '历史状态': 'current', '是否历史': false, '发现时间': '2026-11-29T08:00:00Z' },
  ];
  const rows = rawRows.map(CompareCore.detailToCompareRow);
  assert.notStrictEqual(CompareCore.rowKey(rows[0]), CompareCore.rowKey(rows[1]));
  const sel = CompareCore.buildVersions(rows);
  assert.strictEqual(sel.versions.length, 2);
  // 默认基准应优先落在现行修订上，而非已经被替换的历史修订
  assert.strictEqual(sel.baseKey, CompareCore.rowKey(rows[1]));
  const payload = CompareCore.buildComparePayload({
    query: 'SYN-1',
    activeFilter: 'all',
    view: CompareCore.VIEW_DEFAULTS,
    queryRows: rows,
    sel,
    majority: CompareCore.majorityPatterns(rows),
    fileId: 'f'.repeat(32),
    defaultBom: 'all',
    includeHistory: true,
  });
  assert.strictEqual(payload.include_history, true);
  assert.strictEqual(payload.file_id, 'f'.repeat(32));
  assert.deepStrictEqual(payload.versions.map((v) => v.history_id), [101, 102]);
  assert.deepStrictEqual(payload.versions.map((v) => v.revision), [1, 2]);
});

check('sort_versions_by_attributes', () => {
  const versions = [
    { key: 'B', parentCode: 'P02', parentName: '乙', version: 'V2', defaultBOM: '0', disabled: '1', rows: [1] },
    { key: 'A', parentCode: 'P01', parentName: '甲', version: 'V1', defaultBOM: '1', disabled: '0', rows: [1, 2, 3] },
  ];
  assert.deepStrictEqual(CompareCore.sortVersions(versions, { sortKey: 'parentCode', sortDir: 'asc' }).map((v) => v.key), ['A', 'B']);
  assert.deepStrictEqual(CompareCore.sortVersions(versions, { sortKey: 'itemCount', sortDir: 'desc' }).map((v) => v.key), ['A', 'B']);
  assert.deepStrictEqual(CompareCore.sortVersions(versions, { sortKey: 'itemCount', sortDir: 'asc' }).map((v) => v.key), ['B', 'A']);
  assert.deepStrictEqual(CompareCore.sortVersions(versions, { sortKey: 'disabled', sortDir: 'asc' }).map((v) => v.key), ['A', 'B']);
});

check('sort_cost_recipes_parks_missing_sales_and_margin_last', () => {
  const recipes = [
    { key: 'R1', parent_code: 'P01', version: 'V1', current_total: 12, sales_price: 20, lines: [1] },
    { key: 'R2', parent_code: 'P02', version: 'V1', current_total: 10, sales_price: null, lines: [1, 2] },
    { key: 'R3', parent_code: 'P03', version: 'V1', current_total: 15, sales_price: 18, lines: [1, 2, 3] },
  ];
  const byCostAsc = CostCore.sortCostRecipes(recipes, { sortKey: 'current_total', sortDir: 'asc' }).map((r) => r.key);
  assert.deepStrictEqual(byCostAsc, ['R2', 'R1', 'R3']);
  const bySalesAsc = CostCore.sortCostRecipes(recipes, { sortKey: 'sales_price', sortDir: 'asc' }).map((r) => r.key);
  const bySalesDesc = CostCore.sortCostRecipes(recipes, { sortKey: 'sales_price', sortDir: 'desc' }).map((r) => r.key);
  assert.deepStrictEqual(bySalesAsc, ['R3', 'R1', 'R2']);
  assert.deepStrictEqual(bySalesDesc, ['R1', 'R3', 'R2']);
});

console.log(JSON.stringify(out));
"""


class FormulaCoreJsTests(unittest.TestCase):
    def test_cost_core_pure_functions(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node 不在 PATH，跳过 cost-core.js 算法断言")
        result = subprocess.run(
            [node, "-e", HARNESS, "--", str(COST_CORE), str(COMPARE_CORE)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(0, result.returncode, msg=result.stderr[-2000:])
        passed = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(20, len(passed), msg=f"实际通过：{passed}")


if __name__ == "__main__":
    unittest.main()
