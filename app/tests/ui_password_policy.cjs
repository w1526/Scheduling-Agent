// Check the same registration policy in both public signup forms and the API.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {spawn,execFileSync}=require('node:child_process');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const root=path.resolve('artifacts','password-policy-'+Date.now());fs.mkdirSync(root,{recursive:true});
fs.writeFileSync(path.join(root,'clock.txt'),'2026-10-27T08:00:00+08:00');
let browser,server;
(async()=>{
 server=spawn(path.resolve('../.venv-cpsat/Scripts/python.exe'),['-B','-m','tests.ui_fixture_server',root],{windowsHide:true,stdio:['ignore','pipe','pipe']});
 const port=await new Promise((resolve,reject)=>{let out='',err='';server.stdout.on('data',b=>{out+=b;if(/^\d+\s*$/.test(out))resolve(Number(out.trim()));});server.stderr.on('data',b=>err+=b);server.on('exit',()=>reject(Error(err)));setTimeout(()=>reject(Error('startup timeout '+err)),15000).unref();});
 browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
 const page=await browser.newPage({baseURL:`http://127.0.0.1:${port}`}),errors=[];
 page.on('pageerror',e=>errors.push(e.message));
 for(const [url,prefix,endpoint] of [['/workflow/elder/agent','family-','/auth/register-family'],['/workflow/login','','/auth/register']]){
  await page.context().clearCookies();
  await page.goto(url);await page.locator('#'+prefix+'auth-switch').click();
  await page.locator('#'+prefix+'username').fill(prefix?'familytest':'nursetest');
  const password=page.locator('#'+prefix+'password');
  assert.equal(await password.getAttribute('minlength'),'7');
  assert.equal(await page.locator('#'+prefix+'password-help').isVisible(),true);
  for(const invalid of ['abc123','abcdefg','1234567']){
   await password.fill(invalid);assert.equal(await password.evaluate(e=>e.checkValidity()),false);
   const r=await page.request.post(endpoint,{headers:{Origin:`http://127.0.0.1:${port}`},data:{username:'invaliduser',password:invalid}});
   assert.equal(r.status(),422);assert.equal((await r.json()).error,'INVALID_PASSWORD');
  }
  await page.locator('#'+prefix+'auth-switch').click();
  assert.equal(await password.getAttribute('pattern'),null);
  assert.equal(await page.locator('#'+prefix+'password-help').isVisible(),false);
  await page.locator('#'+prefix+'auth-switch').click();
  if(prefix){await page.locator('#signup-elder').fill('测试老人');await page.locator('#signup-contact').fill('测试联系人');await page.locator('#signup-phone').fill('13200000000');}
  await password.fill('abc1234');await page.locator('#'+prefix+'password-confirm').fill('abc1234');
  const response=page.waitForResponse(r=>r.url().endsWith(endpoint));
  await page.locator('#'+prefix+'auth-submit').click();assert.equal((await response).status(),200);
  if(prefix)await page.locator('#agent-logout').waitFor({state:'visible'});
  else await page.waitForURL('**/workflow/caregiver');
 }
 assert.deepEqual(errors,[]);console.log('PASS: both signup forms accept seven characters with letters and digits; invalid passwords rejected by browser and API; login has no new pattern. Artifacts: '+root);
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{
 if(browser)await browser.close();
 if(server){try{execFileSync('taskkill',['/PID',String(server.pid),'/T','/F'],{windowsHide:true,stdio:'ignore'});}catch{server.kill();}}
});
