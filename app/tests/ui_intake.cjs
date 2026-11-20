// End-to-end intake using an empty database and a controlled clock.
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const {spawn,execFileSync}=require('child_process');const fs=require('fs');const path=require('path');
const root=path.resolve('artifacts','intake_20261027','browser-'+Date.now());fs.mkdirSync(root,{recursive:true});fs.writeFileSync(path.join(root,'clock.txt'),'2026-10-27T08:00:00+08:00');
let browser,server;const errors=[];
(async()=>{
  server=spawn(process.env.CARE_TEST_PYTHON||require('node:path').resolve(__dirname,'../../.venv-cpsat/Scripts/python.exe'),['-m','tests.ui_fixture_server',root],{cwd:process.cwd(),windowsHide:true,stdio:['ignore','pipe','pipe']});
  const port=await new Promise((resolve,reject)=>{let out='';server.stdout.on('data',b=>{out+=b;if(/^\d+\s*$/.test(out))resolve(Number(out.trim()))});server.stderr.on('data',b=>errors.push(String(b)));server.on('exit',code=>reject(Error('fixture exited '+code)));setTimeout(()=>reject(Error('startup timeout')),15000).unref();});
  browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
  const page=await browser.newPage({viewport:{width:1440,height:1050}});page.on('pageerror',e=>errors.push(e.message));
  await page.goto(`http://127.0.0.1:${port}/workflow/workers`);await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===0);
  if(!await page.locator('#fit').isDisabled() || await page.locator('#fit-task').inputValue()!=='')throw Error('empty site must not offer a candidate calculation');
  async function go(name){await require('./ui_navigation.cjs').goToPage(page,name);}
  async function postClick(selector,endpoint){const waiter=page.waitForResponse(r=>r.url().endsWith(endpoint)&&r.request().method()==='POST');await page.locator(selector).click();const r=await waiter,d=await r.json();if(!r.ok())throw Error(endpoint+': '+JSON.stringify(d));await page.waitForFunction(()=>document.getElementById('status').textContent!=='处理中…');return d;}
  async function fill(id,v){await page.locator('#'+id).fill(v);}
  async function check(id){await page.locator('#'+id).check();}
  await fill('worker-name','测试护理员');await fill('worker-phone','13800138000');await page.locator('#worker-gender').selectOption('女');await fill('worker-experience','2');await fill('worker-languages','普通话');await fill('worker-personality','耐心，先解释再操作');await fill('worker-habits','作息规律');await fill('worker-base','测试站');
  await page.locator('#worker-occupation').selectOption('养老护理员');await page.locator('#worker-level').selectOption('4');await fill('worker-certificate','TEST-CERT');
  await page.locator('#worker-form details summary').click();await page.locator('#worker-add-window').click();await page.locator('.window-start').fill('2026-10-28T08:00');await page.locator('.window-end').fill('2026-10-28T18:00');await check('worker-declaration');
  const worker=await postClick('#worker-form button[type=submit]','/intake/workers');
  if(!(await page.locator('#worker-submissions').innerText()).includes('待审核'))throw Error('worker not pending');
  await go('requests');await fill('request-elder','测试老人');await fill('request-contact','测试家属');await fill('request-phone','TEST-200');await page.locator('#request-source').selectOption('FAMILY');await fill('request-relationship','子女');
  await fill('request-location','测试住所');await fill('request-items','协助进餐');await fill('request-start','2026-10-28T09:00');await fill('request-end','2026-10-28T10:00');await check('request-declaration');
  const task=await postClick('#request-form button[type=submit]','/intake/tasks');
  if(!await page.locator('[data-view="request-records"]').isVisible())throw Error('submitted demand must open its records page');
  await page.locator('#request-submissions').getByRole('button',{name:'查看详情'}).click();
  if(!(await page.locator('#request-detail-content').innerText()).includes('协助进餐')||await page.locator('body').getAttribute('data-portal')!=='elder')throw Error('demand details left the family space');
  await page.locator('#request-detail-close').click();
  await fill('request-search','no-matching-request');if(await page.locator('#request-submissions tbody tr').count())throw Error('request search did not filter');
  await fill('request-search',task.entity_id);if(await page.locator('#request-submissions tbody tr').count()!==1)throw Error('request search lost submitted record');
  await page.locator('#request-filter').selectOption('APPROVED');if(await page.locator('#request-submissions tbody tr').count())throw Error('request status filter failed');
  await page.locator('#request-filter').selectOption('ALL');await fill('request-search','');
  await go('review');
  await fill('setup-site','INTAKE_UI_TEST');await fill('setup-version','TEST-1');await page.locator('#setup-travel').selectOption('yes');await fill('setup-ref','TEST_RULES');await check('setup-verified');
  await postClick('#setup-form button[type=submit]','/intake/setup');
  // Return the request, edit it on its own page, and resubmit the same identity.
  await page.locator('#review-queue tbody tr').filter({hasText:'测试老人'}).getByRole('button',{name:'查看 / 审核'}).click();
  await fill('intake-review-reason','请补充现场服务要求');await postClick('#review-return','/intake/review');
  await go('request-records');await page.locator('#request-submissions').getByRole('button',{name:'修改后重新提交'}).click();await fill('request-notes','现场已准备好餐食，需要协助进餐');await check('request-declaration');
  const amended=await postClick('#request-form button[type=submit]','/intake/tasks');if(amended.entity_id!==task.entity_id)throw Error('resubmission changed identity');
  await go('review');
  async function reviewCommon(){if(await page.locator('#review-until').count())throw Error('intake review must not require an expiry');await fill('intake-review-reason','构造测试资料已核实');await fill('review-ref','TEST_REVIEW');await check('review-identity');await check('review-details');}
  await page.locator('#review-queue tbody tr').filter({hasText:'测试护理员'}).getByRole('button',{name:'查看 / 审核'}).click();await reviewCommon();await check('review-qualification');await check('review-ledger-verified');
  await page.locator('#review-skill-groups input[value="DAILY"]').check();
  await postClick('#review-approve','/intake/review');
  await page.locator('#review-queue tbody tr').filter({hasText:'测试老人'}).getByRole('button',{name:'查看 / 审核'}).click();await reviewCommon();
  await fill('review-languages','普通话');await page.locator('#review-payment').selectOption('NOT_REQUIRED');await page.locator('#review-equipment').selectOption('NOT_REQUIRED');await page.locator('#review-expression').selectOption('SELF');await check('review-requirements');
  await postClick('#review-approve','/intake/review');
  await go('tasks');if(await page.locator('#fit-task').inputValue()!==task.entity_id)throw Error('saved task not selected automatically');const fit=await postClick('#fit','/evidence/recompute');if(fit.result.task.task_id!==task.entity_id)throw Error('wrong task computed');if(fit.result.roles[0].independent.length!==1)throw Error('reviewed ordinary task should be automatically eligible');if(!(await page.locator('#candidates').innerText()).includes('安排确认'))throw Error('missing final confirmation guidance');if(fit.result.roles[0].requirements.language_requirements[0]!=='普通话'||!(await page.locator('#candidates').innerText()).includes('沟通语言（普通话）已依据有效审核记录匹配'))throw Error('reviewed language evidence was not reused');
  await page.reload();await page.waitForFunction(id=>document.getElementById('fit-task').value===id,task.entity_id);await postClick('#fit','/evidence/recompute');
  await go('review');
  await require('./ui_navigation.cjs').goToPage(page,'review','travel');await page.locator('#map-correction-tools>summary').click();await page.locator('.manual-travel>summary').click();await fill('travel-from','测试站');await fill('travel-to','测试住所');await fill('travel-minutes','20');await fill('travel-ref','TEST_ROUTE');await check('travel-both');await check('travel-verified');
  await postClick('#travel-form button[type=submit]','/intake/travel');
  await go('schedule');await page.locator('#backend').selectOption(process.env.CARE_TEST_BACKEND||'EXACT_GRID');const plan=await postClick('#solve','/schedule/solve');if(plan.assignments.length!==1)throw Error('intake did not produce assignment');
  await go('confirmations');
  for(let i=0;i<2;i++){const row=page.locator('#confirmations>.confirmation-row').nth(i);await row.locator('select').nth(1).selectOption('ACCEPT');await row.locator('[data-field=confirmation-source]').selectOption('PHONE');await row.locator('input').nth(1).fill('TEST_CONSENT');await postClick(`#confirmations>.confirmation-row:nth-child(${i+1}) button`,'/schedule/confirm');}
  await postClick('#commit','/schedule/commit');
  await page.reload();await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===1);
  await go('worker-records');if(!(await page.locator('#worker-submissions').innerText()).includes('已通过'))throw Error('approval not restored');await go('workers');
  for(const name of ['workers','requests','review']){await go(name);await page.screenshot({path:path.join(root,name+'-desktop.png'),fullPage:true});}
  await page.setViewportSize({width:390,height:844});
  for(const name of ['workers','requests','review']){await go(name);if(!await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))throw Error('mobile overflow: '+name);await page.screenshot({path:path.join(root,name+'-mobile.png'),fullPage:true});}
  for(const name of ['workers','requests','review']){const r=await page.request.get(`http://127.0.0.1:${port}/workflow/${name}`);if(r.status()!==200)throw Error('deep link failed');}
  if(errors.length)throw Error(errors.join('\n'));
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({status:'PASSED',backend:process.env.CARE_TEST_BACKEND||'EXACT_GRID',worker:worker.entity_id,task:task.entity_id,scenario:'registration -> request -> return -> resubmit -> review -> automatic eligibility -> travel -> schedule -> confirm -> commit -> reload',pageErrors:errors},null,2));
  console.log('Intake browser PASS: '+root);
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{if(browser)await browser.close();if(server){try{execFileSync('taskkill',['/PID',String(server.pid),'/T','/F'],{windowsHide:true,stdio:'ignore'});}catch{server.kill();}}});
