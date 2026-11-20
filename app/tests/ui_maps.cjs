// Offline browser acceptance; no real household/worker data or live tile downloads.
const assert=require('node:assert/strict');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const {spawn,execFileSync}=require('node:child_process');
const fs=require('node:fs'),path=require('node:path');
const {goToPage}=require('./ui_navigation.cjs');
const root=path.resolve('artifacts','maps_20261030','browser-'+Date.now());
fs.mkdirSync(root,{recursive:true});fs.writeFileSync(path.join(root,'clock.txt'),'2026-10-30T08:00:00+08:00');
let browser,server;const errors=[];
(async()=>{
  server=spawn(process.env.CARE_TEST_PYTHON||require('node:path').resolve(__dirname,'../../.venv-cpsat/Scripts/python.exe'),['-m','tests.ui_maps_server',root],{cwd:process.cwd(),windowsHide:true,stdio:['ignore','pipe','pipe']});
  const port=await new Promise((resolve,reject)=>{
    let output='';server.stdout.on('data',b=>{output+=b;if(/^\d+\s*$/.test(output))resolve(Number(output.trim()));});
    server.stderr.on('data',b=>errors.push(String(b)));server.on('exit',code=>reject(Error('fixture exit '+code)));
    setTimeout(()=>reject(Error('startup timeout')),15000).unref();
  });
  const base='http://127.0.0.1:'+port;
  browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
  const page=await browser.newPage({viewport:{width:1440,height:1100},reducedMotion:'reduce'});
  page.on('pageerror',e=>errors.push(e.message));
  let tiles=0,searches=0;
  const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=','base64');
  await page.route('https://tile.openstreetmap.org/**',route=>{tiles++;return route.fulfill({contentType:'image/png',body:png});});
  page.on('request',r=>{if(r.url().endsWith('/maps/search'))searches++;if(!r.url().startsWith(base)&&!r.url().startsWith('https://tile.openstreetmap.org/'))errors.push('Unexpected external request '+r.url());});
  await page.goto(base+'/workflow/admin/schedule');await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===0);
  assert.equal(tiles,0,'Map tiles loaded without a person opening the map');
  const snapshot=await(await page.request.get(base+'/system/example')).json();snapshot.tasks=snapshot.tasks.slice(0,1);snapshot.travel={};
  const imported=await page.request.post(base+'/system/snapshot',{data:{request_id:'fixture-import',expected_revision:0,snapshot}});assert.ok(imported.ok());
  async function clickPost(selector,endpoint){
    const wait=page.waitForResponse(r=>r.url().endsWith(endpoint)&&r.request().method()==='POST');
    await page.locator(selector).click();const response=await wait,data=await response.json();
    assert.ok(response.ok(),JSON.stringify(data));await page.waitForFunction(()=>document.getElementById('status').textContent!=='处理中…');return data;
  }
  await page.locator('#global-refresh').click();await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===1);
  const missing=await clickPost('#solve','/schedule/solve');assert.equal(missing.assignments.length,0);
  const reasons=await page.locator('#position-unassigned p').allTextContents();assert.equal(new Set(reasons).size,reasons.length,'Repeated identical position reason');
  await page.locator('#position-unassigned').getByRole('link',{name:'查询并补充通勤 →'}).click();
  assert.equal(await page.locator('#travel-from').inputValue(),'BASE');assert.equal(await page.locator('#travel-to').inputValue(),'HOME_1');
  assert.ok(await page.locator('#review-travel-panel').isVisible());
  await page.locator('#map-search-from').fill('测试护理站');assert.equal(searches,0,'Search must be an explicit click');
  await clickPost('#map-search-from-button','/maps/search');
  assert.equal(await page.locator('#map-from-lon').inputValue(),'','A search result was selected automatically');
  await page.locator('#map-from-results button').click();
  await page.locator('#map-search-to').fill('测试住所');await clickPost('#map-search-to-button','/maps/search');await page.locator('#map-to-results button').click();
  const preview=await clickPost('#map-calculate','/maps/route');assert.deepEqual(preview.routes.map(r=>r.minutes),[3,6]);
  const before=await(await page.request.get(base+'/system/state')).json();assert.deepEqual(before.snapshot.travel,{});
  assert.ok(await page.locator('#map-save').isDisabled());
  await page.locator('#map-toggle').click();assert.ok(await page.locator('.leaflet-container').isVisible());
  await page.locator('input[name=map-pick][value=to]').check();await page.locator('#travel-map').click({position:{x:240,y:160}});
  assert.ok(await page.locator('#map-estimate').isHidden(),'Moving a point did not invalidate the estimate');
  await clickPost('#map-search-to-button','/maps/search');await page.locator('#map-to-results button').click();
  await page.locator('#map-mode').selectOption('walking');await clickPost('#map-calculate','/maps/route');
  assert.ok((await page.locator('#map-estimate-details').innerText()).includes('步行'));
  await page.locator('#map-mode').selectOption('cycling');assert.ok(await page.locator('#map-estimate').isHidden());
  await clickPost('#map-calculate','/maps/route');await page.locator('#map-verified').check();
  await page.evaluate(()=>window.scrollTo({top:0,behavior:'instant'}));await page.screenshot({path:path.join(root,'route-preview-desktop.png'),fullPage:true,animations:'disabled'});
  await page.setViewportSize({width:390,height:844});await page.locator('#map-toggle').click();
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'Mobile overflow');
  await page.evaluate(()=>window.scrollTo({top:0,behavior:'instant'}));await page.screenshot({path:path.join(root,'route-preview-mobile.png'),fullPage:true,animations:'disabled'});
  await clickPost('#map-save','/maps/apply');
  assert.ok((await page.locator('#intake-travel-table').innerText()).includes('地图校正 · 骑行'));
  assert.ok((await page.locator('#intake-travel-table').innerText()).includes('6 分钟'));
  await goToPage(page,'schedule');const plan=await clickPost('#solve','/schedule/solve');assert.equal(plan.assignments.length,1);
  await page.reload();await page.waitForFunction(()=>connected&&!busy&&candidateTasks().length===1);
  await goToPage(page,'review','travel');
  await page.locator('#map-correction-tools>summary').click();
  await page.locator('#travel-from').fill('BASE');await page.locator('#travel-to').fill('HOME_1');
  assert.equal(await page.locator('#map-from-lon').inputValue(),'121.4','Saved origin point not restored');
  const travelBefore=(await(await page.request.get(base+'/system/state')).json()).snapshot.travel;
  await page.locator('#map-search-from').fill('服务不可用');
  const failure=page.waitForResponse(r=>r.url().endsWith('/maps/search'));await page.locator('#map-search-from-button').click();assert.equal((await failure).status(),503);
  await page.waitForFunction(()=>document.getElementById('status').textContent.includes('测试地图服务不可用'));
  assert.deepEqual((await(await page.request.get(base+'/system/state')).json()).snapshot.travel,travelBefore);
  await page.locator('#map-search-from').fill('无结果');await clickPost('#map-search-from-button','/maps/search');
  assert.ok((await page.locator('#map-from-results').innerText()).includes('没有找到精确地点'));
  await page.locator('.manual-travel>summary').click();await page.locator('#travel-minutes').fill('15');await page.locator('#travel-ref').fill('TEST-MANUAL');await page.locator('#travel-both').check();await page.locator('#travel-verified').check();
  await clickPost('#travel-form button[type=submit]','/intake/travel');
  const manual=(await(await page.request.get(base+'/system/state')).json()).snapshot.travel;assert.equal(manual.BASE.HOME_1,15);assert.equal(manual.HOME_1.BASE,15);
  assert.ok((await page.locator('#intake-travel-table').innerText()).includes('人工核实'));
  assert.deepEqual(errors,[]);
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({status:'PASSED',scenario:'missing-route link -> explicit geocoding -> pick points -> asymmetric roundtrip -> map click invalidates -> mode change invalidates -> save -> schedule -> reload -> failure preserves data -> manual override',offlineFixtures:true,pageErrors:errors},null,2));
  console.log('Map browser PASS: '+root);
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();
  if(server){try{execFileSync('taskkill',['/PID',String(server.pid),'/T','/F'],{windowsHide:true,stdio:'ignore'});}catch{server.kill();}}
});

