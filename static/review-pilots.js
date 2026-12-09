'use strict';

const selector = document.querySelector('#batch');
const statusLine = document.querySelector('#status');
const panel = document.querySelector('#results');
const refresh = document.querySelector('#refresh');
const base = './api/v1/review-pilots';
const number = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 2});
const labels = {
  draft: '待批准', approved: '待运行', running: '评审中', paused: '已暂停', stopped: '已停止', complete: '已结束',
  queued: '待处理', skipped: '已跳过', failed: '失败', registry_only: '仅登记', pass: '通过建议',
  return: '待改进', manual_review: '待人工复核', classification_pending: '待确认分类',
  basic_compliance_only: '仅基础合规', missing_check_results: '缺少检查项', invalid_check_results: '检查项无效',
  input_over_limit: '超出输入上限', approved_document_changed: '文档版本或组织归属已变化',
  extract_incomplete: '正文无法完整提取', source_version_unavailable: '无法核对文档源版本',
  model_output_incomplete: '模型输出不完整', model_result_invalid: '模型返回格式异常',
  haiku_not_in_application_catalog: 'Haiku 尚未授权', token_count_unavailable: '模型计量接口不可用',
};
let generation = 0;
let catalogue;

function element(tag, value, className) {
  const node = document.createElement(tag);
  if (value !== undefined && value !== null) node.textContent = String(value);
  if (className) node.className = className;
  return node;
}

function statusLabel(code) { return labels[code] || code || '—'; }
function amount(value) { return value == null ? '—' : number.format(value); }

async function api(suffix = '', body) {
  const request = await fetch(base + suffix, body === undefined ? {cache: 'no-store'} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
  });
  if (request.status === 401) throw new Error('请先登录知识库，再打开评审试点。');
  const data = await request.json();
  if (!request.ok) throw new Error(statusLabel(data.detail?.code || '无法读取试点评审。'));
  return data;
}

function metric(label, value) {
  const card = element('div', null, 'card');
  card.append(element('div', label, 'hint'), element('strong', value, 'pilot-metric'));
  return card;
}

function showReport(data) {
  const metrics = element('div', null, 'grid metrics pilot-metrics');
  metrics.append(metric('有效评分 / 样本', `${data.scored} / ${data.sampleCount}`), metric('新规则均分', amount(data.scoreAverage)),
    metric('待人工复核', data.manualReview), metric('已计量 Token', amount(data.usage.totalTokens)));
  const card = element('section', null, 'card');
  card.append(element('h2', '逐篇评分'));
  const tableWrap = element('div', null, 'table-wrap pilot-table');
  const table = element('table', null, 'data-table');
  const row = element('tr');
  for (const column of ['文档', '知识库所属部门', '文体', '旧规则', '新规则', '人工', '结果', 'Token']) row.append(element('th', column));
  const head = element('thead');
  head.append(row);
  const body = element('tbody');
  for (const item of data.items) {
    const entry = element('tr');
    const basic = item.new?.basicScore;
    const result = statusLabel(item.new?.suggestion || item.code || item.new?.status || item.state);
    const fallback = item.new?.status === 'basic_compliance_only' && item.new.fallbackReason;
    entry.append(element('td', item.name, 'pilot-doc'), element('td', item.department),
      element('td', item.new?.genre || item.genreHint), element('td', amount(item.old?.score)),
      element('td', basic == null ? amount(item.new?.score) : `基础合规 ${amount(basic)} 分`),
      element('td', amount(item.human?.score)), element('td', fallback ? `${result} · ${statusLabel(fallback)}` : result),
      element('td', amount(item.tokens)));
    body.append(entry);
  }
  table.append(head, body);
  tableWrap.append(table);
  card.append(tableWrap);
  const c = data.comparison;
  card.append(element('p', `新旧有效配对 ${c.pairedModelScores} 篇，平均分差 ${amount(c.meanNewMinusOld)}。有人工参考 ${c.humanReferences} 篇。`, 'hint'));
  panel.replaceChildren(metrics, card);
  statusLine.textContent = `${statusLabel(data.state)} · ${data.modelId} · ${data.rubricVersion}${data.code ? ` · ${statusLabel(data.code)}` : ''}${data.usage.unsettledTokens ? ` · 待对账 ${amount(data.usage.unsettledTokens)} Token` : ''}`;
}

function choice(options) {
  const select = element('select', null, 'input');
  for (const [value, title] of options) {
    const option = element('option', title);
    option.value = value;
    select.append(option);
  }
  return select;
}

