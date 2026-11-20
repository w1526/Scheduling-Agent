// Browser acceptance for the three synthetic coordination portals.
const {chromium} = require(process.env.SCHEDULING_PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

async function submitTwice(page, label, routePattern, afterFirst) {
  const button = page.getByRole('button',{name:label,exact:true});
  let entered, release, writes = 0;
  const started = new Promise(resolve=>{entered=resolve;});
  const blocked = new Promise(resolve=>{release=resolve;});
  const intercept = async route=>{
    if(route.request().method()!=='POST')return route.continue();
    writes++;
    entered();
    await blocked;
    await route.continue();
  };
  await page.route(routePattern,intercept);
  const response = page.waitForResponse(result=>result.request().method()==='POST'&&
    result.url().endsWith(routePattern.split('*').pop()),{timeout:10000});
  try {
    await button.click();
    await Promise.race([started,response]);
    assert.equal(await button.isDisabled(),true);
    await button.evaluate(item=>item.form.requestSubmit());
    if(afterFirst)await afterFirst();
  } finally {
    release();
  }
  const saved = await response;
  assert.equal(saved.ok(),true,await saved.text());
  return async ()=>{
    assert.equal(writes,1,`Multiple writes from ${label}`);
    await page.unroute(routePattern,intercept);
  };
}

async function main() {
  const app = path.resolve(__dirname,'..');
  const artifacts = path.join(app,'artifacts');
  fs.mkdirSync(artifacts,{recursive:true});
  const root = fs.mkdtempSync(path.join(artifacts,'ui_coordination_'));
  process.env.TMP = root;
  process.env.TEMP = root;
  const python = process.env.CARE_TEST_PYTHON || path.join(app,'..','.venv-coordination','Scripts','python.exe');
  const server = spawn(python,['-B','-m','tests.ui_coordination_server',root],
    {cwd:app,windowsHide:true,stdio:['ignore','pipe','pipe']});
  let browser;
  try {
    const port = await new Promise((resolve,reject)=>{
      let out='',err='';
      server.stdout.on('data',buffer=>{
        out+=buffer;
        if(/^\d+\s*$/.test(out))resolve(Number(out.trim()));
      });
      server.stderr.on('data',buffer=>{err+=buffer;});
      server.on('exit',()=>reject(Error(err)));
      setTimeout(()=>reject(Error('Synthetic fixture startup timed out '+err)),15000).unref();
    });
    const base = 'http://127.0.0.1:'+port;
    browser = await chromium.launch({channel:'msedge',headless:true});
    const errors = [];
    const caregiver = await browser.newContext({viewport:{width:800,height:820}});
    const caregiverLogin = await caregiver.request.post(base+'/auth/login',{data:{
      username:'fixture-caregiver',password:'pass1234',
    }});
    assert.equal(caregiverLogin.ok(),true);
    const workerPage = await caregiver.newPage();
    workerPage.on('pageerror',error=>errors.push(error.message));
    await workerPage.goto(base+'/workflow/caregiver/coordination');
    await workerPage.getByRole('button',{name:/等待当事人答复/}).click();
    await workerPage.getByText('可以考虑本次服务',{exact:true}).waitFor({state:'attached'});
    const checkWorkerWrites = await submitTwice(workerPage,'保存答复','**/coordination/cases/*/answers');
    await workerPage.getByText('已答复 ·',{exact:false}).waitFor();
    await checkWorkerWrites();
    assert.equal(await workerPage.getByRole('button',{name:'提交变更重审'}).count(),0);
    const family = await browser.newContext({viewport:{width:390,height:844}});
    const login = await family.request.post(base+'/auth/login',{data:{username:'fixture-family',password:'pass1234'}});
    assert.equal(login.ok(),true);
    const page = await family.newPage();
    page.on('pageerror',error=>errors.push(error.message));
    page.on('request',request=>{if(!request.url().startsWith(base))errors.push('unexpected outbound request');});
    await page.goto(base+'/workflow/elder/coordination');
    await page.waitForFunction(async()=>{
      const response=await fetch('/coordination/cases');
      return response.ok&&(await response.json()).cases.some(item=>item.status==='WAITING_USER');
    },null,{polling:200,timeout:10000});
    await page.getByRole('button',{name:'刷新协调进度',exact:true}).click();
    await page.getByRole('button',{name:/等待当事人答复/}).click();
    for(let i=0;i<10&&!await page.getByRole('button',{name:'标记为已读'}).count();i++){
      await page.waitForTimeout(350);
      await page.getByRole('button',{name:'刷新协调进度'}).click();
    }
    await page.getByText('站内可见',{exact:false}).waitFor();
    let lostResponse = false;
    await page.route('**/coordination/cases/*/read',async route=>{
      const saved = await route.fetch();
      assert.equal(saved.ok(),true);
      lostResponse = true;
      await route.abort('connectionreset');
    },{times:1});
    await page.getByRole('button',{name:'标记为已读'}).click();
    await page.getByText('已读 ·',{exact:false}).waitFor();
    assert.equal(lostResponse,true);
    assert.equal(await page.getByText('已答复 ·',{exact:false}).count(),0);
    await page.getByRole('button',{name:'保存答复'}).click();
    await page.getByText('已答复 ·',{exact:false}).waitFor();
    for(let i=0;i<10&&!await page.getByRole('button',{name:'提交变更重审'}).count();i++){
      await page.waitForTimeout(350);
      await page.getByRole('button',{name:'刷新协调进度'}).click();
    }
    await page.getByRole('button',{name:'刷新协调进度'}).and(page.locator(':enabled')).waitFor();
    await page.getByRole('checkbox',{name:'我已核对差异并明确提交站点重审'}).check();
    const checkFamilyWrites = await submitTwice(page,'提交变更重审','**/request-changes/*/submit',async()=>{
      const rerendered = page.getByRole('checkbox',{name:'我已核对差异并明确提交站点重审'});
      await page.getByRole('button',{name:'刷新协调进度'}).click();
      await page.getByRole('button',{name:'刷新协调进度'}).and(page.locator(':enabled')).waitFor();
      assert.equal(await rerendered.isChecked(),false);
      await rerendered.check();
      await page.getByRole('button',{name:'提交变更重审',exact:true}).click();
    });
    await page.getByRole('heading',{name:'需求变更 · 待重审'}).waitFor();
    await checkFamilyWrites();
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
    const staff = await browser.newPage({viewport:{width:1280,height:800}});
    staff.on('pageerror',error=>errors.push(error.message));
    await staff.goto(base+'/workflow/admin/coordination');
    await staff.getByRole('button',{name:/等待提交或站点审核/}).click();
    await staff.getByText(/^个案编号 · coord-[0-9a-f]{32}$/).waitFor();
    await staff.getByLabel('审核依据').fill('合成验收重新核实可服务时段');
    assert.equal(await staff.getByLabel('审核决定').inputValue(),'');
    await staff.getByLabel('审核决定').selectOption('APPROVE');
    await staff.getByLabel('核实有效期（北京时间）').fill('2026-10-30T18:00');
    const checkStaffWrites = await submitTwice(staff,'保存审核决定','**/request-changes/*/review');
    const approvedChange=staff.locator('#coord-changes');
    await approvedChange.getByRole('heading',{name:'需求变更 · 审核通过'}).waitFor();
    assert.equal(await approvedChange.getByRole('link',{name:'前往排班管理'}).getAttribute('href'),'/workflow/admin/schedule#proposals');
    await checkStaffWrites();
    const state = await (await staff.request.get(base+'/system/state')).json();
    assert.equal(state.assignments.length,0);
    await staff.getByLabel('个案状态').selectOption('CLOSED');
    await staff.getByRole('button',{name:'筛选',exact:true}).click();
    await staff.getByText('没有符合筛选条件的个案。').waitFor();
    await staff.getByRole('button',{name:'清除筛选'}).click();
    const refreshProgress=staff.getByRole('button',{name:'刷新协调进度'});
    await refreshProgress.click();
    await staff.waitForFunction(()=>!document.getElementById('coord-refresh').disabled);
    await staff.locator('#coord-open-change').click();
    await staff.waitForFunction(()=>!document.getElementById('coord-open-change').disabled);
    const editor=staff.locator('#coord-changes');
    await editor.getByLabel('变更依据或当事人原话').fill('本人提出更换服务地点');
    await editor.getByRole('checkbox',{name:'修改服务地点'}).check();
    await editor.getByLabel('服务地点',{exact:true}).fill('测试新住所');
    let lostDraftResponse=false;
    await staff.route('**/request-changes',async route=>{
      assert.equal(route.request().method(),'POST');
      const saved=await staff.request.post(route.request().url(),{data:route.request().postDataJSON()});
      assert.equal(saved.ok(),true,await saved.text());
      lostDraftResponse=true;
      await route.abort('connectionreset');
    },{times:1});
    const saveDraft=editor.getByRole('button',{name:'保存变更草稿'});
    const missing=await saveDraft.evaluate(button=>[...button.form.querySelectorAll(':invalid')]
      .map(control=>control.closest('label')?.textContent).filter(Boolean));
    assert.deepEqual(missing,[]);
    await saveDraft.click();
    await editor.getByText('服务地点 · 原 测试住所 → 新 测试新住所').waitFor();
    assert.equal(lostDraftResponse,true);
    const target = state.intake.find(item=>item.kind==='TASK'&&item.status==='APPROVED');
    const direct = await family.newPage();
    direct.on('pageerror',error=>errors.push(error.message));
    await direct.goto(base+'/workflow/elder/coordination?'+new URLSearchParams({submission_id:target.submission_id}));
    const familyChanges=direct.locator('#coord-changes');
    await familyChanges.getByRole('checkbox',{name:'我已核对差异并明确提交站点重审'}).check();
    await familyChanges.getByRole('button',{name:'提交变更重审'}).click();
    await familyChanges.getByRole('heading',{name:'需求变更 · 待重审'}).waitFor();
    assert.equal((await family.request.get(base+'/request-changes?view=pending')).status(),403);
    await staff.goto(base+'/workflow/admin/review#applications');
    await staff.getByRole('link',{name:'查看待重审的需求变更',exact:true}).click();
    const reviewQueue=staff.locator('#coord-change-review-queue');
    await reviewQueue.getByRole('button',{name:'查看变更 · '+target.entity_id,exact:true}).click();
    await editor.getByLabel('审核依据').fill('重新核实服务地点');
    await editor.getByLabel('审核决定').selectOption('APPROVE');
    await editor.getByLabel('核实有效期（北京时间）').fill('2026-10-30T18:00');
    await editor.getByRole('checkbox',{name:'已重新核实新服务项目和执行条件'}).check();
    await editor.getByRole('button',{name:'保存审核决定'}).click();
    const latestChange=editor.locator('section').filter({hasText:'服务地点 · 原 测试住所 → 新 测试新住所'});
    await latestChange.getByRole('heading',{name:'需求变更 · 审核通过'}).waitFor();
    assert.equal(await latestChange.getByRole('link',{name:'前往排班管理'}).getAttribute('href'),'/workflow/admin/schedule#proposals');
    await reviewQueue.getByText('暂无待重审的需求变更。',{exact:true}).waitFor();
    const revised = await (await staff.request.get(base+'/system/state')).json();
    assert.equal(revised.snapshot.tasks[0].fit_input.task.location,'测试新住所');
    const recoverAfterDisconnect = async (endpoint, button) => {
      let requestId;
      await staff.route(url=>url.pathname===endpoint&&!url.search,async route=>{
        assert.equal(route.request().method(),'POST');
        requestId=route.request().postDataJSON().request_id;
        const saved=await route.fetch();
        assert.equal(saved.ok(),true,await saved.text());
        await route.abort('connectionreset');
      },{times:1});
      const receipt=staff.waitForResponse(response=>{
        const url=new URL(response.url());
        return response.request().method()==='GET'&&url.pathname===endpoint&&
          requestId&&url.searchParams.get('request_id')===requestId;
      },{timeout:10000});
      await button.click();
      const result=await (await receipt).json();
      assert.equal(result.recorded,true);
      return result;
    };
    const releasePolicy = async (version, reason) => {
      await staff.getByLabel('发布或回退至').selectOption(version);
      await staff.getByLabel('评估证据编号').fill('EDGE-FIXTURE-RELEASE');
      await staff.getByLabel('操作原因').fill(reason);
      await staff.getByRole('checkbox',{name:'我已核对评估证据'}).check();
      await recoverAfterDisconnect('/coordination/policy-releases',staff.getByRole('button',{name:'保存策略切换'}));
      await staff.getByText('新个案使用 '+version,{exact:true}).waitFor();
    };
    await releasePolicy('coordination-policy-2','验证候选策略');
    await releasePolicy('coordination-policy-1','回退到稳定策略');
    const history = await (await staff.request.get(base+'/coordination/policy-releases')).json();
    assert.deepEqual(history.history.map(release=>release.status),['ACTIVE','SUPERSEDED']);
    await staff.getByRole('button',{name:'刷新协调进度'}).click();
    await staff.getByLabel('协调目标').fill('验证建案断线回执');
    const created=await recoverAfterDisconnect('/coordination/cases',staff.getByRole('button',{name:'保存并开始协调'}));
    await staff.getByText('个案编号 · '+created.case_id,{exact:true}).waitFor();
    const cases=await (await staff.request.get(base+'/coordination/cases')).json();
    assert.equal(cases.cases.filter(item=>item.case_id===created.case_id).length,1);
    await recoverAfterDisconnect('/coordination/settings',staff.getByRole('button',{name:'暂停自动协调',exact:true}));
    await staff.getByRole('button',{name:'启用自动协调',exact:true}).waitFor();
    await staff.getByLabel('协调目标').fill('验证人工待办结束');
    const manualSaved=staff.waitForResponse(response=>response.request().method()==='POST'&&
      response.url()===base+'/coordination/cases');
    await staff.getByRole('button',{name:'保存到人工待办',exact:true}).click();
    const manual=await (await manualSaved).json();
    assert.equal(manual.status,'HANDED_OFF');
    await staff.getByRole('heading',{name:'人工交接',exact:true}).waitFor();
    const detail=staff.locator('#coord-detail');
    await detail.getByRole('heading',{name:'下一步怎么做',exact:true}).waitFor();
    await staff.waitForFunction(()=>document.activeElement.id==='coord-detail-title');
    assert.equal(new URL(staff.url()).searchParams.get('case_id'),manual.case_id);
    assert.equal(await staff.locator('#coord-detail-title').evaluate(item=>{
      const bounds=item.getBoundingClientRect();return bounds.top>=0&&bounds.bottom<=innerHeight;
    }),true);
    await staff.reload();
    await detail.getByText('个案编号 · '+manual.case_id,{exact:true}).waitFor();
    await detail.getByRole('heading',{name:'下一步怎么做',exact:true}).waitFor();
    await detail.getByRole('button',{name:'办理需求变更',exact:true}).click();
    await staff.waitForFunction(()=>document.activeElement.id==='coord-changes-title');
    await editor.getByRole('heading',{name:'新建需求变更草稿',exact:true}).waitFor();
    await staff.getByLabel('协调目标').fill('已有个案的目标不能静默覆盖');
    const reused=await recoverAfterDisconnect('/coordination/cases',staff.getByRole('button',{name:'保存到人工待办',exact:true}));
    assert.equal(reused.case_id,manual.case_id);
    await staff.locator('#coord-case-notice').getByText(
      '该需求已有未结束的协调，已打开原个案。刚填写的目标未覆盖原记录，请核对后继续处理。',{exact:true}).waitFor();
    await staff.waitForFunction(()=>document.activeElement.id==='coord-detail-title');
    assert.equal((await (await staff.request.get(base+'/coordination/cases')).json()).cases.length,cases.cases.length);
    await staff.getByRole('button',{name:'查看人工待办',exact:true}).click();
    await staff.getByLabel('个案状态').locator('option:checked').filter({hasText:'由站点人工跟进'}).waitFor({state:'attached'});
    const pending=await (await staff.request.get(base+'/coordination/cases?status=HANDED_OFF')).json();
    assert.ok(pending.cases.some(item=>item.case_id===manual.case_id));
    await staff.getByLabel('操作依据').fill('已核对实际处理结果');
    await recoverAfterDisconnect('/coordination/cases/'+manual.case_id+'/close',
      staff.getByRole('button',{name:'结束协调个案',exact:true}));
    await staff.getByText('结束依据 · 已核对实际处理结果',{exact:true}).waitFor();
    assert.equal(await staff.getByRole('button',{name:'结束协调个案',exact:true}).count(),0);
    const afterClose=await (await staff.request.get(base+'/coordination/cases?status=HANDED_OFF')).json();
    assert.ok(afterClose.cases.every(item=>item.case_id!==manual.case_id));
    const narrowPortals = [];
    for(const [role,portal] of [['family',page],['caregiver',workerPage],['staff',staff]]){
      await portal.setViewportSize({width:390,height:844});
      assert.equal(await portal.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true,
        `horizontal overflow in ${role} coordination portal`);
      await portal.getByRole('button',{name:'刷新协调进度',exact:true}).waitFor();
      narrowPortals.push(role);
    }
    assert.deepEqual(errors,[]);
    fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({passed:true,browser:'Edge',width:390,
      narrowPortals,caseFilters:true,visibleCaseNumber:true,manualChangeReview:true,duplicateSubmission:true,lostResponseRecovery:true,
      policyReleaseAndRollback:true,workbenchWriteRecovery:true,staffChangeReviewQueue:true,manualCaseClose:true,
      manualNextStep:true,savedCaseFocused:true,caseReloadRecovery:true,existingCaseNotice:true,changeEditorFocused:true},null,2));
    console.log(path.join(root,'result.json'));
  } catch(error) {
    if(browser) {
      const last=browser.contexts().flatMap(context=>context.pages()).at(-1);
      if(last) {
        fs.writeFileSync(path.join(root,'failure.json'),JSON.stringify({error:error.message,url:last.url(),
          page:await last.locator('body').innerText(),focus:await last.evaluate(()=>document.activeElement.id)},null,2));
        await last.screenshot({path:path.join(root,'failure.png'),fullPage:true});
      }
    }
    console.error('Browser diagnostics: '+root);
    throw error;
  } finally {
    if(browser)await browser.close();
    server.kill();
  }
}

main().catch(error=>{console.error(error);process.exitCode=1;});
