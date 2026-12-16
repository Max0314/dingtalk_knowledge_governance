'use strict';

const connectorBase='/api/v1/operations/connectors';
const connectorRoutes={
  search:['文档搜索','名称或所在目录匹配，支持中文关键词、文件类型和时间范围。',{keyword:'固件升级',searchFields:['name','path'],nodeType:'all',pageSize:20}],
  workspaces:['知识库列表','只返回当前应用已获授权且可见的知识库。',{keyword:'研发',pageSize:20}],
  children:['目录浏览','不传 parentId 时从库根目录开始，每次返回一层。',{workspaceId:'sample-hub',parentId:'kits'}],
  detail:['节点详情','通过知识库和节点标识获取原文入口及已核实的路径。',{workspaceId:'sample-hub',nodeId:'guide'}]
};

function connectorDialog(label,body){
  const box=document.querySelector('#conn-dialog');
  box.innerHTML=`<header><h2>${esc(label)}</h2><button type="button" class="conn-close" aria-label="关闭">×</button></header>${body}`;
  box.setAttribute('aria-label',label);
  box.querySelector('.conn-close').onclick=()=>box.close();
  box.onclose=()=>{if(!box.open)box.replaceChildren()};
  if(!box.open)box.showModal();
  return box;
}

function connectorSecret(token){
  const box=connectorDialog('保存应用密钥',`<div class="conn-body">
    <p>此密钥仅显示一次。请存入连接器的凭据管理中，关闭后可通过轮换重新生成。</p>
    <input type="password" class="input" readonly autocomplete="off" aria-label="新密钥">
    <p role="status" class="conn-message"></p></div><footer><button class="secondary" data-reveal>显示</button>
    <button class="secondary" data-copy>复制密钥</button><button class="primary" data-done>已保存，关闭</button></footer>`);
  const field=box.querySelector('input');
  field.value=token;
  box.querySelector('[data-reveal]').onclick=e=>{
    field.type=field.type==='password'?'text':'password';
    e.target.textContent=field.type==='password'?'显示':'隐藏';
  };
  box.querySelector('[data-copy]').onclick=async()=>{
    try{await navigator.clipboard.writeText(field.value);box.querySelector('[role="status"]').textContent='已复制'}
    catch{field.type='text';field.select();box.querySelector('[role="status"]').textContent='请使用系统复制快捷键保存密钥'}
  };
  box.querySelector('[data-done]').onclick=()=>box.close();
}

async function connectorAction(box,method,path,data){
  const submit=box.querySelector('.primary'),error=box.querySelector('[role="alert"]');
  if(submit.disabled)return;
  submit.disabled=true;error.textContent='';
  const stop=e=>e.preventDefault();
  box.addEventListener('cancel',stop);
  box.querySelector('.conn-close').disabled=true;
  try{
    const saved=await api(connectorBase+path,{method,headers:{'X-KG-Admin':'1','Content-Type':'application/json'},
      body:data?JSON.stringify(data):undefined});
    if(!box.isConnected)return;
    if(saved.token)connectorSecret(saved.token);else{box.close();toast('应用授权已更新')}
    try{await refreshConnectors()}catch(e){if(!aborted(e))toast('请刷新应用列表')}
  }catch(e){if(!aborted(e))error.textContent=e.message}
  finally{
    submit.disabled=false;
    box.removeEventListener('cancel',stop);
    const close=box.querySelector('.conn-close');if(close)close.disabled=false;
  }
}

