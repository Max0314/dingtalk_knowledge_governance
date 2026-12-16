/* Local metadata exploration. The hash records applied filters and drill position. */
function routeParams(){return new URLSearchParams(location.hash.split('?')[1]||'')}

const workspaceLevelOptions=[[1,'C','公司级'],[2,'D','部门级'],[4,'P','项目级'],[8,'I','个人级'],[16,'','其他']];
const defaultWorkspaceLevels=23;
function workspaceLevelMask(value,fallback=defaultWorkspaceLevels){
  return /^(?:[0-9]|[12]\d|3[01])$/.test(String(value))?Number(value):fallback;
}
function workspaceLevelSummary(mask){
  return workspaceLevelOptions.filter(([bit])=>mask&bit).map(([,code,label])=>code||label).join('、')||'未选等级';
}

const explorerPositions=new Map();
const explorerPanels={period:'.kg-chart-details',search:'#kg-search-form .kg-more-filters'};
let explorerEntrySequence=0;

function ensureExplorerEntry(){
  if(history.state?.kgEntry)return history.state.kgEntry;
  const entry=`${Date.now()}-${++explorerEntrySequence}`;
  history.replaceState({...history.state,kgEntry:entry},'',location.href);
  return entry;
}

function saveExplorerPosition(hash){
  const entry=state.renderEntry;
  if(!hash||!entry)return null;
  const position={hash,scrollY:window.scrollY,panels:{},
    rank:document.querySelector('.kg-rank-list')?.scrollTop,
    period:document.querySelector('.kg-chart-details .table-wrap')?.scrollTop};
  for(const [key,selector] of Object.entries(explorerPanels)){
    const panel=document.querySelector(selector);
    if(panel)position.panels[key]=panel.open;
  }
  explorerPositions.delete(entry);explorerPositions.set(entry,position);
  if(explorerPositions.size>40)explorerPositions.delete(explorerPositions.keys().next().value);
  return position;
}

function explorerPosition(hash,matchHash=false){
  const original=explorerPositions.get(history.state?.kgEntry)||history.state?.kgPosition;
  return original||(matchHash?[...explorerPositions.values()].findLast(position=>position.hash===hash):null);
}

function restoreExplorerPosition(position){
  for(const [key,open] of Object.entries(position.panels)){
    const panel=document.querySelector(explorerPanels[key]);if(panel)panel.open=open;
  }
  const rank=document.querySelector('.kg-rank-list'),period=document.querySelector('.kg-chart-details .table-wrap');
  if(rank&&position.rank!=null)rank.scrollTop=position.rank;
  if(period&&position.period!=null)period.scrollTop=position.period;
  if(Math.abs(window.scrollY-position.scrollY)>1)window.scrollTo(0,position.scrollY);
}

function rememberPagePosition(){
  const position=saveExplorerPosition(state.renderHash||location.hash);
  history.replaceState({...history.state,kgPosition:position},'',location.href);
}

function exploreRoute(view,filters,{replace=false,restore=false,resultAnchor=false,folderTrail,folderBack}={}){
  const params=new URLSearchParams();
  Object.entries(filters).forEach(([key,value])=>{if(value!==''&&value!=null)params.set(key,value)});
  const hash=`#/${view}${params.size?'?'+params:''}`;
  if(hash===location.hash)return;
  if(replace){history.replaceState(history.state,'',hash);state.renderHash=hash;return}
  rememberPagePosition();
  const sameSearch=view==='documents'&&state.routeKey==='documents';
  history.pushState({resultAnchor,folderTrail:folderTrail??(sameSearch?history.state?.folderTrail:null),
    folderBack:folderBack??(sameSearch?history.state?.folderBack:'')},'',hash);
  state.depth++;
  render({restore,restoreMatch:restore});
}

function explorerFeedback(status,text='',retry=null){
  status.hidden=!text;
  status.classList.toggle('kg-update-pending',Boolean(text&&!retry));
  status.classList.toggle('kg-update-error',Boolean(retry));
  status.textContent=text;
  if(retry){const control=document.createElement('button');control.type='button';control.textContent='重试';control.onclick=retry;status.append(control)}
}

function drillButton(label,action,current=false){
  return current?`<span aria-current="location">${esc(label)}</span>`:`<button type="button" data-time-depth="${action}">${esc(label)}</button>`;
}

function filterChip(label,keys){
  return `<button type="button" class="kg-filter-chip" data-clear-keys="${esc(keys)}" aria-label="移除${esc(label)}">${esc(label)} <span aria-hidden="true">×</span></button>`;
}

function bindFilterChips(host,filters,go){
  host.querySelectorAll('[data-clear-keys]').forEach(chip=>chip.onclick=()=>{
    const next={...filters};
    chip.dataset.clearKeys.split(',').forEach(key=>delete next[key]);
    go(next);
  });
}

function analysisState(){
  const params=routeParams(),st=Object.fromEntries(params);
  st.levels=workspaceLevelMask(st.levels);
  st.period=({all:'all',month:'month',year:'year'})[st.period]||(st.month?'month':'year');
  st.month=st.period==='month'&&/^\d{4}-\d{2}$/.test(st.month||'')?st.month:st.period==='month'?dashboardMonth():'';
  st.year=st.period==='year'&&/^\d{4}$/.test(st.year||'')?st.year:st.period==='year'?dashboardMonth().slice(0,4):'';
  st.day=st.month&&st.day?.startsWith(st.month+'-')&&/^\d{4}-\d{2}-\d{2}$/.test(st.day)?st.day:'';
  st.groupBy=st.groupBy==='uploader'?'uploader':'owner';
  st.sort=['routine','bulk'].includes(st.sort)?st.sort:'total';
  const modes=st.month?['calendar','trend','cumulative','composition']:['trend','cumulative','composition'];
  st.chart=modes.includes(st.chart)?st.chart:modes[0];
  return st;
}

function analysisRoute(st,change){exploreRoute('increments',{...st,...change})}

function analysisQuery(st,override={}){
  const f={...st,...override};
  return new URLSearchParams({year:f.year||'',month:f.month||'',day:f.day||'',scope:f.scope||'',levels:workspaceLevelMask(f.levels),group_by:f.groupBy,
    owner_department:f.owner||'',workspace_id:f.ws||'',department:f.dept||'',biz_group:f.group||'',person:f.person||'',
    exact_org:'true',include_scores:'false'});
}

function goToAnalysis(year,month='',scope='',workspace={}){
  exploreRoute('increments',{period:month?'month':year?'year':'all',year,month,scope,ws:workspace.id,wsName:workspace.name});
}

function analysisTimeLabel(st){
  if(st.day)return `${Number(st.day.slice(5,7))} 月 ${Number(st.day.slice(8))} 日`;
  if(st.month)return `${st.month.slice(0,4)} 年 ${Number(st.month.slice(5))} 月`;
  return st.year?`${st.year} 年`:'全部年份';
}

function fullAnalysisTime(st){return st.day?`${st.day.slice(0,4)} 年 ${analysisTimeLabel(st)}`:st.year?`${st.year} 年全年`:analysisTimeLabel(st)}

function searchFromAnalysis(st){
  exploreRoute('documents',{kind:'file',year:st.year,month:st.month,day:st.day,scope:st.scope,levels:st.levels,owner:st.owner,
    ws:st.ws,wsName:st.wsName,dept:st.dept,group:st.group,employee:st.person,personLabel:st.personLabel,backTo:state.analysisView?.appliedHash||location.hash});
}

