'use strict';

const inventoryPageSize = 10;
const inventoryRequests = new WeakMap();
const inventoryColors = ['one', 'two', 'three', 'other'];

function inventorySize(bytes) {
  if (bytes === null) return '未采集';
  let value = Number(bytes);
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB', 'EB'];
  let index = 0;
  while (value >= 1000 && index < units.length - 1) { value /= 1000; index++; }
  return `${value.toLocaleString('zh-CN', {maximumFractionDigits: index ? 2 : 0})} ${units[index]}`;
}

function inventoryTotals(libraries) {
  let known = 0, files = 0, bytes = 0n;
  for (const library of libraries) {
    known += library.known;
    files += library.files;
    if (library.bytes !== null) bytes += library.bytes;
  }
  return {files, known, bytes: known || !files ? bytes : null, count: libraries.length};
}

function inventorySorted(items, key, descending) {
  return [...items].sort((a, b) => {
    const left = a[key], right = b[key];
    if (left === null || right === null) {
      if (left !== right) return left === null ? 1 : -1;
    } else if (left !== right) {
      return (left < right ? -1 : 1) * (descending ? -1 : 1);
    }
    return a.name.localeCompare(b.name, 'zh-CN') || a.id.localeCompare(b.id);
  });
}

function inventoryShare(value, total) {
  return total > 0n ? Number(value * 10000n / total) / 100 : 0;
}

function inventoryComposition(libraries, total) {
  if (!total) return '';
  const ordered = inventorySorted(libraries.filter(library => library.bytes > 0n), 'bytes', true);
  const top = ordered.slice(0, 3).map(({name, bytes}) => ({name, bytes}));
  if (ordered.length > 3) top.push({name: '其他库', bytes: ordered.slice(3).reduce((sum, row) => sum + row.bytes, 0n)});
  return `<div class="kg-inventory-composition"><p class="kg-inventory-label">已知容量构成</p>
    <div class="kg-inventory-stack" aria-hidden="true">${top.map(({bytes}, i) => `<span class="kg-inventory-color-${inventoryColors[i]}" style="flex-grow:${Number(bytes)}"></span>`).join('')}</div>
    <ul class="kg-inventory-legend">${top.map(({name, bytes}, i) => `<li><span class="kg-inventory-color-${inventoryColors[i]}" aria-hidden="true"></span>${esc(name)} ${Math.round(inventoryShare(bytes, total))}%</li>`).join('')}</ul></div>`;
}