function connectorEditor(data,item){
  const checked=(key,v)=>item?.[key]?.includes(v)?'checked':'';
  const box=connectorDialog(item?'编辑应用授权':'新建接入应用',`<form>
    <div class="conn-body"><div class="conn-fields">
      <label>应用名称<input name="title" class="input" required maxlength="80" placeholder="例如 产品资料助手" value="${esc(item?.name)}"></label>
      <label>每秒请求上限<input name="qps" class="input" type="number" min="1" max="5" required value="${item?.qps||2}"></label>
    </div>
    <fieldset><legend>开放接口</legend><div class="conn-grid">${Object.entries(data.scopes).map(([k,v])=>
       `<label><input type="checkbox" name="scope" value="${esc(k)}" ${checked('scopes',k)}>${esc(v)}</label>`).join('')}</div></fieldset>
    <fieldset><legend>授权知识库 <small id="grant-total"></small></legend>
      <input name="filter" class="input" type="search" placeholder="输入库名查找" aria-label="筛选可授权知识库">
      <div class="conn-scroll">${data.workspaces.map(w=>`<label><input type="checkbox" name="space" value="${esc(w.id)}" ${checked('workspaceIds',w.id)}>${esc(w.name)}</label>`).join('')}</div>
      <small>不提供个人库、敏感库及失效库。未勾选的库不可查询。</small>
    </fieldset>
    <label class="conn-check"><input type="checkbox" name="active" ${item?.enabled?'checked':''}>启用应用</label>
    <label class="conn-check"><input type="checkbox" name="approve" required>已确认所选库的标题、目录和链接允许向该应用的所有使用者共享。</label>
    <p role="alert"></p></div>
    <footer><button class="primary" type="submit">${item?'保存授权':'创建并生成密钥'}</button></footer></form>`);
  const form=box.querySelector('form'),rows=[...form.querySelectorAll('.conn-scroll label')];
  function filter(){
    const q=form.elements.filter.value.trim().toLowerCase();
    rows.forEach(row=>row.hidden=!row.textContent.toLowerCase().includes(q));
    form.querySelector('#grant-total').textContent='已选 '+form.querySelectorAll('[name="space"]:checked').length+' 个';
  }
  form.elements.filter.oninput=filter;
  form.onchange=e=>{if(['scope','space'].includes(e.target.name))form.elements.approve.checked=false;filter()};
  filter();
  form.onsubmit=e=>{
    e.preventDefault();
    const f=new FormData(form);
    if(!f.getAll('scope').length||!f.getAll('space').length){
      form.querySelector('[role="alert"]').textContent='请至少选择一项接口和一个知识库。';return;
    }
    connectorAction(box,item?'PUT':'POST',item?`/${item.id}?revision=${item.revision}`:'',
      {name:f.get('title').trim(),scopes:f.getAll('scope'),workspaceIds:f.getAll('space'),
       qps:Number(f.get('qps')),approved:f.has('approve'),enabled:f.has('active')});
  };
}

function connectorConfirm(item,action){
  const rotate=action==='rotate',title=rotate?'轮换密钥':'停用应用';
  const box=connectorDialog(title,`<div class="conn-body"><b>${esc(item.name)}</b>
    <p>${rotate?'旧密钥会立即失效，连接器需要更新凭据。':'该应用将无法继续查询。重新启用需确认授权范围。'}</p>
    <p role="alert"></p></div><footer><button class="primary">确认${title}</button></footer>`);
  box.querySelector('.primary').onclick=()=>connectorAction(box,'POST',`/${item.id}/${action}?revision=${item.revision}`);
}

function connectorGuide(){
  const body=`<section class="card conn-guide"><h2>只读查询接口</h2><p>在请求头中使用 <code>Authorization: Bearer &lt;应用密钥&gt;</code>，请求体为 JSON。每页默认 20 条，最多 50 条。</p>
    <p>下一页沿用原条件，并把响应的 <code>nextCursor</code> 传入 <code>cursor</code>。未核实的目录和个人库不会返回。</p>
    ${Object.entries(connectorRoutes).map(([key,[title,desc,example]],i)=>`<details ${i?'':'open'}><summary><b>${title}</b><code>POST /api/open/v1/${key}</code></summary>
      <p>${desc}</p><pre>${esc(JSON.stringify(example,null,2))}</pre></details>`).join('')}
    <p>401 凭据无效　403 授权不足　404 节点不可用　422 请调整查询　429 请求过快　503 稍后重试</p>
    <a href="api/v1/operations/connectors/spec" download="knowledge-search-v1.json">下载 OpenAPI 接口定义 ↓</a></section>`;
  return body;
}

