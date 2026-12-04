const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync(require('node:path').join(__dirname,'../static/app.js'),'utf8');
const explorer=fs.readFileSync(require('node:path').join(__dirname,'../static/explore.js'),'utf8');
const section=source.slice(source.indexOf('const regionRequests='),source.indexOf("const app=document"));
test('same-page old response cannot replace the newest filter',async()=>{
  const pending=[];
  const context=vm.createContext({AbortController,navAbort:new AbortController(),aborted:e=>e.name==='AbortError',toast:()=>{},
    api:()=>new Promise(resolve=>pending.push(resolve))});
  vm.runInContext(section,context);
  const old=vm.runInContext("regionFetch('tree','old')",context);
  const recent=vm.runInContext("regionFetch('tree','new')",context);
  pending[1]({period:'new'});pending[0]({period:'old'});
  assert.equal(await old,null);assert.equal((await recent).period,'new');
});
test('navigation invalidates a same-page region even if fetch ignores abort',async()=>{
  let finish;
  const context=vm.createContext({AbortController,navAbort:new AbortController(),aborted:e=>false,toast:()=>{},
    api:()=>new Promise(resolve=>finish=resolve)});
  vm.runInContext(section,context);
  const response=vm.runInContext("regionFetch('files','old')",context);
  vm.runInContext('navAbort.abort();navAbort=new AbortController()',context);
  finish({period:'old'});assert.equal(await response,null);
});
test('person-panel error retry invokes the original selection callback',async()=>{
  let retried=0;
  const button={},notice={dataset:{},append:()=>{},remove:()=>{}},box={querySelector:()=>null,prepend:()=>{}};
  const context=vm.createContext({AbortController,navAbort:new AbortController(),aborted:()=>false,toast:()=>{},
    document:{querySelector:()=>box,createElement:tag=>tag==='button'?button:notice},
    api:async()=>{throw new Error('synthetic failure')},retrySelection:()=>{retried++}});
  vm.runInContext(section,context);
  assert.equal(await vm.runInContext("regionFetch('person-panel','failed',retrySelection)",context),null);
  button.onclick();assert.equal(retried,1);
});

test('same-page navigation leaves the shell and scroll alone until results arrive',async()=>{
  let settle, skeletons=0, scrolls=0, restored;
  const section=source.slice(source.indexOf('function render({restore'),source.indexOf('function navigate(view)'));
  const saved={scrollY:449,panels:{period:true}};
  const context=vm.createContext({AbortController,navAbort:null,state:{authReady:true,routeKey:'increments'},
    window:{AbortController,scrollTo:()=>scrolls++},location:{hash:'#/increments?day=2026-10-23'},history:{state:{}},
    ensureExplorerEntry:()=>1,explorerPosition:()=>saved,restoreExplorerPosition:position=>{restored=position},
    document:{querySelector:()=>({}),querySelectorAll:()=>[],body:{classList:{remove(){}}}},
    routeOf:()=>({key:'increments',view:'increments',local:true,run:options=>new Promise(resolve=>{
      assert.equal(options.local,true);settle=resolve;
    })}),pageSkeleton:()=>skeletons++});
  vm.runInContext(section,context);
  const update=vm.runInContext('render({restore:true})',context);
  assert.equal(skeletons,0);assert.equal(scrolls,0);assert.equal(restored,undefined);
  settle(true);await update;
  assert.equal(restored,saved);
});

test('a slow or failed drill retains the applied data and offers a scoped retry',async()=>{
  let fail, requestCount=0;
  const status={classList:{toggle(){}},append(button){this.retry=button}};
  const buttons=[{},{}],card={innerHTML:'rendered calendar',isConnected:true,querySelector:()=>({}),querySelectorAll:()=>buttons,
    setAttribute(){},removeAttribute(){}};
  const current={year:'2026',month:'2026-10',day:'2026-10-22'};
  const requested={month:'2026-10',day:'2026-10-23',groupBy:'owner'};
  const context=vm.createContext({URLSearchParams,navAbort:new AbortController(),state:{inc:current,analysisView:{loaded:true}},requested,
    document:{querySelector:selector=>selector==='#treeCard'?card:status,createElement:()=>({})},
    regionFetch:(name,url,retry,{onError})=>new Promise(resolve=>{requestCount++;fail=()=>{onError('暂时不可用');resolve(null)}})});
  vm.runInContext(explorer,context);
  const update=vm.runInContext('renderTreeSection(requested)',context);
  assert.match(status.textContent,/正在更新.*23 日/);assert.equal(card.innerHTML,'rendered calendar');
  fail();assert.equal(await update,false);
  assert.match(status.textContent,/暂时不可用.*上次结果/);assert.equal(context.state.inc,current);
  assert.equal(buttons[0].disabled,false);status.retry.onclick();assert.equal(requestCount,2);
  fail();
});