function dismissDashboardPopovers(event){
  const toolbar=document.querySelector('#analysisFilters');
  if(!toolbar)return;
  for(const details of toolbar.querySelectorAll('.kg-control-popover[open]')){
    if(!details.contains(event.target))details.open=false;
  }
  const search=toolbar.querySelector('#kg-dashboard-search');
  if(search&&!search.contains(event.target))state.analysisView?.closeSearch?.();
}

function analysisControls(st){
  const current=dashboardMonth(),currentYear=current.slice(0,4),year=st.year||st.month?.slice(0,4)||currentYear;
  const holder=document.querySelector('#analysisControls');
  state.analysisView.filters=st;
  const selectedLevels=workspaceLevelMask(st.levels);
  const crumbs=[drillButton('全部年份','all',st.period==='all')];
  if(st.year||st.month)crumbs.push(drillButton(`${year} 年`,'year',st.period==='year'));
  if(st.month)crumbs.push(drillButton(`${Number(st.month.slice(5))} 月`,'month',!st.day));
  if(st.day)crumbs.push(drillButton(`${Number(st.day.slice(8))} 日`,'day',true));
  const chips=[st.owner&&filterChip(`库归属 · ${st.owner}`,'owner'),
    st.dept&&filterChip(`上传人归属 · ${st.dept}`,'dept,group,person,personLabel'),
    st.group&&filterChip(`业务组 · ${st.group}`,'group,person,personLabel'),st.person&&filterChip(st.personLabel||'已选上传人','person,personLabel'),
    st.ws&&filterChip(st.wsName||'已选知识库','ws,wsName')].filter(Boolean);
  holder.innerHTML=`<details class="kg-control-popover" id="kg-time-control"><summary><span>时间</span><b>${esc(fullAnalysisTime(st))}</b></summary>
        <div class="kg-control-menu kg-time-menu"><div class="kg-control-head"><strong>选择统计时间</strong><div class="kg-year-step">
          <button type="button" class="secondary" data-year-step="-1" aria-label="前一年">‹</button><label class="sr-only" for="kg-picker-year">年份</label>
          <input class="input" id="kg-picker-year" type="number" min="1900" max="${currentYear}" value="${esc(year)}" required>
          <button type="button" class="secondary" data-year-step="1" aria-label="后一年">›</button></div></div>
          <div id="kg-month-grid" class="kg-month-grid"></div><div class="kg-control-foot">
          <button type="button" class="secondary" data-time-preset="year">查看全年</button><button type="button" class="secondary" data-time-preset="current">本月</button>
          <button type="button" class="secondary" data-time-preset="all">全部年份</button></div></div></details>
      <label class="kg-scope-control"><span>范围</span><select class="input" name="scope" aria-label="组织范围"><option value="">全部已收录库</option><option value="rd_system" ${st.scope?'selected':''}>研发七部门所属库</option></select></label>
      <details class="kg-control-popover" id="kg-level-control"><summary><b>统计范围</b><span class="kg-filter-count" aria-label="已选等级">${workspaceLevelOptions.filter(([bit])=>selectedLevels&bit).length}/${workspaceLevelOptions.length}</span></summary>
        <form class="kg-control-menu kg-level-menu" id="kg-level-form"><fieldset><legend>计入统计的知识库等级</legend>
          ${workspaceLevelOptions.map(([bit,code,label])=>`<label><input type="checkbox" name="level" value="${bit}" ${selectedLevels&bit?'checked':''}>${code?`${code} · `:''}${label}</label>`).join('')}
          </fieldset><div class="kg-control-foot"><button type="button" class="kg-inline-link" id="kg-level-default">恢复默认</button>
          <button type="submit" class="primary">应用</button></div></form></details>`;
  const trail=document.querySelector('#analysisTrail');
  trail.innerHTML=`<div class="kg-explorer-top"><nav class="kg-breadcrumb" aria-label="时间下钻路径">${crumbs.join('<span aria-hidden="true">›</span>')}</nav>
      <button type="button" class="secondary kg-quiet" id="kg-analysis-back" ${st.period==='all'?'hidden':''}>← ${st.day?'返回整月':st.month?'返回全年':'返回全部年份'}</button></div>
    ${chips.length?`<div class="kg-chip-row" aria-label="当前筛选">${chips.join('')}</div>`:''}`;
  const setDepth=depth=>analysisRoute(st,{period:depth,year:depth==='year'?year:'',month:depth==='month'?st.month:'',day:'',chart:depth===st.period?st.chart:''});
  trail.querySelectorAll('[data-time-depth]').forEach(button=>button.onclick=()=>setDepth(button.dataset.timeDepth));
  trail.querySelector('#kg-analysis-back').onclick=()=>setDepth(st.day?'month':st.month?'year':'all');
  bindFilterChips(trail,st,next=>exploreRoute('increments',next));
  const time=holder.querySelector('#kg-time-control'),levelControl=holder.querySelector('#kg-level-control'),picker=holder.querySelector('#kg-picker-year');
  const grid=holder.querySelector('#kg-month-grid');
  const drawMonths=()=>{
    const value=picker.value;
    time.querySelector('[data-year-step="-1"]').disabled=Number(value)<=1900;
    time.querySelector('[data-year-step="1"]').disabled=Number(value)>=Number(currentYear);
    grid.innerHTML=Array.from({length:12},(_,index)=>{
      const month=`${value}-${String(index+1).padStart(2,'0')}`;
      return `<button type="button" data-pick-month="${esc(month)}" aria-pressed="${month===st.month}" ${(picker.checkValidity()&&month<=current)?'':'disabled'}>${index+1} 月</button>`;
    }).join('');
  };
  const pick=(period,chosenYear='',month='')=>{
    time.open=false;
    time.querySelector('summary').focus({preventScroll:true});
    analysisRoute(st,{period,year:chosenYear,month,day:'',chart:st.period===period?st.chart:''});
  };
  grid.onclick=event=>{const button=event.target.closest('[data-pick-month]');if(button&&!button.disabled)pick('month','',button.dataset.pickMonth)};
  picker.oninput=drawMonths;drawMonths();
  time.querySelectorAll('[data-year-step]').forEach(button=>button.onclick=()=>{
    picker.value=Math.max(1900,Math.min(Number(currentYear),Number(picker.value||year)+Number(button.dataset.yearStep)));
    drawMonths();
  });
  time.querySelectorAll('[data-time-preset]').forEach(button=>button.onclick=()=>{
    const value=button.dataset.timePreset;
    if(value==='year'&&picker.reportValidity())pick('year',picker.value);
    if(value==='current')pick('month','',current);
    if(value==='all')pick('all');
  });
  time.ontoggle=()=>{
    if(time.open)levelControl.open=false;
    else {picker.value=year;drawMonths()}
  };
  [time,levelControl].forEach(popover=>popover.onkeydown=event=>{
    if(event.key==='Escape'&&popover.open){popover.open=false;popover.querySelector('summary').focus({preventScroll:true})}
  });
  const scope=holder.querySelector('[name="scope"]');
  scope.onchange=()=>{const next=scope.value;scope.value=st.scope||'';analysisRoute(st,{scope:next})};
  const levelForm=holder.querySelector('#kg-level-form');
  const checkboxes=[...levelForm.querySelectorAll('[name="level"]')];
  levelControl.ontoggle=()=>{if(levelControl.open)time.open=false;else levelForm.reset()};
  holder.querySelector('#kg-level-default').onclick=()=>{
    checkboxes.forEach(input=>{input.checked=Boolean(defaultWorkspaceLevels&Number(input.value))});
  };
  levelForm.onsubmit=event=>{
    event.preventDefault();
    const levels=checkboxes.reduce((mask,input)=>input.checked?mask|Number(input.value):mask,0);
    levelControl.open=false;
    levelControl.querySelector('summary').focus({preventScroll:true});
    if(levels!==selectedLevels)analysisRoute(st,{levels});
  };
}

