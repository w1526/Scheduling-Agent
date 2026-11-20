// Browser regression: switching portals must preserve personal login without sending it to management.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {spawn,execFileSync} = require('node:child_process');
let playwright;
try {playwright=require('playwright');} catch {playwright=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');}
const root=path.resolve(__dirname,'../..');
const artifactRoot=path.join(root,'app/artifacts');
fs.mkdirSync(artifactRoot,{recursive:true});
const temporary=fs.mkdtempSync(path.join(artifactRoot,'portal-sessions-'));
const previousTemp={TEMP:process.env.TEMP,TMP:process.env.TMP};
process.env.TEMP=temporary;process.env.TMP=temporary;
const python=path.join(root,'.venv-cpsat/Scripts/python.exe');
const program=`
from fit_model.server import CareHTTPServer, handler
from fit_model.workflow import Workflow
from examples.workflow_example import site_example
import sys
w=Workflow(sys.argv[1],automatic_travel=False)
w.import_snapshot(dict(request_id='seed',expected_revision=0,snapshot=site_example()),'local-admin')
server=CareHTTPServer(('127.0.0.1',0),handler(w.runs,w))
print(server.server_port,flush=True)
server.serve_forever()
`;
const server=spawn(python,['-u','-c',program,path.join(temporary,'test.sqlite3')],{cwd:path.join(root,'app'),windowsHide:true});
let browser;
(async()=>{
  const port=await new Promise((resolve,reject)=>{
    const timer=setTimeout(()=>reject(Error('Test server startup timed out')),15000);
    server.once('error',reject);
    server.once('exit',code=>reject(Error('Test server exited: '+code)));
    server.stderr.on('data',chunk=>process.stderr.write(chunk));
    server.stdout.once('data',chunk=>{clearTimeout(timer);resolve(Number(String(chunk).trim()));});
  });
  const base='http://127.0.0.1:'+port;
  browser=await playwright.chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
  const context=await browser.newContext();
  const page=await context.newPage(),errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  for(const role of ['family','caregiver']){
    const credentials={username:'portal_'+role,password:'Portal1234'};
    const register=await context.request.post(base+(role==='family'?'/auth/register-family':'/auth/register'),{data:credentials});
    assert.ok(register.ok(),await register.text());
    const account=(await register.json()).account;
    const cookie=(await context.cookies()).find(c=>c.name==='care_session').value;
    // The server must still reject a personal credential on management routes.
    assert.equal((await context.request.get(base+'/system/state')).status(),role==='family'?403:200);
    const management=page.waitForResponse(r=>r.url()===base+'/system/state');
    await page.goto(base+'/workflow/admin');
    assert.equal((await management).status(),200);
    await page.waitForFunction(()=>connected);
    assert.equal(await page.locator('#status').isVisible(),false);
    assert.ok(await page.evaluate(()=>state.snapshot.tasks.length>0));
    // Exercise a management POST as well as the initial GET.
    assert.ok(await page.evaluate(()=>action(()=>api('/schedule/housekeeping',{request_id:crypto.randomUUID()}),null,'')));
    const staff=page.waitForResponse(r=>r.url()===base+'/agent/staff/state');
    await page.goto(base+'/workflow/admin/agent');
    assert.equal((await staff).status(),200);
    assert.equal((await context.cookies()).find(c=>c.name==='care_session').value,cookie);
    assert.equal((await context.request.get(base+'/auth/session')).ok(),true);
    assert.equal((await (await context.request.get(base+'/auth/session')).json()).account.id,account.id);
    const personalPath=role==='family'?'/family/state':'/caregiver/state';
    const personal=page.waitForResponse(r=>r.url()===base+personalPath);
    await page.goto(base+(role==='family'?'/workflow/elder':'/workflow/caregiver'));
    const response=await personal;
    assert.equal(response.status(),200);
    assert.equal((await response.json()).account.id,account.id);
    await page.waitForFunction(()=>connected&&!busy);
    assert.equal(await page.locator('#status').isVisible(),false);
    if(role==='family'){
      await page.goto(base+'/workflow/elder/records');
      await page.waitForFunction(()=>connected&&!busy);
      assert.equal(await page.locator('#status').isVisible(),false);
      assert.equal(await page.locator('#request-record-count').textContent(),'0 项需求');
    }
    await context.request.post(base+'/auth/logout',{data:{}});
    console.log('PASS '+role+' -> management GET/POST -> staff assistant -> personal portal');
  }
  assert.deepEqual(errors,[]);
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();
  if(server.exitCode===null){const stopped=new Promise(resolve=>server.once('exit',resolve));server.kill();await stopped;}
  Object.assign(process.env,previousTemp);
  const resolved=fs.realpathSync(temporary);
  assert.ok(resolved.startsWith(fs.realpathSync(artifactRoot)+path.sep));
  // Use native PowerShell for Windows task-owned directory cleanup.
  execFileSync('powershell.exe',['-NoProfile','-NonInteractive','-Command',
    'Remove-Item -LiteralPath $env:CARE_PORTAL_TEST_TEMP -Recurse -Force -ErrorAction Stop'],
    {windowsHide:true,env:{...process.env,CARE_PORTAL_TEST_TEMP:resolved}});
});
