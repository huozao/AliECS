// compare-core.js — 配方对比核心算法（网站 + 微信小程序共享，单一事实源）。
// 权威源：AliECS services/public-web/formula/compare-core.js；
// 本文件是 weapp 副本，勿手改——改权威源后跑 `node scripts/sync-shared.mjs` 同步。
// 纯计算/纯格式化：零 DOM、零存储、零网络。兼容红线：禁 ?. / ?? / Intl（iOS JSCore）。
// 行为单测：weapp-lab tests/compare-core.test.js（node --test）。
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.CompareCore = factory();
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const DASH = '—';
  const ratio = (value) => Number.isFinite(Number(value)) ? `${(Number(value) * 100).toFixed(3)}%` : '';
  const ratioD = (value) => (!Number.isFinite(Number(value)) || Math.abs(Number(value)) < 0.000005) ? DASH : ratio(value);
  const fmtDelta = (value) => `${value > 0 ? '+' : ''}${(Number(value) * 100).toFixed(3)}%`;
  // Intl-free 千分位：十进制定点(6位)进位正确+尾零裁剪。极端边界与旧 Intl 实现可能有
  // 半位差异——网站与小程序共用本实现，两端一致性由构造保证，无跨端漂移。
  const formatQty = (value) => {
    const n = Number(value);
    if (!Number.isFinite(n)) return DASH;
    if (Math.abs(n) >= 1e21) return String(n);
    const fixed = n.toFixed(6);
    const parts = fixed.replace('-', '').split('.');
    const frac = parts[1].replace(/0+$/, '');
    const grouped = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ',');
    return (n < 0 && fixed.indexOf('-') === 0 ? '-' : '') + (frac ? `${grouped}.${frac}` : grouped);
  };
  const shortVersion = (value) => { const text = String(value || ''); return text.length > 18 ? text.replace('2026-', '26-') : text; };
  const rowKey = (row) => (row && row.historyId != null && row.historyId !== '')
    ? `${row.parentCode}|||${row.version}|||h:${row.historyId}`
    : `${row.parentCode}|||${row.version}`;
  const mode = (items) => {
    const counts = new Map();
    items.filter((item) => item !== '' && item != null).forEach((item) => counts.set(String(item), (counts.get(String(item)) || 0) + 1));
    const sorted = [...counts.entries()].sort((a, b) => b[1] - a[1]);
    return sorted.length ? sorted[0][0] : '';
  };
  const itemPrefix = (code) => String(code || '').slice(0, 3);
  const NON_DISABLED_VALUES = new Set(['', '0', '否', 'False', 'false']);
  const rowDisabled = (row) => !NON_DISABLED_VALUES.has(String((row && ('停用' in row ? row['停用'] : row.disabled)) || '').trim());

  function numberFromCell(value) {
    const text = String(value == null ? '' : value).trim();
    if (!text) return 0;
    const numeric = Number(text.replace('%', ''));
    if (!Number.isFinite(numeric)) return 0;
    return text.indexOf('%') >= 0 ? numeric / 100 : numeric;
  }

  function detailToCompareRow(row) {
    const rawHistoryId = row['修订ID'] != null && row['修订ID'] !== '' ? row['修订ID'] : row.history_id;
    const rawRevision = row['修订号'] != null && row['修订号'] !== '' ? row['修订号'] : row.revision;
    const historyStatus = String(row['历史状态'] || row.history_status || '');
    const isHistory = Boolean(
      row['是否历史'] === true || row['是否历史'] === 'true' || row['是否历史'] === 1 || row.is_history
      || historyStatus === 'superseded' || historyStatus === 'missing'
    );
    const parsedHistoryId = (rawHistoryId != null && rawHistoryId !== '' && Number.isFinite(Number(rawHistoryId))) ? Number(rawHistoryId) : null;
    const parsedRevision = (rawRevision != null && rawRevision !== '' && Number.isFinite(Number(rawRevision))) ? Number(rawRevision) : null;
    return {
      parentCode: String(row['父件编码'] || ''),
      parentName: String(row['父件名称'] || ''),
      version: String(row['版本号_子件'] || ''),
      itemCode: String(row['子件编码'] || ''),
      itemName: String(row['子件名称'] || ''),
      spec: String(row['规格型号_子件'] || ''),
      unit: String(row['计量单位_子件'] || ''),
      qty: numberFromCell(row['需用数量']),
      ratio: numberFromCell(row['比例']),
      defaultBOM: String(row['默认BOM'] || ''),
      disabled: String(row['停用'] || ''),
      historyId: parsedHistoryId,
      revision: parsedRevision,
      historyStatus: historyStatus,
      isHistory: isHistory,
      discoveredAt: String(row['发现时间'] || row.discovered_at || ''),
      changeType: String(row['变更类型'] || row.change_type || ''),
      archivedAt: String(row['归档时间'] || row.archived_at || ''),
      missingSince: String(row['源端未见时间'] || row.missing_since || ''),
    };
  }

  function majorityPatterns(rows) {
    return {
      parentCode: mode(rows.map((row) => row.parentCode)),
      itemLen: Number(mode(rows.map((row) => String(row.itemCode).length))) || 0,
      itemPrefix: mode(rows.map((row) => itemPrefix(row.itemCode))),
    };
  }
  function isSpecialParentCode(code, majority) {
    return Boolean(majority.parentCode && String(code) !== String(majority.parentCode));
  }
  function isSpecialItemCode(code, majority) {
    const text = String(code || '');
    return Boolean((majority.itemLen && text.length !== majority.itemLen) || (majority.itemPrefix && itemPrefix(text) !== majority.itemPrefix));
  }
  function codeTip(code, majority) {
    const text = String(code || '');
    const reasons = [];
    if (majority.itemLen && text.length !== majority.itemLen) reasons.push(`长度${text.length}位，多数为${majority.itemLen}位`);
    if (majority.itemPrefix && itemPrefix(text) !== majority.itemPrefix) reasons.push(`前缀${itemPrefix(text)}，多数前缀${majority.itemPrefix}`);
    return reasons.join('；');
  }

  function buildVersions(rows) {
    const map = new Map();
    rows.forEach((row) => {
      const key = rowKey(row);
      if (!map.has(key)) {
        map.set(key, {
          key,
          parentCode: row.parentCode,
          parentName: row.parentName,
          version: row.version,
          defaultBOM: '',
          disabled: '1',
          historyId: row.historyId != null ? row.historyId : null,
          revision: row.revision != null ? row.revision : null,
          historyStatus: row.historyStatus || '',
          isHistory: Boolean(row.isHistory),
          discoveredAt: row.discoveredAt || '',
          changeType: row.changeType || '',
          archivedAt: row.archivedAt || '',
          missingSince: row.missingSince || '',
          rows: [],
          maxRatio: 0,
        });
      }
      const version = map.get(key);
      version.rows.push(row);
      version.maxRatio = Math.max(version.maxRatio, row.ratio || 0);
      if (String(row.defaultBOM) === '1') version.defaultBOM = '1';
      if (!rowDisabled(row)) version.disabled = '0';
    });
    const versions = [...map.values()];
    const selectedKeys = new Set(versions.map((version) => version.key));
    const defaultVersion = versions.find((version) => !version.isHistory && version.defaultBOM === '1')
      || versions.find((version) => version.defaultBOM === '1')
      || versions.find((version) => !version.isHistory)
      || versions[0]
      || null;
    const enabledVersion = versions.find((version) => !version.isHistory && !rowDisabled(version))
      || versions.find((version) => !rowDisabled(version))
      || versions[versions.length - 1]
      || defaultVersion;
    const baseKey = defaultVersion ? defaultVersion.key : '';
    const targetCandidates = versions.filter((version) => version.key !== baseKey);
    const targetKeys = new Set((targetCandidates.length ? targetCandidates : [enabledVersion || defaultVersion]).filter(Boolean).map((version) => version.key));
    return { versions, selectedKeys, baseKey, targetKeys };
  }

  // sel = { versions, selectedKeys:Set, baseKey, targetKeys:Set }
  function selectedVersions(sel) {
    return sel.versions.filter((version) => sel.selectedKeys.has(version.key));
  }
  function baseVersion(sel) {
    return sel.versions.find((version) => version.key === sel.baseKey) || selectedVersions(sel)[0] || sel.versions[0] || null;
  }
  function normalizeTargets(sel) {
    const selected = selectedVersions(sel), selectedKeys = new Set(selected.map((version) => version.key)), base = baseVersion(sel);
    sel.targetKeys = new Set([...sel.targetKeys].filter((key) => selectedKeys.has(key)));
    if (base && selected.length > 1) sel.targetKeys.delete(base.key);
    if (!sel.targetKeys.size) {
      const fallback = selected.filter((version) => !base || version.key !== base.key);
      sel.targetKeys = new Set((fallback.length ? fallback : selected).map((version) => version.key));
    }
  }
  function targetVersions(sel) {
    const selected = selectedVersions(sel);
    if (!selected.length) return [];
    const base = baseVersion(sel);
    const explicit = selected.filter((version) => sel.targetKeys.has(version.key));
    if (explicit.length) return explicit;
    const fallback = selected.filter((version) => !base || version.key !== base.key);
    return fallback.length ? fallback : (base ? [base] : selected);
  }
  function isTargetVersion(sel, version) {
    return targetVersions(sel).some((target) => target.key === version.key);
  }
  const targetLabel = (version) => {
    const base = `${version.parentCode}｜${version.version || '-'}`;
    if (version && (version.isHistory || version.historyId != null) && version.revision != null) {
      return `${base} (R${version.revision})`;
    }
    return base;
  };
  function versionMaxRatio(sel, key) {
    const found = sel.versions.find((version) => version.key === key);
    return (found && found.maxRatio) || 1;
  }

  function itemFamily(row) {
    const text = (row.itemName || row.spec || row.itemCode).replace(/[0-9A-Za-z\-_\s（）()]/g, '');
    return `${row.unit}::${text.slice(0, 3) || row.itemCode.slice(0, 3)}`;
  }
  function buildCompareMatrix(queryRows, sel) {
    const map = new Map();
    queryRows.forEach((row) => {
      const key = rowKey(row);
      if (!sel.selectedKeys.has(key)) return;
      if (!map.has(row.itemCode)) map.set(row.itemCode, { itemCode: row.itemCode, itemName: row.itemName, spec: row.spec, unit: row.unit, family: itemFamily(row), cells: {} });
      map.get(row.itemCode).cells[key] = row;
    });
    return [...map.values()].sort((a, b) => a.itemCode.localeCompare(b.itemCode, 'zh-CN'));
  }
  function categoryHasReplacement(row, rows, target, sel) {
    const base = baseVersion(sel);
    if (!base || !target) return false;
    const peers = rows.filter((item) => item.family === row.family);
    if (peers.length < 2) return false;
    const baseCodes = peers.filter((item) => item.cells[base.key]).map((item) => item.itemCode).sort().join(',');
    const targetCodes = peers.filter((item) => item.cells[target.key]).map((item) => item.itemCode).sort().join(',');
    return Boolean(baseCodes && targetCodes && baseCodes !== targetCodes);
  }
  function rowStatusForTarget(row, rows, target, sel) {
    const base = baseVersion(sel);
    const baseCell = base ? row.cells[base.key] : null;
    const targetCell = target ? row.cells[target.key] : null;
    if (categoryHasReplacement(row, rows, target, sel) && (!baseCell || !targetCell)) return 'replace';
    if (!baseCell && targetCell) return 'add';
    if (baseCell && !targetCell) return 'del';
    if (baseCell && targetCell && Math.abs(targetCell.ratio - baseCell.ratio) > 0.000001) return 'change';
    const values = [baseCell ? baseCell.ratio : NaN, targetCell ? targetCell.ratio : NaN].filter(Number.isFinite);
    const unique = [...new Set(values.map((value) => value.toFixed(6)))];
    if (values.length && unique.length === 1) return 'same';
    if (!baseCell && !targetCell) return 'history';
    return 'same';
  }
  function rowStatus(row, rows, sel) {
    const targets = targetVersions(sel);
    if (!targets.length) return rowStatusForTarget(row, rows, baseVersion(sel), sel);
    const statuses = targets.map((target) => rowStatusForTarget(row, rows, target, sel));
    const priority = ['replace', 'add', 'del', 'change', 'same', 'history'];
    return priority.find((status) => statuses.includes(status)) || 'same';
  }
  const statusText = { change: '变更', replace: '替换', add: '新增', del: '删除', same: '一致', history: '历史' };
  const statusClass = { change: 'st-change', replace: 'st-replace', add: 'st-add', del: 'st-del', same: 'st-same', history: 'st-history' };
  const EXPORT_ST_ORDER = { replace: 0, add: 1, del: 2, change: 3, same: 4, history: 5 };
  const FILTER_LABELS = { all: '全部', diff: '仅差异', replace: '仅替换', adddel: '仅新增/删除', change: '仅比例变化', same: '仅一致' };
  function passCompareFilter(status, activeFilter) {
    return activeFilter === 'all' || (activeFilter === 'diff' && status !== 'same') || (activeFilter === 'replace' && status === 'replace') || (activeFilter === 'adddel' && (status === 'add' || status === 'del')) || (activeFilter === 'change' && status === 'change') || (activeFilter === 'same' && status === 'same');
  }
  const VIEW_DEFAULTS = { code: true, spec: true, qty: true, pct: true, arrow: true, delta: true, newTag: true, bar: true, insight: true };

  // 子件行排序。页面表格和导出 Excel 都走这一个函数——两边各排一次迟早会漂
  // （改这条之前：页面按 buildCompareMatrix 的编码序，Excel 按状态分组，同一份数据两种行序）。
  const SORT_KEYS = { default: '默认（状态分组）', code: '子件编码', name: '子件名称', ratio: '比例（目标配方）', family: '物料族' };
  const SORT_DEFAULT = { sortKey: 'default', sortDir: 'asc' };
  // 目标配方里的比例；该行在目标里没有就回落到基准，都没有则 NaN（排到最后）。
  function targetRatioGetter(sel) {
    const targets = targetVersions(sel), base = baseVersion(sel);
    return function (row) {
      for (let i = 0; i < targets.length; i += 1) {
        const cell = row.cells[targets[i].key];
        if (cell) return cell.ratio;
      }
      const baseCell = base ? row.cells[base.key] : null;
      return baseCell ? baseCell.ratio : NaN;
    };
  }
  function sortCompareRows(rows, args) {
    const options = args || {};
    const key = options.sortKey || 'default';
    const desc = options.sortDir === 'desc';
    const ratioOf = options.ratioOf || function () { return NaN; };
    const byCode = (a, b) => String(a.itemCode).localeCompare(String(b.itemCode), 'zh-CN');
    const byText = (field) => (a, b) => String(a[field] || '').localeCompare(String(b[field] || ''), 'zh-CN') || byCode(a, b);
    const orderOf = (st) => (st in EXPORT_ST_ORDER ? EXPORT_ST_ORDER[st] : 9);
    if (key === 'ratio') {
      // 无比例的行（包装袋、色粉包这类不计比例的）恒定压在最后，正倒序都不把它们翻上来。
      // 判据必须与 ratioD 显示 DASH 的阈值一致：detailToCompareRow 走 numberFromCell，
      // 空比例出来是 0 而不是 NaN，只判 isFinite 会把它们当成「占比 0」排进队列，倒序时翻到最前。
      const hasRatio = (row) => { const value = Number(ratioOf(row)); return Number.isFinite(value) && Math.abs(value) >= 0.000005; };
      const valued = rows.filter(hasRatio);
      const blank = rows.filter((row) => !hasRatio(row)).sort(byCode);
      valued.sort((a, b) => (Number(ratioOf(b)) - Number(ratioOf(a))) || byCode(a, b));
      if (desc) valued.reverse();
      return valued.concat(blank);
    }
    let cmp;
    if (key === 'code') cmp = byCode;
    else if (key === 'name') cmp = byText('itemName');
    else if (key === 'family') cmp = byText('family');
    else cmp = (a, b) => (orderOf(a.st) - orderOf(b.st)) || byCode(a, b);
    const sorted = [...rows].sort(cmp);
    return desc ? sorted.reverse() : sorted;
  }

  // 配方列（BOM 列）排序：以某一个子件行为基准，按该行的比例或数量给列排序。
  // 与 sortCompareRows 对称，同样只此一处——页面表格和导出 Excel 的列序必须同源。
  const COL_SORT_DEFAULT = { itemCode: '', dir: 'desc', metric: 'ratio' };
  function sortCompareColumns(versions, args) {
    const options = args || {};
    const itemCode = options.itemCode || '';
    if (!itemCode) return versions;
    const row = (options.rows || []).find((item) => String(item.itemCode) === String(itemCode));
    if (!row) return versions;
    const metric = options.metric === 'qty' ? 'qty' : 'ratio';
    const valueOf = (version) => {
      const cell = row.cells[version.key];
      return cell ? Number(cell[metric]) : NaN;
    };
    // 该配方不含此子件（cell 缺失），或含但该口径为 0（包装袋这类不计比例的），
    // 都恒定压在最后：正倒序都不该把「没有这个料」的配方翻到最前面。
    const has = (version) => { const value = valueOf(version); return Number.isFinite(value) && Math.abs(value) >= 0.000005; };
    const valued = versions.filter(has);
    const blank = versions.filter((version) => !has(version));
    valued.sort((a, b) => (valueOf(b) - valueOf(a)) || String(a.parentCode).localeCompare(String(b.parentCode), 'zh-CN'));
    if (options.dir === 'asc') valued.reverse();
    return valued.concat(blank);
  }

  const VERSION_SORT_DEFAULT = { sortKey: 'default', sortDir: 'asc' };
  function sortVersions(versions, args) {
    const options = args || {};
    const key = options.sortKey || 'default';
    const list = Array.isArray(versions) ? versions.slice() : [];
    if (key === 'default' || !key) return list;
    const desc = options.sortDir === 'desc';
    const cmpText = (a, b) => String(a || '').localeCompare(String(b || ''), 'zh-CN');
    const byCodeVer = (a, b) => cmpText(a.parentCode, b.parentCode) || cmpText(a.version, b.version);
    list.sort((a, b) => {
      let diff = 0;
      if (key === 'parentCode') diff = cmpText(a.parentCode, b.parentCode) || cmpText(a.version, b.version);
      else if (key === 'parentName') diff = cmpText(a.parentName, b.parentName) || byCodeVer(a, b);
      else if (key === 'version') diff = cmpText(a.version, b.version) || cmpText(a.parentCode, b.parentCode);
      else if (key === 'itemCount') diff = ((a.rows ? a.rows.length : 0) - (b.rows ? b.rows.length : 0)) || byCodeVer(a, b);
      else if (key === 'defaultBOM') diff = ((a.defaultBOM === '1' ? 1 : 0) - (b.defaultBOM === '1' ? 1 : 0)) || byCodeVer(a, b);
      else if (key === 'disabled') diff = ((rowDisabled(a) ? 1 : 0) - (rowDisabled(b) ? 1 : 0)) || byCodeVer(a, b);
      else diff = byCodeVer(a, b);
      return desc ? -diff : diff;
    });
    return list;
  }

  function applyQuickSelect(sel, quickMode) {
    const all = sel.versions.map((version) => version.key);
    if (quickMode === 'all') sel.selectedKeys = new Set(all);
    else if (quickMode === 'none') sel.selectedKeys = new Set();
    else if (quickMode === 'invert') sel.selectedKeys = new Set(all.filter((key) => !sel.selectedKeys.has(key)));
    else if (quickMode === 'default') sel.selectedKeys = new Set(sel.versions.filter((version) => version.defaultBOM === '1').map((version) => version.key));
    else if (quickMode === 'activeDefault') sel.selectedKeys = new Set(sel.versions.filter((version) => !rowDisabled(version) || version.defaultBOM === '1').map((version) => version.key));
    if (!sel.selectedKeys.has(sel.baseKey)) {
      const first = sel.versions.find((version) => sel.selectedKeys.has(version.key));
      sel.baseKey = first ? first.key : '';
    }
    normalizeTargets(sel);
  }

  function buildComparePayload(args) {
    const query = args.query, activeFilter = args.activeFilter, view = args.view, queryRows = args.queryRows, sel = args.sel, majority = args.majority;
    const selected = selectedVersions(sel);
    if (!selected.length) return null;
    const base = baseVersion(sel), targets = targetVersions(sel);
    if (!base || !targets.length) return null;
    const rowsAll = buildCompareMatrix(queryRows, sel);
    const ordered = sortCompareColumns(selected, Object.assign({ rows: rowsAll }, args.colSort || {}));
    const rows = sortCompareRows(
      rowsAll.map((row) => Object.assign({}, row, { st: rowStatus(row, rowsAll, sel) })).filter((row) => passCompareFilter(row.st, activeFilter)),
      { sortKey: args.sortKey, sortDir: args.sortDir, ratioOf: targetRatioGetter(sel) },
    );
    return {
      query,
      filter_label: FILTER_LABELS[activeFilter] || activeFilter,
      file_id: args.fileId || null,
      default_bom: args.defaultBom || 'all',
      include_history: Boolean(args.includeHistory),
      view,
      versions: ordered.map((version) => ({
        label: targetLabel(version),
        code: version.parentCode,
        version: version.version || '',
        is_base: version.key === base.key,
        is_target: targets.some((target) => target.key === version.key),
        history_id: version.historyId != null ? version.historyId : null,
        revision: version.revision != null ? version.revision : null,
        is_history: Boolean(version.isHistory),
        history_status: version.historyStatus || '',
        discovered_at: version.discoveredAt || null,
      })),
      rows: rows.map((row) => ({
        status: row.st,
        item_code: row.itemCode,
        item_name: row.itemName,
        spec: row.spec || '',
        unit: row.unit || '',
        code_warn: isSpecialItemCode(row.itemCode, majority),
        cells: ordered.map((version) => {
          const cell = row.cells[version.key];
          if (!cell) return null;
          const baseCell = row.cells[base.key];
          const isBase = version.key === base.key;
          const isTarget = targets.some((target) => target.key === version.key);
          return {
            ratio: cell.ratio,
            qty: cell.qty,
            delta: (!isBase && isTarget && baseCell) ? cell.ratio - baseCell.ratio : null,
            is_new: Boolean(!isBase && isTarget && !baseCell),
          };
        }),
      })),
    };
  }

  return {
    DASH, ratio, ratioD, fmtDelta, formatQty, shortVersion, rowKey, mode, itemPrefix, rowDisabled,
    numberFromCell, detailToCompareRow, majorityPatterns, isSpecialParentCode, isSpecialItemCode, codeTip,
    buildVersions, selectedVersions, baseVersion, normalizeTargets, targetVersions, isTargetVersion, targetLabel, versionMaxRatio,
    itemFamily, buildCompareMatrix, categoryHasReplacement, rowStatusForTarget, rowStatus,
    statusText, statusClass, EXPORT_ST_ORDER, FILTER_LABELS, passCompareFilter, VIEW_DEFAULTS,
    SORT_KEYS, SORT_DEFAULT, sortCompareRows, targetRatioGetter,
    COL_SORT_DEFAULT, sortCompareColumns,
    VERSION_SORT_DEFAULT, sortVersions,
    applyQuickSelect, buildComparePayload,
  };
}));
