const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync(require('node:path').join(__dirname,'../static/app.js'),'utf8');
const explorer=fs.readFileSync(require('node:path').join(__dirname,'../static/explore.js'),'utf8');
function helpers(){const context=vm.createContext({URL,location:{href:'https://example.test/knowledge_governance/'},state:{coverageNames:{}}});
  vm.runInContext(source.slice(source.indexOf('const nf='),source.indexOf('const COLOR=')),context);return context}
test('HTML text and quoted attributes escape metadata, preserving the original text',()=>{
  const context=helpers();context.payload='<img src=x onerror="alert(1)"> & \' /';
  const value=vm.runInContext('esc(payload)',context);
  assert.equal(value,'&lt;img src=x onerror=&quot;alert(1)&quot;&gt; &amp; &#39; /');
});
test('external document links reject active schemes and URL credentials',()=>{
  const context=helpers();
  for(const url of ['javascript:alert(1)','data:text/html,<script>alert(1)</script>','https://user:password@example.test']){
    context.url=url;assert.equal(vm.runInContext('safeLink(url)',context),'#')}
  context.url='https://example.test/document?a=1&b=2';
  assert.equal(vm.runInContext('safeLink(url)',context),'https://example.test/document?a=1&amp;b=2');
});
test('search results render malicious titles, paths and uploaders as text',()=>{
  const context=helpers();
  vm.runInContext(explorer,context);
  context.items=[{kind:'file',name:'<svg onload=alert(1)>',path:[{name:'<img src=x onerror=alert(1)>'}],
    uploader_name:'<script>alert(1)</script>',workspace_name:'"><iframe src=x>',url:'javascript:alert(1)',created_day:'2026-10-10'}];
  const html=vm.runInContext('searchResultMarkup(items)',context);
  assert.ok(!/<(?:img|svg|iframe|script)\b/.test(html));assert.ok(!html.includes('href="javascript:'));
  assert.ok(html.includes('&lt;svg'));assert.ok(html.includes('&lt;img'));assert.ok(!html.includes('href="#"'));
});
test('search highlight escapes both matching text and surrounding markup',()=>{
  const context=helpers();
  vm.runInContext(explorer,context);
  const html=vm.runInContext(`searchHighlight('A <SVG> <img> 中文', '<svg>')`,context);
  assert.equal(html,'A <mark>&lt;SVG&gt;</mark> &lt;img&gt; 中文');
  assert.equal(vm.runInContext("searchHighlight('固件升级说明','升级')",context),'固件<mark>升级</mark>说明');
});
test('review details escape model-generated findings and document metadata',async()=>{
  const context=helpers();let output='';
  Object.assign(context,{navAbort:null,ensureCurrentNav:()=>{},api:async()=>({name:'<img src=x onerror=alert(1)>',node_id:'synthetic',workspace_id:'synthetic',
    reviews:[],latest_review:{ai_score:80,genre:'<svg onload=alert(1)>',tier:'A',verdict:'pass',dimensions:{
      synthetic:{label:'<script>bad</script>',deduction:1,cap:10,findings:[{message:'<iframe src=x>'}]},
      model:{genre:'<img src=x>',rule_score:90,model_score:80,findings:[{message:'<script>bad</script>'}],model_dimensions:{'<img src=x>':'<svg>'}}}}}),
    shell:(title,sub,body)=>{output=body},document:{querySelector:()=>({})}});
  vm.runInContext(source.slice(source.indexOf('async function documentDetail('),source.indexOf('async function workspaces(')),context);
  await vm.runInContext("documentDetail('synthetic')",context);
  assert.ok(!/<(?:img|svg|iframe|script)\b/.test(output));assert.ok(output.includes('&lt;iframe'));
});
test('held reviews show evidence and no numeric score in document details or history',async()=>{
  const context=helpers();let output='';
  const review={review_instance_id:'synthetic',ai_score:null,verdict:'manual_review',review_scope:'full_content',
    dimensions:{check_1:{label:'范围',cap:20,deduction:0,applicable_points:85,findings:[]},
      check_4:{label:'条件',cap:0,deduction:0,reason:'inapplicable',position:2,findings:[]}}};
  Object.assign(context,{navAbort:null,ensureCurrentNav:()=>{},api:async()=>({name:'Synthetic',node_id:'synthetic',
    workspace_id:'synthetic',reviews:[review],latest_review:review}),shell:(title,sub,body)=>{output=body},
    document:{querySelector:()=>({})}});
  vm.runInContext(source.slice(source.indexOf('async function documentDetail('),source.indexOf('async function workspaces(')),context);
  await vm.runInContext("documentDetail('synthetic')",context);
  assert.match(output,/待复核/);assert.match(output,/不计入均分/);assert.match(output,/不适用/);
  assert.match(output,/依据段落 2/);assert.doesNotMatch(output,/null|\/100|NaN/);
});
