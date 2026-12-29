'use strict';

const registerViews = {
  workspaces:{
    title:'知识库管理', sub:'按归属、负责人和容量盘点已收录的知识库。',
    placeholder:'搜索库名、部门、业务组、创建人或管理员',
    fields:{
      level:['全部等级',['C','公司级'],['D','部门级'],['P','项目级'],['I','个人级'],['其他','其他']],

      sort:['按名称排序',['files','文件最多'],['size','容量最大'],['recent','最近同步']]
    },
    chips:['全部知识库',['department','未分配部门'],['admin','未设置管理员'],['empty','空知识库']],
    key:'missing'
  },
  reviews:{
    title:'历史评审', sub:'按上传月查找评审结果，点击文档查看当次评分和扣分依据。',
    placeholder:'搜索文档、知识库、部门、上传人或文体',
    fields:{
      source:['全部来源',['sample','正式抽评'],['other','其他记录']],
      sort:['最近评审',['oldest','最早评审'],['high','分数从高到低'],['low','分数从低到高']]
    },
    chips:['全部结论',['pass','通过'],['return','待改进'],['manual_review','待复核']],
    key:'verdict'
  }
};

function registerSelect(name, [title,...options]){
  return `<select class="input" name="${name}" aria-label="${title}"><option value="">${title}</option>${options.map(([v,t])=>`<option value="${v}">${t}</option>`).join('')}</select>`
}

function registerMetrics(view, data){
  const m=data.filtered||data.summary;
  const cells=view==='reviews'?
    [['评审记录',nf(data.total),'次'],['正式抽评均分',m.average??'—',m.average==null?'':'分'],['正式有效评分',nf(m.scored),'次'],['待复核',nf(m.held),'次']]:
    [['知识库',nf(data.total),'个'],['文件总数',nf(m.files),'份'],['未分配部门',nf(m.unassigned),'个'],['未设置管理员',nf(m.no_admin),'个']];
  return cells.map(([label,value,unit],i)=>`<div class="gov-metric"><span>${label}</span><div class="gov-count">${esc(value)}<small>${unit}</small></div><i aria-hidden="true">${['▤','◫','◎','◷'][i]}</i></div>`).join('')
}

function registerRows(view,rows){
  const reviews=view==='reviews';
  const title=reviews?['文档 / 所属库','上传人','上传月','评分','结论','评审时间']:['知识库 / 所属部门','管理员','文件数','已知容量','同步时间','操作'];
  const people=names=>names.length?`<span title="${esc(names.join('、'))}">${esc(names[0])}${names.length>1?' 等 '+names.length+' 人':''}</span>`:'<span class="gov-muted">未设置</span>';
  const body=rows.map((x,i)=>{
    const name=reviews?x.document_name:x.name;
    const top=`<td><button class="gov-title" data-detail="${i}">${esc(name)}</button>`;
    const date=iso=>esc(beijingTime(iso).slice(0,16));
    if(reviews)return `<tr>${top}<small>${fmt(x.workspace_name)} · ${fmt(x.genre)}</small></td>
      <td data-k="上传人">${fmt(x.uploader_name)}</td><td data-k="上传月">${fmt(x.upload_month)}</td>
      <td data-k="评分"><b class="gov-score">${x.ai_score??'—'}</b><small>${x.sample?'正式抽评':x.review_scope==='full_content'?'历史全文':'历史元数据'}</small></td>
      <td data-k="结论"><span class="gov-tag ${x.verdict==='pass'?'ok':'attention'}">${esc(verdictText(x.verdict))}</span></td>
      <td data-k="评审时间">${date(x.created_at)}<small>${fmt(x.rule_version)}</small></td></tr>`;
    return `<tr>${top}<small><span class="gov-level">${esc(x.level_label)}</span> ${x.unassigned?'未分配部门':esc(x.department_name)}</small></td>
      <td data-k="管理员">${people(x.administrators)}</td>
      <td data-k="文件数"><b>${nf(x.document_count)}</b></td>
      <td data-k="已知容量">${inventorySize(x.size_bytes)}${x.known_files?`<small>已知 ${nf(x.known_files)} 份</small>`:''}</td>
      <td data-k="同步时间">${date(x.synced_at)}</td>
      <td data-k="操作"><button class="gov-link" data-files="${i}">查文档</button><button class="gov-link" data-manage="${i}">管理</button></td></tr>`
  }).join('');
  return `<div class="table-wrap"><table class="gov-table"><thead><tr>${title.map(t=>`<th>${t}</th>`).join('')}</tr></thead><tbody>${body}</tbody></table></div>`
}