async function refreshConnectors(){
  const ctrl=navAbort,data=await api(connectorBase);ensureCurrentNav(ctrl);
  const host=document.querySelector('#conn-apps'),idx=data.index;
  const phases={disabled:'未启用',starting:'准备中',live:'本地建索引',history:'合并历史',stale:'基线已变化',ready:idx.updating?'增量更新中':'索引就绪'};
  const ws=new Map(data.workspaces.map(w=>[w.id,w.name]));
  const n=data.apps.reduce((a,v)=>a+Number(v.enabled),0);
  host.innerHTML=`<div class="conn-summary card">
      <div><small>接入应用</small><strong>${nf(data.apps.length)}</strong><span>${n} 个已启用</span></div>
      <div><small>已索引节点</small><strong>${nf(idx.indexed)}</strong><span>${esc(phases[idx.phase])}</span></div>
      <div><small>待定位节点</small><strong>${nf(idx.pending)}</strong><span>不对外展示</span></div>
    </div><section class="card conn-list"><div class="conn-heading"><h2>应用授权</h2><button class="primary" id="conn-new">＋ 新建应用</button></div>
    <p>${data.enabled?'仅返回已授权的本地元数据。调用统计自本次服务启动起计算。':'开放接口总开关已关闭，凭据暂不可用。'}</p>
    ${data.apps.map((item,i)=>`<article data-conn="${i}">
      <div class="conn-name"><b>${esc(item.name)}</b><span class="gov-tag ${item.enabled?'ok':''}">${item.enabled?'已启用':'已停用'}</span></div>
      <div class="conn-actions"><button data-action="edit">编辑授权</button><button data-action="rotate">轮换密钥</button>${item.enabled?'<button data-action="disable">停用</button>':''}</div>
      <div class="conn-acl">${item.scopes.map(k=>`<span>${esc(data.scopes[k])}</span>`).join('')}<small>每秒 ${item.qps} 次</small></div>
      <div class="conn-stats">成功 ${nf(item.stats.success)} · 限流 ${nf(item.stats.limited)} · 拒绝 ${nf(item.stats.forbidden)} · 错误 ${nf(item.stats.error)}</div>
      <details><summary>已授权 ${item.workspaceIds.length} 个库</summary>${item.workspaceIds.map(id=>`<p>${esc(ws.get(id)||'已不可用')}</p>`).join('')}</details>
    </article>`).join('')||'<div class="kg-search-empty">尚未接入应用，创建后可分配独立的接口权限与知识库。</div>'}</section>`;
  host.querySelector('#conn-new').onclick=()=>connectorEditor(data);
  host.querySelectorAll('[data-action]').forEach(b=>b.onclick=()=>{
    const item=data.apps[Number(b.closest('article').dataset.conn)];
    if(b.dataset.action==='edit')connectorEditor(data,item);else connectorConfirm(item,b.dataset.action);
  });
}

async function connectorPlatform(){
  shell('开放平台','管理连接器的只读访问范围、密钥和调用频率。',operationsNav('connectors')+`
    <section id="conn-apps" class="conn-page">加载应用授权…</section>
    <section id="conn-help" class="conn-page" hidden>${connectorGuide()}</section>
    <dialog id="conn-dialog"></dialog>`,
    '<button class="secondary" id="conn-toggle">接口文档 ↗</button><button class="secondary" id="conn-refresh">刷新</button>');
  const a=document.querySelector('#conn-apps'),b=document.querySelector('#conn-help');
  document.querySelector('#conn-toggle').onclick=e=>{
    a.hidden=!a.hidden;b.hidden=!a.hidden;e.target.textContent=a.hidden?'← 返回应用':'接口文档 ↗';
  };
  document.querySelector('#conn-refresh').onclick=()=>refreshConnectors().catch(e=>{if(!aborted(e))toast(e.message)});
  await refreshConnectors();
}
