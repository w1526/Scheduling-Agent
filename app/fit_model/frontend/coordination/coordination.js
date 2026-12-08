'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const staff = location.pathname.includes('/admin/');
  const caregiver = location.pathname.includes('/caregiver/');
  const api = '/coordination/cases';
  const changeApi = '/request-changes';
  const policyApi = '/coordination/policy-releases';
  const states = {NEW:'待处理',RUNNING:'正在核对可行方案',WAITING_USER:'等待当事人答复',
    WAITING_STAFF:'等待提交或站点审核',READY_FOR_WORKFLOW:'已交回正式排班',HANDED_OFF:'由站点人工跟进',
    CLOSED:'已结束',PAUSED:'已暂停',DRAFT:'草稿待提交',SUBMITTED:'待重审',APPROVED:'审核通过',
    RETURNED:'已退回',WITHDRAWN:'已撤回',SUPERSEDED:'已由新版本替代'};
  const receipts = {GENERATED:'已生成',QUEUED:'已进入站内发送队列',AVAILABLE:'站内可见',
    READ:'已读',ANSWERED:'已答复',VERIFIED_REPLY:'工作人员已核实并代填',STALE:'答复未生效（已过期或安排有变化）',
    CANCELLED:'已停止接收答复',EXPIRED:'已到答复期限',
    FAILED:'站内送达失败',EXTERNAL_NOT_CONNECTED:'外部通知未接通'};
  const pending = new Map();
  const writes = new Map();
  let current = null, paused = false, targets = [];
  let automaticAvailable = false;
  let caseFilters = new URLSearchParams(), pageCursors = [null], nextCursor = null;
  let latestListRequest = 0;
  const date = value => new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
  const rangeFormat=new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',year:'numeric',
    month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
  const windowText = value => rangeFormat.formatRange(new Date(value.start),new Date(value.end));
  const localTime = value => value.length===16?value+':00+08:00':value+'+08:00';
  const services = [['LIFE_CARE','生活照护'],['COMPANIONSHIP','陪伴服务'],['MOBILITY_ASSISTANCE','助行服务']];
  const traits = {SMOKING:['吸烟情况',['NON_SMOKER','不吸烟'],['SMOKER','吸烟']],
    GENDER:['性别',['FEMALE','女性'],['MALE','男性']],
    INTERACTION_STYLE:['交流方式',['QUIET','安静'],['TALKATIVE','健谈']]};
  const node = (tag,value) => {const el=document.createElement(tag);if(value!==undefined)el.textContent=value;return el;};
  function disclosure(label, ...children) {
    const box=node('details');
    box.append(node('summary',label),...children);
    return box;
  }
  const causes={CONSTRAINT_CONFLICT:'服务条件冲突',PREFERRED_WORKER_UNAVAILABLE:'指定护工不可用',
    CONDITIONAL_ACCEPTANCE:'当事人提出附加条件'};
  const field = (label,input) => {const el=node('label',label);el.append(input);return el;};
  const uid = () => crypto.randomUUID();
  function notice(message){$('coord-notice').textContent=message;}
  function focusPanel(panel, title) {
    $(panel).scrollIntoView({block:'start',behavior:'instant'});
    $(title).focus({preventScroll:true});
  }
  async function openCase(id) {
    const item=await show(id);
    if(!item||current!==id)return;
    const url=new URL(location.href);
    url.searchParams.set('case_id',id);
    url.searchParams.delete('submission_id');
    url.hash='coord-detail';
    history.replaceState(null,'',url);
    focusPanel('coord-detail','coord-detail-title');
    return item;
  }
  async function send(url, body) {
    const response = await fetch(url,{method:body?'POST':'GET',credentials:staff?'omit':'same-origin',
      headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});
    const data = await response.json();
    if(!response.ok)throw Object.assign(Error(data.user_message||data.detail||'操作未完成，请刷新进度。'),
      {status:response.status});
    return data;
  }
  async function request(url, body) {
    if(!body)return send(url);
    const {request_id,...fields}=body, fingerprint=JSON.stringify(fields);
    const writing=writes.get(url);
    if(writing) {
      if(writing.fingerprint===fingerprint)return writing.result;
      throw Error('已有操作正在保存，请等候回执。');
    }
    const result=save(url,fields,request_id,fingerprint);
    writes.set(url,{fingerprint,result});
    try {return await result;}
    finally {writes.delete(url);}
  }
  async function save(url, fields, requestId, fingerprint) {
    const existing=pending.get(url);
    const key=existing?.fingerprint===fingerprint?existing.key:requestId;
    pending.set(url,{fingerprint,key});
    try {
      const data=await send(url,{...fields,request_id:key});
      pending.delete(url);
      return data;
    } catch(error) {
      if(error.status>=400&&error.status<500){pending.delete(url);throw error;}
      const detailWrite=/^\/(coordination\/cases\/coord-|request-changes\/change-)[^/]+\//.test(url);
      if(detailWrite||[api,changeApi,policyApi,'/coordination/settings'].includes(url)) {
        const params=new URLSearchParams({request_id:key});
        if(url===changeApi)params.set('submission_id',fields.submission_id);
        const result=await send(url+'?'+params).catch(()=>null);
        if(result?.recorded){
          pending.delete(url);
          return result;
        }
      }
      throw Error('连接中断，暂未确认操作结果。可刷新进度或按原内容重试。');
    }
  }
  async function run(fn, button) {
    if(button?.disabled)return;
    if(button)button.disabled=true;
    try {notice('');await fn();}
    catch(error){notice(error.message||'暂时无法读取协调进度。');}
    finally {if(button)button.disabled=false;}
  }
  function button(label, action) {
    const item=node('button',label);item.type='button';item.onclick=()=>run(action,item);return item;
  }
  function select(values) {
    const input=node('select');
    for(const [value,label] of values){const option=node('option',label);option.value=value;input.append(option);}
    return input;
  }
  function formSubmit(form,label,callback) {
    const item=node('button',label);item.type='submit';item.className='primary';form.append(item);
    form.onsubmit=event=>{event.preventDefault();run(callback,item);};
  }
  async function loadPolicyReleases() {
    const policy=await request(policyApi);
    const panel=$('coord-policy');
    panel.hidden=!policy.available_versions.length;
    if(panel.hidden)return;
    $('coord-policy-active').textContent='新个案使用 '+policy.active_version+
      (policy.available_versions.includes(policy.active_version)?'':' · 当前模式不可调用，请回退');
    const form=$('coord-policy-release');
    form.dataset.activeVersion=policy.active_version;
    const choices=policy.available_versions.filter(version=>version!==policy.active_version);
    form.hidden=!choices.length;
    $('coord-policy-version').replaceChildren(...select(choices.map(version=>[version,version])).children);
    $('coord-policy-history').replaceChildren(...policy.history.map(release=>node('li',
      release.previous_version+' → '+release.version+' · '+date(release.reviewed_at)+' · '+
      release.reviewed_by+' · '+release.reason+' · '+release.evidence_ref)));
  }
  async function loadCases(filters=caseFilters, cursors=pageCursors) {
    const listRequest=++latestListRequest;
    const params=new URLSearchParams(filters);
    if(cursors.at(-1)!==null)params.set('cursor',cursors.at(-1));
    const data=await request(params.size?api+'?'+params:api);
    if(listRequest!==latestListRequest)return;
    caseFilters=filters;
    pageCursors=cursors;
    nextCursor=data.next_cursor??null;
    paused=data.globally_paused;
    $('coord-list').replaceChildren(...data.cases.map(item=>{
      const row=button(staff?(causes[item.trigger]||item.goal||'查看协调事项'):item.task_id,()=>openCase(item.case_id));
      row.append(node('small',(states[item.status]||item.status)+(staff?' · '+item.task_id:'')));
      row.dataset.caseId=item.case_id;
      row.setAttribute('aria-current',String(current===item.case_id));
      return row;
    }));
    if(!data.cases.length)$('coord-list').append(node('p',filters.size===1&&filters.get('status')==='HANDED_OFF'?
      '暂无人工待办。':filters.size?'没有符合筛选条件的个案。':'暂无需要跟进的协调个案。'));
    if(staff){
      if(!current)$('case-prompt').textContent=data.cases.length?'选择一条协调个案，查看安排和下一步。':
        (filters.size?'可以清除筛选，查看其他个案。':'如需处理新的事项，请展开发起协调。');
      $('coord-pagination').hidden=cursors.length===1&&nextCursor===null;
      $('coord-previous').disabled=cursors.length===1;
      $('coord-next').disabled=nextCursor===null;
      $('coord-page-number').textContent='第 '+cursors.length+' 页';
    }
  }
  let targetListRequest=0;
  async function loadCoordinationTargets() {
    const version=++targetListRequest;
    const site=await request('/system/state');
    if(version!==targetListRequest)return;
    const locked=new Set((site.assignments||[]).filter(a=>['COMMITTED','IN_PROGRESS','PAUSED','COMPLETED'].includes(a.status)).map(a=>a.task_id));
    targets=(site.intake||[]).filter(item=>item.kind==='TASK'&&item.status==='APPROVED'&&!locked.has(item.entity_id));
    const input=$('coord-target'), selected=input.value;
    const options=select(targets.map(item=>[item.submission_id,item.entity_id+' · 版本 '+item.version]));
    input.replaceChildren(...options.children);
    if(targets.some(item=>item.submission_id===selected))input.value=selected;
  }
  async function showManualQueue() {
    await loadCases(new URLSearchParams({status:'HANDED_OFF'}),[null]);
    const filters=$('coord-filters');
    $('coord-filter-status').value='HANDED_OFF';
    filters.elements.namedItem('created_from').value='';
    filters.elements.namedItem('created_to').value='';
  }

  async function refresh() {
    await loadCases();
    if(staff) {
      const [budget]=await Promise.all([
        request('/coordination/budget'),loadPolicyReleases(),loadChangeReviewQueue(),loadCoordinationTargets(),
      ]);
      $('coord-budget').hidden=false;
      const manualBudget=budget.daily_limit&&budget.can_start_case===false;
      automaticAvailable=budget.worker_available&&!manualBudget;
      $('coord-create').querySelector('button[type=submit]').textContent=paused||!automaticAvailable?
        '保存到人工待办':'保存并开始协调';
      $('coord-budget').textContent=budget.daily_limit?
        '今日调用 '+budget.calls_today+' / '+budget.daily_limit+
        ' · 单案最多 '+budget.case_limit+' 次'+
        (typeof budget.cost_upper_usd==='number'?' · 已知费用估算上限 $'+budget.cost_upper_usd.toFixed(6):'')+
        (budget.calls_without_cost?' · '+budget.calls_without_cost+' 次无费用记录':'')+
        (manualBudget?' · '+(budget.calls_today>=budget.daily_limit?'今日额度已用完':'模型暂不可用')+'，新个案转人工':
          budget.warning_80_percent?' · 已达日预算的 80%':''):
        '当前使用本机演示或人工业务流程。';
      if(!budget.worker_available)$('coord-budget').textContent='协调工作器未启用，新个案进入人工待办。';
      else if(paused)$('coord-budget').textContent+=' 站点已暂停自动协调，新个案进入人工待办。';
      const recent=budget.recent_calls||[];
      $('coord-usage').hidden=!recent.length;
      $('coord-model-change').textContent=budget.alias_change?
        '检测到模型标识或版本指纹变化 · '+date(budget.alias_change.at)+' · 请用合成案例复核。':'';
      $('coord-calls').replaceChildren(...recent.map(call=>{
        const usage=call.usage;
        const tokens=usage&&typeof usage.prompt_tokens==='number'&&typeof usage.completion_tokens==='number'?
          ' · 输入 '+usage.prompt_tokens+' / 输出 '+usage.completion_tokens:'';
        const cost=typeof call.cost_upper_usd==='number'?' · 估算上限 $'+call.cost_upper_usd.toFixed(6):'';
        const status=call.status==='OK'?'成功':call.status==='RESERVED'?'待回执':'失败（'+call.status+'）';
        return node('li',date(call.created_at)+' · '+(call.purpose==='EVALUATE_EXTRACT'?'受理评测':'协调')+' · '+
          (call.returned_model||call.requested_model)+' · '+status+tokens+cost);
      }));
      $('coord-global').textContent=paused?'启用自动协调':'暂停自动协调';
    }
    if(current)await show(current);
  }
  let latestDetailRequest = 0;
  async function show(id) {
    const detailRequest = ++latestDetailRequest;
    const route=api+'/'+encodeURIComponent(id), data=await request(route), item=data.case;
    const change=item.pending_change_id?await changeCard(item.pending_change_id):null;
    if(detailRequest!==latestDetailRequest)return;
    current=id;
    $('coord-case-notice').textContent='';
    const content=document.createDocumentFragment();
    $('case-prompt').hidden=true;
    for(const row of $('coord-list').querySelectorAll('[data-case-id]'))
      row.setAttribute('aria-current',String(row.dataset.caseId===id));
    const head=node('div');head.className='case-head';
    head.append(node('strong',states[item.status]||item.status),node('span','需求 '+item.task_id));
    content.append(head);
    const management=document.createDocumentFragment();
    if(item.status==='HANDED_OFF'||item.status==='PAUSED')content.append(node('p','可联系站点继续处理需求。'));
    if(staff) {
      management.append(node('p','策略版本 · '+item.policy_version+' · 提示词版本 · '+item.prompt_version,'helper-text'));
      if(data.policy_available===false&&item.status!=='CLOSED')
        content.append(node('p','当前运行模式无法使用此个案的原策略，请继续人工处理。'));
      if(data.staff_summary)content.append(staffSummary(item,data.staff_summary));
      if(['HANDED_OFF','PAUSED'].includes(item.status)) {
        const next=node('section');next.className='coord-next-step';
        next.append(node('h3','下一步怎么做'));
        if(item.pending_change_id) {
          next.append(node('p','该个案已有需求变更，请先查看变更状态，按提示提交、补充或审核。'));
        } else {
          next.append(node('p','已登记为人工待办，接下来由工作人员核实和办理。当前服务需求尚未修改。'));
          const steps=node('ol');
          for(const text of ['核对本个案的协调目标、停止原因及已有答复。',
            '联系当事人，确认具体可接受的时段、护工及服务条件。',
            '条件明确后，点击“办理需求变更”，填写新条件并核对差异，再明确提交站点重审。'])
            steps.append(node('li',text));
          next.append(steps);
        }
        next.append(button(item.pending_change_id?'查看需求变更':'办理需求变更',()=>openChanges(item.submission_id)));
        content.append(next);
      }
      if(item.status!=='CLOSED') {
        const reason=node('input');reason.required=true;reason.maxLength=500;
        const controls=node('div');controls.append(field('操作依据',reason));
        const verified=node('input');verified.type='checkbox';
        const needsVerification=item.owner_mode!=='AUTOMATIC'&&item.trigger_confirmation_id&&!item.trigger_condition_reviewed;
        if(needsVerification)controls.append(field('我已核实附条件答复及可调整范围',verified));
        const actions=item.owner_mode==='AUTOMATIC'?[['pause','暂停个案'],['handoff','人工接管']]:[['resume','恢复个案']];
        actions.push(['close','结束协调个案']);
        for(const [action,label] of actions){
          const control=button(label,async()=>{
            if(!reason.reportValidity())return;
            if(action==='resume'&&needsVerification&&!verified.checked)throw Error('恢复前请先核实当事人条件。');
            await request(route+'/'+action,{request_id:uid(),expected_version:item.version,reason:reason.value,
              condition_reviewed:action==='resume'&&needsVerification?verified.checked:undefined});
            await refresh();
            if(action==='close')notice('协调个案已结束，处理依据已保存。');
          });
          control.disabled=action==='resume'&&(paused||!automaticAvailable||data.policy_available===false);
          controls.append(control);
        }
        management.append(controls);
      }
    }
    for(const question of data.questions)content.append(questionCard(item,question,route));
    if(change)content.append(change);
    if(!caregiver&&!(staff&&['HANDED_OFF','PAUSED'].includes(item.status)))
      content.append(button('办理需求变更',()=>openChanges(item.submission_id)));
    if(staff)content.append(disclosure('个案管理与策略记录',management));
    $('coord-content').replaceChildren(content);
    $('coord-detail').hidden=false;
    return item;
  }
  function staffSummary(item, summary) {
    const section=node('section');
    const handoff=item.status==='HANDED_OFF'||(item.status==='CLOSED'&&summary.stop_reason!==item.stop_reason);
    section.append(node('h3',handoff?'人工交接':(causes[item.trigger]||'本次协调事项')),node('p',summary.goal));
    const record=node('p','个案编号 · '+item.case_id);
    const reasons={NO_FEASIBLE_OPTION:'当前范围内暂无可行方案',DATA_REQUIRED:'需要补齐资料',
      REQUESTER_HANDOFF:'当事人要求转人工',UNCLEAR_REPLY:'答复需要人工核实',
      CONDITIONAL_PROPOSAL_REPLY:'当事人附条件接受，须核实可调整范围',
      VERSION_CONFLICT:'需求或站点资料已更新',EXTERNAL_NOT_CONNECTED:'没有可验证的站内接收账号',
      IN_APP_DELIVERY_FAILED:'没有可验证的站内接收账号',
      MODEL_BUDGET_EXHAUSTED:'模型调用额度已用完',MODEL_CIRCUIT_OPEN:'模型连续不可用',
      GLOBAL_PAUSE:'站点已暂停自动协调',COORDINATION_RUNTIME_UNAVAILABLE:'自动协调暂不可用'};
    if(summary.stop_reason&&summary.stop_reason!=='STAFF_CLOSED')
      section.append(node('p','停止原因 · '+(reasons[summary.stop_reason]||summary.stop_reason)));
    if(item.closure){
      section.append(node('p','结束依据 · '+item.closure.reason),
        node('p','结束记录 · '+date(item.closure.closed_at)+' · '+item.closure.closed_by,'helper-text'));
    }else if(item.status==='CLOSED'&&handoff&&item.stop_reason)
      section.append(node('p','结束依据 · '+item.stop_reason));
    if(summary.trigger_reply)section.append(node('p',
      (summary.trigger_reply.kind==='WORKER'?'护工':'需求方')+'附条件答复 · '+summary.trigger_reply.condition));
    for(const failure of summary.delivery_failures||[])section.append(node('p',receipts[failure.stage]+' · '+date(failure.at)));
    if(summary.fact_refs.length)record.append(node('span',' · 事实引用 '+summary.fact_refs.join('、')));
    const trials={FEASIBLE_IN_SCOPE:'限定范围内有可行方案',SEARCH_LIMIT:'试算到达搜索上限',
      DATA_REQUIRED:'缺少试算所需的资料',PROVEN_INFEASIBLE_IN_SCOPE:'限定范围内无可行方案',
      NOT_SELECTED_IN_GLOBAL_PLAN:'目标可安排，全站优化未选中'};
    if(summary.simulations.length){
      section.append(node('h3','排班方案对比'));
      for(const trial of summary.simulations){
        const block=node('section');block.className='trial';
        const grid=node('div');grid.className='plans';
        const impact=trial.site_impact, alternative=trial.site_alternative;
        const twoWay=impact?.assigned_count===1 && impact.target_selected===false &&
          alternative?.assigned_count===1 && alternative.omitted_task_ids.length===1;
        if(twoWay)block.append(node('p','这两个方案都只能安排一条需求。请看每种安排下谁需要等待。'));
        if(impact){
          const plan=node('section');plan.className='plan';
          plan.append(node('h4','按全站需求排班'));
          if(impact.target_selected==null)plan.append(node('p','全站试算结果有待核实。'));
          else if(twoWay){
            plan.append(node('p','另一条需求排上，当前需求等待。'),node('small','已选需求 '+alternative.omitted_task_ids[0]));
            if(!impact.search_complete)plan.append(node('small','搜索尚未完成，结果可能变化。'));
          }else {
            plan.append(node('p','可安排 '+impact.assigned_count+' 条需求，'+
              (impact.target_selected?'包含当前需求。':'当前需求排不上。')));
            if(alternative?.omitted_task_ids.length)
              plan.append(node('p','本方案中安排的需求包括 '+alternative.omitted_task_ids.join('、')+'。'));
            if(!impact.search_complete)plan.append(node('small','搜索尚未完成，结果可能变化。'));
          }
          grid.append(plan);
        }
        const optionBox=node('section');optionBox.className='plan alternative';
        optionBox.append(node('h4',alternative?'如果安排当前需求':'当前需求的试算结果'));
        if(twoWay)optionBox.append(node('p','当前需求排上，另一条需求等待。'));
        else if(alternative){
          optionBox.append(node('p','可安排 '+alternative.assigned_count+' 条需求。'));
          if(alternative.omitted_task_ids.length)optionBox.append(node('p','需要另行安排：'+alternative.omitted_task_ids.join('、')));
        }else optionBox.append(node('p',trials[trial.code]||trial.code));
        for(const option of trial.options){
          optionBox.append(node('p',windowText(option)),node('p','护工 '+option.workers.join('、')));
        }
        grid.append(optionBox);block.append(grid,node('small','试算有效至 '+date(trial.expires_at)+
          (trial.options.length?' · 候选时段尚未预留。':'')));
        section.append(block);
      }
    }
    if(summary.awaiting.length){
      const list=node('ul');
      for(const wait of summary.awaiting)list.append(node('li',
        (wait.recipient_role==='CAREGIVER'?'护工':'需求方')+' · '+(handoff?wait.question:'等待回复')+
        (wait.latest_end_hint?' · 已知最晚结束 '+date(wait.latest_end_hint):'')+' · 原答复期限 '+date(wait.expires_at)));
      section.append(node('h3',handoff?'接管时尚未答复':'接下来等谁答复'),list);
    }
    if(summary.change)section.append(node('p','变更单 · '+(states[summary.change.status]||summary.change.status)));
    if(handoff)section.append(node('p',summary.awaiting.length?'下一步 · 核实未答问题和当前意愿，再决定是否重新试算。':
      '下一步 · 核对当前需求和停止原因，补齐资料或确认是否继续协调。'));
    section.append(disclosure('查看个案编号与依据',record));
    return section;
  }
  function questionCard(item, question, route) {
    const card=node('section');card.className='panel';
    const deadlineReasons={QUESTION_WINDOW:'本轮答复时限',CURRENT_SERVICE_START:'原服务开始',
      TRIAL_EXPIRES:'试算到期',OPTION_START:'候选时段开始'};
    const deadlineReason=deadlineReasons[question.expiry_reason];
    card.append(node('h3',staff?(question.recipient_role==='CAREGIVER'?'发给护工的问题':'发给需求方的问题'):'站内协调消息'),node('p',question.question),
      node('p','答复期限 · '+date(question.expires_at)+(deadlineReason?' · '+deadlineReason:'')));
    if(question.reply_block_reason==='DEADLINE_REACHED')
      card.append(node('p','答复期限已到。请联系站点继续处理。'));
    if(question.reply_block_reason==='COORDINATION_PAUSED')
      card.append(node('p','协调已暂停。如需继续，请联系站点。'));
    if(question.status==='CANCELLED'&&!question.reply_block_reason)
      card.append(node('p','这条消息已结束。如需继续，请联系站点。'));
    const history=node('ul');
    for(const receipt of question.receipts||[])history.append(node('li',(receipts[receipt.stage]||receipt.stage)+' · '+date(receipt.at)+
      (staff&&receipt.actor?' · '+(receipt.actor==='system:coordination'?'系统':receipt.actor):'')));
    if(history.childElementCount)card.append(disclosure('查看消息送达记录',history));
    if(question.original_window)card.append(node('p','原服务时段 · '+windowText(question.original_window)));
    const choices=node('ul');
    for(const option of question.options) {
      const personnel=typeof option.keeps_preferred_worker==='boolean'?
        (option.keeps_preferred_worker?' · 保留原偏好护工':' · 改用其他护工'):'';
      const fee=option.charge_mode?(option.charge_mode==='FREE_DEMO'?' · 免费演示':' · 费用须重新核实'):'';
      choices.append(node('li',windowText(option)+personnel+fee+' · 试算尚未预留'));
    }
    card.append(choices);
    if(staff&&question.answer) {
      const saved=question.answer;
      const answers={ACCEPT_OPTION:'愿意考虑试算选项',CONDITIONAL:'提出附加条件',
        TIME_WINDOW:'补充可服务时段',DECLINE:'不接受本次调整',HANDOFF:'要求人工跟进'};
      if(answers[saved.answer_type])card.append(node('p','答复结果 · '+answers[saved.answer_type]));
      if(saved.time_window)card.append(node('p','答复时段 · '+windowText(saved.time_window)));
      if(saved.raw)card.append(node('p','答复原话 · '+saved.raw));
      if(saved.attestation)card.append(node('p','核验依据 · '+saved.attestation.evidence_ref));
    }
    if(question.status==='AVAILABLE'&&!staff&&!(question.receipts||[]).some(r=>r.stage==='READ'))
      card.append(button('标记为已读',async()=>{
        await request(route+'/read',{request_id:uid(),question_id:question.question_id});await show(item.case_id);
      }));
    if(question.status==='AVAILABLE'&&!question.reply_block_reason) {
      const common={question_id:question.question_id,expected_request_version:item.request_version};
      const answerRoute=route+(staff?'/verified-answer':'/answers');
      const workerQuestion=caregiver||question.recipient_role==='CAREGIVER';
      if(question.question_type==='CLARIFY_WINDOW') {
        const form=node('form'),start=node('input'),end=node('input');
        start.type=end.type='datetime-local';start.required=end.required=true;
        if(question.latest_end_hint){
          end.value=end.max=question.latest_end_hint.slice(0,16);
          card.append(node('p','已记录最晚结束时间 '+date(question.latest_end_hint)+'。请补充最早开始时间，也可选择更早结束。'));
        }
        form.append(field('最早开始（北京时间）',start),field('最晚结束（北京时间）',end));
        const attestation=staff?verifiedFields(form,workerQuestion):()=>({});
        formSubmit(form,staff?'核验并代录可服务时段':'保存可服务时段',async()=>{
          await request(answerRoute,{...common,...attestation(),request_id:uid(),answer_type:'TIME_WINDOW',
            earliest_start:start.value+':00+08:00',latest_end:end.value+':00+08:00'});
          await show(item.case_id);
        });
        if(staff)card.append(disclosure('已联系当事人，代为记录答复',node('p','请根据电话、当面或可核验消息中的实际答复填写。'),form));
        else card.append(form);
        if(!staff)card.append(button('不接受调整',async()=>{
          await request(route+'/answers',{...common,request_id:uid(),answer_type:'DECLINE'});await show(item.case_id);
        }),button('请站点人工跟进',async()=>{
          await request(route+'/answers',{...common,request_id:uid(),answer_type:'HANDOFF'});await show(item.case_id);
        }));
        return card;
      }
      const form=node('form');
      const replies=[['ACCEPT_OPTION',workerQuestion?'可以考虑本次服务':'愿意考虑一个试算选项']];
      if(!workerQuestion)replies.push(['CONDITIONAL','提出附加条件']);
      replies.push(['DECLINE',workerQuestion?'该时段不可用':'不接受调整'],['HANDOFF','请站点人工跟进']);
      const answer=select(replies);
      const options=select(question.options.map((option,index)=>[option.option_id,'选项 '+(index+1)+' · '+windowText(option)]));
      const reply=node('textarea');reply.maxLength=2000;
      const choiceField=field('试算选项',options),replyField=field('请说明可接受的条件',reply);
      const update=()=>{choiceField.hidden=answer.value!=='ACCEPT_OPTION';replyField.hidden=answer.value!=='CONDITIONAL';reply.required=!replyField.hidden;};
      answer.onchange=update;update();
      form.append(field(staff?'当事人答复':'您的答复',answer),choiceField);
      if(!staff)form.append(replyField);
      else reply.required=false;
      const attestation=staff?verifiedFields(form,workerQuestion):()=>({reply:reply.value||undefined});
      formSubmit(form,staff?'核验并代录答复':'保存答复',async()=>{
        await request(answerRoute,{...common,...attestation(),request_id:uid(),answer_type:answer.value,
          option_id:answer.value==='ACCEPT_OPTION'?options.value:undefined,
        });
        await show(item.case_id);
        notice('答复已保存。后续请核对需求变更和正式安排。');
      });
      if(staff)card.append(disclosure('已联系当事人，代为记录答复',node('p','请根据电话、当面或可核验消息中的实际答复填写。'),form));
      else card.append(form);
    }
    return card;
  }
  function verifiedFields(form,workerQuestion) {
    const channel=select([['PHONE','电话'],['IN_PERSON','当面'],['MESSAGE','其他可核验消息']]);
    const source=select([['SELF','老人本人'],['PROXY','有效代理']]);
    const respondent=node('input'),evidence=node('input'),reply=node('textarea'),verified=node('input');
    respondent.maxLength=120;evidence.maxLength=500;reply.maxLength=2000;
    verified.type='checkbox';respondent.required=evidence.required=reply.required=verified.required=true;
    form.append(field('怎样联系到答复人',channel));
    if(!workerQuestion)form.append(field('答复人身份',source));
    form.append(field('答复人姓名',respondent),field('你怎样确认了答复人的身份',evidence),field('对方当时怎么说',reply),
      field('我已核实答复人身份和答复内容',verified));
    return ()=>({channel:channel.value,source:workerQuestion?'SELF':source.value,respondent:respondent.value,
      evidence_ref:evidence.value,reply:reply.value,identity_verified:verified.checked});
  }
  let changeQueueRequest=0, changeViewRequest=0, selectedChangeSubmission=null;
  async function loadChangeReviewQueue() {
    const version=++changeQueueRequest;
    const data=await request(changeApi+'?view=pending');
    if(version!==changeQueueRequest)return;
    const total=data.changes.length;
    $('coord-change-review-count').textContent=total?'待重审 '+total+' 项':'暂无待重审的需求变更。';
    const items=data.changes.map(change=>{
      const item=node('li');
      item.append(button('查看变更 · '+change.task_id,async()=>{
        await openChanges(change.submission_id);
        $('coord-changes').scrollIntoView({block:'start'});
        $('coord-changes-title').focus({preventScroll:true});
      }),node('p','需求版本 '+change.base_version+' · 提交于 '+date(change.submitted_at)+
        (change.editable?'':' · 已到最早服务时间，请联系站点核实')));
      return item;
    });
    $('coord-change-review-list').replaceChildren(...items);
    $('coord-change-review-queue').hidden=false;
  }
  async function openChanges(submissionId, returnedId=null) {
    const view=++changeViewRequest;
    const overview=await request(changeApi+'?'+new URLSearchParams({submission_id:submissionId}));
    if(view!==changeViewRequest)return;
    selectedChangeSubmission=submissionId;
    const content=$('coord-change-content');
    const cards=overview.changes.map(change=>renderChange(change,async()=>{
      if(staff)await Promise.all([loadChangeReviewQueue(),loadCoordinationTargets()]);
      await openChanges(submissionId);
    },overview));
    if(!cards.length)cards.push(node('p','该需求暂无变更记录。'));
    const returned=returnedId&&overview.changes.find(change=>
      change.id===returnedId&&change.status==='RETURNED'&&change.id===overview.pending_change_id);
    if(overview.editable&&(returned||!overview.pending_change_id))cards.unshift(changeDraftForm(overview,returned));
    else if(!overview.editable)cards.unshift(node('p','当前需求状态只允许查看已有变更。'));
    if(overview.current_version_lock_paused)cards.unshift(node('p','当前需求版本仍有效，新的正式锁定已暂停。'));
    cards.unshift(node('p',overview.task_id+' · 当前需求版本 '+overview.version));
    content.replaceChildren(...cards);
    $('coord-changes').hidden=false;
    if(returned&&overview.editable)content.querySelector('form').scrollIntoView({block:'start'});
    else focusPanel('coord-changes','coord-changes-title');
  }
  function changeDraftForm(overview, returned) {
    const form=node('form'), source=node('textarea'), fields=new Map();
    const original=returned?.patch||{};
    source.required=true;source.maxLength=500;
    form.append(node('h3',returned?'补充退回的需求变更':'新建需求变更草稿'),
      field('变更依据或当事人原话',source));
    function add(name,label,inputs,read,restore) {
      const enabled=node('input');enabled.type='checkbox';
      const group=node('fieldset');group.hidden=true;group.disabled=true;
      enabled.onchange=()=>{group.hidden=!enabled.checked;group.disabled=!enabled.checked;};
      group.append(...inputs);
      if(Object.hasOwn(original,name)){
        restore(original[name]);
        enabled.checked=true;
        enabled.onchange();
      }
      form.append(field(label,enabled),group);
      fields.set(name,{enabled,read});
    }
    const shanghaiDate=new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',dateStyle:'short',timeStyle:'medium'});
    for(const [name,label] of [['start','修改最早开始时间'],['latest_start','修改最晚开始时间'],['end','修改最晚结束时间']]){
      const input=node('input');input.type='datetime-local';input.step=1;input.required=true;
      add(name,label,[field('北京时间',input)],()=>localTime(input.value),
        value=>{input.value=shanghaiDate.format(new Date(value)).replace(' ','T');});
    }
    for(const [name,label,min,max] of [['duration_minutes','修改服务时长（分钟）',15,1440],['worker_count','修改护工人数',1,5]]){
      const input=node('input');input.type='number';input.min=min;input.max=max;input.required=true;
      add(name,label,[field(label,input)],()=>Number(input.value),value=>{input.value=value;});
    }
    const category=select(services);
    add('service_type','修改服务类别',[field('服务类别',category)],()=>category.value,value=>{category.value=value;});
    for(const [name,label,required] of [['items','服务项目',true],['professional_requirements','专业要求',false],
      ['language_requirements','沟通语言要求',false]]){
      const input=node('textarea');input.required=required;
      add(name,'修改'+label,[field(label+(required?'（每行一项）':'（每行一项，留空表示移除）'),input)],
        ()=>input.value.split(/\r?\n/).map(value=>value.trim()).filter(Boolean),
        value=>{input.value=value.join('\n');});
    }
    const locationInput=node('input');locationInput.required=true;locationInput.maxLength=300;
    add('location','修改服务地点',[field('服务地点',locationInput)],()=>locationInput.value,
      value=>{locationInput.value=value;});
    const worker=node('input');worker.maxLength=160;
    add('worker_id','修改指定护工',[field('护工编号（留空表示取消指定）',worker)],()=>worker.value.trim()||null,
      value=>{worker.value=value||'';});
    const preferenceControls=Object.entries(traits).map(([dimension,[label,...values]])=>{
      const input=select([['','不设条件'],...values.flatMap(([value,name])=>
        [[value+':SOFT','优先 '+name],[value+':HARD','必须 '+name]])]);
      return {dimension,input,label};
    });
    add('verified_preferences','重新填写人员偏好和硬条件',preferenceControls.map(({label,input})=>field(label,input)),
      ()=>preferenceControls.filter(({input})=>input.value).map(({dimension,input})=>{
        const [target,kind]=input.value.split(':');return {dimension_id:dimension,target,kind};
      }),value=>{
        for(const {dimension,input} of preferenceControls){
          const item=value.find(p=>p.dimension_id===dimension);
          if(item)input.value=item.target+':'+item.kind;
        }
      });
    const payee=node('input'), amount=node('input'), basis=node('textarea');
    payee.required=true;payee.maxLength=120;amount.type='number';amount.required=true;amount.min=1;amount.max=100000000;
    basis.required=true;basis.maxLength=1000;
    add('quote','申请修改报价',[field('收费主体',payee),field('金额（分）',amount),field('计费依据',basis)],
      ()=>({payee:payee.value,amount_fen:Number(amount.value),basis:basis.value}),
      value=>{payee.value=value.payee;amount.value=value.amount_fen;basis.value=value.basis;});
    formSubmit(form,'保存变更草稿',async()=>{
      const patch=Object.fromEntries([...fields].filter(([,value])=>value.enabled.checked).map(([name,value])=>[name,value.read()]));
      if(!Object.keys(patch).length)throw Error('请至少选择一项变更内容。');
      await request(changeApi,{request_id:uid(),submission_id:overview.submission_id,
        expected_request_version:overview.version,source_ref:source.value,patch,
        replaces_change_id:returned?.id,replaces_change_version:returned?.version});
      await openChanges(overview.submission_id);
      notice('草稿已保存，请核对差异后明确提交。');
    });
    return form;
  }
  async function changeCard(id) {
    return renderChange(await request(changeApi+'/'+encodeURIComponent(id)),async()=>{
      if(staff)await Promise.all([loadChangeReviewQueue(),loadCoordinationTargets()]);
      await show(current);
    });
  }
  function renderChange(change, afterWrite, overview) {
    const route=changeApi+'/'+encodeURIComponent(change.id);
    const card=node('section');card.className='panel';
    card.append(node('h3','需求变更 · '+(states[change.status]||change.status)));
    const labels={time_window:'服务时间',duration_minutes:'服务时长',worker_id:'指定护工',preferred_worker_id:'优先护工',
      worker_count:'护工人数',service_type:'服务类别',items:'服务项目',location:'服务地点',
      professional_requirements:'专业要求',language_requirements:'沟通语言要求',verified_preferences:'人员偏好与硬条件',quote:'报价'};
    function display(name,value){
      if(value==null)return '未设置';
      if(name==='time_window')return windowText(value);
      if(name==='service_type')return services.find(([key])=>key===value)?.[1]||value;
      if(name==='quote')return `${value.payee} · ¥${(value.amount_fen/100).toFixed(2)} · ${value.basis}`;
      if(name==='verified_preferences')return value.map(item=>{
        const options=traits[item.dimension_id]?.slice(1)||[];
        return (item.kind==='HARD'?'必须':'优先')+' '+(options.find(([key])=>key===item.target)?.[1]||item.target);
      }).join('、')||'无';
      if(Array.isArray(value))return value.join('、')||'无';
      return value;
    }
    for(const [name,values] of Object.entries(change.difference))
      card.append(node('p',(labels[name]||name)+' · 原 '+display(name,values.before)+' → 新 '+display(name,values.after)));
    if(change.review?.reason)card.append(node('p','审核意见 · '+change.review.reason));
    if(change.status==='RETURNED')
      card.append(node('p','原需求版本仍有效，新的正式锁定继续暂停。可补充后重新提交，或明确撤回。'));
    if(change.status==='WITHDRAWN'&&change.outbox_event_id)
      card.append(node('p','已恢复原需求，等待重新排班和确认。'));
    if(staff&&change.status==='APPROVED'&&change.new_request_version===overview?.version) {
      const needsQuote=Boolean(change.new_quote_version||change.superseded_quote_version);
      const link=node('a',needsQuote?'办理费用答复':'前往排班管理');
      link.href=needsQuote
        ? '/workflow/admin/review?'+new URLSearchParams({quote:change.task_id})+'#quotes'
        : '/workflow/admin/schedule#proposals';
      card.append(node('p',needsQuote?'变更已生效。先办理当前需求版本的费用答复，再重新排班。':
        '变更已生效。请按新条件生成草案，并重新核对双方意愿。'),link);
    }
    if(change.replaces_change_id)card.append(node('p','原退回变更 · '+change.replaces_change_id));
    if(change.superseded_quote_version)
      card.append(node('p',`原报价第 ${change.superseded_quote_version} 版已随需求更新失效。`));
    if(change.new_quote_version)
      card.append(node('p',`本次重审生成报价第 ${change.new_quote_version} 版，按当前版本核对费用答复。`));
    const actionable=!overview||(overview.editable&&change.base_version===overview.version);
    const pendingId=overview?.pending_change_id;
    if(actionable&&change.status==='RETURNED'&&(!overview||pendingId===change.id))
      card.append(button('补充退回内容',()=>openChanges(change.submission_id,change.id)));
    if(actionable&&change.status==='DRAFT'&&(!overview||pendingId===(change.replaces_change_id??null))) {
      const form=node('form'),source=select([['SELF','老人本人'],['PROXY','已核实的有效代理']]);
      const respondent=node('input');respondent.maxLength=120;
      const proxyField=field('已核实代理姓名',respondent);proxyField.hidden=true;
      source.onchange=()=>{proxyField.hidden=source.value!=='PROXY';respondent.required=!proxyField.hidden;};
      const consent=node('input');consent.type='checkbox';consent.required=true;
      form.append(field('提交身份',source),proxyField,field('我已核对差异并明确提交站点重审',consent));
      const verification=staff?staffChangeAttestation(form,respondent,proxyField,source):null;
      formSubmit(form,'提交变更重审',async()=>{
        await request(route+'/submit',{request_id:uid(),expected_version:change.version,...verification?.(),
          declaration:consent.checked,source:source.value,respondent:respondent.value,
          ...(staff?{}:{evidence_ref:'站内明确核对并提交变更'})});
        await afterWrite();
      });
      card.append(form);
    }
    if(actionable&&['DRAFT','SUBMITTED','RETURNED'].includes(change.status)){
      const action=node('details'), form=node('form');
      action.append(node('summary','撤回变更'),form);
      const source=select([['SELF','老人本人'],['PROXY','已核实的有效代理']]);
      const respondent=node('input');respondent.maxLength=120;
      const identity=field('已核实代理姓名',respondent);identity.hidden=true;
      source.onchange=()=>{identity.hidden=source.value!=='PROXY';respondent.required=!identity.hidden;};
      const reason=node('textarea');reason.required=true;reason.maxLength=1000;
      const consent=node('input');consent.type='checkbox';consent.required=true;
      form.append(field('撤回身份',source),identity,field('撤回原因',reason),field('当事人明确撤回本次变更',consent));
      const verification=staff?staffChangeAttestation(form,respondent,identity,source):null;
      formSubmit(form,'确认撤回',async()=>{
        await request(route+'/withdraw',{request_id:uid(),expected_version:change.version,...verification?.(),
          source:source.value,respondent:respondent.value,declaration:consent.checked,reason:reason.value});
        await afterWrite();
      });
      card.append(action);
    }
    if(staff&&actionable&&change.status==='SUBMITTED') {
      const form=node('form'),decision=select([['','请选择审核结论'],['APPROVE','审核通过'],['RETURN','退回补充']]);
      decision.required=true;
      const reason=node('textarea');reason.required=true;reason.maxLength=1000;
      const until=node('input');until.type='datetime-local';
      const expiry=field('核实有效期（北京时间）',until);
      const checked=node('input');checked.type='checkbox';
      const checklist=field('已重新核实新服务项目和执行条件',checked);
      const conditional=Object.keys(change.patch).some(key=>
        ['worker_count','items','location','service_type','professional_requirements','language_requirements','verified_preferences'].includes(key));
      decision.onchange=()=>{
        until.required=decision.value==='APPROVE';
        until.disabled=expiry.hidden=!until.required;
        checklist.hidden=!until.required||!conditional;checked.required=!checklist.hidden;
      };
      form.append(field('审核决定',decision),field('审核依据',reason),expiry);
      form.append(checklist);decision.onchange();
      formSubmit(form,'保存审核决定',async()=>{
        const conclusion=decision.value;
        await request(route+'/review',{request_id:uid(),expected_version:change.version,
          decision:conclusion,reason:reason.value,requirements_verified:checked.checked,
          valid_until:until.value?localTime(until.value):undefined});
        await afterWrite();
        if(!overview && conclusion==='APPROVE') {
          await openChanges(change.submission_id);
          $('coord-detail').hidden=true;
        }
      });
      card.append(form);
    }
    return card;
  }
  function staffChangeAttestation(form, respondent, respondentField, source){
    respondent.required=true;respondentField.hidden=false;
    respondentField.firstChild.nodeValue='已核实当事人姓名';
    source.onchange=null;
    const channel=select([['PHONE','电话'],['IN_PERSON','当面'],['MESSAGE','消息']]);
    const occurred=node('input');occurred.type='datetime-local';occurred.step=1;occurred.required=true;
    const evidence=node('textarea');evidence.required=true;evidence.maxLength=500;
    const checked=node('input');checked.type='checkbox';checked.required=true;
    form.append(field('确认渠道',channel),field('实际确认时间（北京时间）',occurred),
      field('核实依据',evidence),field('已核实身份并说明变更差异',checked));
    return ()=>({channel:channel.value,occurred_at:localTime(occurred.value),
      evidence_ref:evidence.value,identity_verified:checked.checked});
  }
  if(staff) {
    document.body.classList.add('workbench');
    $('site-settings').hidden=false;
    $('filter-tools').hidden=false;
    $('case-prompt').hidden=false;
    const filters=$('coord-filters');
    filters.hidden=false;
    const caseStatuses=['NEW','RUNNING','WAITING_USER','WAITING_STAFF','READY_FOR_WORKFLOW','HANDED_OFF','CLOSED','PAUSED'];
    $('coord-filter-status').replaceChildren(...select([['','全部状态'],...caseStatuses.map(key=>[key,states[key]])]).children);
    filters.onsubmit=event=>{
      event.preventDefault();
      const values=new URLSearchParams([...new FormData(filters)].filter(([,value])=>value));
      run(()=>loadCases(values,[null]),filters.querySelector('button[type=submit]'));
    };
    filters.onreset=()=>run(()=>loadCases(new URLSearchParams(),[null]));
    $('coord-manual-queue').onclick=()=>run(showManualQueue,$('coord-manual-queue'));
    $('coord-previous').onclick=()=>run(()=>loadCases(caseFilters,pageCursors.slice(0,-1)));
    $('coord-next').onclick=()=>run(()=>loadCases(caseFilters,[...pageCursors,nextCursor]));
    $('coord-policy-release').onsubmit=event=>{
      event.preventDefault();
      const form=event.currentTarget;
      run(async()=>{
        await request(policyApi,{request_id:uid(),expected_policy_version:form.dataset.activeVersion,
          policy_version:$('coord-policy-version').value,evidence_ref:$('coord-policy-evidence').value,
          reason:$('coord-policy-reason').value,reviewed:$('coord-policy-reviewed').checked});
        form.reset();
        await loadPolicyReleases();
        notice('策略切换已记录，适用于新个案。');
      },form.querySelector('button[type=submit]'));
    };
    $('coord-title').textContent='站点协调工作台';
    $('coord-return').href='/workflow/admin/agent';
    $('coord-admin').hidden=false;
    $('coord-open-change').onclick=()=>run(async()=>{
      const submissionId=$('coord-target').value;
      if(!submissionId)throw Error('请先选择要变更的已审核需求。');
      await openChanges(submissionId);
      $('coord-changes').scrollIntoView({block:'start'});
    },$('coord-open-change'));
    $('coord-create').onsubmit=event=>{event.preventDefault();run(async()=>{
      const target=targets.find(item=>item.submission_id===$('coord-target').value);
      if(!target)return;
      const goal=$('coord-goal').value;
      const item=await request(api,{request_id:uid(),submission_id:target.submission_id,
        expected_request_version:target.version,trigger:$('coord-trigger').value,goal});
      current=item.case_id;
      await refresh();
      const saved=await openCase(item.case_id);
      if(!saved)return;
      $('coord-case-notice').textContent=saved.goal!==goal?
        '该需求已有未结束的协调，已打开原个案。刚填写的目标未覆盖原记录，请核对后继续处理。':
        saved.owner_mode==='MANUAL'?'已打开人工待办。请按“下一步怎么做”核实条件并继续办理。':'已打开协调个案，可在下方查看处理进度。';
    },event.currentTarget.querySelector('button[type=submit]'));};
    $('coord-global').onclick=()=>run(async()=>{
      await request('/coordination/settings',{request_id:uid(),paused:!paused,reason:paused?'工作人员启用':'工作人员暂停'});
      await refresh();
    },$('coord-global'));
  }
  if(caregiver) {
    $('coord-title').textContent='我的协调消息';
    $('coord-return').textContent='返回我的排班';
    $('coord-return').href='/workflow/caregiver';
  }
  $('coord-refresh').onclick=()=>run(async()=>{
    const submission=selectedChangeSubmission, view=changeViewRequest;
    await refresh();
    if(submission&&view===changeViewRequest)await openChanges(submission);
  },$('coord-refresh'));
  run(async()=>{
    await refresh();
    const params=new URLSearchParams(location.search),submissionId=params.get('submission_id'),caseId=params.get('case_id');
    if(!caregiver&&submissionId){
      await openChanges(submissionId);
      $('coord-changes').scrollIntoView({block:'start'});
    }else if(caseId){
      await openCase(caseId);
    }else if(staff&&location.hash==='#coord-manual-queue'){
      await showManualQueue();
      $('filter-tools').open=true;
      $('coord-manual-queue').focus();
    }else if(staff&&location.hash==='#coord-change-review-queue'){
      $('coord-change-review-queue').scrollIntoView({block:'start'});
      $('coord-change-review-title').focus({preventScroll:true});
    }else if(staff){
      const rows=$('coord-list').querySelectorAll('[data-case-id]');
      if(rows.length===1)await show(rows[0].dataset.caseId);
    }
  });
})();