function periodRows(tree){
  const rows=new Map(tree.rows.map(row=>[row.key,row]));
  if(!tree.year&&!tree.month)return [...rows.values()].sort((a,b)=>a.key.localeCompare(b.key));
  const current=dashboardMonth(),prefix=tree.month||tree.year;
  const size=tree.month?new Date(Date.UTC(Number(prefix.slice(0,4)),Number(prefix.slice(5)),0)).getUTCDate():
    prefix===current.slice(0,4)?Number(current.slice(5)):12;
  return Array.from({length:size},(_,i)=>{
    const key=`${prefix}-${String(i+1).padStart(2,'0')}`;
    return rows.get(key)||{key,total:0,routine:0,bulk:0};
  });
}

function lineOption(rows,mode,comparison=[]){
  const byKey=new Map(comparison.map(row=>[row.key.slice(4),row.total]));
  let current=0,prior=0;
  const total=rows.map(row=>{current+=row.total;return mode==='cumulative'?current:row.total});
  const option=stackedOption(rows.map(row=>({month:row.label,routine:row.routine,bulk_import:row.bulk})));
  if(mode==='composition')return option;
  const series=[{name:mode==='cumulative'?'本期累计':'新增文件',type:'line',data:total,showSymbol:rows.length<17,symbolSize:7,
    lineStyle:{width:3,color:'#087f75'},itemStyle:{color:'#087f75'},areaStyle:{color:'#087f751b'}}];
  if(comparison.length){
    series.push({name:'上年同期',type:'line',data:rows.map(row=>row.key===dashboardMonth()?null:prior+=(byKey.get(row.key.slice(4))||0)),showSymbol:false,
      lineStyle:{width:2,type:'dashed',color:'#657cb9'},itemStyle:{color:'#657cb9'}});
  }
  return {...option,legend:{top:0},tooltip:{trigger:'axis',axisPointer:{type:'line'}},series};
}

function renderCalendar(st,rows,drill){
  const current=dashboardMonth(),now=Number(new Intl.DateTimeFormat('en',{day:'numeric',timeZone:'Asia/Shanghai'}).format(new Date()));
  const first=(new Date(st.month+'-01T00:00:00Z').getUTCDay()+6)%7;
  const max=Math.max(1,...rows.map(row=>row.total));
  const chart=document.querySelector('#kg-plot');
  chart.innerHTML=`<div class="kg-calendar" aria-label="每日新增日历">
    ${['一','二','三','四','五','六','日'].map(d=>`<span class="kg-calendar-weekday">${d}</span>`).join('')}
    ${'<span aria-hidden="true"></span>'.repeat(first)}${rows.map((row,index)=>{
      const intensity=row.total?Math.max(1,Math.ceil((row.total/max)**.65*4)):0;
      const future=st.month===current&&index+1>now;
      return `<button type="button" data-chart-day="${row.key}" class="kg-cal-${intensity}" aria-pressed="${st.day===row.key}" ${future?'disabled':''}
        aria-label="${esc(row.key)}，${future?'未来日期':`${nf(row.total)} 份新增`}"><b>${index+1}</b><small>${future?'—':nf(row.total)}</small></button>`;
  }).join('')}</div><div class="kg-calendar-legend"><span>新增较少</span><i class="kg-cal-0"></i><i class="kg-cal-1"></i><i class="kg-cal-2"></i><i class="kg-cal-3"></i><i class="kg-cal-4"></i><span>新增较多</span></div>`;
  chart.querySelectorAll('[data-chart-day]').forEach(button=>button.onclick=()=>drill(button.dataset.chartDay));
}

function incrementCsv(rows,st){
  const lines=[['时间','新增文件','日常新增','批量导入'],...rows.map(row=>[row.key,row.total,row.routine,row.bulk])];
  const url=URL.createObjectURL(new Blob(['\ufeff'+lines.map(row=>row.join(',')).join('\n')],{type:'text/csv;charset=utf-8'}));
  const link=document.createElement('a');link.href=url;link.download=`知识库新增-${st.day||st.month||st.year||'全部年份'}.csv`;link.click();
  setTimeout(()=>URL.revokeObjectURL(url),0);
}

function drillAnalysis(key){
  const st=state.inc;
  if(st.period==='all')analysisRoute(st,{period:'year',year:key,chart:''});
  else if(st.period==='year')analysisRoute(st,{period:'month',month:key,year:'',chart:'calendar'});
  else if(key!==st.day&&key.slice(0,7)===st.month&&key<=searchToday())analysisRoute(st,{day:key});
}

function keepExplorerAnchor(anchor,update){
  const offset=anchor.getBoundingClientRect().top,scrolled=window.scrollY>0;
  update();
  const shift=anchor.getBoundingClientRect().top-offset;
  if(scrolled&&Math.abs(shift)>1)window.scrollBy(0,shift);
}

