'use strict';

function operationsNav(key){
  return `<nav class="gov-tabs ops-tabs" aria-label="运营设置">${[['diagnostics','运行状态'],['rules','评分规则'],['models','模型配置']].map(([id,t])=>`<a href="#/${id}" ${id===key?'aria-current="page"':''}>${t}</a>`).join('')}</nav>`
}

function requestBreakdown(d){
  if(!d.monthly)return '';
  const names={'storage.search':'按文件名搜索','wiki.batchQuery':'核实文件节点','oauth.accessToken':'获取访问令牌',
    'exclusive.fileAuditLogs':'读取企业审计日志','wiki.workspaceDetail':'核对库信息','wiki.workspaces':'获取知识库列表',
    'wiki.nodes':'读取目录','storage.downloadInfo':'获取下载信息'};
  const top=d.usage.items.filter(x=>x.period==='month:'+d.month && x.interface!=='total' && x.calls>0)
    .sort((a,b)=>b.calls-a.calls).slice(0,3);
  if(!top.length)return '';
  return `<div class="ops-flags"><b>本月主要请求</b>${top.map(x=>`<span>${esc(names[x.interface]||x.interface)} · ${nf(x.calls)} 次（${(100*x.calls/d.monthly).toFixed(1)}%）</span>`).join('')}</div>
    <p class="hint">按请求尝试次数统计，含取令牌和失败请求，同一份文档可能需要多次请求。</p>`;
}

function operationsSummary(d){
  const r=d.runtime,last=d.runs[0],stateLabel={running:'执行中',waiting_directory:'等待完整目录',blocked:'执行受阻',deferred:'待续评',needs_attention:'需检查',complete:'已完成',idle:'暂无待评',interrupted:'执行中断'};
  const reason={batch_closed_or_unsettled:'调用待核账',department_budget:'部门额度不足',daily_budget:'今日额度不足',budget_exhausted:'本月额度不足',invalid_output_pause:'连续三次输出异常',rd_organization_snapshot_missing:'缺部门月快照',daily_candidates:'当日候选检查已达上限',flash_config_required:'模型参数不匹配',transport_error:'网络异常'};
  const fmtTime=v=>v?beijingTime(v).slice(5,16):'暂无记录';
  const auditLate=r.audit_through && Date.now()-Date.parse(r.audit_through)>Math.max(30,d.auditMinutes*3)*60000;
  const projectionLate=r.bi_enabled&&d.dirtySince&&Date.now()-Date.parse(/Z$|[+-]\d\d:\d\d$/.test(d.dirtySince)?d.dirtySince:d.dirtySince+'Z')>900000;
  const biProblem=d.biError||d.queued>1||projectionLate;
  const card=(label,status,info,style='')=>`<article class="ops-step ${style}"><span>${esc(label)}</span><strong>${esc(status)}</strong><small>${esc(info)}</small></article>`;
  const meter=(label,used,limit,caption)=>`<article><span>${label}</span><b>${nf(used)} <small>/ ${nf(limit)}</small></b>
    <progress aria-label="${label}" max="${Math.max(1,limit)}" value="${used}"></progress><small>${esc(caption)}</small></article>`;
  const monthlyLimit=d.usage.limits.effective_monthly;
  const reviewStatus=!d.configured?'未启用':d.overdue?'未按时启动':d.modelPaused?'今日待核账':!d.modelVersion?'检查模型':stateLabel[last?.state]||'等待首轮';
  return `<div class="gov ops-summary"><div class="ops-steps">
    ${card('钉钉增量采集',!r.audit_enabled?'未启用':auditLate?'采集延迟':r.audit_through?'采集至 '+fmtTime(r.audit_through):'等待首轮',d.auditMinutes+' 分钟拉取一次 · '+d.bridgeSeconds+' 秒处理一次',!r.audit_enabled?'off':auditLate?'warn':'')}
    ${card('正式抽评',reviewStatus,'每日 '+String(d.hour).padStart(2,'0')+':00 · 月初 3 天补上月',!d.configured?'off':d.overdue||d.pending||!d.modelVersion||['blocked','needs_attention','interrupted','waiting_directory'].includes(last?.state)?'warn':'')}
    ${card('BI 增量推送',!r.bi_enabled?'未启用':d.biError?'推送异常':d.queued?'待确认 '+d.queued+' 批':'已确认 '+nf(d.ack)+' 批次',d.biMinutes+' 分钟检查一次 · '+fmtTime(r.bi_updated_at),!r.bi_enabled?'off':biProblem?'warn':'')}
    </div>
    <div class="ops-flags"><span>通知 ${r.notify_enabled?'已开启':'已关闭'}</span><span>全量校准 ${r.scan.enabled?'已开启':'已关闭'}</span>
    <span>目录核对 ≤ ${d.directoryLimit} 次/日</span><span>${esc(d.rule)} · ${d.modelVersion?'模型配置符合要求':'待配置 DeepSeek Flash'}</span></div>
    ${d.queue? `<p class="${d.queue>1000?'ops-warning':'hint'}">待处理审计事件 ${d.queue>1000?'1,000+':nf(d.queue)} 条，含同一文档的多次变更。BI 回执只反映已推送的批次。</p>`:''}
    ${Object.entries(d.pauses).map(([k,v])=>`<p class="ops-warning">${esc(k)} · ${v?'暂缓至 '+fmtTime(v):'限速状态不可用'}</p>`).join('')}
    ${projectionLate?'<p class="ops-warning">最早的待汇总节点已等待超过 15 分钟。</p>':''}
    ${d.gapSince?`<p class="hint">历史审计缺口始于 ${fmtTime(new Date(d.gapSince).toISOString())} · 最近全量校准 ${fmtTime(d.reconciled)}</p>`:''}
    <div class="ops-heading"><h2>用量与预算</h2><span>${esc(d.month)} · 北京时间</span></div>
    ${d.monthly>=d.usage.limits.org_review_at?`<p class="ops-warning">本月已达 ${nf(d.usage.limits.org_review_at)} 次提醒线。当前生效上限为 ${nf(monthlyLimit)} 次，建议核对企业剩余额度。</p>`:''}
    <div class="ops-meters">
    ${meter('钉钉请求 / 月',d.monthly,monthlyLimit,'今日 '+nf(d.today)+' 次 · 共享 '+d.qps+' QPS')}
    ${meter('模型 Token / 月',d.tokens,d.monthlyLimit,'调用 '+nf(d.calls)+' 次 · 预留未结 '+nf(d.tokens-d.settled))}
    ${meter('模型 Token / 日',d.dailyTokens,d.dailyLimit,'达到日限后，未发送任务次日续评')}
    </div>
    ${requestBreakdown(d)}
    <div class="ops-heading"><h2>最近抽评</h2><a class="gov-link" href="#/reviews?source=sample">查看正式记录 →</a></div>
    ${d.pending?'<p class="ops-warning">有模型调用待核账，已保留预估用量。原文不重复发送，次日继续其他文档。</p>':''}
    ${d.biError?`<p class="ops-warning">BI 推送异常 · ${esc(d.biError)}</p>`:''}
    ${d.runs.length?`<div class="table-wrap"><table class="gov-table ops-table"><thead><tr><th>执行日期</th><th>上传月</th><th>目录补齐</th><th>可抽评</th><th>新增评分</th><th>待复核</th><th>状态</th></tr></thead><tbody>
      ${d.runs.map(x=>`<tr><td>${esc(x.day)}</td><td>${esc(x.month)}</td>${['repaired','eligible','scored','held'].map(k=>`<td>${esc(x.summary[k]??'—')}</td>`).join('')}<td>${esc(stateLabel[x.state]||x.state)} ${esc(reason[x.summary.reason]||x.summary.reason)}${x.summary.fallback?' · 按父目录核验':''}${x.summary.directory_wait?' · 目录核对延迟':''}${x.summary.directory_error?' · '+esc(x.summary.directory_stage)+' '+esc(x.summary.directory_error):''}${x.summary.page_error?' · '+esc(x.summary.page_error):''}</td></tr>`).join('')}
    </tbody></table></div>`:`<p class="hint">${d.configured?'尚无执行记录。':'自动抽评未启用。查看本页不会触发采集或模型调用。'}</p>`}
    </div>`
}

