// Offline browser regression for the audited failures. Uses only an isolated DB.
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),{spawn}=require('node:child_process');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const root=path.resolve(process.env.CARE_BUTTON_TEST_DIR||'artifacts/button_fixes_20261103/browser-'+Date.now());
fs.mkdirSync(root,{recursive:true});fs.writeFileSync(path.join(root,'clock.txt'),'2026-10-27T08:00:00+08:00');
let browser,server;const errors=[],checks=[];
(async()=>{
 server=spawn(process.env.CARE_TEST_PYTHON||path.resolve('../.venv-cpsat/Scripts/python.exe'),['-m','tests.ui_maps_server',root,'--auto'],{windowsHide:true,stdio:['ignore','pipe','pipe']});
 const port=await new Promise((resolve,reject)=>{server.stdout.once('data',b=>resolve(Number(String(b).trim())));server.stderr.on('data',b=>errors.push(String(b)));server.on('exit',c=>reject(Error('fixture exit '+c)));setTimeout(()=>reject(Error('startup timeout')),15000).unref();});
 const base=`http://127.0.0.1:${port}`;browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
 const page=await browser.newPage({viewport:{width:1440,height:1000}});page.on('pageerror',e=>errors.push(e.message));
 const fill=async(id,v)=>page.locator('#'+id).fill(v),check=async id=>page.locator('#'+id).check();
 async function go(url){await page.goto(base+url);await page.waitForFunction(()=>connected&&!busy);}
 async function post(selector,endpoint){const waiting=page.waitForResponse(r=>r.url().endsWith(endpoint)&&r.request().method()==='POST');await page.locator(selector).click();const response=await waiting,data=await response.json();assert.ok(response.ok(),JSON.stringify(data));await page.waitForFunction(()=>!busy);return data;}
 const state=async()=>{const r=await page.request.get(base+'/system/state');assert.ok(r.ok());return r.json();};
 async function api(endpoint,data){const r=await page.request.post(base+endpoint,{data,headers:{'X-Workbench-Portal':'admin'}});assert.ok(r.ok(),await r.text());return r.json();}
 await page.goto(base+'/workflow/login');await page.locator('#auth-switch').click();await fill('username','button-worker');await fill('password','button-test-password1');await fill('password-confirm','button-test-password1');await page.locator('#auth-submit').click();await page.waitForURL('**/workflow/caregiver*');await page.waitForFunction(()=>connected&&!busy);
 await go('/workflow/caregiver/register');
 for(const [id,v] of Object.entries({'worker-name':'不吸烟人员','worker-phone':'13800138000','worker-base':'测试站','worker-experience':'5','worker-languages':'普通话','worker-personality':'耐心','worker-habits':'不吸烟'}))await fill(id,v);
 await page.locator('#worker-gender').selectOption('女');await check('worker-declaration');await page.locator('#worker-windows').evaluate(e=>e.closest('details').open=true);await page.locator('#worker-add-window').click();await page.locator('.window-start').fill('2026-10-28T08:00');await page.locator('.window-end').fill('2026-10-28T18:00');const owner=await post('#worker-form button[type=submit]','/intake/workers');
 // A retained caregiver cookie must not suppress successful family submissions.
 await go('/workflow/elder');for(const [id,v] of Object.entries({'request-elder':'必要条件测试','request-contact':'测试联系人','request-phone':'13800138001','request-location':'测试住所','request-items':'协助进餐','request-start':'2026-10-28T09:00','request-end':'2026-10-28T10:00','request-notes':'只接受不吸烟人员'}))await fill(id,v);await check('request-declaration');const task=await post('#request-form button[type=submit]','/intake/tasks');assert.equal(await page.locator('#request-submissions tbody tr').count(),1);await page.reload();await page.waitForFunction(()=>connected&&!busy);assert.match(await page.locator('#request-submissions').innerText(),/必要条件测试/);checks.push('Caregiver cookie retained: successful family request survives reload in records');
 const workerData={...owner.data,availability:owner.data.availability,qualification:null};
 await api('/intake/workers',{request_id:'smoker',data:{...workerData,name:'吸烟人员'}});await api('/intake/workers',{request_id:'unknown',data:{...workerData,name:'未核实人员'}});
 await go('/workflow/admin/review');await fill('setup-site','BUTTON_FIXES');await fill('setup-version','TEST-1');await fill('setup-ref','TEST-RULES');await page.locator('#setup-travel').selectOption('yes');await check('setup-verified');await post('#setup-form button[type=submit]','/intake/setup');
 async function openReview(name){await page.locator('#review-queue tbody tr').filter({hasText:name}).getByRole('button',{name:'查看 / 审核'}).click();await fill('intake-review-reason','已核实');await fill('review-ref','TEST-REVIEW');await check('review-identity');await check('review-details');}
 for(const [name,value] of [['不吸烟人员','NON_SMOKER'],['吸烟人员','SMOKER'],['未核实人员','']]){
  await openReview(name);await check('review-qualification');await check('review-ledger-verified');await page.locator('#review-trait-SMOKING').selectOption(value);
  await page.locator('#review-skill-groups input[value="DAILY"]').check();
  if(value){
   let count=0;const listener=r=>{if(r.url().endsWith('/intake/review'))count++;};page.on('request',listener);await page.locator('#review-approve').click();assert.equal(count,0);assert.equal(await page.locator('#review-traits-verified').getAttribute('aria-invalid'),'true');page.off('request',listener);await check('review-traits-verified');
  }
  await post('#review-approve','/intake/review');
 }
 checks.push('Verified traits require attestation; unknown remains unknown; each worker review starts with blank choices');
 async function taskReview(name,kind,count=1){
  await openReview(name);await check('review-requirements');await page.locator('#review-expression').selectOption('SELF');await page.locator('#review-payment').selectOption('PASS');await page.locator('#review-equipment').selectOption('PASS');await page.locator('#review-preference-SMOKING').selectOption('NON_SMOKER');await page.locator('#review-strength-SMOKING').selectOption(kind);await fill('review-count',String(count));
  await page.locator('#review-notes-resolution').selectOption('RESOLVED');await check('review-preferences-verified');return post('#review-approve','/intake/review');
 }
 await openReview('必要条件测试');await check('review-requirements');await page.locator('#review-expression').selectOption('SELF');await page.locator('#review-payment').selectOption('PASS');await page.locator('#review-equipment').selectOption('PASS');await page.locator('#review-preference-SMOKING').selectOption('NON_SMOKER');await page.locator('#review-strength-SMOKING').selectOption('HARD');await check('review-preferences-verified');
 let writes=0;const track=r=>{if(r.url().endsWith('/intake/review'))writes++;};page.on('request',track);await page.locator('#review-approve').click();assert.equal(writes,0);assert.equal(await page.locator('#review-notes-resolution').getAttribute('aria-invalid'),'true');page.off('request',track);
 await page.locator('#review-notes-resolution').selectOption('UNRESOLVED');const failed=page.waitForResponse(r=>r.url().endsWith('/intake/review'));await page.locator('#review-approve').click();assert.equal((await failed).status(),422);await page.waitForFunction(()=>!busy);assert.match(await page.locator('#status').innerText(),/退回补充/);assert.equal((await state()).snapshot.tasks.length,0);
 await page.locator('#review-notes-resolution').selectOption('RESOLVED');await post('#review-approve','/intake/review');checks.push('Unresolved notes block approval; resolved hard requirement is stored');
 const submittedTask=task.data;
 for(const [name,start,end,kind,count] of [['软偏好测试','11:00','12:00','SOFT',1],['双人要求测试','13:00','14:00','HARD',2]]){
  await api('/intake/tasks',{request_id:name,data:{...submittedTask,elder_name:name,start:'2026-10-28T'+start+':00+08:00',end:'2026-10-28T'+end+':00+08:00'}});await go('/workflow/admin/review');await taskReview(name,kind,count);
 }
 await go('/workflow/admin/tasks');await page.locator('#fit-task').selectOption(task.entity_id);await post('#fit','/evidence/recompute');assert.match(await page.locator('#candidates').innerText(),/必要条件（吸烟习惯）不满足/);assert.match(await page.locator('#candidates').innerText(),/必要条件（吸烟习惯）尚未核实/);
 await go('/workflow/admin/schedule');let plan=await post('#solve','/schedule/solve');assert.equal(plan.assignments.length,2);assert.equal(plan.unassigned.length,1);assert.match(await page.locator('#status').innerText(),/2 项待确认安排，仍有 1 项任务未安排/);assert.equal(plan.assignments.find(a=>a.task_id===task.entity_id).roles[0].worker_id,owner.entity_id);checks.push('Hard requirement changes actual worker assignment; two-person task stays unassigned; partial result reported accurately');
 // Adopt a manual map estimate, then move its endpoint through the actual UI.
 await go('/workflow/admin/review#travel');await page.locator('#map-correction-tools > summary').click();await fill('travel-from','测试站');await fill('travel-to','测试住所');await post('#map-calculate','/maps/route');await check('map-verified');await post('#map-save','/maps/apply');await page.locator('.map-coordinates > summary').nth(1).click();await fill('map-to-lon','121.8');await fill('map-to-lat','31.5');await post('#map-to-save-point','/maps/location');let s=await state();assert.equal(s.snapshot.travel['测试站']['测试住所'],undefined);assert.equal(s.snapshot.travel['测试住所']['测试站'],undefined);await go('/workflow/admin/schedule');plan=await post('#solve','/schedule/solve');assert.equal(plan.travel_preparation.calculated,2);s=await state();assert.ok(s.snapshot.travel_evidence.slice(-2).every(e=>e.origin.lon===121.8||e.destination.lon===121.8));checks.push('Correcting adopted map location removes old routes and rebuilds with new coordinates');
 // Exercise a real solver budget limit rather than a mocked success body.
 await page.route('**/schedule/solve',route=>route.continue({postData:JSON.stringify({...route.request().postDataJSON(),max_nodes:1})}));plan=await post('#solve','/schedule/solve');assert.equal(plan.solver_status,'UNKNOWN');assert.match(await page.locator('#status').innerText(),/达到限制，尚未找到可确认安排/);await page.unroute('**/schedule/solve');checks.push('Real solver budget exhaustion is not shown as successful scheduling');
 s=await state();s.snapshot.tasks.forEach(e=>e.payment_status='REVIEW');await api('/system/snapshot',{request_id:'blocked-payments',expected_revision:s.revision,snapshot:s.snapshot});await go('/workflow/admin/schedule');plan=await post('#solve','/schedule/solve');assert.equal(plan.assignments.length,0);assert.match(await page.locator('#status').innerText(),/未生成可确认安排/);assert.doesNotMatch(await page.locator('#status').innerText(),/前往.*安排确认/);await go('/workflow/admin/confirmations');assert.ok(await page.locator('#commit').isDisabled());checks.push('Zero arrangements reported explicitly and cannot be committed');
 await page.setViewportSize({width:390,height:844});await go('/workflow/admin/review');assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));checks.push('New review fields fit mobile width');
 assert.deepEqual(errors,[]);fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({checks,errors},null,2));console.log(JSON.stringify({checks,errors,root},null,2));
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{await browser?.close();server?.kill();});

