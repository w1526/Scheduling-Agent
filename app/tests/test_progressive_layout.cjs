// Run against an isolated test database, never the user's original site.
// CARE_TEST_BASE_URL is required; CARE_LAYOUT_OUTPUT must be inside this project.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let playwright;
try { playwright=require('playwright'); } catch { playwright=require('C:/Users/wangca/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright'); }
const {chromium}=playwright;
const base = process.env.CARE_TEST_BASE_URL;
if (!base || base.includes(':8030')) throw Error('Specify an isolated CARE_TEST_BASE_URL');
const output = process.env.CARE_LAYOUT_OUTPUT;
if(output){
  const destination=path.resolve(output),root=path.resolve(__dirname,'../..');
  if(!destination.startsWith(root+path.sep))throw Error('Keep browser test output inside the project');
  const temporary=path.join(destination,'browser-temp');fs.mkdirSync(temporary,{recursive:true});
  process.env.TEMP=temporary;process.env.TMP=temporary;
}
const measurements = [], checks = [];
const record = name => { checks.push(name); console.log('PASS', name); };

(async () => {
  const browser = await chromium.launch({executablePath:'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe', headless:true});
  try {
    const context = await browser.newContext({viewport:{width:1366,height:768}});
    const page = await context.newPage(), errors=[];
    page.on('pageerror', error=>{errors.push(error.message);console.log('PAGEERROR',error.message);});
    page.on('dialog', dialog=>dialog.accept());
    async function go(route) {
      await page.goto(base+route);
      try{await page.waitForFunction(()=>document.body.dataset.page,{},{timeout:10000});}
      catch(error){console.log('Navigation failed',route,await page.evaluate(()=>({url:location.href,title:document.title,body:document.body.textContent.slice(0,160)})));throw error;}
      await page.waitForTimeout(120);
    }
    async function measure(name, singleScreen=true) {
      const result=await page.evaluate(()=>({url:location.pathname+location.search+location.hash,width:innerWidth,height:innerHeight,scrollWidth:document.documentElement.scrollWidth,scrollHeight:document.documentElement.scrollHeight}));
      measurements.push({name,...result});
      if(output&&singleScreen&&result.scrollHeight>result.height+1){
        await page.screenshot({path:path.join(output,'overflow.png'),fullPage:true});
        console.log('Overflow blocks',await page.locator('.page-heading,.view:not([hidden])>.card,.view:not([hidden])>div,.page-footer').evaluateAll(nodes=>nodes.filter(e=>e.checkVisibility()).map(e=>({tag:e.className,id:e.id,h:e.getBoundingClientRect().height,y:e.getBoundingClientRect().y}))));
      }
      assert.ok(result.scrollWidth<=result.width+1,name+' horizontal overflow');
      if(singleScreen)assert.ok(result.scrollHeight<=result.height+1,`${name}: ${result.scrollHeight} > ${result.height}`);
      return result;
    }
    const username='layout_family_'+Date.now(),password='Layout1234';
    let response=await context.request.post(base+'/auth/register-family',{data:{username,password,basic_profile:{elder_name:'布局验收老人',contact_name:'布局验收家属',phone:'13800138000',submitted_by:'FAMILY',relationship:'子女',location:'测试服务地址'}}});
    assert.ok(response.ok(),await response.text());
    response=await context.request.post(base+'/auth/login',{data:{username,password}});assert.ok(response.ok());
    await go('/workflow/elder');await page.waitForFunction(()=>document.getElementById('request-elder').value==='布局验收老人');
    await measure('request-contact');
    assert.equal(await page.locator('#request-form [data-form-step]:visible').count(),1);
    assert.equal(await page.locator('#family-profile-panel').isVisible(),false);
    assert.equal(await page.locator('#request-form [type=submit]').isVisible(),false);
    const intro=await page.locator('.request-intro').boundingBox(),form=await page.locator('#request-form').boundingBox();
    assert.ok(form.y>intro.y+intro.height+12,'Intro and form need a visible gap');
    if(output)await page.screenshot({path:path.join(output,'request-contact.png')});
    await page.locator('#request-phone').fill('123');
    await page.getByRole('button',{name:'下一步：服务内容',exact:true}).click();
    assert.equal(await page.locator('#request-phone').getAttribute('aria-invalid'),'true');
    assert.ok(await page.locator('[data-form-step=contact]').isVisible());
    await page.locator('#request-phone').fill('13800138000');
    await page.getByRole('button',{name:'下一步：服务内容',exact:true}).click();
    await measure('request-service');await page.locator('#request-items').fill('协助进餐\n整理房间');
    await page.getByRole('button',{name:'上一步',exact:true}).click();
    assert.equal(await page.locator('#request-phone').inputValue(),'13800138000');
    await page.goBack(); // Browser history also restores the step and its input.
    assert.ok(await page.locator('#request-form [data-form-step=service]').isVisible());
    assert.equal(await page.locator('#request-items').inputValue(),'协助进餐\n整理房间');
    record('Step validation, previous step and browser history preserve input');
    await page.getByRole('button',{name:'下一步：时间安排',exact:true}).click();
    const local=offset=>new Date(Date.now()+offset*60000-new Date().getTimezoneOffset()*60000).toISOString().slice(0,16);
    await page.locator('#request-start').fill(local(1440));await page.locator('#request-end').fill(local(1560));
    await measure('request-time');
    await page.locator('#request-duration').fill('180');
    await page.getByRole('button',{name:'下一步：核对提交',exact:true}).click();
    assert.equal(await page.locator('#request-end').getAttribute('aria-invalid'),'true');
    await page.locator('#request-duration').fill('60');
    await page.getByRole('button',{name:'下一步：核对提交',exact:true}).click();
    await measure('request-confirm');assert.match(await page.locator('#request-form [data-form-summary]').innerText(),/协助进餐/);
    await page.locator('#request-declaration').check();
    await page.locator('#request-form [type=submit]').click();
    await page.waitForURL('**/workflow/elder/records');await page.waitForFunction(()=>document.getElementById('request-submissions').textContent.includes('布局验收老人'));
    record('Request time validation, summary and actual submission');
    await page.locator('#request-submissions').getByRole('button',{name:'查看详情'}).click();
    assert.equal(await page.locator('#request-submissions').isVisible(),false);await measure('request-detail');
    await page.locator('#request-detail-close').click();assert.ok(await page.locator('#request-submissions').isVisible());
    await go('/workflow/elder#profile');await page.locator('#family-profile-panel').evaluate(e=>e.open=true);await measure('family-profile');
    const oldPhone=await page.locator('#basic-phone').inputValue();await page.locator('#basic-contact').fill('更新后的联系人');
    await page.locator('#family-profile-form [type=submit]').click();await page.waitForFunction(()=>document.getElementById('status').textContent.includes('基本资料已保存'));
    await page.getByRole('link',{name:'填写本次需求',exact:true}).click();
    assert.equal(await page.locator('#request-contact').inputValue(),'更新后的联系人');assert.equal(await page.locator('#request-phone').inputValue(),oldPhone);
    record('Independent profile page, saved defaults and detail/list switching');
    await context.request.post(base+'/auth/logout',{data:{}});
    await go('/workflow/admin');
    await page.waitForFunction(()=>connected&&!busy);
    const site=await (await context.request.get(base+'/system/state')).json();
    const start='2099-11-19T09:00:00+08:00', end='2099-11-19T10:00:00+08:00';
    const planned=id=>({task_id:id,start,end,roles:[{worker_id:'guide-worker',fit_total:1}],supervision:[]});
    const draft=(id,status,assignments,unassigned=[])=>({proposal_id:id,status,result:{
      proposal_id:id,proposal_version:1,created_at:start,expires_at:end,assignments,unassigned,validation:{checks:[]}
    }});
    const emptyDraft=draft('empty','PROPOSED',[],[{task_id:'guide-unassigned',reasons:['NO_ADMISSION_CANDIDATE']}]);
    const completed={service_id:'guide-partial',task_id:'guide-partial-task',status:'COMPLETED',
      completion:'PARTIAL',closure_status:'NEEDS_REVIEW',version:1,items:[],actual_roles:[{worker_id:'guide-worker'}]};
    const receipt={id:'guide-receipt',service_id:completed.service_id,worker_id:'guide-worker',source:'SELF',
      occurred_at:start,answer:'YES',review_state:'PENDING_REVIEW'};
    const quoteTask={task_id:'guide-fees',elder_id:'guide-elder',elder_name:'报价测试对象',items:['陪伴'],
      roles:[],time_window:{start,end},duration_minutes:60,plan_version:1,
      payment_quote:{plan_version:1,quote_version:1,status:'PENDING_CONFIRMATION'}};
    const expiredTask={...quoteTask,task_id:'guide-expired',
      time_window:{start:'2000-01-01T09:00:00+08:00',end:'2000-01-01T10:00:00+08:00'}};
    const quote={task_id:quoteTask.task_id,plan_version:1,quote_version:1,status:'PENDING_CONFIRMATION',
      payee:'测试站点',amount_fen:5000,basis:'陪伴服务一小时'};
    const pending=draft('actionable','PROPOSED',[planned('guide-task')]);
    pending.confirmation_blockers=[{reason:'MISSING',kind:'ELDER',task_id:'guide-task',person_id:''}];
    const waiting=draft('worker-reply','PROPOSED',[planned('guide-worker-reply')]);
    waiting.confirmation_blockers=[{reason:'MISSING',kind:'WORKER',task_id:'guide-worker-reply',person_id:'guide-worker'}];
    const locking=draft('auto-locking','PROPOSED',[planned('guide-locking')]);
    locking.confirmation_blockers=[];
    locking.auto_commit={status:'QUEUED'};
    await page.route('**/system/state',route=>route.fulfill({json:{...site,assignments:[],intake:[],
      snapshot:{...site.snapshot,tasks:[quoteTask,expiredTask].map(task=>({fit_input:{task,workers:[]}}))},
      quotes:[quote],quote_readiness:{[quoteTask.task_id]:'PENDING_CONFIRMATION'},
      confirmations:[],outbox:[],proposals:[pending,waiting,locking,emptyDraft],
      pending_request_change_count:0,manual_coordination_count:0,
      services:[{...completed,service_id:'guide-other',task_id:'guide-other-task',closure_status:'PENDING_CONFIRMATION',completion:'COMPLETE'},completed],
      feedback:{receipts:[receipt],evidence:[],fulfillment:[]}}}));
    await go('/workflow/admin');await page.waitForFunction(()=>connected&&!busy);
    assert.equal(await page.locator('#page-title').innerText(),'人工待办');
    assert.equal(await page.locator('.page-action').isVisible(),false);
    assert.equal(await page.locator('[data-view=overview] .stats-grid, [data-view=overview] table').count(),0);
    await page.locator('.sidebar .nav-item[data-page=tasks]').click();
    assert.equal(new URL(page.url()).hash,'#candidates');
    assert.equal(await page.locator('#task-count').innerText(),'1 项');
    assert.equal(await page.locator('#task-list tbody tr').count(),1);
    assert.match(await page.locator('#task-list').innerText(),/guide-fees/);
    await page.locator('#task-next-actions').getByRole('link',{name:'查看候选人员'}).click();
    await page.locator('.sidebar [data-page=overview]').click();
    await page.evaluate(time=>{
      state.server_time=time;
      readAt=Date.now();
      updateTimedViews();
    },start);
    await page.locator('.sidebar .nav-item[data-page=tasks]').click();
    await page.locator('#submenu-tasks [data-section=candidates]').click();
    assert.equal(new URL(page.url()).hash,'#candidates');
    assert.equal(await page.locator('#task-count').innerText(),'0 项');
    assert.equal(await page.locator('#task-next-actions').getByRole('link',{name:'查看候选人员'}).count(),0);
    await page.locator('#task-next-actions').getByRole('link',{name:'查看未安排需求的收尾入口'}).click();
    assert.equal(new URL(page.url()).hash,'#closing');
    record('Task count and list agree through the service-window boundary');

    await go('/workflow/admin');await page.waitForFunction(()=>connected&&!busy);
    assert.equal(await page.locator('#todo-count').innerText(),'6');
    assert.equal(await page.locator('#todo-list .todo-item').count(),5);
    await page.locator('#todo-list').getByRole('link',{name:/落实费用答复/}).click();
    assert.equal(await page.locator('#quote-task').inputValue(),quoteTask.task_id);
    assert.match(await page.locator('#quote-current').innerText(),/50.00.*陪伴服务一小时/);
    assert.equal(await page.locator('#quote-confirm-form').isVisible(),true);
    assert.equal(await page.locator('#quote-form').isVisible(),false);
    assert.equal(await page.locator('#quote-decision').inputValue(),'');
    await page.goBack();
    await page.locator('#todo-list').getByRole('link',{name:/代录老人侧排班答复/}).click();
    assert.equal(await page.locator('#confirm-proposal-select').inputValue(),'actionable');
    assert.equal(await page.locator('.confirmation-row:focus').count(),1);
    await page.reload();await page.waitForFunction(()=>connected&&!busy);
    assert.equal(await page.locator('#confirm-proposal-select').inputValue(),'actionable');
    await page.getByRole('button',{name:'登记实际答复',exact:true}).click();
    assert.equal(await page.locator('.confirmation-row:focus').count(),1);
    assert.equal(await page.locator('#commit').isEnabled(),false);
    await page.locator('#confirm-proposal-select').selectOption('empty');
    await page.locator('#confirmation-next a').click();
    assert.equal(await page.locator('#proposal-select').inputValue(),'empty');
    assert.match(await page.locator('#proposal-unassigned').innerText(),/没有符合这项任务要求的护工/);
    assert.equal(await page.locator('#proposal-next [data-page=confirmations]').count(),0);
    await go('/workflow/admin/services#completion');await page.waitForFunction(()=>connected&&!busy);
    await page.locator('#completion-queue tr').filter({hasText:'guide-partial-task'}).getByRole('link').click();
    assert.equal(await page.locator('#completion-service').inputValue(),completed.service_id);
    assert.equal(await page.locator('#completion-decision').inputValue(),'');
    assert.equal(await page.locator('#completion-decision option[value=RESOLVE_COMPLETE]').evaluate(option=>option.disabled),true);
    await page.getByRole('button',{name:'下一步：记录答复',exact:true}).click();
    assert.equal(await page.locator('#completion-decision').getAttribute('aria-invalid'),'true');
    await go('/workflow/admin');
    await page.locator('#todo-list').getByRole('link',{name:/核查已收到的反馈/}).click();
    assert.equal(await page.locator('#feedback-service').inputValue(),completed.service_id);
    assert.equal(await page.locator('#feedback-review-id').inputValue(),receipt.id);
    assert.equal(await page.locator('#feedback-review-decision').inputValue(),'');
    await page.setViewportSize({width:390,height:844});await measure('mobile-workflow-guidance',false);
    await go('/workflow/admin/confirmations?proposal=missing');await page.waitForFunction(()=>connected&&!busy);
    assert.equal(await page.locator('#confirm-proposal-select').inputValue(),'');
    assert.equal(await page.locator('#commit').isEnabled(),false);
    assert.match(await page.locator('#confirmation-caption').innerText(),/无法查看/);
    await page.setViewportSize({width:1366,height:768});
    await go('/workflow/admin');await page.waitForFunction(()=>connected&&!busy);
    await page.evaluate(()=>{
      state.proposals.find(p=>p.proposal_id==='auto-locking').auto_commit.status='NEEDS_ATTENTION';
      state.proposals.find(p=>p.proposal_id==='worker-reply').confirmation_blockers[0].reason='CONDITIONAL';
      renderAdminTodos();
    });
    const exceptions=page.locator('#todo-list').getByRole('link',{name:/处理确认或锁定异常/});
    assert.equal(await exceptions.count(),2);
    assert.match(await exceptions.nth(0).getAttribute('href'),/proposal=worker-reply/);
    assert.match(await exceptions.nth(1).getAttribute('href'),/proposal=auto-locking/);
    await page.evaluate(()=>{
      state.proposals.find(p=>p.proposal_id==='actionable').result.expires_at='2000-01-01T00:00:00+08:00';
      const task = {...taskOf('guide-fees'),task_id:'guide-task'};
      state.snapshot.tasks.push({fit_input:{task,workers:[]}});
      state.pending_request_change_count=1;
      state.manual_coordination_count=1;
      renderTasks();
      renderAdminTodos();
    });
    assert.equal(await page.locator('#todo-list').getByRole('link',{name:/代录老人侧排班答复/}).count(),0);
    const todoLink=name=>page.locator('#todo-list').getByRole('link',{name});
    await todoLink(/处理待安排或重排需求/).click();
    assert.match(await page.locator('#schedule-pending').innerText(),/guide-task.*原草案已过期/s);
    await page.locator('#schedule-pending').getByRole('link',{name:'查看人选是否符合要求'}).click();
    assert.equal(await page.locator('#fit-task').inputValue(),'guide-task');
    const home=()=>page.locator('.sidebar [data-page=overview]').click();
    await home();
    await todoLink(/收尾过期未安排需求/).click();
    assert.match(await page.locator('#expired-unassigned').innerText(),/guide-expired/);
    await page.locator('#expired-unassigned').getByRole('link',{name:'核实并填写收尾原因'}).click();
    assert.equal(await page.locator('#close-task').inputValue(),'guide-expired');
    assert.equal(await page.locator('#close-task-reason:focus').count(),1);
    await home();

    await page.evaluate(()=>{
      const time = offset=>new Date(now()+offset*60000).toISOString();
      const assignment=(id,start,end,status='COMMITTED')=>({assignment_id:id,task_id:id,start:time(start),
        end:time(end),status,roles:[{worker_id:'guide-worker'}],supervision:[]});
      state.assignments=[assignment('guide-arrival',-10,50),assignment('guide-overdue',-70,-10),
        assignment('guide-conflict',60,120),assignment('guide-healthy',60,120)];
      state.personnel=[{worker_id:'guide-worker',affected_assignments:[
        {assignment_id:'guide-conflict',task_id:'guide-conflict',status:'COMMITTED',availability_conflict:true}
      ]}];
      state.snapshot.workers['guide-worker']={name:'验收护工',availability:[],daily_limit_minutes:480,version:1};
      state.bound_worker_ids=[];
      const waiting=state.proposals.find(p=>p.proposal_id==='worker-reply');
      waiting.confirmation_blockers[0].reason='MISSING';
      const invalid=state.proposals.find(p=>p.proposal_id==='actionable');
      invalid.status='INVALIDATED';
      state.confirmations.push({proposal_id:'actionable',task_id:'guide-task',kind:'WORKER',decision:'DECLINE'});
      const task=taskOf('guide-task');
      const dueTask={...task,task_id:'guide-due',time_window:{start:time(-20),end:time(40)}};
      state.snapshot.tasks.push({fit_input:{task:dueTask,workers:[]}});
      state.proposals.push({proposal_id:'guide-due-draft',status:'PROPOSED',
        result:{expires_at:time(20),assignments:[{task_id:'guide-due',start:time(-5),end:time(40)}]},
        confirmation_blockers:[{task_id:'guide-due',kind:'ELDER',reason:'MISSING'}]});
      state.intake.push({submission_id:'guide-automation',entity_id:'guide-automatic-failure',kind:'TASK',status:'APPROVED',
        version:1,data:{elder_name:'验收排班异常',items:['陪伴'],service_type:'COMPANIONSHIP',
          start:task.time_window.start,end:task.time_window.end,duration_minutes:60,location:'验收地址'},reviews:[],
        automation:{status:'NEEDS_ATTENTION',failure_reason:'验收通勤异常',message:'验收通勤异常'}});
      state.snapshot.tasks.push({fit_input:{task:{...task,task_id:'guide-automatic-failure'},workers:[]}});
      state.services.push({service_id:'guide-closed',task_id:'guide-closed-task',status:'COMPLETED',
        closure_status:'CONFIRMED',completion:'COMPLETE',actual_roles:[{worker_id:'guide-worker'}]});
      state.feedback.fulfillment.push({service_id:'guide-closed',worker_id:'guide-worker',version:2,outcome:'PENDING_REVIEW',published:true});
      renderAssignments();
      renderServices();
      renderAdminTodos();
    });
    await todoLink(/核实到场超时/).click();
    assert.match(await page.locator('#unreported-services').innerText(),/guide-arrival/);
    assert.doesNotMatch(await page.locator('#unreported-services').innerText(),/guide-overdue/);
    await page.locator('#unreported-services').getByRole('link',{name:'查看这项正式安排'}).click();
    assert.match(await page.locator('#assignments').innerText(),/guide-arrival/);
    assert.equal(await page.locator('#assignments tbody tr').count(),1);
    await home();
    await todoLink(/核实超时服务/).click();
    assert.match(await page.locator('#unreported-services').innerText(),/guide-overdue/);
    assert.doesNotMatch(await page.locator('#unreported-services').innerText(),/guide-arrival/);
    await home();
    await todoLink(/复核正式安排异常/).click();
    assert.match(await page.locator('#assignments').innerText(),/guide-conflict.*可用时段未覆盖/s);
    assert.equal(await page.locator('#assignments tbody tr').count(),1);
    assert.equal(await page.locator('#assignments .assignment-check:checked').count(),0);
    await home();
    await todoLink(/为待确认的护工开通账号/).click();
    assert.equal(await page.locator('#account-worker').inputValue(),'guide-worker');
    assert.equal(await page.locator('#account-worker option').count(),2);
    await home();
    await todoLink(/核实服务是否按约完成/).click();
    await page.locator('#pending-fulfillment').getByRole('link',{name:'核实这项服务'}).click();
    assert.equal(await page.locator('#feedback-service').inputValue(),'guide-closed');
    assert.equal(await page.locator('#feedback-worker').inputValue(),'guide-worker');
    assert.equal(await page.locator('#evidence-version').inputValue(),'3');
    await home();
    await todoLink(/处理待安排或重排需求/).click();
    assert.match(await page.locator('#schedule-pending').innerText(),/guide-task.*护工已拒绝/s);
    assert.match(await page.locator('#schedule-pending').innerText(),/guide-due.*已到开始时间/s);
    assert.doesNotMatch(await page.locator('#schedule-pending').innerText(),/guide-automatic-failure/);
    await home();
    await todoLink(/处理自动排班异常/).click();
    assert.equal(new URL(page.url()).searchParams.get('submission'),'guide-automation');
    assert.match(await page.locator('#review-automation').innerText(),/验收通勤异常/);
    assert.equal(await page.locator('#review-automation').getByRole('button',{name:'重试自动排班'}).isVisible(),true);
    await home();
    const pendingApplication=site.intake.find(record=>record.status==='PENDING'&&record.data.elder_name==='布局验收老人');
    assert.ok(pendingApplication);
    await page.evaluate(record=>{state.intake.push(record);renderAdminTodos();},pendingApplication);
    await todoLink(/审核护理需求与人员资料/).click();
    assert.equal(new URL(page.url()).searchParams.get('submission'),pendingApplication.submission_id);
    assert.match(await page.locator('#review-detail-title').innerText(),/布局验收老人/);
    await home();
    assert.match(await page.locator('#todo-list').getByRole('link',{name:/重审需求变更/}).getAttribute('href'),/#coord-change-review-queue$/);
    await page.locator('#todo-list').getByRole('link',{name:/跟进人工协调个案/}).click();
    await page.waitForFunction(()=>document.getElementById('coord-filter-status')?.value==='HANDED_OFF');
    await page.unroute('**/system/state');
    record('Actionable dashboard counts, exact record links and explicit review decisions');

    // Audit the management destinations with the site's copied data.
    for(const route of ['/workflow','/workflow/admin','/workflow/admin/review#applications','/workflow/admin/review#quotes','/workflow/admin/review#automation','/workflow/admin/review#admission','/workflow/admin/review#travel','/workflow/admin/tasks#candidates','/workflow/admin/tasks#evidence','/workflow/admin/tasks#resources','/workflow/admin/tasks#import','/workflow/admin/schedule#proposals','/workflow/admin/schedule#drafts','/workflow/admin/schedule#assignments','/workflow/admin/schedule#pending','/workflow/admin/confirmations','/workflow/admin/services#completion','/workflow/admin/services#history','/workflow/admin/services#overdue','/workflow/admin/feedback#feedback','/workflow/admin/feedback#verification','/workflow/admin/feedback#fulfillment','/workflow/admin/feedback#publish','/workflow/admin/archive#records','/workflow/admin/archive#closing','/workflow/admin/settings#workspace','/workflow/admin/settings#accounts','/workflow/admin/settings#instructions','/workflow/admin/settings#results']){
      // Management queues and evidence histories grow with the records. Check
      // horizontal fit here and keep the single-screen checks for form steps.
      await go(route);await measure(route,false);
    }
    // Pagination must expose every record and retain semantic mobile labels.
    await go('/workflow/admin/tasks#candidates');
    await page.evaluate(()=>table('task-list',['编号','内容'],Array.from({length:11},(_,i)=>['task-'+i,'内容 '+i])));
    assert.equal(await page.locator('#task-list tbody tr').count(),4);
    await page.locator('#task-list').getByRole('button',{name:'下一页',exact:true}).click();
    assert.match(await page.locator('#task-list tbody').innerText(),/task-4/);
    await page.locator('#task-list').getByRole('button',{name:'下一页',exact:true}).click();
    assert.equal(await page.locator('#task-list tbody tr').count(),3);
    record('Management pages have no horizontal overflow; lists paginate all records');
    // Review branches remain independently validated; returning needs only a reason.
    await go('/workflow/admin/review#applications');
    await page.locator('#review-kind').selectOption('TASK');
    const requestRow=page.locator('#review-queue tbody tr').filter({hasText:'布局验收老人'});
    while(!await requestRow.count()){
      const next=page.locator('#review-queue').getByRole('button',{name:'下一页',exact:true});
      assert.ok(await next.count()&&await next.isEnabled(),'New request must be reachable');await next.click();
    }
    await requestRow.getByRole('button',{name:'查看 / 审核'}).click();
    await page.waitForURL('**/workflow/admin/review-detail?*');await page.waitForTimeout(120);await measure('review-read',false);
    assert.equal(await page.locator('#review-form .form-step-nav').isVisible(),false);
    assert.equal(await page.locator('#review-ref').isVisible(),false);
    assert.equal(await page.locator('#intake-review-reason').evaluate(e=>e.required),false);
    await page.locator('#intake-review-reason').fill('请补充服务地址的楼栋信息');
    await page.locator('#review-return').click();await page.waitForURL('**/workflow/admin/review#applications');
    record('Task review branch and actual return for corrections');
    // A new caregiver account exercises the complete registration form.
    await context.request.post(base+'/auth/logout',{data:{}});
    const workerName='layout_worker_'+Date.now();response=await context.request.post(base+'/auth/register',{data:{username:workerName,password}});assert.ok(response.ok());
    await context.request.post(base+'/auth/login',{data:{username:workerName,password}});
    await go('/workflow/caregiver/register');
    await page.locator('#worker-name').fill('布局验收护工');await page.locator('#worker-gender').selectOption({label:'女'});await page.locator('#worker-phone').fill('13800138001');
    await measure('worker-identity');await page.getByRole('button',{name:'下一步：地址与联系人',exact:true}).click();
    await page.locator('#worker-base').fill('测试住址');await measure('worker-address');
    await page.getByRole('button',{name:'下一步：服务能力',exact:true}).click();
    await page.locator('#worker-experience').fill('2');await page.locator('#worker-languages').fill('普通话');await measure('worker-skills');
    await page.getByRole('button',{name:'下一步：职业证书',exact:true}).click();await measure('worker-certificate');
    await page.getByRole('button',{name:'下一步：沟通与习惯',exact:true}).click();
    await page.locator('#worker-personality').fill('沟通温和');await page.locator('#worker-habits').fill('不吸烟');await measure('worker-preferences');
    await page.getByRole('button',{name:'下一步：可服务时段',exact:true}).click();await measure('worker-availability');
    await page.getByRole('button',{name:'下一步：核对提交',exact:true}).click();await measure('worker-confirm');
    await page.locator('#worker-declaration').check();await page.locator('#worker-form [type=submit]').click();
    await page.waitForURL('**/workflow/caregiver/records');await page.waitForFunction(()=>document.getElementById('worker-submissions').textContent.includes('布局验收护工'));
    record('All seven caregiver steps fit and registration succeeds');
    // The assistant uses separate work pages and saves the same draft across steps.
    await context.request.post(base+'/auth/logout',{data:{}});
    await page.goto(base+'/workflow/admin/agent');await page.waitForFunction(()=>!document.getElementById('agent-workspace').hidden);
    await measure('agent-profiles');
    if(!await page.locator('#profile-details').evaluate(e=>e.open))await page.locator('#profile-details>summary').click();
    await page.locator('#profile-name').fill('布局验收助手对象');await page.locator('#profile-contact').fill('布局验收联系人');await page.locator('#profile-phone').fill('13800138002');await page.locator('#profile-location').fill('助手测试地址');
    await measure('agent-profile-form');
    await page.locator('#agent-profile-form [type=submit]').click();await page.waitForFunction(()=>document.getElementById('agent-notice').textContent.includes('服务对象资料已保存'));
    await page.locator('#agent-new-session').click();await page.waitForFunction(()=>document.body.dataset.agentView==='conversation'&&!document.getElementById('agent-send').disabled);
    await measure('agent-conversation');
    await page.getByRole('link',{name:'草稿与提交',exact:true}).click();
    await page.locator('#draft-service-type').selectOption('COMPANIONSHIP');await page.locator('#draft-items').fill('陪伴散步');
    await measure('agent-draft-content');
    await page.getByRole('link',{name:'下一步：时间安排',exact:true}).click();await page.locator('#draft-start').fill(local(1440));await page.locator('#draft-end').fill(local(1560));await page.locator('#draft-duration').fill('60');await measure('agent-draft-time');
    await page.getByRole('link',{name:'下一步：联系与补充',exact:true}).click();await measure('agent-draft-contact');
    await page.getByRole('link',{name:'下一步：核对提交',exact:true}).click();await measure('agent-draft-confirm',false);
    assert.match(await page.locator('.agent-draft-summary').innerText(),/陪伴散步/);
    await page.locator('#agent-save-draft').click();await page.waitForFunction(()=>document.getElementById('agent-notice').textContent.includes('手动修改已保存'));
    await page.reload();await page.waitForFunction(()=>!document.getElementById('agent-workspace').hidden&&document.getElementById('draft-items').value==='陪伴散步');
    assert.equal(await page.locator('#draft-duration').inputValue(),'60');
    await page.getByRole('link',{name:'需求与服务进度',exact:true}).click();await measure('agent-tracking',false);
    record('Assistant work pages, progressive draft and saved input after reload');
    // Responsive fallback preserves access; never lock body overflow or disable zoom.
    await context.request.post(base+'/auth/login',{data:{username:workerName,password}});
    await page.setViewportSize({width:390,height:844});await go('/workflow/caregiver/register');await measure('mobile-worker',false);
    assert.equal(await page.evaluate(()=>getComputedStyle(document.body).overflowY),'visible');
    await page.locator('#menu-toggle').focus();await page.keyboard.press('Enter');assert.equal(await page.locator('#menu-toggle').getAttribute('aria-expanded'),'true');
    await page.keyboard.press('Escape');assert.equal(await page.locator('#menu-toggle').getAttribute('aria-expanded'),'false');
    await page.setViewportSize({width:683,height:384});await go('/workflow/caregiver/register');await measure('200-percent-equivalent',false);
    record('Mobile navigation, keyboard and narrow/zoom-equivalent reflow');
    assert.deepEqual(errors,[],'Browser script errors');
    if(output)fs.writeFileSync(path.join(output,'results.json'),JSON.stringify({checks,measurements},null,2));
    console.log(`${checks.length} browser scenarios passed; ${measurements.length} layouts measured.`);
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
