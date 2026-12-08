'use strict';
function renderCareService(){
  populateSelect('care-service-assignment',(state.assignments||[]).filter(a=>a.duty==='执行护理'&&['COMMITTED','IN_PROGRESS','PAUSED'].includes(a.status)),'assignment_id',a=>a.elder_name+' / '+a.items.join('、')+' / '+date(a.start,true));
  careServiceSelection();
}
function careServiceSelection(){
  const a=state.assignments.find(a=>a.assignment_id===$('care-service-assignment').value), finishing=a&&a.status!=='COMMITTED';
  $('care-finish-fields').hidden=!finishing;$('care-service-submit').disabled=!a;
  careServiceLabels(a,finishing);
  $('care-service-time').value=localInput(new Date(now()).toISOString());
  $('care-service-items').replaceChildren(node('legend','实际完成项目'));
  for(const item of a?.items||[]){const label=node('label',undefined,'field'),input=node('input');input.type='checkbox';input.value=item;label.append(input,document.createTextNode(' '+item));$('care-service-items').append(label);}
  $('care-service-note').value='';$('care-completion').value='COMPLETE';
}
function careServiceLabels(a,finishing){
  const overdue=a&&completionUnknown(a);
  $('care-service-time-label').textContent=finishing?'实际结束时间':'实际开始时间';
  $('care-service-submit').textContent=overdue?(finishing?'补充完工':'补录开始服务'):(finishing?'提交完工':'到场并开始服务');
  $('care-service-hint').textContent=overdue?'已到约定结束时间，完成情况待核实。请按真实发生时间补充记录；尚未记录开始的，先补录实际开始，再补充完工情况。':a?(finishing?'提交后等待老人或有效代理确认；未全部完成会转交管理员核实。':'请在实际到场后开始服务。'):'暂无可操作的本人执行服务。';
}
$('care-service-assignment').onchange=careServiceSelection;
const myOpenInvitations=()=>(state.pending_confirmations||[]).filter(x=>new Date(x.expires_at).getTime()>now());
const myReplyCurrent=x=>x.decision!=='UNKNOWN'&&new Date(x.reply_valid_until).getTime()>now();
$('care-service-form').onsubmit=async e=>{
  e.preventDefault();const a=state.assignments.find(a=>a.assignment_id===$('care-service-assignment').value);if(!a)return;
  await action(async()=>{
    await api('/caregiver/services/events',{event_id:uid(),assignment_id:a.assignment_id,expected_version:a.service_version,type:a.status==='COMMITTED'?'START':'FINISH',occurred_at:$('care-service-time').value+':00+08:00',completion:$('care-completion').value,items:[...$('care-service-items').querySelectorAll('input:checked')].map(i=>i.value),note:$('care-service-note').value});await refresh();
  },e.submitter,a.status==='COMMITTED'?'已记录开始服务。':'已提交完工，请等待站点核实确认。');
};
function personalCompletionStatus(assignment, status){
  const closure=assignment.closure_status;
  const hint={
    PENDING_CONFIRMATION:'请等待站点联系老人或授权代理确认。',
    NEEDS_REVIEW:'站点正在核实实际完成情况。',
    CLOSED_INCOMPLETE:'这次服务已结案，无需填写合作意愿。',
  }[closure];
  const note=assignment.completion_history?.at(-1)?.note||assignment.completion_note;
  return stacked(labels[status]||status,[hint,note].filter(Boolean).join(' '));
}
function renderMySchedule(preserveDraft=false){
  const profile=state.intake[0],a=state.account;
  $('caregiver-greeting').textContent=(profile?.data.name||a.username)+'，这是您的排班';
  $('connection-label').textContent=a.username;$('sidebar-site').textContent='个人工作台';
  renderMyConfirmations();
  const day=v=>new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date(v));
  const today=day(state.server_time),active=x=>['COMMITTED','IN_PROGRESS','PAUSED'].includes(x.status)||['PENDING_CONFIRMATION','NEEDS_REVIEW'].includes(x.closure_status);
  const todayRows=state.assignments.filter(x=>active(x)&&day(x.start)<=today&&day(x.end)>=today);
  $('my-today').textContent=todayRows.length;
  $('my-upcoming').textContent=state.assignments.filter(x=>x.status==='COMMITTED').length;
  $('my-active').textContent=state.assignments.filter(x=>['IN_PROGRESS','PAUSED'].includes(x.status)).length;
  $('my-completed').textContent=state.assignments.filter(x=>x.closure_status==='CONFIRMED').length;
  const filter=$('my-filter').value;
  const rows=filter==='today'?todayRows:state.assignments.filter(x=>filter==='all'||(filter==='history'?!active(x):active(x)));
  table('my-assignments',['服务时间','服务对象','服务内容','服务地点','我的职责','状态','操作'],rows.map(x=>[stacked(date(x.start),date(x.end)+' 结束'),x.elder_name,x.items.join('、'),x.location,x.duty,personalCompletionStatus(x,assignmentStatus(x)),
    x.duty==='执行护理' && ['COMMITTED','IN_PROGRESS','PAUSED'].includes(x.status)
      ? routeLink('my-schedule',x.status==='COMMITTED'?(completionUnknown(x)?'补录开始时间':'记录到场'):(completionUnknown(x)?'补录完工':'提交完工'),'text-link','record',{assignment:x.assignment_id})
      : '—']),'暂无服务安排','站点正式锁定您的排班后，安排会在这里显示。可点击右上角刷新查看最新安排。');
  if(!preserveDraft)renderCareService();
  else {const selected=state.assignments.find(a=>a.assignment_id===$('care-service-assignment').value);careServiceLabels(selected,selected&&selected.status!=='COMMITTED');}
  $('my-assignments').querySelectorAll('tbody tr').forEach(row=>[...row.children].forEach((cell,i)=>cell.dataset.label=['服务时间','服务对象','服务内容','服务地点','我的职责','状态','操作'][i]));
  if(myOpenInvitations().some(item=>!myReplyCurrent(item))){
    const box=node('p','有排班建议等您答复。','form-notice');
    box.append(' ',routeLink('my-schedule','查看待我确认','text-link','confirmations'));
    $('my-assignments').prepend(box);
  }
  if(!profile){const box=node('p','请先完善个人资料，提交站点审核后才能参与排班。','form-notice');box.append(routeLink('workers','去完善资料 →'));$('my-assignments').prepend(box);}
}
function renderMyConfirmations(){
  renderScheduleInvitations($('my-confirmations'),false);
}
function renderFamilySchedule(){
  const count=$('family-invitation-count');
  const unread=myOpenInvitations().filter(x=>!myReplyCurrent(x)).length;
  count.hidden=!unread;count.textContent=unread;
  renderScheduleInvitations($('family-confirmations'),true);
  table('family-schedules',['服务时间','服务对象','服务内容','服务地点','护理人员','状态'],
    (state.family_schedules||[]).map(x=>[stacked(date(x.start),date(x.end)+' 结束'),x.elder_name,x.items.join('、'),
      x.location,x.workers.join('、'),personalCompletionStatus(x,x.closure_status||x.status)]),'暂无正式安排','双方接受且系统核对通过后，会在这里显示。');
}
document.addEventListener('workbench:navigate',()=>{
  if(connected&&navigation.currentPage==='family-schedule')renderFamilySchedule();
});
function renderScheduleInvitations(box,family){
  box.replaceChildren();
  const rows=myOpenInvitations();
  if(!rows.length){box.append(node('p','暂无待确认安排。站点生成排班建议后，与您有关的安排会出现在这里。','muted'));return;}
  for(const x of rows){
    const card=node('section',undefined,'confirmation-row schedule-invitation');
    card.append(node('strong',x.elder_name+' · '+(family?(x.mode==='PROXY'?'由您代为确认':'由您本人确认'):x.duty)),
      node('p',date(x.start)+' — '+date(x.end)),node('p','地点：'+x.location+' · 服务：'+x.items.join('、')));
    if(family)card.append(node('p','护理人员：'+x.workers.join('、')));
    card.append(node('p','答复截止：'+date(x.expires_at)));
    const replied=myReplyCurrent(x);
    const decision=replied?({ACCEPT:'已接受，等待其他人答复或系统复核',BACKUP:'仅作备用',DECLINE:'已拒绝',CONDITIONAL:'附条件答复，待协调'}[x.decision]||x.decision)
      :x.reply_valid_until&&new Date(x.reply_valid_until).getTime()<=now()?'原答复已过期，请重新确认':'未回复';
    card.append(node('p','本次答复：'+decision));
    async function reply(decision,condition){
      const body={request_id:uid(),proposal_id:x.proposal_id,proposal_version:x.proposal_version,task_id:x.task_id,decision,condition};
      if(!family)Object.assign(body,{kind:'WORKER',person_id:state.account.worker_id,mode:'SELF',valid_until:x.expires_at});
      await api(family?'/family/confirm':'/caregiver/confirm',body);
      await refresh();
    }
    const actions=node('div',undefined,'consent-actions');
    for(const [decision,label] of [['ACCEPT','接受本次安排'],['DECLINE','拒绝本次安排']]){
      const button=node('button',label,'btn '+(decision==='ACCEPT'?'btn-primary':'btn-secondary'));
      button.onclick=()=>action(()=>reply(decision),button,decision==='ACCEPT'?'已接受。请在服务安排中查看最终结果。':'已记录拒绝，站点将跟进。');
      actions.append(button);
    }
    const conditional=node('details'), condition=node('textarea'), sendCondition=node('button','提交附条件答复','btn btn-secondary');
    condition.required=true;condition.maxLength=1000;sendCondition.type='button';
    sendCondition.onclick=()=>{
      if(!condition.reportValidity())return;
      return action(()=>reply('CONDITIONAL',condition.value.trim()),sendCondition,'附条件答复已提交，站点将进一步核实。');
    };
    conditional.append(node('summary','附条件接受'),formLabel('可接受安排的条件',condition),sendCondition);
    if(replied){
      const revise=node('details');revise.append(node('summary','修改答复'),actions,conditional);card.append(revise);
    }else card.append(actions,conditional);
    box.append(card);
  }
}
document.addEventListener('workbench:state',()=>{
  if(portalOf(navigation.currentPage)==='elder')renderFamilySchedule();
});
$('my-filter').onchange=renderMySchedule;
function renderPersonalFeedback(){
  const portal=portalOf(navigation.currentPage);
  if(!['caregiver','elder'].includes(portal))return;
  const box=$(portal==='caregiver'?'care-service-feedback':'family-service-feedback');
  box.replaceChildren();
  const services=state.service_feedback||[];
  const progress=portal==='caregiver'?routeLink('my-schedule','查看服务进度','btn btn-secondary','assignments',{work:'progress'}):
    routeLink('family-schedule','查看服务进度','btn btn-secondary',undefined,{work:'progress'});
  const guidance=node('div',undefined,'toolbar');
  if(!services.length){
    guidance.append(node('p','站点确认服务已全部完成后，即可在这里填写合作意愿。'));
  }
  guidance.append(progress);
  box.append(guidance);
  const reviewLabels={PENDING_REVIEW:'已提交，待站点核查',VERIFIED:'站点已核查',REJECTED:'核查未通过，可重新提交'};
  for(const service of services){
    const card=node('section',undefined,'confirmation-row');
    const participant=portal==='caregiver'?service.elder_name:service.worker_name;
    const title=[participant,service.items.join('、')].filter(Boolean).join(' · ');
    card.append(node('h3',title||'已执行服务'),node('p','实际结束时间 '+date(service.ended_at)));
    if(service.receipt){
      const receipt=service.receipt;
      card.append(node('p',reviewLabels[receipt.review_state]+' · '+feedbackAnswerLabels[receipt.answer]),
        node('p','回执编号 '+receipt.id,'muted'));
    }
    if(!service.receipt||service.receipt.review_state==='REJECTED'){
      const form=node('form'),answer=node('select'),submit=node('button','提交反馈','btn btn-primary');
      answer.required=true;
      answer.append(new Option('请选择',''),...Object.entries(feedbackAnswerLabels).map(([value,label])=>new Option(label,value)));
      submit.type='submit';
      form.append(formLabel('您愿意继续与对方合作吗？',answer),submit);
      form.onsubmit=event=>{
        event.preventDefault();
        if(!answer.value)return;
        return action(async()=>{
          await saveEvidence('/service-feedback/submissions',{service_id:service.service_id,expected_version:service.expected_version,
            worker_id:service.worker_id,source:service.source,answer:answer.value,question_version:'1'});
          await refresh();
        },submit,'反馈已提交，站点核查后可查看结果。');
      };
      card.append(form);
    }
    box.append(card);
  }
}
document.addEventListener('workbench:state',renderPersonalFeedback);
$('account-logout').onclick=async()=>{
  if(await action(()=>api('/auth/logout',{}),$('account-logout'),''))location.href=portalOf(navigation.currentPage)==='elder'?'/workflow/elder/login':'/workflow/login';
};
function fillMyProfile(){
  if(state.account&&navigation.currentPage==='workers'&&state.intake[0]&&!editingWorker)editSubmission(state.intake[0]);
}
document.addEventListener('workbench:navigate',fillMyProfile);
function renderAccountTargets(){
  if(portalOf(navigation.currentPage)!=='admin')return;
  const select=$('account-worker'),old=select.value;
  const people=new Map((state.intake||[]).filter(r=>r.kind==='WORKER').map(r=>[r.entity_id,r.data.name]));
  for(const [id,w] of Object.entries(state.snapshot?.workers||{}))if(!people.has(id))people.set(id,w.name||id);
  const onlyPending=navigation.currentPage==='settings' && navigation.currentSection==='accounts' &&
    new URLSearchParams(location.search).get('work')==='unbound';
  const ids=onlyPending?workersNeedingAccounts():[...people.keys()];
  const context=$('account-work-context');
  context.hidden=!onlyPending;
  if(onlyPending)context.replaceChildren(
    ids.length?'为排班草案中等待本人确认的护工开通账号。 ':'当前没有等待开通账号的护工。 ',
    routeLink('settings','查看全部人员档案','text-link','accounts'));
  select.replaceChildren(new Option('请选择人员档案',''),...ids.map(id=>new Option((people.get(id)||id)+'（'+id+'）',id)));
  select.value=ids.includes(old)?old:onlyPending&&ids.length===1?ids[0]:'';
}
document.addEventListener('workbench:navigate',renderAccountTargets);
document.addEventListener('workbench:state',()=>{
  fillMyProfile();
  $('account-logout').hidden=!['caregiver','elder'].includes(portalOf(navigation.currentPage))||!state.account;
  if(portalOf(navigation.currentPage)==='elder'&&state.account){$('connection-label').textContent=state.account.username;$('sidebar-site').textContent='我的护理需求';}
  renderAccountTargets();
});
$('create-worker-account').onsubmit=async e=>{
  e.preventDefault();await action(async()=>{
    await api('/auth/create-caregiver',{username:$('account-username').value,password:$('account-password').value,worker_id:$('account-worker').value});
    $('create-worker-account').reset();
    await refresh();
  },e.submitter,'护工账号已开通并绑定，请将账号信息交给本人。');
};

