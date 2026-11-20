// Role-specific navigation, separate record pages, drafts and responsive layouts.
const assert=require('node:assert/strict');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const {spawn,execFileSync}=require('node:child_process');
const fs=require('node:fs'),path=require('node:path');
const {goToPage,paths}=require('./ui_navigation.cjs');
const root=path.resolve('artifacts','role_pages_20261030','browser-'+Date.now());
fs.mkdirSync(root,{recursive:true});fs.writeFileSync(path.join(root,'clock.txt'),'2026-10-30T08:00:00+08:00');
let browser,server;const errors=[];
(async()=>{
  server=spawn(process.env.CARE_TEST_PYTHON||require('node:path').resolve(__dirname,'../../.venv-cpsat/Scripts/python.exe'),['-m','tests.ui_fixture_server',root],{cwd:process.cwd(),windowsHide:true,stdio:['ignore','pipe','pipe']});
  const port=await new Promise((resolve,reject)=>{
    let output='';server.stdout.on('data',b=>{output+=b;if(/^\d+\s*$/.test(output))resolve(Number(output.trim()));});
    server.stderr.on('data',b=>errors.push(String(b)));server.on('exit',code=>reject(Error('fixture exit '+code)));
    setTimeout(()=>reject(Error('startup timeout')),15000).unref();
  });
  const base=`http://127.0.0.1:${port}`;
  browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
  const page=await browser.newPage({viewport:{width:1440,height:1050},reducedMotion:'reduce'});
  page.on('pageerror',e=>errors.push(e.message));
  page.on('request',r=>{if(!r.url().startsWith(base))errors.push('External request '+r.url());});
  await page.goto(base+'/workflow');await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===0);
  assert.equal(await page.locator('.portal-card').count(),3);
  assert.equal(await page.locator('.sidebar').isVisible(),false);
  assert.equal(await page.locator('.view:visible').getAttribute('data-view'),'home');
  await goToPage(page,'requests');
  assert.equal(await page.locator('body').getAttribute('data-portal'),'elder');
  assert.deepEqual(await page.locator('.sidebar nav .nav-item:visible').evaluateAll(as=>as.map(a=>a.dataset.page)),['requests','request-records']);
  assert.equal(await page.locator('#request-submissions').isVisible(),false);
  await page.locator('#request-elder').fill('切页保留的需求草稿');
  await goToPage(page,'request-records');assert.equal(await page.locator('#request-form').isVisible(),false);
  await page.goBack();assert.equal(await page.locator('#request-elder').inputValue(),'切页保留的需求草稿');
  await goToPage(page,'workers');
  assert.equal(await page.locator('body').getAttribute('data-portal'),'caregiver');
  assert.deepEqual(await page.locator('.sidebar nav .nav-item:visible').evaluateAll(as=>as.map(a=>a.dataset.page)),['workers','worker-records']);
  assert.equal(await page.locator('#worker-records-panel').isVisible(),false);
  await page.locator('#worker-name').fill('切页保留的人员草稿');
  await goToPage(page,'worker-records');assert.equal(await page.locator('#worker-form').isVisible(),false);
  await goToPage(page,'requests');assert.equal(await page.locator('#request-elder').inputValue(),'切页保留的需求草稿');
  await goToPage(page,'workers');assert.equal(await page.locator('#worker-name').inputValue(),'切页保留的人员草稿');
  await page.locator('#worker-name').fill('');
  await goToPage(page,'requests');await page.locator('#request-elder').fill('');
  await goToPage(page,'review');
  assert.equal(await page.locator('body').getAttribute('data-portal'),'admin');
  assert.equal(await page.locator('.sidebar [data-page=workers]').isVisible(),false);
  assert.equal(await page.locator('.sidebar [data-page=requests]').isVisible(),false);
  await goToPage(page,'tasks');await goToPage(page,'schedule');await page.goBack();
  assert.equal(await page.locator('.view:visible').getAttribute('data-view'),'tasks');
  await page.goForward();assert.equal(await page.locator('.view:visible').getAttribute('data-view'),'schedule');
  const views=['home','requests','request-records','workers','worker-records','overview','review'];
  for(const [device,viewport] of [['desktop',{width:1440,height:1050}],['mobile',{width:390,height:844}]]){
    await page.setViewportSize(viewport);
    for(const name of views){
      await goToPage(page,name);
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'Page overflow: '+device+' '+name);
      await page.screenshot({path:path.join(root,name+'-'+device+'.png'),fullPage:true,animations:'disabled'});
    }
  }
  for(const [name,url] of Object.entries(paths)){
    await page.goto(base+url);await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===0);
    assert.equal(await page.locator('.view:visible').getAttribute('data-view'),name,'Direct route '+url);
    await page.reload();await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===0);
    assert.equal(await page.locator('.view:visible').getAttribute('data-view'),name,'Reload '+url);
  }
  for(const name of ['workers','requests','review','overview','tasks','schedule','confirmations','services','feedback','settings']){
    await page.goto(base+'/workflow/'+name);assert.equal(new URL(page.url()).pathname,paths[name],'Legacy route '+name);
  }
  for(const url of ['/workflow/notifications','/workflow/admin/notifications']){
    await page.goto(base+url);await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===0);
    assert.equal(new URL(page.url()).pathname,paths.overview,'Retired notification route '+url);
    assert.equal(await page.locator('.view:visible').getAttribute('data-view'),'overview');
  }
  assert.equal(await page.locator('[data-page=notifications], [data-view=notifications], #receipt-dialog, .notification-link').count(),0);
  for(const url of ['/workflow/elder/review','/workflow/caregiver/review','/workflow/admin/workers','/static/server.py'])assert.equal((await page.request.get(base+url)).status(),404);
  assert.deepEqual(errors,[]);
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({status:'PASSED',scenario:'separate role menus -> independent forms/records -> drafts -> browser history -> desktop/mobile -> direct routes/reloads -> legacy links',routes:Object.values(paths),pageErrors:errors},null,2));
  console.log('Role pages browser PASS: '+root);
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();
  if(server){try{execFileSync('taskkill',['/PID',String(server.pid),'/T','/F'],{windowsHide:true,stdio:'ignore'});}catch{server.kill();}}
});
