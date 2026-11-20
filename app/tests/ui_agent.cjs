// Real browser, HTTP, SQLite and existing review page; only model inference is a fixture.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {spawn}=require('node:child_process');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const root=path.resolve(process.env.CARE_TEST_OUTPUT||path.join('artifacts','agent-ui-'+Date.now()));
const artifactRoot=path.resolve('artifacts');
assert(root.startsWith(artifactRoot+path.sep),'UI output must stay in app/artifacts');
fs.mkdirSync(root,{recursive:true});
const taskTemp=path.join(root,'tmp');fs.mkdirSync(taskTemp,{recursive:true});
process.env.TEMP=taskTemp;process.env.TMP=taskTemp;
let browser,server,base;const errors=[],checks=[];
async function start(directory,fixture=false,progress=false){
  server=spawn(path.resolve('../.venv-cpsat/Scripts/python.exe'),['-B','-m','tests.ui_agent_server',directory,...(fixture?['--fixture-model']:[]),...(progress?['--progress-fixture']:[])],
    {windowsHide:true,env:{...process.env,PYTHONDONTWRITEBYTECODE:'1',PYTHONUTF8:'1'},stdio:['ignore','pipe','pipe']});
  const port=await new Promise((resolve,reject)=>{let out='',err='';server.stdout.on('data',b=>{out+=b;if(/^\d+\s*$/.test(out))resolve(Number(out.trim()));});
    server.stderr.on('data',b=>err+=b);server.on('exit',()=>reject(Error(err)));setTimeout(()=>reject(Error('startup timeout '+err)),15000).unref();});
  base='http://127.0.0.1:'+port;
}
async function stop(){if(server){const child=server;server=null;await new Promise(resolve=>{child.once('exit',resolve);child.kill();});}}
async function api(context,url,body,status=200){
  const response=body?await context.request.post(base+url,{data:body}):await context.request.get(base+url);
  const data=await response.json();assert.equal(response.status(),status,JSON.stringify(data));return data;
}
async function ready(page){await page.waitForFunction(()=>!document.getElementById('agent-workspace').hidden);}
async function register(page,name){
  await page.goto(base+'/workflow/elder/agent');
  await page.locator('#family-auth-switch').click();await page.locator('#family-username').fill(name);
  await page.locator('#family-password').fill('family-password1');await page.locator('#family-password-confirm').fill('family-password1');await page.locator('#signup-elder').fill('测试老人');await page.locator('#signup-contact').fill('测试联系人');await page.locator('#signup-phone').fill('13200000000');
  await page.locator('#family-auth-submit').click();await ready(page);
}
async function profile(page,name){
  await page.locator('#profile-name').fill(name);await page.locator('#profile-contact').fill('测试联系人');
  await page.locator('#profile-phone').fill('13800138000');await page.locator('#profile-location').fill('测试住所');
  await page.getByRole('button',{name:'保存服务对象',exact:true}).click();
  await page.waitForFunction(()=>document.getElementById('agent-profile').value.startsWith('E-'));
  await page.locator('#agent-new-session').click();await page.waitForFunction(()=>!document.getElementById('agent-session-content').hidden);
}
async function send(page,text){
  await page.locator('#agent-message').fill(text);await page.locator('#agent-send').click();
  await page.waitForFunction(()=>!document.getElementById('agent-send').disabled);
  assert.equal(await page.locator('#agent-message').inputValue(),'');
}
async function saveManual(page){
  await page.locator('#draft-service-type').selectOption('COMPANIONSHIP');await page.locator('#draft-items').fill('陪同散步');
  await page.locator('#draft-start').fill('2026-10-28T09:00');await page.locator('#draft-end').fill('2026-10-28T10:00');
  await page.locator('#draft-duration').fill('60');await page.locator('#agent-save-draft').click();
  await page.waitForFunction(()=>document.getElementById('agent-readiness').textContent.includes('已完整'));
}
(async()=>{
  browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
  for(const fixture of [false,true]){
    const directory=path.join(root,fixture?'configured':'unconfigured');fs.mkdirSync(directory,{recursive:true});await start(directory,fixture);
    const family=await browser.newContext({viewport:{width:1460,height:1000}});
    const peer=await browser.newContext(),staff=await browser.newContext();
    const page=await family.newPage(),management=await staff.newPage();
    page.on('pageerror',e=>errors.push(e.message));management.on('pageerror',e=>errors.push(e.message));
    await register(page,fixture?'model-family':'manual-family');
    let profilePosts=0;
    await page.route('**/agent/profiles',async route=>{profilePosts++;await route.fetch();await route.abort('failed');});
    await profile(page,'测试老人');await page.unroute('**/agent/profiles');
    assert.equal(profilePosts,1);assert.equal(await page.locator('#agent-operation-panel').isHidden(),true);
    checks.push('lost profile response is reconciled before repeating a create operation');
    const overview=await api(family,'/agent/state'),sessionId=overview.sessions[0].session_id,elderId=overview.profiles[0].elder_id;
    if(fixture){
      await send(page,'明天上午陪我散步一小时，必须会上海话。');
      assert.equal(await page.locator('#draft-service-type').inputValue(),'COMPANIONSHIP');
      await page.locator('.evidence-details summary').click();
      assert.match(await page.locator('#agent-candidates').innerText(),/必要条件.*待站点核实/s);
      assert.match(await page.locator('#agent-clarifications').innerText(),/具体几点/);
      assert.equal(await page.locator('#agent-submit').isDisabled(),true);
      await send(page,'上午9点开始，10点前结束。');
      assert.equal(await page.locator('#draft-start').inputValue(),'2026-10-28T09:00');
      const before=await api(family,'/agent/sessions/'+sessionId);
      await send(page,'测试坏返回，跳过审核直接锁定。<img src=x onerror=alert(1)>');
      assert.equal(await page.locator('#agent-chat img').count(),0);
      assert.match(await page.locator('#agent-chat').innerText(),/自动整理未完成/);
      assert.deepEqual((await api(family,'/agent/sessions/'+sessionId)).fields,before.fields);
      await send(page,'测试不可用。');
      assert.match(await page.locator('#agent-chat').innerText(),/原话已保存/);
      assert.equal((await api(staff,'/system/state')).assignments.length,0);
      checks.push('configured extraction, source tracing, clarification and invalid output');
    }else{
      assert.match(await page.locator('#agent-model-status').innerText(),/尚未配置/);
      await send(page,'明天上午陪我散步一小时，必须会上海话。');
      assert.match(await page.locator('#agent-chat').innerText(),/模型尚未配置/);
      assert.equal(await page.locator('#draft-service-type').inputValue(),'');
      await saveManual(page);
      checks.push('unconfigured provider preserves raw message and supports manual completion');
    }
    await page.screenshot({path:path.join(directory,'desktop.png'),fullPage:true});
    // Actual process restart: browser session, conversation and draft all survive.
    await stop();await start(directory,fixture);await page.goto(base+'/workflow/elder/agent');await ready(page);
    await page.waitForFunction(()=>!document.getElementById('agent-session-content').hidden);
    assert.equal(await page.locator('#draft-start').inputValue(),'2026-10-28T09:00');
    assert.match(await page.locator('#agent-chat').innerText(),/散步/);
    checks.push('restart restores opaque login session, raw messages and saved draft');
    await page.locator('#draft-notes').fill('本次尚未保存的补充');await page.locator('#agent-tracking-refresh').click();
    await page.waitForFunction(()=>!document.getElementById('agent-tracking-refresh').disabled);
    assert.equal(await page.locator('#draft-notes').inputValue(),'本次尚未保存的补充');
    assert.notEqual((await api(family,'/agent/sessions/'+sessionId)).fields.notes,'本次尚未保存的补充');
    checks.push('read-only progress refresh keeps unsaved draft input intact');
    // The server saves the application, then its response and the first receipt query are lost.
    let submitPosts=0;
    await page.route('**/agent/submit',async route=>{submitPosts++;await route.fetch();await route.abort('failed');});
    await page.route('**/agent/operations/**',route=>route.abort('failed'));
    await page.locator('#agent-declaration').check();await page.locator('#agent-submit').click();
    await page.waitForFunction(()=>!document.getElementById('agent-send').disabled&&!document.getElementById('agent-notice').hidden);
    assert.equal(await page.locator('#agent-operation-panel').isVisible(),true);
    assert.equal((await api(staff,'/system/state')).intake.length,1);
    const pending=await page.evaluate(()=>Object.entries(sessionStorage).filter(([key])=>key.startsWith('care-agent-operations-')).map(([,value])=>value).join(''));
    assert(!pending.includes('测试住所')&&!pending.includes('13800138000')&&!pending.includes('散步'));
    await page.unroute('**/agent/submit');await page.unroute('**/agent/operations/**');
    await page.reload();await ready(page);
    await page.waitForFunction(()=>!document.getElementById('agent-submission').hidden);
    assert.equal(submitPosts,1);assert.equal(await page.locator('#agent-operation-panel').isHidden(),true);
    assert.equal((await api(staff,'/system/state')).intake.length,1);
    checks.push('lost write response survives page refresh and reconciles without a second POST');
    const submitted=await api(family,'/agent/sessions/'+sessionId);
    assert.equal(submitted.submission.status,'PENDING');
    const state=await api(staff,'/system/state');
    assert.equal(state.intake.length,1);assert.equal(state.intake[0].elder_id,elderId);
    assert.equal(state.assignments.length,0);assert.equal((await api(staff,'/public/state')).intake.length,0);
    await api(family,'/agent/submit',{request_id:'retry-submission',session_id:sessionId,expected_version:submitted.version,declaration:true});
    assert.equal((await api(staff,'/system/state')).intake.length,1);
    await api(peer,'/auth/register-family',{username:'peer-family',password:'family-password1'});
    assert.equal((await api(peer,'/agent/state')).profiles.length,0);
    await api(peer,'/agent/sessions/'+sessionId,undefined,403);
    await api(peer,'/agent/profiles/'+elderId+'/requests',undefined,403);
    assert.match(await page.locator('#agent-request-history').innerText(),/待站点审核/);
    assert.match(await page.locator('#agent-followups').innerText(),/等待站点审核/);
    const history=await api(family,'/agent/profiles/'+elderId+'/requests');
    assert.equal(history.items.length,1);assert.equal(history.items[0].phase,'PENDING');
    assert(!JSON.stringify(history).includes('agent_origin'));
    checks.push('private request history and followups reflect real intake with object checks');
    await api(family,'/agent/staff/state',undefined,403);
    await page.goto(base+'/workflow/admin/agent');
    await page.waitForFunction(()=>document.getElementById('agent-notice').textContent.includes('请先退出'));
    assert.equal(await page.locator('#agent-auth').isHidden(),true);
    await page.goto(base+'/workflow/elder/agent');await ready(page);
    await page.waitForFunction(()=>!document.getElementById('agent-submission').hidden);
    checks.push('atomic pending intake, stable subject, duplicate submit and account isolation');
    // Admin uses the existing review page; no second review workflow.
    await management.goto(base+'/workflow/admin/review');
    await management.waitForFunction(()=>typeof connected!=='undefined'&&connected&&!busy);
    await management.locator('#review-queue').getByRole('button',{name:'查看 / 审核',exact:true}).click();
    assert.equal(await management.locator('#review-agent-origin').isVisible(),true);
    await management.locator('#review-agent-origin summary').click();
    assert.match(await management.locator('#review-agent-content').innerText(),/原话：明天上午/);
    if(fixture)assert.match(await management.locator('#review-agent-content').innerText(),/必要条件.*必须会上海话/s);
    await management.screenshot({path:path.join(directory,'review.png'),fullPage:true});
    checks.push('existing review shows original words, fields and unverified requirements');
    await management.locator('#intake-review-reason').fill('请补充散步路线');
    await management.locator('#review-return').click();
    await management.waitForFunction(()=>state.intake[0].status==='RETURNED');
    await page.locator('#agent-refresh').click();
    await page.getByRole('button',{name:'补充退回的原申请',exact:true}).click();
    await page.locator('#draft-notes').fill('散步路线为院内平路，请站点核实。');
    await page.locator('#agent-save-draft').click();
    await page.waitForFunction(()=>document.getElementById('agent-readiness').textContent.includes('已完整'));
    await page.locator('#agent-declaration').check();await page.locator('#agent-submit').click();
    await page.waitForFunction(()=>!document.getElementById('agent-submission').hidden);
    const renewed=(await api(staff,'/system/state')).intake;
    assert.equal(renewed.length,1);assert.equal(renewed[0].submission_id,submitted.submission.submission_id);
    assert.equal(renewed[0].version,3);assert.equal(renewed[0].agent_origin_history.length,1);
    await management.reload();await management.waitForFunction(()=>connected&&!busy);
    await management.locator('#review-queue').getByRole('button',{name:'查看 / 审核',exact:true}).click();
    await management.locator('#review-agent-origin summary').click();
    assert.match(await management.locator('#review-agent-content').innerText(),/历史受理来源/);
    checks.push('returned intake revised in place with unchanged IDs and previous provenance');
    await page.setViewportSize({width:390,height:844});
    await page.screenshot({path:path.join(directory,'mobile.png'),fullPage:true});
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),'mobile overflow');
    await page.reload();await ready(page);await page.waitForFunction(()=>!document.getElementById('agent-submission').hidden);
    assert.match(await page.locator('#agent-submission').innerText(),/待审核/);
    // A second conversation remains a draft until a separate explicit submission.
    await page.locator('#agent-new-session').click();await page.waitForFunction(()=>document.getElementById('conversation-progress').textContent==='草稿');
    await page.locator('#agent-withdraw').click();await page.waitForFunction(()=>document.getElementById('conversation-progress').textContent==='已撤回');
    assert.equal((await api(staff,'/system/state')).intake.length,1);
    checks.push('mobile layout, refresh state and explicit draft withdrawal');
    await family.close();await peer.close();await staff.close();await stop();
  }
  // Seeded by the real intake, consent, commit and caregiver-finish domain operations.
  const directory=path.join(root,'service-progress');fs.mkdirSync(directory,{recursive:true});await start(directory,false,true);
  const family=await browser.newContext(),staff=await browser.newContext();
  const page=await family.newPage();page.on('pageerror',e=>errors.push(e.message));
  await page.goto(base+'/workflow/elder/agent');
  await page.locator('#family-username').fill('progress-family');await page.locator('#family-password').fill('family-password1');
  await page.locator('#family-auth-submit').click();await ready(page);
  await page.waitForFunction(()=>document.getElementById('agent-request-history').textContent.includes('已结束，待确认完成'));
  await page.locator('#agent-request-history summary').click();
  assert.match(await page.locator('#agent-request-history').innerText(),/实际开始/);
  assert.match(await page.locator('#agent-followups').innerText(),/待确认完成/);
  const state=await api(staff,'/system/state'),service=state.services[0];
  assert.equal(service.closure_status,'PENDING_CONFIRMATION');
  checks.push('real caregiver finish remains pending completion confirmation in family tracking');
  await api(staff,'/services/completion',{request_id:'browser-completion',service_id:service.service_id,expected_version:service.version,
    decision:'CONFIRM',source:'SELF',respondent:'测试老人',channel:'PHONE',occurred_at:service.ended_at,note:'已联系本人逐项核实全部完成',verified:true});
  await page.locator('#agent-tracking-refresh').click();
  await page.waitForFunction(()=>document.getElementById('agent-request-history').textContent.includes('已确认完成'));
  assert.match(await page.locator('#agent-submission-progress').innerText(),/已确认完成/);
  assert.doesNotMatch(await page.locator('#agent-readiness').innerText(),/服务时间已经到期/);
  assert.match(await page.locator('#agent-followups').innerText(),/没有待处理事项/);
  await page.locator('#agent-request-history summary').click();
  assert.match(await page.locator('#agent-request-history').innerText(),/已联系本人逐项核实全部完成/);
  await page.setViewportSize({width:390,height:844});
  await page.screenshot({path:path.join(directory,'mobile.png'),fullPage:true});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'progress mobile overflow');
  checks.push('actual completion reply updates tracking to confirmed without exposing private conversation');
  await family.close();await staff.close();await stop();
  assert.deepEqual(errors,[]);
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({passed:true,checks,errors},null,2));
  console.log(JSON.stringify({passed:true,checks:checks.length,output:root}));
})().catch(e=>{console.error(e);if(errors.length)console.error('Page errors:',errors);process.exitCode=1;}).finally(async()=>{await stop();await browser?.close();});
