// Review details are a durable page, with list filters preserved on return.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {spawn,execFileSync}=require('node:child_process');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const root=path.resolve('artifacts','review-navigation-'+Date.now());fs.mkdirSync(root,{recursive:true});
fs.writeFileSync(path.join(root,'clock.txt'),'2026-10-27T08:00:00+08:00');
const python=path.resolve('../.venv-cpsat/Scripts/python.exe');
let browser,server;
(async()=>{
 execFileSync(python,['-B','-c',`import sys
from pathlib import Path
from tests.test_intake import Workflow,timestamp,NOW,setup,submit
w=Workflow(Path(sys.argv[1])/'ui.sqlite3',clock=lambda:timestamp(NOW))
setup(w)
submit(w)
submit(w,'TASK','task')`,root]);
 server=spawn(python,['-B','-m','tests.ui_fixture_server',root],{windowsHide:true,stdio:['ignore','pipe','pipe']});
 const port=await new Promise((resolve,reject)=>{let out='',err='';server.stdout.on('data',b=>{out+=b;if(/^\d+\s*$/.test(out))resolve(Number(out.trim()));});server.stderr.on('data',b=>err+=b);server.on('exit',()=>reject(Error(err)));setTimeout(()=>reject(Error('startup timeout '+err)),15000).unref();});
 browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
 const page=await browser.newPage({baseURL:`http://127.0.0.1:${port}`,viewport:{width:1440,height:1000}}),errors=[];
 page.on('pageerror',e=>errors.push(e.message));
 const ready=()=>page.waitForFunction(()=>connected&&!busy);
 if(!process.argv.includes('--hard-condition-only')){
 await page.goto('/workflow/admin/review');await ready();
 await page.locator('#review-kind').selectOption('TASK');
 await page.locator('#review-queue button').click();
 assert.equal(new URL(page.url()).pathname,'/workflow/admin/review-detail');
 const detailURL=page.url();assert.ok(new URL(detailURL).searchParams.get('submission'));
 assert.equal(await page.locator('#review-queue').isVisible(),false);
 assert.match(await page.locator('#review-detail-title').innerText(),/测试老人/);
 assert.equal(await page.locator('.view:visible').count(),1);
 await page.goBack();assert.equal(await page.locator('#review-kind').inputValue(),'TASK');
 assert.equal(await page.locator('#review-detail').isVisible(),false);
 await page.goForward();assert.equal(await page.locator('#review-form').isVisible(),true);
 await page.reload();await ready();assert.match(await page.locator('#review-original').innerText(),/测试老人|测试联系人/);
 await page.goBack();await ready();
 assert.equal(await page.locator('#review-kind').inputValue(),'TASK');
 await page.locator('#review-kind').selectOption('TASK');
 await page.locator('#review-filter').selectOption('ALL');
 await page.locator('#review-queue button').click();
 await page.locator('#intake-review-reason').fill('请补充服务说明');
 await page.locator('#review-return').click();await ready();
 await page.waitForURL('**/workflow/admin/review#applications');
 assert.equal(await page.locator('#review-kind').inputValue(),'TASK');
 assert.equal(await page.locator('#review-filter').inputValue(),'ALL');
 assert.match(await page.locator('#review-queue').innerText(),/已退回/);
 await page.locator('#review-queue button').click();assert.equal(await page.locator('#review-approve').isVisible(),false);
 assert.match(await page.locator('#review-history').innerText(),/请补充服务说明/);
 await page.setViewportSize({width:390,height:844});
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
 await page.goto('/workflow/admin/review-detail?submission=missing');await ready();
 assert.match(await page.locator('#review-original').innerText(),/不存在或当前无法查看/);
 assert.equal(await page.locator('#review-form').isVisible(),false);
 await page.goto('/workflow/admin/review#applications');await ready();
 await page.locator('#review-kind').selectOption('WORKER');
 await page.locator('#review-queue button').click();
 await page.getByRole('button',{name:/下一步.*工时和休息/}).click();
 await page.locator('#review-ledger-verified').check();
 await page.getByRole('button',{name:/下一步.*证书、技能和个人情况/}).click();
 await page.locator('#review-qualification').check();
 const workerSubmission=new URL(page.url()).searchParams.get('submission');
 await page.locator('#review-care-skills').getByText('这位护工不能做或不接的服务',{exact:true}).click();
 const exclusions=page.locator('#review-skill-exclusions');
 const bathing=exclusions.getByRole('checkbox',{name:'帮忙洗澡',exact:true});
 assert.equal(await bathing.inputValue(),'助浴');
 await bathing.check();
 await page.getByRole('button',{name:/下一步.*审核结论/}).click();
 for(const id of ['intake-review-reason','review-ref'])await page.locator('#'+id).fill('测试已核实');
 for(const id of ['review-identity','review-details'])await page.locator('#'+id).check();
 await page.locator('#review-approve').click();await page.waitForURL('**/workflow/admin/review#applications');await ready();
 await page.locator('#review-filter').selectOption('APPROVED');assert.match(await page.locator('#review-queue').innerText(),/测试护工/);
 const workerState=await (await page.request.get('/system/state')).json();
 const savedWorker=workerState.intake.find(record=>record.submission_id===workerSubmission);
 assert.deepEqual(savedWorker.worker_evidence.reviewed_profile.care_skill_review.excluded,['助浴']);
 }
 const family=await browser.newContext();
 const base=`http://127.0.0.1:${port}`;
 const staff=await browser.newPage({baseURL:base});
 staff.on('pageerror',e=>errors.push(e.message));
 const api=async(path,data,client=family.request)=>{
   const response=await client.post(base+path,{data});
   assert.equal(response.ok(),true,await response.text());
   return response.json();
 };
 await api('/auth/register-family',{username:'review-family',password:'fixture-password1'});
 const profile=await api('/agent/profiles',{request_id:'hard-profile',name:'条件测试老人',submitted_by:'SELF',
   contact_name:'测试联系人',phone:'13800138000',location:'测试住所'});
 let session=await api('/agent/sessions',{request_id:'hard-session',elder_id:profile.elder_id});
 const edit=async(route,data)=>api('/agent/'+route,{session_id:session.session_id,expected_version:session.version,...data});
 session=await edit('draft',{request_id:'hard-draft',fields:{service_type:'LIFE_CARE',items:['协助进餐'],
   start:'2026-10-28T09:00:00+08:00',end:'2026-10-28T10:00:00+08:00',duration_minutes:60}});
 session=await edit('messages',{request_id:'hard-text',text:'必须会四川话，必须是不吸烟的护工。胡老师优先联系，别人也可以。'});
 assert.equal(session.model_outcome,'NOT_CONFIGURED');
 session=await edit('submit',{request_id:'hard-submit',declaration:true});
 await staff.goto('/workflow/admin/review-detail?submission='+session.submission.submission_id);
 const pendingPreference=staff.locator('#review-pending-preferences');
 await pendingPreference.getByText('胡老师优先联系',{exact:true}).waitFor();
 assert.equal(await pendingPreference.isVisible(),true);
 if(await staff.locator('#review-preferred-worker').count())
   assert.equal(await staff.locator('#review-preferred-worker').inputValue(),'');
 await staff.getByLabel('补录已核实的必要语言（每行一种）').fill('四川话');
 await staff.getByLabel('补录必须满足的吸烟习惯').selectOption('NON_SMOKER');
 await staff.getByLabel('必要条件核对结果及依据').fill('与提交人核对了四川话和不吸烟要求。');
 const approval=staff.waitForResponse(response=>response.url()===base+'/intake/review'&&response.request().method()==='POST',{timeout:8000});
 await staff.getByRole('button',{name:'通过并自动生成排班建议'}).click();
 const decision=await approval.catch(async error=>{throw Error((await staff.locator('#status').textContent())+' '+error.message);});
 assert.equal(decision.ok(),true,await decision.text());
 await staff.waitForURL('**/workflow/admin/review#applications');
 const site=await (await staff.request.get(base+'/system/state')).json();
 const task=site.snapshot.tasks.find(entry=>entry.fit_input.task.task_id===session.submission.entity_id).fit_input.task;
 assert.deepEqual(task.roles[0].language_requirements,['四川话']);
 assert.deepEqual(task.roles[0].hard_preferences[0].targets,['NON_SMOKER']);
 assert.equal(task.preferred_worker_id,undefined);
 await family.close();
 assert.deepEqual(errors,[]);
 fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({passed:true,visiblePendingPreference:true,
   siteDidNotSelectWorker:true,hardConditionReview:true,fullNavigation:!process.argv.includes('--hard-condition-only')},null,2));
 console.log('PASS: '+(process.argv.includes('--hard-condition-only')?'hard condition review':'review navigation and hard condition review')+'. Artifacts: '+root);
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{
 if(browser)await browser.close();
 if(server){try{execFileSync('taskkill',['/PID',String(server.pid),'/T','/F'],{windowsHide:true,stdio:'ignore'});}catch{server.kill();}}
});
