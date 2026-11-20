// Browser lifecycle acceptance test in an isolated database, with a controlled clock.
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const {spawn}=require('child_process');const fs=require('fs');const path=require('path');const assert=require('node:assert/strict');
const root=path.resolve('artifacts','ui_acceptance_'+Date.now());fs.mkdirSync(root,{recursive:true});fs.writeFileSync(path.join(root,'clock.txt'),'2026-10-23T10:00:00+08:00');
process.env.TEMP=root;process.env.TMP=root;
let browser,server;const errors=[];
(async()=>{
 server=spawn(process.env.CARE_TEST_PYTHON||path.resolve('../.venv-cpsat/Scripts/python.exe'),['-B','-m','tests.ui_fixture_server',root],{cwd:process.cwd(),windowsHide:true,stdio:['ignore','pipe','pipe']});
 const port=await new Promise((resolve,reject)=>{let out='';server.stdout.on('data',b=>{out+=b;if(/^\d+\s*$/.test(out))resolve(Number(out.trim()))});server.stderr.on('data',b=>errors.push(String(b)));server.on('exit',code=>reject(Error('server exit '+code+' '+errors.join(''))));setTimeout(()=>reject(Error('server startup timeout '+errors.join(''))),15000).unref()});
 browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
 const base=`http://127.0.0.1:${port}`;
 const page=await browser.newPage({baseURL:base,viewport:{width:1440,height:1000}});page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(!r.url().startsWith('http://127.0.0.1:'))errors.push('unexpected external request '+r.url())});
 const visiblePasswords=page.locator('input[type=password]:visible');
 await page.goto('/workflow/admin');await page.waitForFunction(()=>connected&&!busy);
 assert.equal(await visiblePasswords.count(),0,'The management home has no visible password field');
 await page.locator('#todo-list').getByRole('link',{name:/启用站点规则/}).click();
 assert.equal(await page.locator('#setup-site:focus').count(),1);
 async function click(id,success=/操作完成/){await page.locator('#'+id).click();await page.waitForFunction(()=>!busy);assert.match(await page.locator('#status').textContent(),success,id);}
 async function go(name, section){await require('./ui_navigation.cjs').goToPage(page,name,section);}
 async function post(request, route, data) {
  const response=await request.post(route,{data});
  assert.equal(response.status(),200,await response.text());
  return response.json();
 }
 await go('settings','accounts');
 assert.equal(await visiblePasswords.count(),1);
 assert.equal(await visiblePasswords.getAttribute('id'),'account-password');
 await go('tasks','import');
 await click('example');
 const sample=JSON.parse(await page.locator('#snapshot').inputValue());
 const names={LI:'测试护工甲',ZHAO:'测试护工乙',WU:'测试护工丙'};
 for(const [id,w] of Object.entries(sample.workers))w.name=names[id];
 for(const entry of sample.tasks){entry.fit_input.task.elder_name=entry.fit_input.task.elder_id==='E1'?'测试老人甲':'测试老人乙';for(const w of entry.fit_input.workers)w.name=names[w.worker_id];}
 await page.locator('#snapshot').fill(JSON.stringify(sample));await click('import');
 const confirmationsSent=[];page.on('request',r=>{if(r.url().endsWith('/schedule/confirm'))confirmationsSent.push(r.postDataJSON());});
 await go('tasks','evidence');
 if(await page.locator('#fit-task').inputValue()!=='T1')throw Error('first saved task not selected');
 await click('fit');
 if(!((await page.locator('#candidates').innerText()).includes('测试护工甲'))||/护工(?:LI|ZHAO|WU)/.test(await page.locator('#candidates').innerText()))throw Error('candidate names or explanation missing');
 await page.locator('#fit-task').selectOption('T2');
 if(await page.locator('#candidates table').count())throw Error('previous task evidence still visible');
 await click('fit');
 await go('tasks','candidates');
 await page.locator('#task-search').fill('no-matching-task');await click('global-refresh');
 if(await page.locator('#fit-task').inputValue()!=='T2')throw Error('search or refresh changed selected task');
 await page.locator('#task-search').fill('E1');
 assert.equal(await page.locator('#task-list tbody tr').count(),1,'Task search matches the service recipient');
 await page.locator('#task-search').fill('');
 const backend=process.env.CARE_TEST_BACKEND||'EXACT_GRID';
 await go('schedule','proposals');await page.locator('#backend').selectOption(backend);await click('solve');
 assert.match(await page.locator('#validation').textContent(),new RegExp(backend));
 if(!((await page.locator('#proposal').innerText()).includes('测试护工'))||/\b(?:LI|ZHAO|WU)\b/.test(await page.locator('#proposal').innerText()))throw Error('proposal still shows worker codes');
 const initial=await page.evaluate(()=>proposal);
 const workerContexts=new Map();
 const workerCredentials=workerID=>({username:'worker-'+workerID.toLowerCase(),password:'Example1234'});
 const participants=new Set(initial.assignments.flatMap(a=>[...a.roles.map(r=>r.worker_id),...a.supervision.map(r=>r.supervisor_id)]));
 await go('overview');
 const accountTodo=page.locator('#todo-list').getByRole('link',{name:/为待确认的护工开通账号/});
 await accountTodo.click();
 assert.equal(await page.locator('#account-worker option').count(),participants.size+1);
 for(const worker_id of participants){
  const credentials=workerCredentials(worker_id);
  await post(page.request,'/auth/create-caregiver',{...credentials,worker_id});
  const worker=await browser.newContext({baseURL:base});
  await post(worker.request,'/auth/login',credentials);
  workerContexts.set(worker_id,worker);
  const workerPage=await worker.newPage();
  workerPage.on('pageerror',error=>errors.push(error.message));
  await workerPage.goto('/workflow/caregiver#confirmations');
  const accept=workerPage.getByRole('button',{name:'接受本次安排',exact:true});
  const replyCount=initial.assignments.filter(a=>a.roles.some(r=>r.worker_id===worker_id)||a.supervision.some(r=>r.supervisor_id===worker_id)).length;
  for(let i=0;i<replyCount;i++){
   const reply=workerPage.waitForResponse(r=>r.url().endsWith('/caregiver/confirm')&&r.request().method()==='POST');
   await accept.first().click();
   assert.equal((await reply).status(),200);
   await workerPage.waitForFunction(()=>!busy);
  }
  await workerPage.close();
 }
 await go('overview');
 await click('global-refresh');
 assert.equal(await accountTodo.count(),0,'Bound workers no longer require staff account setup');
 await go('confirmations');
 await click('global-refresh');
 assert.equal(await visiblePasswords.count(),0,'The confirmation page has no visible password field');
 for(const taskId of ['T1','T2']){
  const blocker=page.locator('#confirmation-scope li').filter({hasText:taskId});
  await blocker.getByRole('button',{name:'登记实际答复',exact:true}).click();
  const row=page.locator('#confirmations .confirmation-row:visible');
  assert.match(await row.getByLabel('确认对象').inputValue(),/测试老人/);
  await row.getByLabel('对方本次意愿').selectOption('ACCEPT');
  await row.locator('[data-field=confirmation-source]').selectOption('PHONE');
  await row.locator('[data-field=confirmation-note]').fill('验收人员核实老人答复');
  await row.getByRole('button',{name:'保存确认记录'}).click();
  await page.waitForFunction(()=>!busy);
  assert.match(await page.locator('#status').textContent(),/答复已保存|确认已保存/);
 }
 assert.deepEqual(confirmationsSent.map(p=>[p.kind,p.person_id]),[['ELDER','E1'],['ELDER','E2']]);
 await page.reload();await page.waitForFunction(()=>connected&&!busy);
 assert.equal(await visiblePasswords.count(),0,'Reloading the confirmation page keeps passwords hidden');
 assert.equal(await page.evaluate(id=>state.confirmations.filter(c=>c.proposal_id===id&&c.decision==='ACCEPT').length,initial.proposal_id),2+participants.size);
 await page.waitForFunction(()=>state.assignments.length===2 || document.getElementById('commit').disabled===false);
 if(await page.locator('#commit').isEnabled())await click('commit',/正式锁定/);
 assert.equal(await page.evaluate(()=>state.assignments.length),2);
 await go('schedule','assignments');await page.locator('.assignment-check').first().check();await click('replan');
 assert.equal(await page.locator('#proposal-select option').count(),2);
 await page.locator('#proposal-next [data-page=confirmations]').click();
 assert.match(await page.locator('#confirmation-summary').textContent(),/T1/);
 await go('schedule','drafts');await page.locator('#proposal-select').selectOption(initial.proposal_id);
 assert.match(await page.locator('#proposal-status').innerText(),/已锁定/);
 await go('schedule','assignments');
 await page.locator('#assignments tbody tr').filter({hasText:'T1'}).locator('.assignment-check').uncheck();
 const second=page.locator('#assignments tbody tr').filter({hasText:'T2'}).locator('.assignment-check');
 await second.check();
 await page.locator('.cancel-controls summary').click();
 await page.locator('#cancel-reason').fill('验收取消未开始的第二项安排');
 await click('cancel',/已取消/);
 assert.match(await page.locator('#assignments').innerText(),/已取消/);
 await go('services','history');
 // Seed service events through the retained API; caregiver UI is covered by ui_completion.cjs.
 async function recordService(type,when){
  fs.writeFileSync(path.join(root,'clock.txt'),when);
  await page.evaluate(async({type,when})=>{
   const a=state.assignments.find(a=>a.task_id==='T1'&&['COMMITTED','IN_PROGRESS'].includes(a.status));
   const svc=state.services.find(s=>s.assignment_id===a.assignment_id);
   await api('/services/events',{event_id:uid(),assignment_id:a.assignment_id,expected_version:svc?.version||0,type,occurred_at:when,actual_roles:a.roles,actual_supervision:a.supervision,completion:'COMPLETE',items:taskOf(a.task_id).items,evidence_ref:'UI_'+type});await refresh();
  },{type,when});
 }
 await recordService('START','2026-10-24T09:00:00+08:00');
 await recordService('FINISH','2026-10-24T10:00:00+08:00');
 if(!(await page.locator('#service-history').innerText()).includes('测试护工'))throw Error('service history missing names');
 await go('services','completion');
 await page.locator('#completion-decision').selectOption('CONFIRM');
 await page.getByRole('button',{name:'下一步：记录答复',exact:true}).click();
 await page.locator('#completion-respondent').fill('测试老人甲');
 await page.getByRole('button',{name:'下一步：核对保存',exact:true}).click();
 await page.locator('#completion-note').fill('已核实所有服务项目完成');
 await page.locator('#completion-verified').check();
 await page.locator('#completion-form [type=submit]').click();
 await page.waitForFunction(()=>state.services[0]?.closure_status==='CONFIRMED');

 const service=await page.evaluate(()=>state.services[0]);
 const workerID=service.actual_roles[0].worker_id;
 assert.equal(service.task_id,'T1');
 const recompute=async()=>{
  const {result}=await post(page.request,'/evidence/recompute',{task_id:'T1'});
  return result.roles[0].independent.find(worker=>worker.worker_id===workerID).total;
 };
 const before=await recompute();
 await go('feedback','feedback');
 assert.equal(await page.locator('#feedback-worker').inputValue(),workerID);
 assert.match(await page.locator('#feedback-worker option:checked').textContent(),/测试护工/);
 await page.locator('#answer').selectOption('YES');
 await click('feedback',/回答已保存并生效/);
 const worker=workerContexts.get(workerID);
 // The fixture clock advanced beyond the confirmation session's lifetime.
 await post(worker.request,'/auth/login',workerCredentials(workerID));
 await post(worker.request,'/service-feedback/submissions',{
  request_id:'smoke-worker-feedback',service_id:service.service_id,expected_version:service.version,
  worker_id:workerID,source:'WORKER',answer:'YES',question_version:'1',
 });
 await go('feedback','verification');
 await click('global-refresh');
 await page.locator('#feedback-review-decision').selectOption('VERIFY');
 await page.locator('#feedback-review-basis').fill('验收已核实反馈人和服务关系');
 await page.locator('#feedback-verified').check();
 await page.locator('#feedback-review-form [type=submit]').click();
 await page.waitForFunction(()=>!busy);
 assert.match(await page.locator('#status').textContent(),/核查已通过/);
 await go('feedback','fulfillment');
 await page.locator('#evidence-ref').fill('UI_FEEDBACK');
 await page.locator('#standard').fill('DEMO_STANDARD');
 await page.locator('#review-reason').fill('演示核实按约完成');
 await page.locator('#outcome').selectOption('SUCCESS');
 await click('review',/履约结论已保存/);
 await go('overview');
 await page.locator('#todo-list').getByRole('link',{name:/发布已核查的证据/}).click();
 assert.equal(await page.locator('#publication-queue').isVisible(),true);
 await page.locator('#publication-reason').fill('已核对本批服务证据');
 await click('publish',/证据已发布/);
 const updatedScore=await recompute();
 assert.ok(updatedScore>before,`Published evidence should improve the score: ${before} to ${updatedScore}`);
 assert.equal(updatedScore.toFixed(2),'59.77','Recomputed score for the two-task fixture');
 await go('overview');
 if(await page.locator('[data-view=overview] .stats-grid, [data-view=overview] #assignments').count())throw Error('dashboard includes routine progress');
 await page.locator('[data-nav-group=schedule] [data-section=assignments]').evaluate(link=>link.click());
 if(!(await page.locator('#assignments').innerText()).includes('测试护工'))throw Error('formal schedule missing names');
 await page.locator('[data-nav-group=services] [data-section=history]').evaluate(link=>link.click());
 if(!(await page.locator('#service-history').innerText()).includes('已完成'))throw Error('service history missing completion');
 await go('overview');
 if(await page.locator('[data-page=notifications], [data-view=notifications], #receipt-dialog, .notification-link').count())throw Error('unavailable notification UI is still present');
 assert.ok(await page.evaluate(()=>state.outbox.some(o=>o.kind==='NOTICE'&&o.status!=='DELIVERED')),'The test needs pending notices');
 const todosBefore=await page.locator('#todo-count').textContent();
 await page.evaluate(()=>{
  state.outbox=state.outbox.filter(item=>item.kind!=='NOTICE');
  renderAdminTodos();
 });
 assert.equal(await page.locator('#todo-count').textContent(),todosBefore,'Pending notices do not change the number of actionable jobs');
 await page.screenshot({path:path.join(root,'workflow-desktop.png'),fullPage:true});
 const views=['overview','tasks','schedule','confirmations','services','feedback','settings'];
 for(const name of views){await go(name);await page.screenshot({path:path.join(root,name+'-desktop.png'),fullPage:true});}
 await page.setViewportSize({width:390,height:844});
 for(const name of views){await go(name);if(!await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth))throw Error('mobile overflow on '+name);await page.screenshot({path:path.join(root,name+'-mobile.png'),fullPage:true});}
 await page.setViewportSize({width:1440,height:1000});
 await go('tasks');await go('schedule');await page.goBack();if(!(await page.locator('[data-view=tasks]').isVisible()))throw Error('back navigation failed');await page.goForward();if(!(await page.locator('[data-view=schedule]').isVisible()))throw Error('forward navigation failed');
 for(const name of views){const direct=await page.request.get(`http://127.0.0.1:${port}/workflow/${name}`);if(direct.status()!==200)throw Error('deep route failed '+name);}
 if((await page.request.get(`http://127.0.0.1:${port}/system/state`)).status()!==200)throw Error('local state should load without credentials');
 if((await page.request.get(`http://127.0.0.1:${port}/static/server.py`)).status()!==404)throw Error('static allowlist bypass');
 for(const legacy of ['/workflow/notifications','/workflow/admin/notifications']){
   await page.goto(`http://127.0.0.1:${port}`+legacy);await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===0);
   if(new URL(page.url()).pathname!=='/workflow/admin'||!await page.locator('[data-view=overview]').isVisible())throw Error('retired notification link did not open overview');
 }
 await go('tasks');
 await page.evaluate(()=>{state.snapshot.workers.LI.name='同名护工';state.snapshot.workers.ZHAO.name='同名护工';renderTasks();});
 const duplicate=await page.locator('#worker-list').textContent();if(!duplicate.includes('同名护工（LI）')||!duplicate.includes('同名护工（ZHAO）'))throw Error('same-name people are ambiguous: '+duplicate);
 await page.evaluate(()=>{delete state.snapshot.workers.WU.name;for(const e of tasks())for(const w of e.fit_input.workers)if(w.worker_id==='WU')delete w.name;renderTasks();});
 if(!(await page.locator('#worker-list').textContent()).includes('未登记姓名（WU）'))throw Error('missing-name record is hidden or guessed');
 await page.goto(`http://127.0.0.1:${port}/`);if(await page.locator('input[type=password]').count())throw Error('legacy password field should not exist');await page.locator('#load').click();await page.waitForFunction(()=>document.getElementById('input').value.includes('T1'));await page.locator('#evaluate').click();await page.waitForFunction(()=>document.getElementById('message').textContent!=='计算中…');
 if(!(await page.locator('#results').innerText()).includes('80.50'))throw Error('legacy fit page regression');
 if(errors.length)throw Error(errors.join('\n'));
 fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({status:'PASSED',backend,scenario:'import -> solve -> both parties confirm -> commit -> start -> finish -> closure -> feedback -> review -> publish -> recompute',updatedScore,pageErrors:errors},null,2));
 console.log('Browser lifecycle PASS: '+root);
})().catch(e=>{console.error('Browser lifecycle artifacts: '+root);console.error(e);process.exitCode=1}).finally(async()=>{if(browser)await browser.close();if(server)server.kill()});
