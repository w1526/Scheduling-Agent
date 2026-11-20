// Real HTTP intake -> approval -> personal consent -> dispatch -> service -> closure.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {spawn}=require('node:child_process');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const root=path.resolve('artifacts/completion_20261103','browser-'+Date.now());fs.mkdirSync(root,{recursive:true});
let browser;const servers=[],errors=[],checks=[];
(async()=>{
 browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
 for(const scenario of ['self','proxy','partial','dispute','late','missing-start']){
  const dir=path.join(root,scenario);fs.mkdirSync(dir);
  const server=spawn(path.resolve('../.venv-cpsat/Scripts/python.exe'),['-m','tests.ui_completion_server',dir],{windowsHide:true,stdio:['ignore','pipe','pipe']});servers.push(server);
  const port=await new Promise((resolve,reject)=>{let output='';server.stdout.on('data',b=>{output+=b;if(/^\d+\s*$/.test(output))resolve(Number(output.trim()));});server.stderr.on('data',b=>errors.push(String(b)));server.on('exit',c=>reject(Error('server exit '+c)));setTimeout(()=>reject(Error('startup timeout')),20000).unref();});
  const base=`http://127.0.0.1:${port}`,contexts=[];
  async function context(){const c=await browser.newContext({baseURL:base,viewport:{width:1440,height:1000}});contexts.push(c);return c;}
  const admin=await context(),nurse=await context(),other=await context();
  async function api(c,url,body,status=200){const response=body?await c.request.post(url,{data:body}):await c.request.get(url);const result=await response.json();assert.equal(response.status(),status,JSON.stringify(result));return result;}
  const state=()=>api(admin,'/system/state');
  const account=(await api(nurse,'/auth/register',{username:'nurse',password:'nurse-password1'})).account;
  await api(other,'/auth/register',{username:'other',password:'other-password1'});
  const worker=await api(nurse,'/intake/workers',{request_id:'worker',data:{name:'测试护工',phone:'13800138000',gender:'女',address_type:'HOME',experience_years:2,languages:['普通话'],personality:'耐心，习惯先沟通',habits:'作息规律',skills:['LIFE_CARE'],base_location:'测试站',availability:[{start:'2026-10-28T08:00:00+08:00',end:'2026-10-28T18:00:00+08:00'}],qualification:{occupation:'养老护理员',level:4,number:'TEST-CERT'},notes:'构造验收数据',declaration:true}});
  const task=await api(admin,'/intake/tasks',{request_id:'task',data:{elder_name:'测试老人',contact_name:'测试联系人',phone:'TEST-200',submitted_by:'FAMILY',relationship:'子女',service_type:'LIFE_CARE',items:['协助进餐'],start:'2026-10-28T09:00:00+08:00',end:'2026-10-28T10:00:00+08:00',duration_minutes:60,location:'测试住所',notes:'构造验收需求',declaration:true}});
  await api(admin,'/intake/setup',{request_id:'setup',site_id:'COMPLETION_TEST',rules_version:'TEST',grid_minutes:15,buffer_minutes:5,rest_minutes:30,max_continuous_minutes:240,travel_counts_as_work:true,evidence_ref:'TEST_RULES',verified:true});
  for(const r of [worker,task]){
   const body={request_id:'approve-'+r.kind,submission_id:r.submission_id,expected_version:r.version,expected_revision:(await state()).revision,decision:'APPROVE',reason:'已核实测试资料',evidence_ref:'TEST_REVIEW',valid_until:'2026-10-30T18:00:00+08:00',identity_verified:true,details_verified:true};
   Object.assign(body,r.kind==='WORKER'?{daily_limit_minutes:480,weekly_limit_minutes:2400,qualification_verified:true,ledger_verified:true,ledger:[]}:{verified_items:['协助进餐'],professional_requirements:[],worker_count:1,priority:1,payment_status:'NOT_REQUIRED',equipment_status:'NOT_REQUIRED',expression_mode:scenario==='proxy'?'PROXY':'SELF',requirements_verified:true,...(scenario==='proxy'?{proxy_identity:'测试代理',proxy_basis:'已核实有效授权'}:{})});
   await api(admin,'/intake/review',body);
  }
  await api(admin,'/intake/travel',{request_id:'route',expected_revision:(await state()).revision,from:'测试站',to:'测试住所',minutes:20,both:true,verified:true,evidence_ref:'TEST_ROUTE'});
  const p=await api(admin,'/schedule/solve',{request_id:'solve',backend:process.env.CARE_TEST_BACKEND||'EXACT_GRID'});assert.equal(p.assignments.length,1);
  const a=p.assignments[0];
  const page=await nurse.newPage(),management=await admin.newPage();for(const pg of [page,management])pg.on('pageerror',e=>errors.push(e.message));
  await page.goto('/workflow/caregiver#confirmations');await page.getByRole('button',{name:'接受本次安排',exact:true}).click();await page.waitForFunction(()=>document.getElementById('my-confirmations').textContent.includes('已接受'));
  await api(admin,'/schedule/confirm',{request_id:'elder',proposal_id:p.proposal_id,proposal_version:p.proposal_version,task_id:a.task_id,kind:'ELDER',person_id:task.elder_id,mode:scenario==='proxy'?'PROXY':'SELF',proxy_identity:scenario==='proxy'?'测试代理':'',decision:'ACCEPT',confirmation_source:'PHONE',confirmation_note:'联系当事人确认本次安排',valid_until:p.expires_at});
  await management.goto('/workflow/admin/confirmations');await management.locator('#commit').click();await management.waitForFunction(()=>state.assignments.length===1);
  // Candidate list expires at the exact start boundary, without a page refresh.
  await management.goto('/workflow/admin/tasks');await management.waitForFunction(()=>document.getElementById('task-count').textContent==='1 项');
  await management.locator('#fit').click();await management.waitForFunction(()=>!busy);
  assert.match(await management.locator('#candidates').innerText(),/测试护工/);
  await management.evaluate(start=>{state.server_time=new Date(new Date(start).getTime()-200).toISOString();readAt=Date.now();},a.start);
  await management.waitForFunction(()=>document.getElementById('task-count').textContent==='0 项');
  assert.equal(await management.locator('#fit-task').inputValue(),'');assert.equal(await management.locator('#fit').isDisabled(),true);
  assert.doesNotMatch(await management.locator('#candidates').innerText(),/测试护工/);
  assert.equal(await management.evaluate(()=>state.snapshot.tasks.length),1);
  fs.writeFileSync(path.join(dir,'clock.txt'),scenario==='missing-start'?a.end:a.start);await api(nurse,'/auth/login',{username:'nurse',password:'nurse-password1'});await api(other,'/auth/login',{username:'other',password:'other-password1'});await page.goto('/workflow/caregiver#record');await page.reload();await page.waitForFunction(()=>document.getElementById('care-service-submit')?.disabled===false);
  if(scenario==='missing-start'){assert.equal(await page.locator('#care-service-submit').textContent(),'补录开始服务');await page.locator('#care-service-time').fill(a.start.slice(0,16));assert.match(await page.locator('#my-assignments').innerText(),/完成情况待核实/);}
  const startResponse=page.waitForResponse(r=>r.url().endsWith('/caregiver/services/events'));startResponse.catch(()=>{});
  await page.locator('#care-service-submit').click();assert.doesNotMatch(await page.locator('#status').textContent(),/尚未提交|操作未完成/);assert.equal((await startResponse).status(),200);await page.waitForFunction(()=>state.assignments[0]?.status==='IN_PROGRESS');
  const initial=(await state()).services[0];assert.equal(initial.started_at,a.start);
  if(scenario==='self'){
   await page.locator('#care-service-note').fill('到点更新也保留草稿');
   await page.evaluate(end=>{state.server_time=new Date(new Date(end).getTime()-200).toISOString();readAt=Date.now();},a.end);
   await page.waitForFunction(()=>document.getElementById('care-service-submit').textContent==='补充完工');
   assert.equal(await page.locator('#care-service-note').inputValue(),'到点更新也保留草稿');
   await management.goto('/workflow/admin/services');await management.waitForFunction(()=>state.assignments.length===1);
   await management.evaluate(end=>{state.server_time=new Date(new Date(end).getTime()-200).toISOString();readAt=Date.now();},a.end);
   await management.waitForFunction(()=>document.getElementById('unreported-services').textContent.includes('完成情况待核实'));
   assert.match(await management.locator('#service-history').innerText(),/完成情况待核实/);
  }

  const late=['late','missing-start'].includes(scenario);
  fs.writeFileSync(path.join(dir,'clock.txt'),late?new Date(new Date(a.end).getTime()+15*60000).toISOString():a.end);
  await page.reload();await page.waitForFunction(()=>document.getElementById('care-service-submit').textContent==='补充完工');
  assert.match(await page.locator('#my-assignments').innerText(),/完成情况待核实/);
  // Boundary updates preserve an in-progress supplementary report.
  await page.locator('#care-service-note').fill('保留正在填写的补录说明');
  await page.locator('#care-service-time').fill(a.end.slice(0,16));
  await page.evaluate(()=>{timeViewKey='';updateTimedViews();});
  assert.equal(await page.locator('#care-service-note').inputValue(),'保留正在填写的补录说明');
  assert.equal(await page.locator('#care-service-time').inputValue(),a.end.slice(0,16));
  await management.goto('/workflow/admin/services');await management.waitForFunction(()=>document.getElementById('unreported-services').textContent.includes('完成情况待核实'));
  assert.equal((await state()).services[0].closure_status,undefined);

  await page.locator('#care-service-items input').check();
  if(scenario==='partial'){await page.locator('#care-completion').selectOption('PARTIAL');await page.locator('#care-service-note').fill('老人临时不适，项目仅部分执行');}
  const finishRequest=page.waitForRequest(r=>r.url().endsWith('/caregiver/services/events'));await page.locator('#care-service-submit').click();const finishBody=(await finishRequest).postDataJSON();
  await page.waitForFunction(()=>state.assignments[0]?.closure_status);
  let svc=(await state()).services[0];assert.equal(svc.ended_at,a.end);
  assert.equal(svc.closure_status,scenario==='partial'?'NEEDS_REVIEW':'PENDING_CONFIRMATION');
  assert.equal(await page.locator('#my-completed').innerText(),'0');
  assert.equal((await api(nurse,'/caregiver/services/events',finishBody)).version,svc.version);
  await api(other,'/caregiver/services/events',{...finishBody,event_id:'forged'},403);
  await api(admin,'/caregiver/services/events',{...finishBody,event_id:'anonymous'},401);
  await management.goto('/workflow/admin/services');await management.waitForFunction(()=>document.getElementById('completion-service').value);
  assert.equal(await management.getByRole('heading',{name:'记录实际服务',exact:true}).count(),0);
  assert.equal(await management.locator('#event, #service-assignment').count(),0);
  assert.match(await management.locator('#service-history').innerText(),/测试护工/);
  assert.doesNotMatch(await management.locator('#unreported-services').innerText(),/完成情况待核实/);
  assert.equal(await management.evaluate(()=>archivedTasks().length),0,'待确认或待核实的服务不能提前归档');
  async function confirm(decision,note){
   await management.locator('#completion-decision').selectOption(decision);if(decision!=='CLOSE_INCOMPLETE')await management.locator('#completion-source').selectOption(scenario==='proxy'?'PROXY':'SELF');
   await management.locator('#completion-respondent').fill(scenario==='proxy'?'测试代理':'测试老人');await management.locator('#completion-note').fill(note);await management.locator('#completion-verified').check();
   const result=management.waitForResponse(r=>r.url().endsWith('/services/completion'));await management.locator('#completion-form button').click();assert.equal((await result).status(),200);await management.waitForFunction(()=>!busy);
  }
  if(scenario==='dispute'){await confirm('DISPUTE','老人要求核对服务内容');assert.equal((await state()).services[0].closure_status,'NEEDS_REVIEW');assert.equal(await management.evaluate(()=>archivedTasks().length),0);await confirm('RESOLVE_COMPLETE','再次联系老人逐项核对，确认全部完成');}
  else await confirm(scenario==='partial'?'CLOSE_INCOMPLETE':'CONFIRM',scenario==='partial'?'已联系老人核实中止原因，按未全部完成结案':'已联系当事人逐项核实，确认全部完成');
  svc=(await state()).services[0];assert.equal(svc.closure_status,scenario==='partial'?'CLOSED_INCOMPLETE':'CONFIRMED');assert.equal(svc.completion_history.length,scenario==='dispute'?2:1);
  await page.goto('/workflow/caregiver#assignments');await page.reload();await page.locator('#my-filter').selectOption('all');await page.waitForFunction(()=>document.getElementById('my-assignments').textContent.includes('结案')||document.getElementById('my-completed').textContent==='1');
  assert.equal(await page.locator('#my-completed').innerText(),scenario==='partial'?'0':'1');
  await management.goto('/workflow/admin/archive');await management.waitForFunction(()=>document.querySelector('#closed-tasks tbody tr'));
  assert.match(await management.locator('#closed-tasks').innerText(),/测试老人/);
  assert.match(await management.locator('#closed-tasks').innerText(),scenario==='partial'?/未全部完成结案/:/已完成/);
  assert.equal(await management.locator('#closed-tasks tbody tr').count(),1);
  assert.equal(await management.locator('#closed-tasks a[data-page=services]').count(),1);
  assert.equal(await management.evaluate(()=>state.snapshot.tasks[0].closed),undefined,'归档展示不得重写需求关闭记录');
  // Existing terminal records remain archived after a fresh page load.
  await management.reload();await management.waitForFunction(()=>document.querySelector('#closed-tasks tbody tr'));
  assert.equal(await management.locator('#closed-tasks tbody tr').count(),1);

  for(const pg of [page,management]){await pg.setViewportSize({width:390,height:844});await pg.locator('#sidebar').evaluate(async e=>{await Promise.all(e.getAnimations().map(a=>a.finished));});assert.equal(await pg.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);}
  if(scenario==='self'){await page.screenshot({path:path.join(dir,'caregiver-mobile.png'),fullPage:true});await management.screenshot({path:path.join(dir,'admin-mobile.png'),fullPage:true});}
  const result=await api(admin,'/services/completion',{request_id:'terminal-repeat',service_id:svc.service_id,expected_version:svc.version,decision:'CONFIRM',source:'SELF',respondent:'测试老人',channel:'PHONE',occurred_at:a.end,note:'重复结案测试',verified:true},422);assert.equal(result.error,'INVALID_INPUT');
  checks.push({scenario,status:svc.closure_status,history:svc.completion_history.length,ownership:true,idempotency:true,mobile:true});
  for(const c of contexts)await c.close();server.kill();
 }
 assert.deepEqual(errors,[]);fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({passed:true,backend:process.env.CARE_TEST_BACKEND||'EXACT_GRID',checks,errors},null,2));console.log(root);
})().catch(e=>{console.error(e);console.error(errors);process.exitCode=1;}).finally(async()=>{if(browser)await browser.close();for(const s of servers)s.kill();});
