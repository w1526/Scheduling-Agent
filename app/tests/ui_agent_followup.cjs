// Conversation -> follow-up -> short answer -> automatic draft -> explicit submission.
// Uses a task-owned database and fixture model, never the original site database.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {spawn}=require('node:child_process');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const root=path.resolve('artifacts','agent-followup-browser-'+Date.now());
fs.mkdirSync(root,{recursive:true});
const temp=path.join(root,'tmp');fs.mkdirSync(temp);process.env.TEMP=temp;process.env.TMP=temp;
let server,browser;
(async()=>{
  server=spawn(path.resolve('../.venv-cpsat/Scripts/python.exe'),['-B','-u','-m','tests.ui_agent_server',root,'--fixture-model'],
    {windowsHide:true,env:{...process.env,PYTHONDONTWRITEBYTECODE:'1'},stdio:['ignore','pipe','pipe']});
  const port=await new Promise((resolve,reject)=>{
    let out='',err='';const timer=setTimeout(()=>reject(Error('startup timeout '+err)),15000);
    server.stdout.on('data',b=>{out+=b;if(/^\d+\s*$/.test(out)){clearTimeout(timer);resolve(Number(out.trim()));}});
    server.stderr.on('data',b=>err+=b);server.on('exit',()=>{clearTimeout(timer);reject(Error(err));});
  });
  const base='http://127.0.0.1:'+port;
  browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
  const context=await browser.newContext({viewport:{width:1366,height:900}}),page=await context.newPage(),errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  async function api(route,data){const r=await context.request.post(base+route,{data});assert(r.ok(),await r.text());return r.json();}
  await api('/auth/register-family',{username:'followup-family',password:'Family1234',basic_profile:{elder_name:'测试老人',
    contact_name:'测试家属',phone:'13800138000',submitted_by:'FAMILY',relationship:'子女',location:'测试服务地址'}});
  await api('/agent/profiles',{request_id:'test-profile',name:'测试老人',contact_name:'测试家属',phone:'13800138000',
    submitted_by:'FAMILY',relationship:'子女',location:'测试服务地址'});
  await page.goto(base+'/workflow/elder/agent');
  await page.locator('#agent-new-session').click();
  await page.waitForFunction(()=>document.body.dataset.agentView==='conversation');
  await page.locator('#agent-message').fill('明天上午陪我散步一小时，必须会上海话。');
  await page.locator('#agent-send').click();
  await page.waitForFunction(()=>!document.getElementById('agent-send').disabled);
  assert.match(await page.locator('#agent-chat').innerText(),/明天具体几点开始、几点前结束？/);
  assert.equal(await page.locator('#draft-start').inputValue(),'');
  // Older saved replies used to hide the question in a generic instruction.
  await page.route('**/agent/sessions/*',async route=>{
    const response=await route.fetch(),state=await response.json();
    state.messages.at(-1).text='已保存原话及候选条件，还有需要澄清的内容，请在草稿中核对或继续补充。';
    await route.fulfill({response,json:state});
  });
  await page.reload();
  await page.waitForFunction(()=>document.getElementById('agent-chat').textContent.includes('当前待补充'));
  assert.match(await page.locator('#agent-chat .chat-message').last().innerText(),/明天具体几点开始、几点前结束？/);
  await page.unroute('**/agent/sessions/*');
  assert.equal(await page.locator('#agent-answer-form').count(),0);
  await page.locator('[data-agent-page=draft]').click();
  await page.locator('[data-draft-page=time]').click();
  assert(await page.locator('#agent-continue-conversation').isVisible());
  assert.equal(await page.locator('#agent-clarifications').count(),0);
  await page.locator('#agent-continue-conversation').click();
  await page.waitForFunction(()=>document.body.dataset.agentView==='conversation');
  await page.setViewportSize({width:390,height:844});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  await page.locator('#agent-message').fill('上午9点开始，10点前结束。');
  await page.locator('#agent-send').click();
  await page.waitForFunction(()=>!document.getElementById('agent-send').disabled);
  assert.equal(await page.evaluate(()=>document.body.dataset.agentView),'conversation');
  assert.equal(await page.locator('#draft-start').inputValue(),'2026-10-28T09:00');
  assert.equal(await page.locator('#draft-end').inputValue(),'2026-10-28T10:00');
  assert.equal(await page.locator('#draft-duration').inputValue(),'60');
  assert.match(await page.locator('#agent-readiness').innerText(),/已完整/);
  assert.equal(await page.locator('#agent-message').inputValue(),'');
  await page.reload();
  await page.waitForFunction(()=>document.getElementById('draft-start').value==='2026-10-28T09:00');
  await page.locator('[data-agent-page=conversation]').click();
  assert.match(await page.locator('#agent-chat').innerText(),/上午9点开始，10点前结束/);
  await page.locator('#agent-review-link').click();
  assert(await page.locator('#agent-submit-panel').isVisible());
  assert.match(await page.locator('.agent-draft-summary').innerText(),/2026-10-28T09:00/);
  assert(await page.locator('#agent-submit').isDisabled());
  await page.locator('#agent-declaration').check();await page.locator('#agent-submit').click();
  await page.waitForFunction(()=>!document.getElementById('agent-submission').hidden);
  assert.match(await page.locator('#agent-submission').innerText(),/待审核/);
  // Withdrawal directs the user to the next action; a fresh request works repeatedly.
  const withdrawn=[];
  for(let cycle=0;cycle<2;cycle++){
    await page.locator('[data-agent-page=profiles]').click();
    await page.locator('#agent-new-session').click();
    await page.waitForFunction(()=>document.body.dataset.agentView==='conversation'&&!document.getElementById('agent-send').disabled);
    assert.equal(await page.locator('#agent-chat .user').count(),0);
    assert.equal(await page.locator('#agent-message').inputValue(),'');
    assert(await page.locator('#agent-withdraw').isVisible());
    await page.locator('#agent-message').fill('明天上午陪我散步一小时。');
    await page.locator('#agent-send').click();
    await page.waitForFunction(()=>!document.getElementById('agent-send').disabled);
    const id=await page.locator('#agent-session-content').getAttribute('data-session-id');
    withdrawn.push(id);
    await page.locator('#agent-message').fill('这段输入还没有发送');
    await page.locator('#agent-withdraw').click();
    await page.waitForFunction(()=>document.body.dataset.agentView==='profiles'&&!document.getElementById('agent-new-session').disabled);
    assert(await page.locator('#agent-new-session').isVisible());
    assert.match(await page.locator('#agent-notice').innerText(),/点击“新建需求对话”/);
    assert.equal(await page.locator('#agent-message').inputValue(),'');
    const state=await context.request.get(base+'/agent/sessions/'+id);
    const saved=await state.json();
    assert.equal(saved.status,'WITHDRAWN');
    assert(saved.messages.some(m=>m.text==='明天上午陪我散步一小时。'));
    assert(!saved.messages.some(m=>m.text==='这段输入还没有发送'));
    await page.reload();
    await page.waitForFunction(()=>document.body.dataset.agentView==='profiles'&&!document.getElementById('agent-new-session').disabled);
    assert(await page.locator('#agent-new-session').isVisible());
  }
  assert.notEqual(withdrawn[0],withdrawn[1]);
  // Explicitly opening a withdrawn history item still shows its read-only messages.
  await page.locator('[data-agent-page=sessions]').click();
  await page.locator('#agent-session-list button').filter({hasText:'已撤回'}).first().click();
  await page.waitForFunction(()=>document.body.dataset.agentView==='conversation');
  assert.equal(await page.locator('#conversation-progress').innerText(),'已撤回');
  assert(await page.locator('#agent-message').isDisabled());
  await page.locator('[data-agent-page=profiles]').click();
  await page.locator('#agent-new-session').click();
  await page.waitForFunction(()=>document.body.dataset.agentView==='conversation'&&!document.getElementById('agent-send').disabled);
  assert.equal(await page.locator('#agent-message').inputValue(),'');
  assert.equal(await page.locator('#agent-chat .user').count(),0);
  await page.reload();
  await page.waitForFunction(()=>!document.getElementById('agent-send').disabled);
  assert.equal(await page.locator('#agent-chat .user').count(),0);
  assert(await page.locator('#agent-withdraw').isVisible());
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify({passed:true,checks:['actual question visible in chat','clarification answered inside conversation only',
    'automatic time and duration fill','mobile layout','reload persistence','explicit submission required',
    'withdrawal redirects to profiles with clear instructions','unsent text cleared and history retained',
    'new requests can be withdrawn repeatedly','fresh conversation survives reload'],scratch:root}));
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{
  await browser?.close();if(server){const child=server;await new Promise(resolve=>{child.once('exit',resolve);child.kill();});}
});