function mountKnowledgeInventory(container, data) {
  const departments = data.departments.map(({id, name, libraries}) => {
    const rows = libraries.map(row => ({...row, department: name, bytes: row.bytes === null ? null : BigInt(row.bytes)}));
    return {id, name, libraries: rows, ...inventoryTotals(rows)};
  });
  const all = departments.flatMap(department => department.libraries);
  const total = inventoryTotals(all);
  const peak = departments.reduce((max, department) => department.bytes > max ? department.bytes : max, 0n);
  const sizeLabel = bytes => !data.capacity_ready && bytes === null ? '统计中' : inventorySize(bytes);
  const totalNote = data.capacity_ready ? `${nf(total.files - total.known)} 份大小未知` : '容量初始化中，已知容量将逐步补齐';
  let selected = null, departmentSort = 'bytes-desc', rankKey = 'bytes', rankDescending = true, page = 0;

  container.innerHTML = `<div class="kg-kpi-row kg-inventory-totals">
      ${statCard('知识库', `${nf(total.count)} 个`)}${statCard('文件总数', `${nf(total.files)} 份`)}${statCard('已知总容量', sizeLabel(total.bytes), totalNote)}
    </div>
    <div class="kg-inventory-layout"><section class="card kg-panel">
      <header class="kg-panel-heading"><div><h3>知识库分布</h3><p>横条表示已知容量</p></div>
        <label class="kg-inventory-sort"><span>排序</span><select class="input" data-inventory-department-sort><option value="bytes-desc">容量从高到低</option><option value="bytes-asc">容量从低到高</option><option value="files-desc">文件数从多到少</option><option value="files-asc">文件数从少到多</option><option value="count-desc">库数从多到少</option><option value="count-asc">库数从少到多</option></select></label></header>
      <div data-inventory-departments></div></section>
    <section class="card kg-panel"><header class="kg-panel-heading"><div><h3>知识库明细</h3><p data-inventory-selection></p></div><button type="button" class="secondary kg-quiet" data-inventory-clear hidden>查看全部知识库</button></header>
      <div data-inventory-composition></div>
      <div class="table-wrap"><table class="data-table kg-inventory-table" aria-label="知识库排行"><thead><tr><th scope="col">知识库</th>
        <th scope="col" class="num"><button type="button" data-inventory-sort="files">文件数 <span aria-hidden="true"></span></button></th>
        <th scope="col" class="num"><button type="button" data-inventory-sort="bytes">已知容量 <span aria-hidden="true"></span></button></th>
        <th scope="col" class="num">大小未知</th></tr></thead><tbody data-inventory-libraries></tbody></table></div>
      <div class="kg-inventory-pagination"><span data-inventory-page role="status"></span><div class="controls"><button type="button" class="secondary" data-inventory-prev>上一页</button><button type="button" class="secondary" data-inventory-next>下一页</button></div></div>
    </section></div>`;

  const departmentList = container.querySelector('[data-inventory-departments]');
  const clear = container.querySelector('[data-inventory-clear]');
  const prev = container.querySelector('[data-inventory-prev]');
  const next = container.querySelector('[data-inventory-next]');
  const rankButtons = container.querySelectorAll('[data-inventory-sort]');

  function paintDepartments() {
    const [key, direction] = departmentSort.split('-');
    departmentList.innerHTML = inventorySorted(departments, key, direction === 'desc').map(department => `
      <button type="button" class="kg-inventory-dept" data-inventory-dept="${esc(department.id)}" aria-pressed="${selected === department}">
        <span class="kg-inventory-dept-heading"><strong>${esc(department.name)}</strong><b>${esc(sizeLabel(department.bytes))}</b></span>
        <span class="kg-inventory-dept-metrics">${nf(department.count)} 个库 · ${nf(department.files)} 份文件</span>
        <span class="kg-inventory-track" aria-hidden="true"><span style="width:${inventoryShare(department.bytes ?? 0n, peak)}%"></span></span>
      </button>`).join('') || '<p class="kg-empty">当前范围暂无知识库。</p>';
  }

  function paintRank() {
    const libraries = selected?.libraries ?? all;
    const summary = selected ?? total;
    const ordered = inventorySorted(libraries, rankKey, rankDescending);
    const pages = Math.max(1, Math.ceil(ordered.length / inventoryPageSize));
    clear.hidden = !selected;
    container.querySelector('[data-inventory-selection]').textContent = `${selected?.name ?? '当前范围全部知识库'} · ${nf(summary.count)} 个库 · ${nf(summary.files)} 份文件 · ${sizeLabel(summary.bytes)}`;
    container.querySelector('[data-inventory-composition]').innerHTML = inventoryComposition(libraries, summary.bytes);
    container.querySelector('[data-inventory-libraries]').innerHTML = ordered.slice(page * inventoryPageSize, (page + 1) * inventoryPageSize).map((library, index) => `
      <tr><td><div class="kg-inventory-library"><span class="kg-inventory-rank">${page * inventoryPageSize + index + 1}</span><span>${esc(library.name)}${selected ? '' : `<small>${esc(library.department)}</small>`}</span></div></td>
      <td class="num">${nf(library.files)}</td><td class="num">${esc(sizeLabel(library.bytes))}</td><td class="num">${data.capacity_ready ? nf(library.files - library.known) : '—'}</td></tr>`).join('') || '<tr><td colspan="4">暂无知识库。</td></tr>';
    for (const button of rankButtons) {
      const isSorted = button.dataset.inventorySort === rankKey;
      const mark = button.querySelector('span');
      mark.textContent = isSorted ? (rankDescending ? '↓' : '↑') : '↕';
      if (isSorted) button.parentElement.setAttribute('aria-sort', rankDescending ? 'descending' : 'ascending');
      else button.parentElement.removeAttribute('aria-sort');
    }
    container.querySelector('[data-inventory-page]').textContent = `共 ${nf(ordered.length)} 个库 · 第 ${page + 1} / ${pages} 页`;
    prev.disabled = page === 0;
    next.disabled = page + 1 >= pages;
  }

  function setDepartment(department) {
    selected = department;
    page = 0;
    for (const button of departmentList.querySelectorAll('[data-inventory-dept]')) {
      button.setAttribute('aria-pressed', String(selected?.id === button.dataset.inventoryDept));
    }
    paintRank();
  }

  departmentList.onclick = event => {
    const button = event.target.closest('[data-inventory-dept]');
    if (!button) return;
    const hit = departments.find(department => department.id === button.dataset.inventoryDept);
    setDepartment(hit === selected ? null : hit);
  };
  clear.onclick = () => {
    const former = selected?.id;
    setDepartment(null);
    [...departmentList.querySelectorAll('[data-inventory-dept]')].find(button => button.dataset.inventoryDept === former)?.focus({preventScroll: true});
  };
  container.querySelector('[data-inventory-department-sort]').onchange = event => {
    departmentSort = event.target.value;
    paintDepartments();
  };
  for (const button of rankButtons) button.onclick = () => {
    const key = button.dataset.inventorySort;
    rankDescending = rankKey !== key || !rankDescending;
    rankKey = key;
    page = 0;
    paintRank();
  };
  prev.onclick = () => { if (!prev.disabled) { page--; paintRank(); } };
  next.onclick = () => { if (!next.disabled) { page++; paintRank(); } };
  paintDepartments();
  paintRank();
}

async function loadKnowledgeInventory(scope = '', levels = defaultWorkspaceLevels) {
  const section = document.querySelector('#knowledge-inventory');
  if (!section) return;
  const previous = inventoryRequests.get(section);
  if (previous?.scope === scope && previous.levels === levels && (previous.loaded || previous.controller === navAbort)) return;
  const request = {scope, levels, controller: navAbort, loaded: false};
  inventoryRequests.set(section, request);
  const status = section.querySelector('[data-inventory-status]');
  const content = section.querySelector('[data-inventory-content]');
  const scopeLabel = scope === 'rd_system' ? '研发七部门所属库' : '全部已收录库';
  section.querySelector('header p').textContent = `${scopeLabel} · ${workspaceLevelSummary(levels)} · 当前存量`;
  content.hidden = true;
  explorerFeedback(status, '正在读取知识库盘点…');
  let error = '';
  const data = await regionFetch('knowledge-inventory', '/api/v1/metrics/knowledge-inventory?' + new URLSearchParams({scope, levels}), null,
    {onError: message => { error = message; }});
  if (!section.isConnected || inventoryRequests.get(section) !== request || request.controller !== navAbort) return;
  if (!data) {
    explorerFeedback(status, error || '暂时无法读取知识库盘点。', () => {
      inventoryRequests.delete(section);
      void loadKnowledgeInventory(scope, levels);
    });
    return;
  }
  mountKnowledgeInventory(content, data);
  request.loaded = true;
  content.hidden = false;
  explorerFeedback(status);
}
