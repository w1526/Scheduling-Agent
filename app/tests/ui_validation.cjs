// Regression: invalid actions must be visible, actionable and must not write.
const assert=require('node:assert/strict');
const {chromium}=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const {spawn}=require('child_process'),fs=require('fs'),path=require('path');
const root=path.resolve('artifacts','validation_'+Date.now());fs.mkdirSync(root,{recursive:true});fs.writeFileSync(path.join(root,'clock.txt'),'2026-10-23T10:00:00+08:00');
let server,browser;
(async()=>{
  server=spawn(process.env.CARE_TEST_PYTHON||require('node:path').resolve(__dirname,'../../.venv-cpsat/Scripts/python.exe'),['-m','tests.ui_fixture_server',root],{windowsHide:true,stdio:['ignore','pipe','pipe']});
  const port=await new Promise((resolve,reject)=>{let out='',err='';server.stdout.on('data',b=>{out+=b;if(/^\d+\s*$/.test(out))resolve(Number(out.trim()));});server.stderr.on('data',b=>err+=b);server.on('exit',()=>reject(Error(err)));setTimeout(()=>reject(Error('server timeout '+err)),15000).unref();});
  browser=await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',headless:true});
  const page=await browser.newPage({viewport:{width:1280,height:800}}),errors=[];let writes=0;
  page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.method()==='POST')writes++;});
  await page.goto(`http://127.0.0.1:${port}/workflow/admin`);await page.waitForFunction(()=>connected&&!busy);
  async function click(id){await page.locator('#'+id).click();await page.waitForFunction(()=>!busy);assert.match(await page.locator('#status').innerText(),/操作完成/);}
  await page.evaluate(()=>navigate('tasks'));await click('example');await click('import');
  await page.evaluate(()=>navigate('schedule'));await page.locator('#backend').selectOption('EXACT_GRID');await click('solve');
  await page.evaluate(()=>navigate('confirmations'));
  let row=page.locator('.confirmation-row').first(),ref=row.locator('input').nth(1);
  await ref.fill('已联系本人核实本次安排。');const beforeSource=writes;await row.locator('button').click();
  assert.equal(writes,beforeSource);assert.equal(await row.locator('[data-field="confirmation-source"]').getAttribute('aria-invalid'),'true');
  await row.locator('[data-field="confirmation-source"]').selectOption('PHONE');
  for(const missing of ['', '   ']){
    await ref.fill(missing);const before=writes;await row.locator('button').click();
    assert.equal(writes,before);assert.match(await row.locator('.field-error').innerText(),/确认情况/);
    assert.equal(await ref.getAttribute('aria-invalid'),'true');assert.equal(await ref.evaluate(e=>document.activeElement===e),true);
  }
  await ref.fill('电话联系老人本人，已说明本次服务安排，本人表示接受。');await row.locator('select').first().selectOption('PROXY');
  const before=writes;await row.locator('button').click();assert.equal(writes,before);assert.match(await row.locator('.field-error').innerText(),/代理身份/);
  await row.locator('select').first().selectOption('SELF');await row.locator('select').nth(1).selectOption('ACCEPT');await row.locator('button').click();await page.waitForFunction(()=>!busy);
  assert.match(await page.locator('#status').innerText(),/操作完成/);await page.reload();await page.waitForFunction(()=>!busy);
  assert.equal(await page.locator('.confirmation-row').first().locator('input').nth(1).inputValue(),'电话联系老人本人，已说明本次服务安排，本人表示接受。');
  const saved=await page.evaluate(()=>state.confirmations.at(-1));
  assert.equal(saved.evidence_ref,saved.confirmation_id);assert.equal(saved.capture_method,'ADMIN_RECORDED');assert.equal(saved.confirmation_source,'PHONE');assert.equal(saved.external_evidence_ref,'');
  assert.match(await page.locator('.confirmation-receipt').first().innerText(),/管理员代录/);
  // Shared validation applies to every native form, including external form controls.
  for(const [formId,view] of [['request-form','requests'],['setup-form','review'],['review-form','review'],['admission-form','review'],['travel-form','review'],['completion-form','services']]){
    const before=writes;
    const result=await page.evaluate(({formId,view})=>{
      navigate(view);const form=document.getElementById(formId);
      for(let p=form;p;p=p.parentElement){p.hidden=false;if(p.tagName==='DETAILS')p.open=true;}
      const field=[...form.elements].find(e=>e.required&&e.willValidate&&e.type!=='checkbox');field.value='';form.requestSubmit();
      return {invalid:field.getAttribute('aria-invalid'),focused:document.activeElement===field};
    },{formId,view});
    assert.equal(result.invalid,'true',formId);assert.equal(result.focused,true,formId);assert.equal(writes,before,formId);
    if(formId==='request-form')assert.equal(await page.locator('#request-declaration').getAttribute('aria-invalid'),'true');
  }
  // Button actions validate shared evidence.
  await page.evaluate(()=>{navigate('feedback');document.getElementById('feedback').disabled=false;document.getElementById('evidence-ref').value='';});
  await page.locator('#feedback').click();assert.equal(await page.locator('#evidence-ref').getAttribute('aria-invalid'),'true');
  await page.evaluate(()=>{document.getElementById('evidence-version').value='0';document.getElementById('review').disabled=false;});
  await page.locator('#review').click();assert.equal(await page.locator('#evidence-version').getAttribute('aria-invalid'),'true');
  // Backend failures remain next to the initiating button even below the fold.
  await page.evaluate(()=>navigate('confirmations'));
  await page.route('**/schedule/confirm',route=>route.fulfill({status:409,contentType:'application/json',body:JSON.stringify({error:'STALE_PROPOSAL'})}));
  row=page.locator('.confirmation-row').first();await row.locator('button').click();await page.waitForFunction(()=>!busy);
  assert.match(await row.locator('.action-error').innerText(),/资料或安排已变更/);assert.equal(await row.locator('button').isEnabled(),true);
  assert.deepEqual(errors,[]);await page.screenshot({path:path.join(root,'validation.png'),fullPage:true});
  console.log('Validation regression passed: confirmations, whitespace, proxy, persistence, 6 forms, conditional fields, backend failure.');
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{await browser?.close();server?.kill();});