async function formalRules(){
  if(routeParams().get('legacy')==='1')return rules();
  const controller=navAbort,d=await api('/api/v1/operations/rules');
  ensureCurrentNav(controller);
  shell('评分规则','查看正式抽评使用的文体、检查项和复核条件。',operationsNav('rules')+`
    <section class="card gov ops-rule">
      <div class="ops-heading"><h2>研发七部门 · 全文抽评</h2><span class="gov-tag ok">${esc(d.version)}</span></div>
      <p>按知识库归属和上传月统计，每部门每月 10 篇。合格候选达到 ${d.expand20} 或 ${d.expand30} 篇时，目标提高到 20 或 30 篇。</p>
      <p>排除个人库、数字员工、合同、台账、敏感资料和原始附件。目录或正文不完整、无法确定文体时不评分，相同内容不重复评审。</p>
    </section>
    <section class="card gov ops-rule section-gap">
      <div class="ops-heading"><h2>文体评分细则</h2><select class="input" id="gov-genre" aria-label="选择文体">${d.genres.map((g,i)=>`<option value="${i}">${esc(g.name)}</option>`).join('')}</select></div>
      <div id="gov-checks"></div>
      <p>八项基础检查按权重折算至 80 分。可复现实例、边界处理、交叉验证、跨场景复用各 5 分，需各有两处独立证据。70 分起通过，BI 均分目标为 75 分。</p>
      <p>同一依据多次扣分时，在预算内独立复核一次。关键项缺失、矛盾或复核仍有争议时交人工确认，暂不计入均分。</p>
    </section>
    <p class="hint">旧版规则仅用于历史流程。<a class="gov-link" href="#/rules?legacy=1">管理旧版规则</a></p>`);
  const select=document.querySelector('#gov-genre');
  select.onchange=()=>{
    const g=d.genres[select.value];
    document.querySelector('#gov-checks').innerHTML=`<p class="gov-result">关键要求 · ${esc(g.critical)}</p>
      ${g.checks.map((label,i)=>`<div class="gov-check"><span>${i+1}. ${esc(label)} ${g.core.includes(i+1)?'<span class="gov-tag">核心</span>':''}</span><b>权重 ${g.weights[i]}%</b></div>`).join('')}`
  };
  select.onchange()
}