function paintAnalysis(st,tree,view){
  const card=document.querySelector('#treeCard');
  const rows=periodRows(tree),today=searchToday(),observed=st.month?rows.filter(row=>row.key<=today):rows;
  const selected=st.day?observed.filter(row=>row.key===st.day):observed;
  const total=selected.reduce((sum,row)=>sum+row.total,0),bulk=selected.reduce((sum,row)=>sum+row.bulk,0);
  const label=analysisTimeLabel(st);
  const workspaceGroups=Boolean(st.person||(st.groupBy==='owner'&&st.owner));
  const groupTitle=workspaceGroups?'知识库':st.groupBy==='owner'?'库所属部门':st.group?'上传人':st.dept?'业务组':'上传人所属部门';
  const modes=st.month?{calendar:'日历',trend:'趋势',cumulative:'累计',composition:'构成'}:{trend:'趋势',cumulative:'累计',composition:'构成'};
  const notes=[label,`占所选范围 ${total?Math.round((total-bulk)*100/total):0}%`,`占所选范围 ${total?Math.round(bulk*100/total):0}%`];
  document.querySelectorAll('#analysisMetrics .kg-kpi').forEach((item,index)=>{
    item.querySelector('.kg-kpi-number span').textContent=nf([total,total-bulk,bulk][index]);
    item.querySelector('.kg-kpi-note').textContent=notes[index];
  });
  card.querySelector('#kg-main-title').textContent=st.day?'月内视图':st.month?'月内新增':'新增变化';
  card.querySelector('#kg-main-scope').textContent=`${label} · ${tree.scope_label}`;
  card.querySelector('#kg-rank-title').textContent=`${groupTitle}分布`;
  card.querySelector('#kg-rank-scope').textContent=st.wsName?`${label} · ${st.wsName}`:label;
  card.querySelector('#kg-rank-meaning').value=st.groupBy;
  card.querySelector('#kg-rows-order').value=st.sort;
  card.querySelector('#kg-selected-label').textContent=label;
  card.querySelector('#kg-selected-count').textContent=total?`${nf(total)} 份新增`:'该范围暂无新增';
  card.querySelector('#kg-find-selection').textContent=st.day?'查看当天文档 →':'查看该范围文档 →';
  card.querySelector('#kg-find-selection').onclick=()=>searchFromAnalysis(st);
  card.querySelector('#csvBtn').onclick=()=>incrementCsv(selected,st);
  const seriesKey=JSON.stringify(rows.map(row=>[row.key,row.total,row.routine,row.bulk]));
  if(view.seriesKey!==seriesKey){
    view.seriesKey=seriesKey;
    const table=card.querySelector('#kg-period-rows');
    const panel=table.closest('.table-wrap'),scroll=panel.scrollTop;
    table.innerHTML=observed.map(row=>`<tr><td><button type="button" class="kg-inline-link" data-period="${row.key}">${esc(dateLabel(row.key,tree.level))} ›</button></td><td class="num">${nf(row.total)}</td><td class="num">${nf(row.routine)}</td><td class="num">${nf(row.bulk)}</td></tr>`).join('');
    table.onclick=event=>{const button=event.target.closest('[data-period]');if(button)drillAnalysis(button.dataset.period)};
    panel.scrollTop=scroll;
  }
  const tabs=card.querySelector('#kg-plot-modes');
  if(tabs.childElementCount!==Object.keys(modes).length){
    tabs.innerHTML=Object.entries(modes).map(([mode,text])=>`<button type="button" data-chart-mode="${mode}">${text}</button>`).join('');
  }
  const drawChart=async()=>{
    const mode=st.chart,plot=card.querySelector('#kg-plot'),hint=card.querySelector('#kg-plot-note');
    tabs.querySelectorAll('button').forEach(control=>control.setAttribute('aria-pressed',String(control.dataset.chartMode===mode)));
    hint.textContent=mode==='calendar'?'点选日期可在保留月历的同时查看当日分布。':st.month?'点选数据点可查看当天明细。':'点选图中的时间进入下一层。';
    const changed=view.plotKey!==mode+seriesKey;
    view.plotKey=mode+seriesKey;
    if(mode==='calendar'){
      if(changed){disposeChart('incChart');renderCalendar(st,rows,drillAnalysis)}
      else plot.querySelectorAll('[data-chart-day]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.chartDay===st.day)));
      return;
    }
    if(!plot.querySelector('#incChart'))plot.innerHTML='<div id="incChart" class="chart kg-main-chart" aria-label="所选范围文件新增趋势"></div>';
    const chartRows=observed.map(row=>({...row,label:dateLabel(row.key,tree.level)}));
    const paint=(comparison=[])=>{
      renderChart('incChart',lineOption(chartRows,mode,comparison));
      bindChartDrill('incChart',{keys:observed.map(row=>row.key),labels:chartRows.map(row=>row.label),onDrill:drillAnalysis});
    };
    if(mode==='cumulative'&&(st.year||st.month)){
      const prior=String(Number((st.year||st.month).slice(0,4))-1);
      const query=String(analysisQuery(st,{year:st.year?prior:'',month:st.month?prior+st.month.slice(4):'',day:'',groupBy:'owner'}));
      if(view.comparison?.key===query){
        if(changed||view.drawnComparison!==query)paint(view.comparison.rows);
        view.drawnComparison=query;
      }else{
        if(changed||view.drawnComparison)paint();
        view.drawnComparison=null;
        const controller=navAbort;
        const previous=await optional(api('/api/v1/metrics/increments/tree?'+query)).catch(()=>null);
        if(!card.isConnected||state.inc!==st||st.chart!==mode||controller!==navAbort)return;
        if(previous){view.comparison={key:query,rows:previous.rows};view.drawnComparison=query;paint(previous.rows)}
        else{hint.textContent='上年同期暂未加载。';return}
      }
      if(!view.comparison.rows.length)hint.textContent='当前范围暂无上年同期记录。';
      else if(st.year===today.slice(0,4))hint.textContent='上年同期对比至最近一个完整月份。';
    }else if(changed){
      view.drawnComparison=null;paint();
    }
  };
  tabs.onclick=event=>{
    const button=event.target.closest('[data-chart-mode]');
    if(!button||st.chart===button.dataset.chartMode)return;
    st.chart=button.dataset.chartMode;
    if(!card.hasAttribute('aria-busy')){exploreRoute('increments',st,{replace:true});view.appliedHash=location.hash}
    drawChart();
  };
  drawChart();
  const drawRank=()=>{
    const host=card.querySelector('#kg-breakdown'),ordered=[...(tree.breakdown||[])].sort((a,b)=>b[st.sort]-a[st.sort]||a.label.localeCompare(b.label,'zh-CN'));
    const refocus=host.contains(document.activeElement);
    const scroll=groupTitle===view.groupTitle?host.querySelector('.kg-rank-list')?.scrollTop:0;
    view.groupTitle=groupTitle;
    const max=Math.max(1,ordered[0]?.[st.sort]||0);
    const action=row=>workspaceGroups?row.workspace_id&&!st.ws:st.groupBy==='owner'?true:!st.group||Boolean(row.person_key);
    host.innerHTML=ordered.length?`<ul class="kg-rank-list">${ordered.map((row,index)=>{
      const content=`<span class="kg-rank-index">${index+1}</span><span class="kg-rank-info"><b>${esc(row.label)}</b><i style="--rank:${Math.round(row[st.sort]*100/max)}%"></i></span><strong>${nf(row[st.sort])}</strong>`;
      return `<li>${action(row)?`<button type="button" data-rank-row="${index}">${content}<span aria-hidden="true">›</span></button>`:`<div>${content}</div>`}</li>`;
    }).join('')}</ul>`:'<p class="kg-empty">暂无分布数据</p>';
    const list=host.querySelector('.kg-rank-list');if(list&&scroll!=null)list.scrollTop=scroll;
    if(refocus)card.querySelector('#kg-rank-title').focus({preventScroll:true});
    host.querySelectorAll('[data-rank-row]').forEach(button=>button.onclick=()=>{
      const row=ordered[Number(button.dataset.rankRow)];
      const change=workspaceGroups?{ws:row.workspace_id,wsName:row.label}:st.groupBy==='owner'?{owner:row.label}:
        st.group?{person:row.person_key,personLabel:row.label}:st.dept?{group:row.label}:{dept:row.label};
      analysisRoute(st,change);
    });
  };
  card.querySelector('#kg-rank-meaning').onchange=event=>{const next=event.target.value;event.target.value=st.groupBy;analysisRoute(st,{groupBy:next})};
  card.querySelector('#kg-rows-order').onchange=event=>{
    st.sort=event.target.value;
    if(!card.hasAttribute('aria-busy')){exploreRoute('increments',st,{replace:true});view.appliedHash=location.hash}
    drawRank();
  };
  drawRank();
}

async function renderTreeSection(st=analysisState()){
  const card=document.querySelector('#treeCard'),view=state.analysisView;
  if(!card||!view)return false;
  const status=document.querySelector('#kg-analysis-feedback'),layout=card.querySelector('.kg-explorer-grid');
  const controller=navAbort;
  const actions=card.querySelectorAll('#kg-find-selection,#csvBtn');
  actions.forEach(button=>{button.disabled=true});
  card.setAttribute('aria-busy','true');
  explorerFeedback(status,`${view.loaded?'正在更新':'正在读取'} ${fullAnalysisTime(st)}…`);
  let error='';
  const tree=await regionFetch('increments-tree','/api/v1/metrics/increments/tree?'+analysisQuery(st),null,{onError:message=>{error=message}});
  if(controller!==navAbort||!card.isConnected)return false;
  card.removeAttribute('aria-busy');
  if(!tree){
    if(view.loaded)actions.forEach(button=>{button.disabled=false});
    if(error)explorerFeedback(status,`${error}${view.loaded?' 当前显示上次结果。':''}`,()=>renderTreeSection(st));
    return false;
  }
  const active=document.activeElement;
  const focusTarget=active?.closest('#kg-time-control')?'#kg-time-control summary':active?.closest('#kg-level-control')?'#kg-level-control summary':
    active?.matches('#analysisFilters [name="scope"]')?'#analysisFilters [name="scope"]':'';
  keepExplorerAnchor(layout,()=>{
    state.inc=st;
    analysisControls(st);
    if(focusTarget)document.querySelector(focusTarget).focus({preventScroll:true});
    paintAnalysis(st,tree,view);
    view.loaded=true;
    view.appliedHash=location.hash;
    actions.forEach(button=>{button.disabled=false});
    explorerFeedback(status);
  });
  void loadKnowledgeInventory(st.scope,st.levels);
  return true;
}

async function increments({local=false}={}){
  if(!local){
    state.analysisView={};
    shell('知识库看板','查看新增走向，从时间和归属定位文档。',`
      <section class="card kg-filter-panel kg-sticky-tools" id="analysisFilters" aria-label="看板筛选">
        <div class="kg-tools-row"><div id="analysisControls" class="kg-analysis-controls"></div>
          <div id="kg-dashboard-search" class="kg-dashboard-search">
            <input class="input" type="text" role="combobox" aria-label="搜索知识库、人员、部门、业务组" aria-autocomplete="list" aria-expanded="false" aria-controls="kg-dashboard-options"
              placeholder="搜索知识库、人员、部门、业务组" maxlength="64" autocomplete="off" spellcheck="false">
            <div class="kg-control-menu kg-dashboard-suggestions" hidden><p role="status"></p><ul id="kg-dashboard-options" role="listbox" aria-label="搜索结果"></ul></div>
          </div></div>
      </section>
      <div id="analysisTrail" class="kg-current-context"></div>
      <div id="analysisMetrics" class="kg-kpi-row" aria-live="polite">${['新增文件','日常新增','批量导入'].map((name,index)=>`<article class="card kg-kpi ${index===0?'kg-kpi-feature':''}"><span class="kg-kpi-label">${name}</span><strong class="kg-kpi-number"><span>—</span> <small>份</small></strong><span class="kg-kpi-note"></span></article>`).join('')}</div>
      <div id="treeCard"><div class="kg-analysis-grid kg-explorer-grid">
        <section class="card kg-panel"><div class="kg-panel-heading"><div><h2 id="kg-main-title">新增变化</h2><p id="kg-main-scope"></p></div><div id="kg-plot-modes" class="kg-plot-switch" aria-label="图表视图"></div></div>
          <div id="kg-plot"></div><p class="kg-chart-hint" id="kg-plot-note"></p>
          <div class="kg-selection-summary" aria-live="polite"><div><b id="kg-selected-label"></b><span id="kg-selected-count"></span></div><button type="button" class="primary" id="kg-find-selection" disabled>查看该范围文档 →</button></div>
          <details class="kg-chart-details"><summary>按时间查看明细</summary><div class="table-wrap"><table class="data-table kg-table"><thead><tr><th>时间</th><th class="num">新增</th><th class="num">日常</th><th class="num">批量</th></tr></thead><tbody id="kg-period-rows"></tbody></table></div><button type="button" class="secondary kg-quiet" id="csvBtn" disabled>导出 CSV</button></details>
        </section><section class="card kg-panel kg-distribution"><div class="kg-panel-heading"><div><h2 id="kg-rank-title" tabindex="-1">分布</h2><p id="kg-rank-scope"></p></div>
          <div class="kg-rank-tools"><label class="kg-sort">分布口径<select class="input" id="kg-rank-meaning"><option value="owner">按库所属部门</option><option value="uploader">按上传人所属部门</option></select></label>
          <label class="kg-sort">排序<select class="input" id="kg-rows-order"><option value="total">新增总量</option><option value="routine">日常新增</option><option value="bulk">批量导入</option></select></label></div></div><div id="kg-breakdown"></div></section></div></div>
      <p class="kg-explorer-feedback" id="kg-analysis-feedback" role="status" hidden></p>
      <section class="kg-inventory" id="knowledge-inventory" aria-labelledby="kg-inventory-title">
        <header class="kg-panel-heading"><div><h2 id="kg-inventory-title">知识库盘点</h2><p>当前存量 · 按知识库归属</p></div></header>
        <p class="kg-explorer-feedback" data-inventory-status role="status" hidden></p><div data-inventory-content></div>
      </section>`);
    const st=analysisState();
    analysisControls(st);
    state.analysisView.closeSearch=mountDashboardSearch(document.querySelector('#kg-dashboard-search'),()=>state.analysisView.filters);
    document.addEventListener('pointerdown',dismissDashboardPopovers);
    document.addEventListener('focusin',dismissDashboardPopovers);
    void loadKnowledgeInventory(st.scope,st.levels);
  }
  return renderTreeSection();
}

function searchToday(){
  const parts=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(new Date());
  return ['year','month','day'].map(type=>parts.find(p=>p.type===type).value).join('-');
}

function searchRoute(filters,change={},options={}){
  exploreRoute('documents',{...filters,cursor:'',previous:'',...change},options);
}

function searchDateLabel(filters){
  if(filters.day||filters.month||filters.year)return filters.day||filters.month||filters.year+' 年';
  if(filters.dateFrom||filters.dateTo)return (filters.dateFrom||'不限')+' 至 '+(filters.dateTo||'不限');
  return '';
}

function searchPeriod(filters,preset){
  const clear={year:'',month:'',day:'',dateFrom:'',dateTo:'',when:''};
  if(preset==='inherited')return {};
  if(preset==='current')return {...clear,month:dashboardMonth(),when:preset};
  if(preset==='previous'){
    const [year,month]=dashboardMonth().split('-').map(Number);
    return {...clear,month:new Date(Date.UTC(year,month-2,1)).toISOString().slice(0,7),when:preset};
  }
  if(preset==='recent'){
    const from=new Date(searchToday()+'T00:00:00Z');from.setUTCDate(from.getUTCDate()-29);
    return {...clear,dateFrom:from.toISOString().slice(0,10),dateTo:searchToday(),when:preset};
  }
  if(preset==='custom')return {...clear,dateFrom:filters.dateFrom||'',dateTo:filters.dateTo||''};
  return clear;
}

function docScopeClear(){return {ws:'',wsName:'',folder:'',folderName:'',owner:'',scope:'',levels:''}}

function openSearchFolder(filters,ws,name,trail){
  const folder=trail.at(-1);
  searchRoute(filters,{ws,wsName:name,folder:folder?.node_id||'(根目录)',folderName:folder?.name||'根目录',query:'',ext:'',kind:'all'},
    {resultAnchor:true,folderTrail:trail,folderBack:(filters.folder&&history.state?.folderBack)||location.hash});
}

function searchPath(item){
  const path=item.path;
  if(path?.length)return path.map(part=>part.name).join(' › ');
  if(Array.isArray(path))return '根目录';
  const parts=(item.path_text||'').split('/').filter(Boolean);
  if(parts.at(-1)===item.name)parts.pop();
  return parts.length?parts.join(' › '):'目录待定位';
}

function showSearchPreview(item,button){
  const dialog=document.querySelector('#kg-search-preview'),link=item.url&&safeLink(item.url);
  dialog.innerHTML=`<div class="kg-preview-top"><span class="kg-result-icon" aria-hidden="true">▤</span><button type="button" id="kg-close-preview" class="secondary kg-quiet" aria-label="关闭预览">关闭 ×</button></div>
    <div class="kg-preview-body"><small>文档信息</small><h2 id="kg-preview-title">${esc(item.name)}</h2>
    <p class="kg-result-path">${esc(item.workspace_name)} › ${esc(searchPath(item))}</p>
    <dl><dt>创建日期</dt><dd>${fmt(item.created_day)}</dd><dt>上传人</dt><dd>${fmt(item.uploader_name)}</dd><dt>库所属部门</dt><dd>${fmt(item.owner_department)}</dd>
    <dt>AI 评分</dt><dd>${item.ai_score==null?'暂无有效评审':`${esc(item.ai_score)} 分`}</dd></dl>
    <div class="kg-preview-actions">${link&&link!=='#'?`<a class="primary" href="${link}" target="_blank" rel="noopener noreferrer">在新网办公中打开 ↗</a>`:''}
      ${item.has_detail?'<button type="button" class="secondary" id="kg-full-review">查看评审详情</button>':''}</div></div>`;
  dialog.querySelector('#kg-close-preview').onclick=()=>dialog.close();
  const review=dialog.querySelector('#kg-full-review');if(review)review.onclick=()=>{dialog.close();goDoc(item.node_id)};
  dialog.onclose=()=>{if(button.isConnected)button.focus({preventScroll:true})};
  dialog.onclick=event=>{if(event.target===dialog){const r=dialog.getBoundingClientRect();if(event.clientX<r.left||event.clientY<r.top||event.clientX>r.right||event.clientY>r.bottom)dialog.close()}};
  dialog.showModal();
}

function searchHighlight(text,query){
  const value=String(text||'');
  if(!query)return esc(value);
  const index=value.toLowerCase().indexOf(query.toLowerCase());
  if(index<0)return esc(value);
  return esc(value.slice(0,index))+'<mark>'+esc(value.slice(index,index+query.length))+'</mark>'+esc(value.slice(index+query.length));
}

function searchResultMarkup(items,filters={}){
  return `<ol class="kg-search-list">${items.map((item,index)=>{
    const link=item.url&&safeLink(item.url);
    const path=Array.isArray(item.path)&&item.path.length?item.path.map((part,depth)=>`<span aria-hidden="true">›</span><button type="button" data-result-index="${index}" data-parent-depth="${depth}">${searchHighlight(part.name,item.matched_fields?.includes("path")?filters.query:"")}</button>`).join(''):
      ` <span aria-hidden="true">›</span> <span>${esc(searchPath(item))}</span>`;
    return `<li class="kg-search-result"><span class="kg-result-icon ${item.kind==='folder'?'folder':''}" aria-hidden="true">${item.kind==='folder'?'▰':'▤'}</span><div class="kg-result-title">
      <button class="kg-result-open" type="button" data-open-item="${index}">${searchHighlight(item.name,item.matched_fields?.includes('name')?filters.query:'')}</button>
      ${item.matched_fields?.includes('path')?'<span class="kg-hit-label">路径命中</span>':''}
      <div class="kg-result-path"><button type="button" data-result-index="${index}" data-parent-depth="-1">${esc(item.workspace_name)}</button>${path}</div>
    </div><div class="kg-result-meta"><span>${item.kind==='folder'?'文件夹':esc(item.extension||'文档')}</span><span>${filters.sort==='updated'&&item.updated_day?'更新 '+fmt(item.updated_day):fmt(item.created_day)}</span>${item.uploader_name?`<span>${esc(item.uploader_name)}</span>`:''}</div>
    ${link&&link!=='#'?`<a class="secondary kg-quiet kg-result-external" href="${link}" target="_blank" rel="noopener noreferrer" title="在新网办公中打开">打开 ↗</a>`:''}</li>`;
  }).join('')}</ol>`;
}

function searchResultRows(data,filters){
  const host=document.querySelector('#bl-results');
  if(!host)return;
  const items=data.items;
  const actionFilters=[filters.ws||filters.owner||filters.scope||workspaceLevelMask(filters.levels,null)!==null,searchDateLabel(filters)];
  host.innerHTML=items.length?searchResultMarkup(items,filters):`<div class="kg-search-empty"><h3>没有找到匹配结果</h3><p>${filters.cursor?'这一页已没有记录，可以返回第一页。':'可试试更短的关键词，或放宽当前范围。'}</p><div>
    ${actionFilters[1]?'<button type="button" class="secondary" data-search-relax="date">清除时间</button>':''}
    ${actionFilters[0]?'<button type="button" class="secondary" data-search-relax="scope">扩大到全部知识库</button>':''}
    ${filters.cursor?'<button type="button" class="secondary" data-search-relax="page">返回第一页</button>':''}</div></div>`;
  if(items.length&&(data.previous_cursor||data.next_cursor))host.insertAdjacentHTML('beforeend',`<div class="kg-search-page">
    <button type="button" class="secondary" data-search-page="previous" ${data.previous_cursor?'':'disabled'}>← 上一页</button>
    <button type="button" class="secondary" data-search-page="next" ${data.next_cursor?'':'disabled'}>下一页 →</button></div>`);
  document.querySelector('#kg-search-count').textContent=items.length?`当前页 ${nf(items.length)} 条`:'';
  host.querySelectorAll('[data-open-item]').forEach(button=>button.onclick=()=>{
    const item=items[Number(button.dataset.openItem)];
    if(item.kind==='folder')openSearchFolder(filters,item.workspace_id,item.workspace_name,[...(item.path||[]),{node_id:item.node_id,name:item.name}]);
    else showSearchPreview(item,button);
  });
  host.querySelectorAll('[data-parent-depth]').forEach(button=>button.onclick=()=>{
    const item=items[Number(button.dataset.resultIndex)],depth=Number(button.dataset.parentDepth);
    openSearchFolder(filters,item.workspace_id,item.workspace_name,item.path?.slice(0,depth+1)||[]);
  });
  host.querySelectorAll('[data-search-page]').forEach(button=>button.onclick=()=>{
    const previous=button.dataset.searchPage==='previous';
    searchRoute(filters,{cursor:previous?data.previous_cursor:data.next_cursor,previous:previous?'true':''},{resultAnchor:true});
  });
  host.querySelectorAll('[data-search-relax]').forEach(button=>button.onclick=()=>{
    const type=button.dataset.searchRelax;
    searchRoute(filters,type==='scope'?docScopeClear():type==='date'?searchPeriod(filters,'all'):{});
  });
}

function searchFolderContext(data,f){
  const host=document.querySelector('#kg-search-location');
  const saved=history.state?.folderTrail;
  const known=saved?.at(-1)?.node_id===f.folder?saved:data.items.find(item=>item.path?.at(-1)?.node_id===f.folder)?.path;
  const trail=f.folder&&f.folder!=='(根目录)'?(known||[{node_id:f.folder,name:f.folderName||'当前目录'}]):[];
  const back=history.state?.folderBack;
  host.hidden=!f.folder;
  host.innerHTML=f.folder?`<nav class="kg-breadcrumb" aria-label="当前目录路径">
    <button type="button" data-folder-level="0" ${trail.length?'':'disabled'}>${esc(f.wsName||state.coverageNames[f.ws]||'知识库')}</button>
    ${trail.map((part,idx)=>`<span aria-hidden="true">›</span>${idx===trail.length-1?`<span aria-current="location">${esc(part.name)}</span>`:`<button type="button" data-folder-level="${idx+1}">${esc(part.name)}</button>`}`).join('')}
    </nav><small>当前目录直属内容</small>
    ${/^#\/documents(?:\?|$)/.test(back||'')?'<button type="button" class="kg-inline-link" id="kg-folder-back">← 返回原结果</button>':''}`:'';
  host.querySelectorAll('[data-folder-level]').forEach(button=>button.onclick=()=>{
    openSearchFolder(f,f.ws,f.wsName||(state.coverageNames[f.ws]||''),trail.slice(0,Number(button.dataset.folderLevel)));
  });
  const returnButton=host.querySelector('#kg-folder-back');
  if(returnButton)returnButton.onclick=()=>exploreRoute('documents',Object.fromEntries(new URLSearchParams(back.split('?')[1]||'')),
    {restore:true,folderBack:'',folderTrail:[]});
}

async function blSearch(f=Object.fromEntries(routeParams())){
  f.kind=['all','file','folder'].includes(f.kind)?f.kind:'all';
  const params=new URLSearchParams({query:f.query||'',match:f.match||'name',sort:f.sort||'relevance',extension:f.ext||'',kind:f.kind||'all',workspace_id:f.ws||'',folder:f.folder||'',
    owner:f.owner||'',year:f.year||'',month:f.month||'',day:f.day||'',date_from:f.dateFrom||'',date_to:f.dateTo||'',scope:f.scope||'',
    uploader_department:f.dept||'',biz_group:f.group||'',employee:f.employee||'',uploader:f.uploader||'',cursor:f.cursor||'',previous:f.previous||'false'});
  const levels=workspaceLevelMask(f.levels,null);
  if(levels!==null)params.set('levels',levels);
  const host=document.querySelector('#bl-results');
  if(!host)return false;
  const status=document.querySelector('#kg-search-feedback'),controller=navAbort;
  host.setAttribute('aria-busy','true');
  explorerFeedback(status,state.bl?'正在更新检索结果…':'正在检索本地文档…');
  let error='';
  const data=await regionFetch('file-results','/api/v1/search/nodes?'+params,null,{onError:message=>{error=message}});
  if(!host.isConnected||controller!==navAbort)return false;
  host.removeAttribute('aria-busy');
  if(!data){
    if(error)explorerFeedback(status,`${error}${state.bl?' 当前显示上次结果。':''}`,()=>blSearch(f));
    return false;
  }
  state.bl=f;
  keepExplorerAnchor(document.querySelector('#kg-search-results'),()=>{
    applyDocumentFilters(f);
    searchFolderContext(data,f);
    searchResultRows(data,f);
    explorerFeedback(status);
  });
  return true;
}

function documentFilterChips(f){
  const dateLabel=searchDateLabel(f),presetLabel=({current:'本月',previous:'上月',recent:'近 30 天'})[f.when];
  const levels=workspaceLevelMask(f.levels,null);
  const chips=[f.query&&filterChip(`${({both:'名称或路径',path:'目录路径'})[f.match]||'名称'} · ${f.query}`,'query'),f.ext&&filterChip(f.ext.toUpperCase(),'ext'),f.scope&&filterChip('研发七部门所属库','scope'),
    levels!==null&&filterChip(`库等级 · ${workspaceLevelSummary(levels)}`,'levels'),
    f.ws&&filterChip(f.wsName||'所选知识库','ws,wsName,folder,folderName'),f.folder&&filterChip(`目录 · ${f.folderName||'所选目录'}`,'folder,folderName'),
    f.owner&&filterChip(`库归属 · ${f.owner}`,'owner'),dateLabel&&filterChip(presetLabel?`${presetLabel} · ${dateLabel}`:dateLabel,'year,month,day,dateFrom,dateTo,when'),
    f.dept&&filterChip(`上传人归属 · ${f.dept}`,'dept,group,employee,personLabel'),f.group&&filterChip(f.group,'group,employee,personLabel'),
    (f.employee||f.uploader)&&filterChip(f.personLabel||f.uploader||'已选上传人','employee,personLabel,uploader')].filter(Boolean);
  return chips.length?`<div class="kg-chip-row" aria-label="已应用筛选">${chips.join('')}<button type="button" class="kg-inline-link" id="kg-clear-search">清空条件</button></div>`:'';
}

function documentFilters(f){
  const kindLabels={all:'全部',file:'文件',folder:'文件夹'},dateLabel=searchDateLabel(f);
  const preset=['current','previous','recent'].includes(f.when)?f.when:f.dateFrom||f.dateTo?'custom':dateLabel?'inherited':'all';
  return `<form id="kg-search-form">
      <div class="kg-match-mode" role="group" aria-label="匹配位置">
        ${Object.entries({name:'名称',path:'目录路径',both:'名称或路径'}).map(([k,title])=>
        `<label><input type="radio" name="match" value="${k}" ${(f.match||'name')===k?'checked':''}><span>${title}</span></label>`).join('')}
      </div>
      <div class="kg-search-entry"><label><input aria-label="检索关键词" class="input" name="query" type="search" maxlength="140" value="${esc(f.query||'')}" placeholder="输入关键词，例如固件升级"></label>
        <button type="submit" class="primary">搜索</button></div>
      <div class="kg-search-bar"><div class="kg-plot-switch" aria-label="结果类型">${Object.entries(kindLabels).map(([kind,name])=>`<button type="button" data-search-kind="${kind}" aria-pressed="${f.kind===kind}">${name}</button>`).join('')}</div>
        <label class="kg-search-field">知识库<select class="input" id="bl-ws" name="workspace"><option value="">全部知识库</option>${f.ws?`<option value="${esc(f.ws)}" selected>${esc(f.wsName||'所选知识库')}</option>`:''}</select></label>
        <label class="kg-search-field">创建时间<select class="input" name="period"><option value="all" ${preset==='all'?'selected':''}>不限时间</option><option value="current" ${preset==='current'?'selected':''}>本月</option>
          <option value="previous" ${preset==='previous'?'selected':''}>上月</option><option value="recent" ${preset==='recent'?'selected':''}>近 30 天</option><option value="custom" ${preset==='custom'?'selected':''}>自定义</option>${dateLabel&&preset==='inherited'?`<option value="inherited" selected>${esc(dateLabel)}</option>`:''}</select></label>
        <label class="kg-search-field">文件格式<select class="input" name="ext"><option value="">不限格式</option>
          ${['pdf','docx','xlsx','pptx','adoc','md','txt','zip'].map(ext=>`<option value="${ext}" ${f.ext===ext?'selected':''}>${ext==='adoc'?'钉钉文档':ext.toUpperCase()}</option>`).join('')}</select></label>
        <label class="kg-search-field">关键词排序<select class="input" name="sort">${Object.entries({relevance:'相关度优先',newest:'最近创建',updated:'最近更新'}).map(([id,t])=>`<option value="${id}" ${f.sort===id?'selected':''}>${t}</option>`).join('')}</select></label>
      </div>
      <div id="kg-custom-dates" ${preset==='custom'?'':'hidden'}><label class="kg-search-field">开始日期<input class="input" name="from" type="date" value="${esc(f.dateFrom||'')}"></label><label class="kg-search-field">结束日期<input class="input" name="to" type="date" value="${esc(f.dateTo||'')}"></label></div>
      <details class="kg-more-filters" ${f.owner||f.employee||f.uploader?'open':''}><summary>更多筛选</summary><div class="kg-search-extra">
        <label class="kg-search-field">库所属部门<select class="input" id="fl-dept" name="owner"><option value="">全部部门</option>${f.owner?`<option selected value="${esc(f.owner)}">${esc(f.owner)}</option>`:''}</select></label>
        <div class="kg-search-person"><label class="kg-search-field">上传人<input class="input" id="fl-up" maxlength="64" value="${esc(f.personLabel||f.uploader||'')}" placeholder="输入姓名"></label>
          <button type="button" class="secondary" id="kg-find-uploader">查找人员</button></div><div id="kg-uploader-matches" aria-live="polite"></div></div></details>
    </form>`;
}

function applyDocumentFilters(f){
  const controls=document.querySelector('#kg-doc-filters');
  const currentForm=controls.querySelector('form');
  const previous=state.searchFormFilters;
  const keys=['query','match','sort','ext','ws','wsName','year','month','day','dateFrom','dateTo','when','owner','employee','personLabel','uploader'];
  if(!currentForm||!previous||keys.some(key=>(f[key]||'')!==(previous[key]||''))){
    const oldFocus=document.activeElement,focusName=currentForm?.contains(oldFocus)?oldFocus.name:'';
    const open=currentForm?.querySelector('details').open;
    controls.innerHTML=documentFilters(f);
    bindDocumentForm(controls.querySelector('form'),f);
    if(open)controls.querySelector('details').open=true;
    if(focusName)controls.querySelector('form').elements.namedItem(focusName)?.focus({preventScroll:true});
  }
  state.searchFormFilters=f;
  controls.querySelectorAll('[data-search-kind]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.searchKind===f.kind)));
  const chips=document.querySelector('#kg-document-chips');
  chips.innerHTML=documentFilterChips(f);
  bindFilterChips(chips,f,next=>searchRoute(next));
  const clear=chips.querySelector('#kg-clear-search');
  if(clear)clear.onclick=()=>exploreRoute('documents',{backTo:f.backTo},{folderBack:'',folderTrail:[]});
  const backLink=document.querySelector('#kg-search-back-link');
  backLink.hidden=!/^#\/increments(?:\?|$)/.test(f.backTo||'');
  backLink.onclick=()=>exploreRoute('increments',Object.fromEntries(new URLSearchParams(f.backTo?.split('?')[1]||'')),{restore:true});
}

function bindDocumentForm(form,f){
  const uploader=form.querySelector('#fl-up'),output=form.querySelector('#kg-uploader-matches');
  let chosenEmployee=f.employee||'',chosenLabel=f.personLabel||'',choicesRequest=null;
  let composing=false;
  form.elements.query.oncompositionstart=()=>{composing=true};
  form.elements.query.oncompositionend=()=>{composing=false};
  function submit(kind){
    if(composing)return;
    const current=state.bl||f;
    const fields=form.elements,locationId=fields.workspace.value;
    const period=searchPeriod(current,fields.period.value);
    if(fields.period.value==='custom')Object.assign(period,{dateFrom:fields.from.value,dateTo:fields.to.value});
    if(period.dateFrom&&period.dateTo&&period.dateFrom>period.dateTo){toast('结束日期不能早于开始日期');return}
    const changed=locationId!==(current.ws||'');
    const typed=uploader.value.trim();
    searchRoute(current,{...period,kind:kind||current.kind||'all',match:fields.match.value,sort:fields.sort.value,
      ext:kind==='folder'?'':fields.ext.value,query:fields.query.value.trim(),ws:locationId,wsName:locationId?fields.workspace.selectedOptions[0]?.textContent:'',
      folder:changed?'':current.folder,folderName:changed?'':current.folderName,owner:fields.owner.value,employee:chosenEmployee,
      personLabel:chosenLabel,uploader:chosenEmployee?'':typed});
  }
  form.onsubmit=event=>{event.preventDefault();submit()};
  form.elements.sort.onchange=()=>{if(form.elements.query.value.trim())submit()};
  form.elements.ext.onchange=()=>submit(form.elements.ext.value&&state.bl?.kind==='folder'?'file':undefined);
  form.querySelectorAll('[name="match"]').forEach(radio=>radio.onchange=()=>{
    form.elements.query.placeholder=radio.value==='path'?'例如 产品资料/固件升级':'输入关键词，例如固件升级';
    if(form.elements.query.value.trim())submit();else form.elements.query.focus();
  });
  form.querySelectorAll('[data-search-kind]').forEach(button=>button.onclick=()=>{
    const current=state.bl||f;
    if(current.kind!==button.dataset.searchKind)submit(button.dataset.searchKind);
  });
  form.elements.period.onchange=()=>{form.querySelector('#kg-custom-dates').hidden=form.elements.period.value!=='custom'};
  uploader.oninput=()=>{chosenEmployee='';chosenLabel='';choicesRequest?.abort();output.replaceChildren()};
  form.querySelector('#kg-find-uploader').onclick=async()=>{
    const name=uploader.value.trim();
    if(!name){uploader.focus();return}
    choicesRequest?.abort();
    const request=new AbortController(),parent=navAbort;
    const cancel=()=>request.abort();parent?.signal.addEventListener('abort',cancel,{once:true});
    choicesRequest=request;
    output.textContent='正在查找…';
    try{
      const data=await api('/api/v1/search/uploaders?'+new URLSearchParams({query:name,month:f.month||f.day?.slice(0,7)||''}),{signal:request.signal});
      if(choicesRequest!==request||!output.isConnected)return;
      output.innerHTML=data.items.length?data.items.map((row,index)=>`<button class="secondary" type="button" data-uploader-choice="${index}">${esc(row.name)} <small>${esc([row.department,row.group].filter(Boolean).join(' / '))}</small></button>`).join(''):'未找到组织记录，可按输入姓名检索已有文档。';
      output.querySelectorAll('[data-uploader-choice]').forEach(button=>button.onclick=()=>{
        const row=data.items[Number(button.dataset.uploaderChoice)];
        chosenEmployee=row.employee_key;chosenLabel=row.name;uploader.value=row.name;output.replaceChildren();uploader.focus();
      });
    }catch(e){if(!aborted(e)&&output.isConnected)output.textContent=e.message}
    finally{parent?.signal.removeEventListener('abort',cancel)}
  };
  loadWorkspaceOptions('#bl-ws');loadDeptOptions('#fl-dept');
}

async function documents({local=false}={}){
  const f=Object.fromEntries(routeParams());
  f.kind=['all','file','folder'].includes(f.kind)?f.kind:'all';
  if(!local){
    state.bl=null;
    state.searchFormFilters=null;
    shell('文档检索','按名称或所在目录查找，点击路径可进入对应文件夹。',`
      <section class="card kg-search-panel" aria-label="文档筛选"><div id="kg-doc-filters"></div><div id="kg-document-chips"></div></section>
      <section class="card kg-panel kg-search-results" id="kg-search-results"><div class="kg-panel-heading"><h2>检索结果</h2><p id="kg-search-count" aria-live="polite"></p></div><div id="kg-search-location" hidden></div><div id="bl-results"></div></section>
      <p class="kg-explorer-feedback" id="kg-search-feedback" role="status" hidden></p>
      <dialog class="kg-search-preview" id="kg-search-preview" aria-labelledby="kg-preview-title"></dialog>`,
      '<button type="button" class="secondary kg-quiet kg-return-link" id="kg-search-back-link" hidden>← 返回所选统计</button>');
    applyDocumentFilters(f);
  }else{
    const dialog=document.querySelector('#kg-search-preview');
    if(dialog.open)dialog.close();
  }
  return blSearch(f);
}