// Account defaults are separate from the values on each submitted request.
const familyDefaultFields={'request-elder':'elder_name','request-contact':'contact_name','request-phone':'phone',
  'request-source':'submitted_by','request-relationship':'relationship','request-location':'location'};
let defaultsAccount=null,profileFormVersion=null;
function applyFamilyDefaults(previous=null){
  if(portalOf(navigation.currentPage)!=='elder'||editingRequest||!state.basic_profile)return;
  for(const [id,key] of Object.entries(familyDefaultFields)){
    if(!$(id).value||$(id).value===(previous?.[key]??(id==='request-source'?'SELF':null)))$(id).value=state.basic_profile[key]||'';
  }
  requestIdentity();
}
function renderFamilyProfile(){
  if(portalOf(navigation.currentPage)!=='elder'||!state.account)return;
  const profile=state.basic_profile;
  CareFamilyProfile.toggle('basic-',true);
  $('family-profile-summary').textContent=profile?profile.elder_name+' · '+profile.contact_name+' · '+profile.phone:'请补充基本资料，之后发布需求会自动带入。';
  if(profileFormVersion!==(profile?.version||0)){
    CareFamilyProfile.fill('basic-',profile||{});profileFormVersion=profile?.version||0;
    $('family-profile-panel').open=navigation.currentSection==='profile'||!profile;
  }
  if(defaultsAccount!==state.account.id){applyFamilyDefaults();defaultsAccount=state.account.id;}
}
document.addEventListener('workbench:state',renderFamilyProfile);
document.addEventListener('workbench:navigate',()=>{renderFamilyProfile();if(navigation.currentPage==='requests'&&navigation.currentSection==='profile')$('family-profile-panel').open=true;});
$('family-profile-form').onsubmit=e=>{e.preventDefault();action(async()=>{
  const previous=state.basic_profile;
  await api('/family/profile',{request_id:uid(),expected_version:profileFormVersion,basic_profile:CareFamilyProfile.read('basic-')});
  await refresh();applyFamilyDefaults(previous);$('family-profile-panel').open=false;
},e.submitter,'基本资料已保存，下次发布需求会自动带入。');};