function registerPager({limit,offset,total}){
  const page=1+Math.floor(offset/limit),last=Math.max(1,Math.ceil(total/limit));
  const pages=Array.from(new Set([1,page-1,page,page+1,last])).filter(n=>n>=1&&n<=last).sort((a,b)=>a-b);
  return `<div class="gov-pager"><label>每页 <select aria-label="每页条数" data-pagesize>${[10,20,50].map(n=>`<option ${n===limit?'selected':''}>${n}</option>`).join('')}</select> 条</label>
    <div><button data-page="${page-1}" ${page===1?'disabled':''}>上一页</button>
    ${pages.map((n,i)=>((n-pages[i-1])>1?' … ':'')+`<button data-page="${n}" ${page===n?'aria-current="page"':''}>${n}</button>`).join('')}
    <button data-page="${page+1}" ${page===last?'disabled':''}>下一页</button></div></div>`
}

function registerDrawer(x, reviews){
  const dialog=document.createElement('dialog');
  dialog.className='gov-drawer';
  dialog.setAttribute('aria-label',reviews?'当次评审详情':'知识库信息');
  dialog.innerHTML=`<header><b>${reviews?'当次评审详情':'知识库信息'}</b><button class="secondary" autofocus>关闭</button></header>
    <h2>${esc(reviews?x.document_name:x.name)}</h2><div data-body></div>`;
  app.append(dialog);
  dialog.querySelector('button').onclick=()=>dialog.close();
  dialog.onclick=e=>{if(e.target===dialog&&e.clientX<dialog.getBoundingClientRect().left)dialog.close()};
  const request=new AbortController();
  dialog.onclose=()=>{request.abort();dialog.remove()};
  navAbort?.signal.addEventListener('abort',()=>dialog.close(),{once:true});
  dialog.showModal();
  const box=dialog.querySelector('[data-body]');
  const meta=pairs=>'<dl>'+pairs.map(([k,v])=>`<div><dt>${k}</dt><dd>${fmt(v)}</dd></div>`).join('')+'</dl>';
  if(!reviews){
    box.innerHTML=meta([['库所属部门',x.department_name],['业务组',x.biz_group_name],['创建人',x.creator],['管理员',x.administrators.join('、')],['审核员',x.reviewers.join('、')],['文件数',nf(x.document_count)],['已知容量',inventorySize(x.size_bytes)],['最后同步',beijingTime(x.synced_at)]])+`<div class="gov-actions"><button class="primary" data-files>检索库内文档</button><button class="secondary" data-manage>管理归属与角色</button></div>`;
    box.querySelector('[data-files]').onclick=()=>registerFiles(x);
    box.querySelector('[data-manage]').onclick=()=>goWs(x.workspace_id);
    return
  }
  async function detail(){
    box.innerHTML='<p class="hint">正在获取当次记录…</p>';
    try{
      const d=await api('/api/v1/documents/'+encodeURIComponent(x.node_id),{signal:request.signal});
      if(request.signal.aborted)return;
      const r=d.reviews.find(row=>row.review_instance_id===x.review_instance_id);
      if(!r)throw Error('未找到该次评审。请刷新列表再试。');
      const dims=Object.entries(r.dimensions||{}).filter(([k,v])=>k!=='model'&&v?.label);
      const score=r.dimensions?.check_1, advanced=Object.keys(score?.advanced||{});
      const breakdown=score?.basic==null?'':`<p>基础项 ${esc(score.basic)} / 80 · 亮点 ${advanced.length*5} / 20</p>
        <p class="hint">${advanced.length?advanced.map(esc).join('、'):'未记录额外亮点'}${score.verification?' · '+(score.verification==='corroborated'?'二次核验通过':'待人工确认'):''}</p>
        <p class="hint">以下为原始权重分，按适用项折算至 80 分。</p>`;
      box.innerHTML=`<section class="gov-result"><b>${r.ai_score==null?'暂不计分':esc(r.ai_score)+' 分'}</b> ${esc(verdictText(r.verdict))}</section>`+
        meta([['知识库',x.workspace_name],['库所属部门',x.owner_department],['上传人',x.uploader_name],['上传月',x.upload_month],['评审时间',beijingTime(r.created_at)],['文体',r.genre],['规则版本',r.rule_version],['模型版本',r.model_config_version]])+
        `${breakdown}<h3>检查项</h3>${dims.map(([,v])=>`<div class="gov-check"><span>${esc(v.label)}</span><b>${v.reason==='inapplicable'?'不适用':esc(v.score??'—')+' / '+esc(v.cap??'—')}</b></div>`).join('')||'<p>无分项记录</p>'}
        <h3>问题与复核依据</h3>${(r.findings||[]).map(f=>`<p>${esc(f.message)}${f.deduction?'（扣 '+esc(f.deduction)+' 分）':''}</p>`).join('')||'<p class="hint">无问题记录</p>'}`;
    }catch(e){
      if(aborted(e))return;
      box.innerHTML=`<p>${esc(e.message)}</p><button class="secondary">重试</button>`;box.querySelector('button').onclick=detail
    }
  }
  detail()
}

