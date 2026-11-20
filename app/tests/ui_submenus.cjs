// Independent workspaces use the same expandable sidebar and durable section URLs.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const {spawn}=require('node:child_process');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const root=path.resolve('artifacts','submenus-'+Date.now());fs.mkdirSync(root,{recursive:true});
fs.writeFileSync(path.join(root,'clock.txt'),'2026-10-23T10:00:00+08:00');
const expected={review:['applications','admission','travel'],tasks:['candidates','resources','import'],schedule:['proposals','assignments'],services:['completion','overdue','history'],feedback:['feedback','fulfillment','publish'],archive:['records','closing'],settings:['workspace','accounts','instructions','results']};
let browser,server;const errors=[],checks=[];
(async()=>{
 server=spawn(path.resolve('../.venv-cpsat/Scripts/python.exe'),['-B','-m','tests.ui_fixture_server',root],{windowsHide:true,stdio:['ignore','pipe','pipe']});
 const port=await new Promise((resolve,reject)=>{let out='',err='';server.stdout.on('data',b=>{out+=b;if(/^\d+\s*$/.test(out))resolve(Number(out.trim()));});server.stderr.on('data',b=>err+=b);server.on('exit',()=>reject(Error(err)));setTimeout(()=>reject(Error('server startup timeout '+err)),15000).unref();});
 browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
 const context=await browser.newContext({baseURL:`http://127.0.0.1:${port}`,viewport:{width:1440,height:1000}}),page=await context.newPage();
 page.on('pageerror',e=>errors.push(e.message));
 async function ready(){await page.waitForFunction(()=>connected&&!busy);}
 async function openMenu(){if(await page.locator('#menu-toggle').isVisible()&&!await page.locator('#sidebar').evaluate(e=>e.classList.contains('open')))await page.locator('#menu-toggle').click();}
 async function select(workspace,section){
  await openMenu();const toggle=page.locator(`[data-section-toggle="${workspace}"]`);if(await toggle.getAttribute('aria-expanded')!=='true')await toggle.click();
  await page.locator(`.nav-subitem[data-page="${workspace}"][data-section="${section}"]`).click();
 }
 async function verify(workspace,section){
  assert.equal(new URL(page.url()).hash,'#'+section);
  assert.equal(await page.locator('.view:visible').count(),1);
  const visible=await page.locator(`.view[data-view="${workspace}"] [data-subview]:visible`).evaluateAll(items=>items.map(e=>e.dataset.subview));
  assert.ok(visible.length>0,workspace+' '+section+' has content');
  assert.ok(visible.every(value=>value.split(' ').includes(section)),workspace+' mixes sections');
  assert.equal(await page.locator(`.sidebar .nav-subitem[data-page="${workspace}"][data-section="${section}"]`).getAttribute('aria-current'),'page');
  assert.equal(await page.locator('.sidebar a[aria-current="page"]').count(),1);
  assert.match(await page.title(),new RegExp(await page.locator('#page-title').textContent()));
 }
 for(const [workspace,sections] of Object.entries(expected)){
  await page.goto('/workflow/admin/'+workspace);await ready();
  for(const section of sections){await select(workspace,section);await verify(workspace,section);checks.push(workspace+'/'+section);}
 }
 // Back/forward, refresh and copied URLs select the same workspace section.
 await page.goto('/workflow/admin/services#history');await ready();await select('services','overdue');await select('services','completion');
 await page.goBack();await verify('services','overdue');await page.goForward();await verify('services','completion');
 await page.reload();await ready();await verify('services','completion');
 const copied=await page.locator('.nav-subitem[data-page="services"][data-section="history"]').getAttribute('href');
 const tab=await context.newPage();await tab.goto(copied);await tab.waitForFunction(()=>connected&&!busy);assert.equal(await tab.locator('#page-title').textContent(),'服务记录概况');await tab.close();
 // Moving between sections preserves unfinished input and never submits a form.
 let writes=0;page.on('request',r=>{if(r.method()==='POST')writes++;});
 await page.locator('#completion-note').fill('切换栏目时保留的核实说明');
 await select('services','history');await select('services','completion');assert.equal(await page.locator('#completion-note').inputValue(),'切换栏目时保留的核实说明');assert.equal(writes,0);
 await page.goto('/workflow/admin/feedback#feedback');await ready();await page.locator('#evidence-ref').fill('保留共用证据编号');await select('feedback','fulfillment');assert.equal(await page.locator('#evidence-ref').inputValue(),'保留共用证据编号');await select('feedback','publish');assert.equal(await page.locator('#evidence-ref').isVisible(),false);
 // The old review-tab entry points used by route correction open the same sidebar sections.
 await page.evaluate(()=>{navigate('review');selectReviewTab('travel');});await verify('review','travel');
 await page.locator('#map-correction-tools summary').first().click();assert.equal(await page.locator('#travel-from').isVisible(),true);
 await page.evaluate(()=>renderIntake());await verify('review','travel');
 await page.goto('/workflow/admin/services#invalid-section');await ready();await verify('services','completion');
 await page.goto('/workflow/services#history');await ready();await verify('services','history');assert.equal(new URL(page.url()).pathname,'/workflow/admin/services');
 await page.locator('.skip-link').focus();await page.keyboard.press('Enter');assert.equal(await page.locator('#main').evaluate(e=>document.activeElement===e),true);assert.equal(new URL(page.url()).hash,'#history');
 // Keyboard controls expand the submenu and preserve native link navigation.
 const toggle=page.locator('[data-section-toggle="services"]');await toggle.click();assert.equal(await toggle.getAttribute('aria-expanded'),'false');
 await toggle.focus();await page.keyboard.press('Enter');assert.equal(await toggle.getAttribute('aria-expanded'),'true');
 await page.locator('.nav-subitem[data-page="services"][data-section="overdue"]').focus();await page.keyboard.press('Enter');await verify('services','overdue');
 await page.screenshot({path:path.join(root,'admin-desktop.png'),fullPage:true});
 // Mobile drawer, close on selection, Escape, and no page-width overflow.
 await page.setViewportSize({width:390,height:844});
 for(const [workspace,sections] of Object.entries(expected)){
  await select(workspace,sections.at(-1));await verify(workspace,sections.at(-1));
  assert.equal(await page.locator('#menu-toggle').getAttribute('aria-expanded'),'false');
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
 }
 await select('services','history');await openMenu();await page.screenshot({path:path.join(root,'admin-mobile-menu.png'),fullPage:true});
 await page.keyboard.press('Escape');assert.equal(await page.locator('#menu-toggle').getAttribute('aria-expanded'),'false');
 // Caregiver sections are separate; its menu does not expose administrative workspaces.
 const registration=await context.request.post('/auth/register',{data:{username:'submenu-nurse',password:'nurse-password1'}});assert.equal(registration.status(),200);
 await page.goto('/workflow/caregiver#assignments');await ready();
 for(const section of ['assignments','confirmations','record']){await select('my-schedule',section);await verify('my-schedule',section);}
 await openMenu();assert.equal(await page.locator('[data-nav-group="services"]').isVisible(),false);await page.screenshot({path:path.join(root,'caregiver-mobile-menu.png'),fullPage:true});
 assert.deepEqual(errors,[]);fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({passed:true,checks,history:true,keyboard:true,mobile:true,caregiver:true,draftsPreserved:true,errors},null,2));console.log(root);
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{await browser?.close();server?.kill();});
