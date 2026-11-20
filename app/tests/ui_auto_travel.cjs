// Automatic preparation uses fake map services; no address or tile request leaves the fixture.
const assert=require('node:assert/strict');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const {spawn,execFileSync}=require('node:child_process');
const fs=require('node:fs'),path=require('node:path');
const {goToPage}=require('./ui_navigation.cjs');
const root=path.resolve('artifacts','auto_travel_20261030','browser-'+Date.now());
fs.mkdirSync(root,{recursive:true});fs.writeFileSync(path.join(root,'clock.txt'),'2026-10-30T08:00:00+08:00');
let browser,server;const errors=[],external=[];
(async()=>{
  server=spawn(process.env.CARE_TEST_PYTHON||require('node:path').resolve(__dirname,'../../.venv-cpsat/Scripts/python.exe'),['-m','tests.ui_maps_server',root,'--auto'],{cwd:process.cwd(),windowsHide:true,stdio:['ignore','pipe','pipe']});
  const port=await new Promise((resolve,reject)=>{
    let output='';server.stdout.on('data',b=>{output+=b;if(/^\d+\s*$/.test(output))resolve(Number(output.trim()));});
    server.stderr.on('data',b=>errors.push(String(b)));server.on('exit',code=>reject(Error('fixture exit '+code)));
    setTimeout(()=>reject(Error('startup timeout')),15000).unref();
  });
  const base='http://127.0.0.1:'+port;
  browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
  const page=await browser.newPage({viewport:{width:1440,height:1050},reducedMotion:'reduce'});
  page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(!r.url().startsWith(base))external.push(r.url());});
  // The administrator workspace now requires an authenticated account.
  assert.ok((await page.request.post(base+'/auth/bootstrap',{data:{username:'travel-admin',password:'travel-test-password1'}})).ok());
  await page.goto(base+'/workflow/admin/schedule');await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===0);
  const snapshot=await(await page.request.get(base+'/system/example')).json();snapshot.tasks=snapshot.tasks.slice(0,1);snapshot.travel={};
  assert.ok((await page.request.post(base+'/system/snapshot',{data:{request_id:'seed',expected_revision:0,snapshot}})).ok());
  await page.locator('#global-refresh').click();await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===1);
  async function clickPost(selector,endpoint){
    const wait=page.waitForResponse(r=>r.url().endsWith(endpoint)&&r.request().method()==='POST');
    await page.locator(selector).click();const response=await wait,data=await response.json();
    assert.ok(response.ok(),JSON.stringify(data));await page.waitForFunction(()=>!document.getElementById('status').textContent.startsWith('正在')&&document.getElementById('status').textContent!=='处理中…');return data;
  }
  let wait=page.waitForResponse(r=>r.url().endsWith('/schedule/solve'));
  await page.locator('#solve').click();assert.ok(await page.locator('#auto-travel-progress').isVisible(),'Missing preparation progress');
  let result=await(await wait).json();await page.waitForFunction(()=>document.getElementById('status').textContent.includes('操作完成'));
  assert.equal(result.assignments.length,1);assert.equal(result.travel_preparation.calculated,2);
  assert.ok((await page.locator('#schedule-travel-summary').innerText()).includes('已自动计算 2 条通勤'));
  assert.ok(await page.locator('#map-correction-tools').isHidden());
  let state=await(await page.request.get(base+'/system/state')).json();const revision=state.revision;
  assert.equal(state.snapshot.travel.BASE.HOME_1,3);assert.equal(state.snapshot.travel.HOME_1.BASE,6);
  assert.equal(state.snapshot.travel_evidence.length,2);
  result=await clickPost('#solve','/schedule/solve');assert.equal(result.travel_preparation.calculated,0);assert.equal(result.travel_preparation.reused,2);
  state=await(await page.request.get(base+'/system/state')).json();assert.equal(state.revision,revision);assert.equal(state.snapshot.travel_evidence.length,2);
  await goToPage(page,'review','travel');
  assert.equal(await page.locator('#map-correction-tools').getAttribute('open'),null);
  assert.ok(await page.locator('#travel-from').isHidden());
  assert.ok((await page.locator('#intake-travel-table').innerText()).includes('系统自动 · 骑行'));
  await page.evaluate(()=>scrollTo(0,0));await page.screenshot({path:path.join(root,'automatic-travel-desktop.png'),fullPage:true,animations:'disabled'});
  await page.setViewportSize({width:390,height:844});
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'Travel page overflows mobile');
  await page.evaluate(()=>scrollTo(0,0));await page.screenshot({path:path.join(root,'automatic-travel-mobile.png'),fullPage:true,animations:'disabled'});
  await goToPage(page,'schedule');
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'Schedule overflows mobile');
  // A precise automatic match is unavailable for this synthetic source address.
  const uncertain=JSON.parse(JSON.stringify(state.snapshot));uncertain.travel={};uncertain.travel_evidence=[];uncertain.map_locations={};uncertain.map_location_evidence={};
  for(const worker of Object.values(uncertain.workers))for(const window of worker.availability){window.start_location='模糊地址';window.end_location='模糊地址';}
  assert.ok((await page.request.post(base+'/system/snapshot',{data:{request_id:'uncertain',expected_revision:state.revision,snapshot:uncertain}})).ok());
  await page.locator('#global-refresh').click();await page.waitForFunction(rev=>document.getElementById('site').textContent.includes('版本 '+rev),state.revision+1);
  result=await clickPost('#solve','/schedule/solve');assert.equal(result.assignments.length,0);assert.equal(result.travel_preparation.status,'NEEDS_ATTENTION');
  await page.locator('#schedule-travel-summary').getByRole('link',{name:'校正地址 →'}).click();
  assert.ok(await page.locator('#map-correction-tools').getAttribute('open')!==null);
  const which=(await page.locator('#travel-to').inputValue())==='模糊地址'?'to':'from';
  await page.locator('#map-search-'+which).fill('测试护理站');await clickPost('#map-search-'+which+'-button','/maps/search');await page.locator('#map-'+which+'-results button').click();
  await clickPost('#map-'+which+'-save-point','/maps/location');
  await goToPage(page,'schedule');result=await clickPost('#solve','/schedule/solve');
  assert.equal(result.assignments.length,1);assert.equal(result.travel_preparation.status,'COMPLETE');
  await page.reload();await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===1);
  state=await(await page.request.get(base+'/system/state')).json();assert.equal(state.snapshot.map_locations['模糊地址'].lon,121.4);
  // Job failures remain explicit and do not masquerade as a successful calculation.
  const job=await(await page.request.post(base+'/maps/prepare',{data:{request_id:'stale',expected_revision:state.revision-1}})).json();
  let jobState;
  for(let index=0;index<30;index++){jobState=await(await page.request.get(base+'/maps/jobs/'+job.job_id)).json();if(jobState.status!=='RUNNING')break;await new Promise(resolve=>setTimeout(resolve,50));}
  assert.equal(jobState.status,'FAILED');assert.ok(jobState.error.detail.includes('站点资料已更新'));
  assert.deepEqual(errors,[]);assert.deepEqual(external,[]);
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({status:'PASSED',scenario:'one click schedule -> automatic precise geocoding and directed matrix -> cached reuse -> simple desktop/mobile view -> ambiguous address exception -> save position once -> automatic schedule -> restart persistence -> failed-job feedback',offlineFixtures:true,pageErrors:errors},null,2));
  console.log('Automatic travel browser PASS: '+root);
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();
  if(server){try{execFileSync('taskkill',['/PID',String(server.pid),'/T','/F'],{windowsHide:true,stdio:'ignore'});}catch{server.kill();}}
});