function registerFiles(x){
  exploreRoute('documents',{ws:x.workspace_id,wsName:x.name})
}
async function showRegister(view,{local=false}={}){
  const controller=navAbort,config=registerViews[view],reviews=view==='reviews',params=routeParams();
  const valid=(key,values)=>values.includes(params.get(key))?params.get(key):'';
  const filters={query:(params.get('query')||'').slice(0,120),limit:Number(valid('limit',['10','20','50']))||10};
  filters.offset=Math.min(1e7,Math.max(0,parseInt(params.get('offset'))||0));
  for(const [key,options] of Object.entries(config.fields))filters[key]=valid(key,options.slice(1).map(a=>a[0]));
  filters[config.key]=valid(config.key,config.chips.slice(1).map(a=>a[0]));
  if(reviews)filters.month=/^\d{4}-(0[1-9]|1[0-2])$/.test(params.get('month'))?params.get('month'):'';
  if(!local){
    shell(config.title,config.sub,`<div class="gov" id="gov-register">
      <div class="gov-metrics" aria-live="polite"></div>
      <section class="card gov-panel"><form role="search" class="gov-tools">
        <label class="gov-input"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="10" cy="10" r="7"/><path d="M15 15l6 6"/></svg>
          <input name="query" type="search" maxlength="120" autocomplete="off" aria-label="${config.placeholder}" placeholder="${config.placeholder}"></label>
        ${reviews?'<label class="gov-date">上传月 <input type="month" name="month" aria-label="上传月"></label>':''}
        ${Object.entries(config.fields).map(([k,v])=>registerSelect(k,v)).join('')}
        <button class="primary">查询</button><button type="reset" class="gov-link">重置</button>
      </form><div class="gov-strip"><div class="gov-tabs">${config.chips.map((item,i)=>`<button data-tab="${i?item[0]:''}">${i?item[1]:item}</button>`).join('')}</div><span data-total></span></div>
      <div role="status" data-status></div><div data-results></div></section></div>`, '<button class="secondary" id="gov-refresh">刷新</button>')
  }
  const root=document.querySelector('#gov-register'),form=root.querySelector('form'),fields=form.elements;
  const status=root.querySelector('[data-status]'),rows=root.querySelector('[data-results]');
  for(const key of Object.keys(filters))if(fields[key]&&fields[key].value!==filters[key])fields[key].value=filters[key];
  const update=(patch={},typing=false)=>{
    const next={...filters,...Object.fromEntries(new FormData(form)),offset:0,...patch};
    next.query=next.query.trim();
    if(typing){
      exploreRoute(view,next,{replace:true});render()
    }else if(Object.keys(next).some(key=>next[key]!==filters[key]))exploreRoute(view,next);
    else render()
  };
  let timer, composing=false;
  const input=fields.query;
  const debounce=()=>{clearTimeout(timer);if(!composing)timer=setTimeout(()=>update({},true),380)};
  controller?.signal.addEventListener('abort',()=>clearTimeout(timer),{once:true});
  input.addEventListener('compositionstart',()=>{composing=true;clearTimeout(timer)},{signal:controller?.signal});
  input.addEventListener('compositionend',()=>{composing=false;debounce()},{signal:controller?.signal});
  input.oninput=e=>{if(!e.isComposing)debounce()};
  form.onsubmit=e=>{e.preventDefault();if(!composing)update()};
  form.onreset=e=>{e.preventDefault();clearTimeout(timer);exploreRoute(view,{});if(!params.size)render()};
  for(const el of form.querySelectorAll('select,[type=month]'))el.onchange=()=>update();
  root.querySelectorAll('[data-tab]').forEach(b=>{
    b.setAttribute('aria-pressed',String(b.dataset.tab===filters[config.key]));
    b.onclick=()=>update({[config.key]:b.dataset.tab})
  });
  document.getElementById('gov-refresh').onclick=()=>render();
  const query=new URLSearchParams(Object.entries(filters).filter(([,v])=>v!==''));
  root.setAttribute('aria-busy','true');
  rows.inert=true;
  const wait=setTimeout(()=>{status.textContent='正在更新…'},350);
  try{
    const d=await api('/api/v1/'+view+'?'+query);
    ensureCurrentNav(controller);
    if(filters.offset&&filters.offset>=d.total){
      update({offset:Math.max(0,Math.floor((d.total-1)/filters.limit)*filters.limit)},true);return false
    }
    status.textContent='';
    root.querySelector('.gov-metrics').innerHTML=registerMetrics(view,d);
    root.querySelector('[data-total]').textContent='共 '+nf(d.total)+' 条';
    rows.innerHTML=d.total?registerRows(view,d.items)+registerPager(d):
      '<div class="empty">没有符合条件的记录。<button class="gov-link" data-clear>清除筛选</button></div>';
    const clear=rows.querySelector('[data-clear]');if(clear)clear.onclick=()=>form.reset();
    rows.querySelectorAll('[data-detail]').forEach(b=>b.onclick=()=>registerDrawer(d.items[b.dataset.detail],reviews));
    rows.querySelectorAll('[data-files]').forEach(b=>b.onclick=()=>registerFiles(d.items[b.dataset.files]));
    rows.querySelectorAll('[data-manage]').forEach(b=>b.onclick=()=>goWs(d.items[b.dataset.manage].workspace_id));
    rows.querySelectorAll('[data-page]').forEach(b=>b.onclick=()=>update({offset:(Number(b.dataset.page)-1)*d.limit}));
    const size=rows.querySelector('[data-pagesize]');if(size)size.onchange=()=>update({limit:Number(size.value)});
  }catch(e){
    if(aborted(e)||controller!==navAbort)return false;
    rows.replaceChildren();root.querySelector('.gov-metrics').replaceChildren();root.querySelector('[data-total]').textContent='';
    status.innerHTML=`<p>${esc(e.message)} <button class="secondary">重试</button></p>`;status.querySelector('button').onclick=()=>render()
  }finally{
    clearTimeout(wait);
    if(controller===navAbort){rows.inert=false;root.setAttribute('aria-busy','false')}
  }
}
