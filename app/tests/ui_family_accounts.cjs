// Exercise login, signup, form ownership, assistant reuse and logout in the browser.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {spawn,execFileSync}=require('node:child_process');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const root=path.resolve('artifacts','family-accounts-'+Date.now());fs.mkdirSync(root,{recursive:true});
fs.writeFileSync(path.join(root,'clock.txt'),'2026-10-27T08:00:00+08:00');
let browser,server;
(async()=>{
 server=spawn(path.resolve('../.venv-cpsat/Scripts/python.exe'),['-B','-m','tests.ui_fixture_server',root],{windowsHide:true,stdio:['ignore','pipe','pipe']});
 const port=await new Promise((resolve,reject)=>{let out='',err='';server.stdout.on('data',b=>{out+=b;if(/^\d+\s*$/.test(out))resolve(Number(out.trim()));});server.stderr.on('data',b=>err+=b);server.on('exit',()=>reject(Error(err)));setTimeout(()=>reject(Error('startup timeout '+err)),15000).unref();});
 browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
 const context=await browser.newContext({baseURL:`http://127.0.0.1:${port}`}),page=await context.newPage(),errors=[];
 page.on('pageerror',e=>errors.push(e.message));
 const ready=()=>page.waitForFunction(()=>connected&&!busy);
 async function auth(name,register=false){
  await page.goto('/workflow/elder/login');
  if(register)await page.locator('#auth-switch').click();
  await page.locator('#username').fill(name);await page.locator('#password').fill('abc1234');
  if(register){await page.locator('#password-confirm').fill('abc1234');
   await page.locator('#signup-elder').fill(name==='familyone'?'家庭一老人':'家庭二老人');
   await page.locator('#signup-contact').fill('登记联系人');await page.locator('#signup-phone').fill('13200000000');
   await page.locator('#signup-location').fill('登记地址');
  }
  await page.locator('#auth-submit').click();await page.waitForURL('**/workflow/elder');await ready();
 }
 await page.goto('/workflow');await ready();await page.locator('.portal-elder').click();
 await page.waitForURL('**/workflow/elder/login');assert.match(await page.locator('#auth-title').innerText(),/老人及家属/);
 await auth('familyone',true);
 assert.equal(await page.locator('#request-elder').inputValue(),'家庭一老人');
 assert.equal(await page.locator('#request-contact').inputValue(),'登记联系人');
 assert.equal(await page.locator('#request-phone').inputValue(),'13200000000');
 await page.locator('#request-items').fill('保留本次服务草稿');
 await page.locator('#family-profile-panel summary').click();
 await page.locator('#basic-contact').fill('修改后的联系人');
 await page.locator('#family-profile-form button').click();await ready();
 assert.equal(await page.locator('#request-contact').inputValue(),'修改后的联系人');
 assert.equal(await page.locator('#request-items').inputValue(),'保留本次服务草稿');
 for(const [id,value] of Object.entries({'request-elder':'家庭一老人','request-contact':'家庭一联系人','request-phone':'13800138000',
 'request-location':'测试住所','request-items':'整理房间','request-start':'2026-10-28T09:00','request-end':'2026-10-28T10:00'}))await page.locator('#'+id).fill(value);
 await page.locator('#request-declaration').check();
 const submitted=page.waitForResponse(r=>r.url().endsWith('/family/tasks'));
 await page.locator('#request-form button[type=submit]').click();assert.equal((await submitted).status(),200);
 await page.waitForURL('**/workflow/elder/records');await ready();
 assert.match(await page.locator('#request-submissions').innerText(),/家庭一老人/);
 await page.reload();await ready();assert.equal(await page.locator('#request-submissions tbody tr').count(),1);
 await page.locator('#request-submissions button').click();assert.match(await page.locator('#request-detail-content').innerText(),/整理房间/);
 await page.locator('#account-logout').click();await page.waitForURL('**/workflow/elder/login');
 await auth('familytwo',true);await page.goto('/workflow/elder/records');await ready();
 assert.equal(await page.locator('#request-submissions tbody tr').count(),0);
 await page.locator('#account-logout').click();await page.waitForURL('**/workflow/elder/login');
 await auth('familyone');await page.goto('/workflow/elder/records');await ready();assert.equal(await page.locator('#request-submissions tbody tr').count(),1);
 await page.goto('/workflow/elder/agent');await page.locator('#agent-logout').waitFor({state:'visible'});
 assert.equal(await page.locator('#family-auth-form').isVisible(),false);
 await page.waitForFunction(()=>document.getElementById('profile-name').value==='家庭一老人');
 assert.equal(await page.locator('#profile-contact').inputValue(),'修改后的联系人');
 await page.goto('/workflow/elder/records');await ready();await page.setViewportSize({width:390,height:844});
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
 await page.locator('#account-logout').click();await page.waitForURL('**/workflow/elder/login');
 await page.goBack();await page.waitForURL('**/workflow/elder/login');
 await auth('familyone');
 assert.equal(await page.locator('#request-contact').inputValue(),'修改后的联系人');
 await page.locator('#request-form .intake-reset').click();
 assert.equal(await page.locator('#request-phone').inputValue(),'13200000000');
 await page.reload();await ready();assert.equal(await page.locator('#request-elder').inputValue(),'家庭一老人');
 assert.deepEqual(errors,[]);
 console.log('PASS: signup, login, own submissions, refresh, second account isolation, assistant account reuse, logout/back, mobile. Artifacts: '+root);
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{
 if(browser)await browser.close();
 if(server){try{execFileSync('taskkill',['/PID',String(server.pid),'/T','/F'],{windowsHide:true,stdio:'ignore'});}catch{server.kill();}}
});