async function showAssessment(data, ticket) {
  catalogue ||= await api('/rubric');
  if (ticket !== generation) return;
  const blocks = [];
  for (const item of data.items) {
    const card = element('section', null, 'card');
    card.append(element('h2', item.name));
    try {
      const url = new URL(item.url);
      if (url.protocol === 'https:' && /(?:^|\.)dingtalk\.com$/.test(url.hostname)) {
        const link = element('a', '在钉钉打开原文');
        link.href = url.href;
        link.target = '_blank';
        link.rel = 'noreferrer noopener';
        card.append(link);
      }
    } catch (_) { /* Some source documents have no outgoing link. */ }
    blocks.push(card);
    if (item.locked || item.mode === 'adjudicate' && !item.needsAdjudication) {
      card.append(element('p', item.locked ? '已提交并锁定' : '等待两位评审员提交', 'hint'));
      continue;
    }
    const form = element('form', null, 'pilot-form');
    const type = choice([['', '选择文体'], ...catalogue.items.map(g => [g.genre, `${g.tier} 档 · ${g.genre}`])]);
    type.required = true;
    type.setAttribute('aria-label', '文体');
    const checks = element('div', null, 'pilot-checks');
    const critical = choice([['present', '关键项完整'], ['missing', '关键项缺失'], ['conflicting', '关键项矛盾'], ['not_applicable', '关键项不适用']]);
    const criticalText = element('p', '', 'hint');
    critical.setAttribute('aria-label', '关键项状态');
    const save = element('button', '提交并锁定', 'secondary');
    const feedback = element('p', '', 'hint');
    feedback.setAttribute('role', 'status');
    const fields = [];
    function updateForm() {
      const active = catalogue.items.find(g => g.genre === type.value);
      checks.replaceChildren();
      fields.length = 0;
      critical.hidden = !active?.critical;
      criticalText.textContent = active?.critical || '';
      for (const check of active?.checks || []) {
        const row = element('div', null, 'pilot-check');
        const pointLabel = `${check.label}（${check.points} 分）`;
        const state = choice([['met', '满分'], ['partial', '半分'], ['missing', '零分']]);
        const position = element('input', null, 'input');
        position.type = 'number';
        position.min = '0';
        position.max = '100000';
        position.placeholder = '段落号';
        position.setAttribute('aria-label', `${check.label}证据位置`);
        state.setAttribute('aria-label', `${check.label}完成度`);
        fields.push([state, position]);
        row.append(element('span', pointLabel), state, position);
        checks.append(row);
      }
    }
    type.addEventListener('change', updateForm);
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const values = fields.map(([state, position]) => [state.value,
        {met: 'supported', partial: 'incomplete', missing: 'missing'}[state.value], Number(position.value)]);
      if (values.some(([state, , position]) => state !== 'missing' && position < 1)) {
        feedback.textContent = '满分或半分项需填写证据所在段落号。';
        return;
      }
      save.disabled = true;
      try {
        await api(`/${encodeURIComponent(data.batchId)}/samples/${encodeURIComponent(item.sampleId)}/${item.mode}`, {
          version: item.version, genre: type.value, checks: values, critical: critical.hidden ? 'not_applicable' : critical.value,
        });
        await loadBatch();
      } catch (error) {
        feedback.textContent = error.message;
        save.disabled = false;
      }
    });
    updateForm();
    form.append(type, checks, criticalText, critical, save, feedback);
    card.append(form);
  }
  panel.replaceChildren(...blocks);
  statusLine.textContent = `分配给我的文档 ${data.items.length} 篇`;
}

async function loadBatch() {
  const ticket = ++generation;
  if (!selector.value) return;
  refresh.disabled = true;
  try {
    const data = await api('/' + encodeURIComponent(selector.value));
    if (ticket !== generation) return;
    if (data.assessmentOnly) await showAssessment(data, ticket);
    else showReport(data);
  } catch (error) {
    if (ticket === generation) statusLine.textContent = error.message;
  } finally {
    if (ticket === generation) refresh.disabled = false;
  }
}

async function loadList() {
  try {
    const data = await api();
    const current = selector.value || new URLSearchParams(location.search).get('batch');
    selector.replaceChildren(...data.items.map(item => {
      const option = element('option', [item.createdAt?.slice(0, 10), statusLabel(item.state), item.batchId.slice(0, 8)].filter(Boolean).join(' · '));
      option.value = item.batchId;
      return option;
    }));
    if (data.items.some(item => item.batchId === current)) selector.value = current;
    if (selector.value) await loadBatch();
    else statusLine.textContent = '暂无可查看的评审批次。';
  } catch (error) { statusLine.textContent = error.message; }
}

selector.addEventListener('change', loadBatch);
refresh.addEventListener('click', loadList);
loadList();
