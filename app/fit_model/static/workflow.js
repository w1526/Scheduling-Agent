'use strict';

const $ = id => document.getElementById(id);
const navigation = window.CareNavigation.create({icon, isBusy: () => busy});
const {navigate, pageFromPath, portalOf, pagePaths} = navigation;
const labels = {COMMITTED:'待服务',IN_PROGRESS:'服务中',PAUSED:'已暂停',COMPLETED:'已结束',CANCELLED:'已取消',REPLACED:'已替换',PROPOSED:'待确认',INVALIDATED:'已失效',PENDING:'待处理',DELIVERED:'已处理',FAILED:'处理失败',ACCEPT:'接受本次',BACKUP:'仅作备用',DECLINE:'拒绝',UNKNOWN:'未回复',EXPIRED:'已过期'};
Object.assign(labels,{PENDING_CONFIRMATION:'待确认完成',NEEDS_REVIEW:'待核实',CONFIRMED:'已完成',CLOSED_INCOMPLETE:'未全部完成结案'});
function serviceStatus(s){return s?.closure_status||s?.status;}
function completionUnknown(a){return ['COMMITTED','IN_PROGRESS','PAUSED'].includes(a.status)&&new Date(a.end).getTime()<=now();}
function arrivalUnknown(a){return a.status==='COMMITTED' && new Date(a.start).getTime()<=now() && !completionUnknown(a);}
function assignmentStatus(a){return completionUnknown(a)?'COMPLETION_UNKNOWN':serviceStatus(state.services.find(s=>s.assignment_id===a.assignment_id))||a.closure_status||a.status;}
labels.COMPLETION_UNKNOWN='完成情况待核实';
let state = {revision:0, snapshot:null, assignments:[], services:[], proposals:[], confirmations:[], outbox:[]};
let proposal = null, selectedProposalId = '', connected = false, busy = false;
let snapshotDirty = false, readAt = Date.now();
const selectedAssignments = new Set(), confirmationDrafts = new Map();
Object.assign(labels,{AT_LOCATION:'在某地点',IN_TRANSIT:'在途中',SERVING:'服务中'});
const uid = () => crypto.randomUUID();
const tasks = () => (state.snapshot?.tasks || []).filter(e=>!e.closed);
const candidateTasks = () => tasks().filter(e=>new Date(e.fit_input.task.time_window.start).getTime()>now());
const taskOf = id => (state.snapshot?.tasks || []).find(e => e.fit_input.task.task_id === id)?.fit_input.task;
const now = () => state.server_time ? new Date(state.server_time).getTime() + Date.now() - readAt : Date.now();
const validProposal = p => p?.status === 'PROPOSED' && new Date(p.result.expires_at).getTime() > now() &&
  p.result.assignments.every(a=>new Date(a.start).getTime()>=now());
const selectedRecord = () => state.proposals.find(p => p.proposal_id === selectedProposalId);
const proposalUsable = () => validProposal(selectedRecord());
const pendingProposals = () => state.proposals.filter(validProposal);
const isAutomaticDraft = id => state.intake?.some(r=>r.automation?.status==='PROPOSED'&&r.automation.proposal_id===id);

function node(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}
function icon(name) {
  const e = document.createElementNS('http://www.w3.org/2000/svg','svg');
  e.setAttribute('class','icon'); e.setAttribute('aria-hidden','true');
  const use = document.createElementNS(e.namespaceURI,'use'); use.setAttribute('href','#i-'+name); e.append(use); return e;
}
function routeLink(page, text, cls = 'text-link', section, params) {
  const a = node('a', text, cls);
  const search = params ? '?' + new URLSearchParams(params) : '';
  a.href = pagePaths[page] + search + (section ? '#' + section : '');
  a.dataset.page = page;
  a.dataset.search = search;
  if (section) a.dataset.section = section;
  return a;
}
function actionMessage(text, ...links) {
  const result = document.createDocumentFragment();
  result.append(text, ...links.flatMap(link => [' ', link]));
  return result;
}
const proposalParams = id => id ? {proposal: id} : undefined;
function changeLink() {
  const link = node('a','核对待重审的需求变更','text-link');
  link.href = '/workflow/admin/coordination#coord-change-review-queue';
  return link;
}
function empty(id, title, description, page, text) {
  const box = node('div', undefined, 'empty-state'), circle = node('div', undefined, 'empty-icon');
  circle.append(icon('calendar')); box.append(circle, node('strong',title), node('p',description));
  if (page) box.append(routeLink(page,text || '前往处理 →'));
  $(id).replaceChildren(box);
}
const tablePages = new Map();
const collectionPages = new Map();
function pageCollection(id,size=1){
  const box=$(id),items=[...box.children];if(items.length<=size)return;
  const total=Math.ceil(items.length/size);let page=Math.min(collectionPages.get(id)||0,total-1);
  const pager=node('nav',undefined,'list-pagination');pager.setAttribute('aria-label','确认记录分页');
  const info=node('span'),previous=node('button','上一条','btn btn-secondary'),next=node('button','下一条','btn btn-secondary');
  previous.type=next.type='button';info.setAttribute('role','status');pager.append(info,previous,next);box.append(pager);
  function draw(){collectionPages.set(id,page);items.forEach((item,i)=>item.hidden=i<page*size||i>=(page+1)*size);info.textContent=`共 ${items.length} 条 · 第 ${page+1} / ${total} 页`;previous.disabled=page===0;next.disabled=page===total-1;}
  previous.onclick=()=>{page--;draw();};next.onclick=()=>{page++;draw();};draw();
}
function table(id, headers, rows, emptyText = '暂无记录', description = '完成相关操作后，记录将在这里显示。') {
  if (!rows.length) { empty(id,emptyText,description); return; }
  const t = node('table'), head = node('thead'), hr = node('tr'), body = node('tbody');
  headers.forEach(h => { const th=node('th',h); th.scope='col'; hr.append(th); }); head.append(hr);
  const pageSize=4,total=Math.ceil(rows.length/pageSize),param='list_'+id;
  const saved=Number(new URLSearchParams(location.search).get(param) ?? tablePages.get(id) ?? 0);
  let page=Number.isFinite(saved)?Math.max(0,Math.min(total-1,Math.floor(saved))):0;
  function draw(focus=false){
    tablePages.set(id,page);body.replaceChildren();
    rows.slice(page*pageSize,(page+1)*pageSize).forEach(row=>{const tr=node('tr');row.forEach((value,i)=>{const td=node('td');td.dataset.label=headers[i];value instanceof Node?td.append(value):td.textContent=String(value??'—');tr.append(td);});body.append(tr);});
    t.replaceChildren(head,body);$(id).replaceChildren(t);
    if(total>1){
      const pager=node('nav',undefined,'list-pagination');pager.setAttribute('aria-label',headers[0]+'列表分页');
      const info=node('span',`共 ${rows.length} 条 · 第 ${page+1} / ${total} 页`);info.setAttribute('role','status');
      const previous=node('button','上一页','btn btn-secondary'),next=node('button','下一页','btn btn-secondary');
      previous.type=next.type='button';previous.disabled=page===0;next.disabled=page===total-1;
      for(const [button,delta] of [[previous,-1],[next,1]])button.onclick=()=>{
        page+=delta;const url=new URL(location.href);url.searchParams.set(param,String(page));history.replaceState(history.state,'',url);draw(true);
      };
      pager.append(info,previous,next);$(id).append(pager);
    }
    if(focus)$(id).focus({preventScroll:true});
  }
  $(id).classList.add('scroll');$(id).tabIndex=0;$(id).setAttribute('aria-label',headers.join('、'));draw();
}
function badge(value, text) {
  const color = ['PROPOSED','PENDING','BACKUP','PAUSED','PENDING_CONFIRMATION','NEEDS_REVIEW','COMPLETION_UNKNOWN'].includes(value) ? 'amber' : ['IN_PROGRESS','COMMITTED'].includes(value) ? 'blue' : ['CANCELLED','REPLACED','INVALIDATED','UNKNOWN','EXPIRED','CLOSED_INCOMPLETE'].includes(value) ? 'gray' : ['DECLINE','FAILED'].includes(value) ? 'red' : '';
  return node('span', text || labels[value] || value, 'status-badge '+color);
}
function stacked(title, subtitle) {const e=node('div'); e.append(node('span',title,'primary-text'));if(subtitle)e.append(node('small',subtitle));return e;}
function date(value, compact = false) {
  if (!value) return '—';
  const d = new Date(value); if (Number.isNaN(d.getTime())) return String(value);
  return new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',...(compact ? {} : {year:'numeric'}),hour12:false}).format(d);
}
function localInput(value) {
  if (!value) return '';
  const p=new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date(value));
  return p.replace(' ','T');
}
function timeRange(a) {return date(a.start,true)+' – '+date(a.end,true).split(' ').pop();}
function personnelAssignmentText(assignment, {showConflicts=true}={}) {
  const window=assignment.actual_start?
    '实际开始 '+date(assignment.actual_start)+' · 预计结束 '+date(assignment.expected_actual_end):timeRange(assignment);
  return [assignment.task_id,labels[assignment.status]||assignment.status,window,
    showConflicts&&assignment.availability_conflict&&'可用时段未覆盖',
    showConflicts&&assignment.qualification_expires_before_end&&'资格有效期不足'].filter(Boolean).join(' · ');
}
function workerNames() {
  const names=new Map();
  for(const entry of tasks())for(const w of entry.fit_input.workers||[])if(w.name?.trim())names.set(w.worker_id,w.name.trim());
  for(const r of state.intake||[])if(r.kind==='WORKER'&&r.data?.name?.trim()&&!names.has(r.entity_id))names.set(r.entity_id,r.data.name.trim());
  for(const [id,w] of Object.entries(state.snapshot?.workers||{}))if(w.name?.trim())names.set(id,w.name.trim());
  return names;
}
function workerLabel(id) {
  const names=workerNames(),name=names.get(id);
  if(!name)return '未登记姓名（'+(id||'未知人员')+'）';
  return [...names.values()].filter(n=>n===name).length>1?name+'（'+id+'）':name;
}
function taskSubmission(taskId) {
  return state.intake?.find(r=>r.kind==='TASK'&&r.entity_id===taskId);
}
function taskContact(taskId) {
  const data=taskSubmission(taskId)?.data;
  return [data?.contact_name,data?.phone].filter(Boolean).join(' · ');
}
function elderLabel(taskId) {const t=taskOf(taskId);return t?.elder_name||taskSubmission(taskId)?.data?.elder_name||'未登记姓名（'+(t?.elder_id||'未知老人')+'）';}
// Replace only complete identifiers in prose; retain original IDs in stored data and raw evidence.
function personText(value) {
  const labels=new Map([...workerNames().keys()].map(id=>[id,workerLabel(id)]));
  for(const entry of tasks()){const t=entry.fit_input.task;if(t.elder_id)labels.set(t.elder_id,elderLabel(t.task_id));}
  if(!labels.size)return String(value??'');
  const escape=s=>s.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
  const pattern=new RegExp('(^|[^A-Za-z0-9_-])('+[...labels.keys()].sort((a,b)=>b.length-a.length).map(escape).join('|')+')(?=$|[^A-Za-z0-9_-])','g');
  return String(value??'').replace(pattern,(_,prefix,id)=>prefix+labels.get(id));
}
function displayPeople(value) {
  if(Array.isArray(value))return value.map(displayPeople);
  if(value&&typeof value==='object')return Object.fromEntries(Object.entries(value).map(([key,item])=>{
    if(['worker_id','supervisor_id','person_id'].includes(key))return [{worker_id:'护理人员',supervisor_id:'监督人员',person_id:'确认对象'}[key],personText(item)];
    if(key==='elder_id')return ['服务对象',personText(item)];
    return [key,displayPeople(item)];
  }));
  return typeof value==='string'?personText(value):value;
}
function people(a) {return a.roles.map(r=>workerLabel(r.worker_id)).join('、');}
const evidenceRequests = new Map();
async function api(path, body) {
  let response;
  try {
    // Local management has its own identity; preserve personal cookies for personal portals.
    const portal=portalOf(navigation.currentPage);
    response=await fetch(path,{method:body?'POST':'GET',credentials:portal==='admin'?'omit':'same-origin',headers:{'Content-Type':'application/json','X-Workbench-Portal':portal},body:body?JSON.stringify(body):undefined});
  } catch (error) {
    connected=false;
    $('connection-label').textContent='后台连接中断';
    throw Object.assign(Error('暂时无法连接服务，请检查网络连接后刷新重试；如仍无法连接，请联系站点管理员。'+(body?'请先查看记录，确认本次操作是否已保存，再决定是否重新提交。':'')),{uncertain:true});
  }
  let data;
  try {data=await response.json();} catch {throw Object.assign(Error('后台返回了无法识别的结果，请刷新后核对记录。'+(body?'本次提交结果尚未确认，请先核对是否已保存。':'')),{uncertain:true});}
  $('raw').textContent=portalOf(navigation.currentPage)==='caregiver'?'操作结果请在本人的服务及资料记录中查看。':JSON.stringify(data,null,2);
  if(response.status===401){location.href=portalOf(navigation.currentPage)==='elder'?'/workflow/elder/login':'/workflow/login';throw Error('登录已过期，请重新登录');}
  if(!response.ok){
    throw Object.assign(Error(CareMessages.response(data)),{uncertain:response.status>=500});
  }
  return data;
}
async function saveEvidence(path, fields) {
  const signature=path+' '+JSON.stringify(fields);
  const requestId=evidenceRequests.get(signature)??uid();
  evidenceRequests.set(signature,requestId);
  try {
    await api(path,{...fields,request_id:requestId});
  } catch(error) {
    if(!error.uncertain){evidenceRequests.delete(signature);throw error;}
    const query=new URLSearchParams({request_id:requestId});
    if(path==='/evidence/revoke')query.set('kind',fields.kind);
    const receipt=await api(path+'?'+query).catch(()=>null);
    if(!receipt?.recorded)throw Error('连接中断，暂未确认操作结果。请检查记录，或按原内容重试。');
  }
  evidenceRequests.delete(signature);
}
async function action(fn, trigger, success='操作完成。请核对结果及待处理事项。') {
  if(busy)return false; busy=true;
  trigger?.parentElement?.querySelectorAll(':scope > .action-error').forEach(e=>e.remove());
  if(trigger)trigger.disabled=true;
  $('status').hidden=false;$('status').className='busy';$('status').textContent='处理中…';
  try {const result=await fn(),message=typeof success==='function'?success(result):success;$('status').className='';$('status').replaceChildren(message || '');$('status').hidden=!message;return true;}
  catch(error){
    const message='操作未完成：'+personText(CareMessages.local(error.message));
    $('status').hidden=false;$('status').className='error';$('status').textContent=message;
    if(trigger?.isConnected){const alert=node('p',message,'action-error form-errors');alert.setAttribute('role','alert');trigger.after(alert);alert.scrollIntoView({block:'nearest'});}
    return false;
  }
  finally{busy=false;if(trigger)trigger.disabled=false;updateAvailability();}
}
function bind(id, fn, success) {$(id).onclick=event=>{if(validateAction(id))return action(fn,event.currentTarget,success);};}

// Shared field feedback for static forms, dynamic rows and button-driven actions.
let fieldErrorSequence=0;
function fieldName(control){
  const label=control.closest('label');
  return [...(label?.childNodes||[])].filter(n=>n.nodeType===Node.TEXT_NODE||n.nodeName==='SPAN'&&!n.classList.contains('field-error')).map(n=>n.textContent).join('').replace(/\*/g,'').trim()||control.getAttribute('aria-label')||'此项';
}
function clearFieldError(control){
  const id=control.dataset.validationError;if(!id)return;
  document.getElementById(id)?.remove();
  const ids=(control.getAttribute('aria-describedby')||'').split(' ').filter(v=>v&&v!==id);
  if(ids.length)control.setAttribute('aria-describedby',ids.join(' '));else control.removeAttribute('aria-describedby');
  control.removeAttribute('aria-invalid');delete control.dataset.validationError;
}
function validateControls(controls,focus=true){
  let first=null;
  for(const control of controls){
    clearFieldError(control);if(!control.willValidate)continue;
    const missing=control.required&&(control.type==='checkbox'?!control.checked:!control.value.trim());
    if(!missing&&control.validity.valid)continue;
    const label=fieldName(control),message=missing?(control.type==='checkbox'?'请勾选确认：':'请填写或选择“')+label+(control.type==='checkbox'?'。':'”。'):label+'：'+control.validationMessage;
    const error=node('span',message,'field-error');error.id='validation-error-'+(++fieldErrorSequence);
    control.dataset.validationError=error.id;control.setAttribute('aria-invalid','true');
    control.setAttribute('aria-describedby',[control.getAttribute('aria-describedby'),error.id].filter(Boolean).join(' '));
    error.setAttribute('role','alert');(control.closest('label')||control.parentElement).append(error);first ||= control;
  }
  if(first&&focus){
    for(let p=first.parentElement;p;p=p.parentElement)if(p.tagName==='DETAILS')p.open=true;
    document.dispatchEvent(new CustomEvent('workbench:reveal-field',{detail:{control:first}}));
    first.focus({preventScroll:true});first.scrollIntoView({block:'nearest'});
    $('status').hidden=false;$('status').className='error';$('status').textContent='尚未提交，请修改标出的字段。';
  }
  return !first;
}
function requireFields(ids){return ids.map(id=>{const control=$(id);control.required=true;return control;});}
requireFields(['feedback-service','feedback-worker','evidence-version','evidence-ref','standard','review-reason']);
function validateAction(id){
  const base=['feedback-service','feedback-worker','evidence-version','evidence-ref'];
  if(id==='feedback')return validateControls(['feedback-service','feedback-worker','answer'].map($));
  if(id==='review')return validateControls(requireFields([...base,'standard','review-reason']));
  if(id==='publish')return validateControls([$('publication-reason')]);
  if(id==='cancel')return validateControls(requireFields(['cancel-reason']));
  return true;
}
document.addEventListener('submit',event=>{
  if(event.target.id==='worker-form'||event.target.hasAttribute('data-progressive-form'))return;
  if(!validateControls([...event.target.elements].filter(c=>c.matches('input,select,textarea')))){event.preventDefault();event.stopImmediatePropagation();}
},true);
for(const type of ['input','change'])document.addEventListener(type,event=>{
  if(event.target.dataset?.validationError)validateControls([event.target],false);
});
document.addEventListener('reset',event=>event.target.querySelectorAll('[data-validation-error]').forEach(clearFieldError));
document.querySelectorAll('form').forEach(form=>form.noValidate=true);
function updateAvailability() {
  const publishable=[...(state.feedback?.evidence||[]),...(state.feedback?.fulfillment||[])];
  $('publish').disabled=busy||!publishable.some(record=>!record.published);
  $('fit').disabled=busy || !candidateTasks().some(e=>e.fit_input.task.task_id===$('fit-task').value);
  $('load-comparison-runs').disabled=busy||!comparisonTaskId;
  $('compare-calculations').disabled=busy||comparisonRuns.length<2;
  $('commit').disabled=busy || !proposalUsable() || !proposal?.assignments.length || Boolean(selectedRecord()?.confirmation_blockers?.length);
  $('replan').disabled=selectedAssignments.size===0;
  $('cancel').disabled=selectedAssignments.size===0;
  const hasEvidenceTarget=Boolean($('feedback-service').value && $('feedback-worker').value);
  $('feedback').disabled=!hasEvidenceTarget;
  $('review').disabled=!hasEvidenceTarget;
}
async function refresh() {
  const personal=portalOf(navigation.currentPage)==='caregiver';
  const next=await api(personal?'/caregiver/state':portalOf(navigation.currentPage)==='elder'?'/family/state':portalOf(navigation.currentPage)==='home'?'/public/state':'/system/state');
  state=personal?{revision:0,snapshot:null,services:[],proposals:[],confirmations:[],outbox:[],audit_count:0,...next}:next;
  readAt=Date.now();
  if(personal){connected=true;renderMySchedule();document.dispatchEvent(new CustomEvent('workbench:state'));return;}
  connected=true;
  $('connection-label').textContent='本机工作台';
  $('site').textContent=(state.site_id || '尚未导入')+' · 资料版本 '+state.revision;
  $('sidebar-site').textContent=state.site_id || '护理服务工作台';$('audit-count').textContent=state.audit_count+' 条';
  if(!snapshotDirty && state.snapshot){$('snapshot').value=JSON.stringify(state.snapshot,null,2);$('snapshot-hint').textContent='当前已保存的站点资料 · 版本 '+state.revision;}
  for(const id of selectedAssignments)if(!state.assignments.some(a=>a.assignment_id===id && a.status==='COMMITTED'))selectedAssignments.delete(id);
  syncProposals();renderTasks();renderAssignments();renderServices();renderAdminTodos();renderQuotes();updateAvailability();
  document.dispatchEvent(new CustomEvent('workbench:state'));
}
function renderSchedulingQueues() {
  const automaticDrafts = pendingProposals().filter(p=>p.result.assignments.length && isAutomaticDraft(p.proposal_id));
  const automaticNotice = $('automatic-draft-notice');
  automaticNotice.hidden = !automaticDrafts.length;
  automaticNotice.replaceChildren();
  if (automaticDrafts.length) automaticNotice.append(
    `已有 ${automaticDrafts.length} 份自动生成的排班草案。 `,
    routeLink('schedule','查看自动排班草案','text-link','drafts',proposalParams(automaticDrafts.at(-1).proposal_id)));

  const automation = pendingAutomation();
  table('automation-queue',['需求','自动排班状态','操作'],automation.map(r=>[
    stacked(r.data.elder_name,r.entity_id),r.automation.failure_reason||r.automation.message,
    routeLink('review-detail','查看原因并处理','text-link',undefined,{submission:r.submission_id})]),'当前没有自动排班待处理的需求');
  return automation;
}

const needsElderReply = item => item.kind === 'ELDER' && ['MISSING','EXPIRED','RESPONDENT_CHANGED'].includes(item.reason);
const needsConfirmationIntervention = item => !needsElderReply(item) &&
  item.reason !== 'REQUEST_CHANGE_PENDING' && !(item.kind === 'WORKER' && item.reason === 'MISSING');

function unassignedTasks() {
  const assigned = new Set(state.assignments.filter(a=>!['CANCELLED','REPLACED'].includes(a.status)).map(a=>a.task_id));
  return tasks().filter(entry=>!assigned.has(entry.fit_input.task.task_id));
}

function pendingScheduling(drafts, automation) {
  const covered = new Set(drafts.flatMap(draft=>draft.result.assignments.map(a=>a.task_id)));
  const automatic = new Set(automation.map(request=>request.entity_id));
  for (const request of state.intake||[]) {
    if (['QUEUED','RUNNING'].includes(request.automation?.status)) automatic.add(request.entity_id);
  }
  return unassignedTasks().filter(entry=>{
    const task=entry.fit_input.task;
    const started=new Date(task.time_window.start).getTime()<=now();
    return new Date(task.time_window.end).getTime()>now() && !entry.pending_request_change &&
      !covered.has(task.task_id) && !automatic.has(task.task_id) && (started || !quoteNeedsAction(task.task_id));
  }).map(entry=>{
    const task=entry.fit_input.task;
    const previous=state.proposals.findLast(draft=>draft.result.assignments.some(a=>a.task_id===task.task_id));
    const refusal=previous && (state.confirmations||[]).findLast(reply=>reply.proposal_id===previous.proposal_id &&
      reply.task_id===task.task_id && reply.decision==='DECLINE');
    const reason=refusal ? (refusal.kind==='WORKER'?'护工已拒绝':'老人侧已拒绝') :
      previous?.status==='INVALIDATED' ? '原草案已失效' :
      previous && !validProposal(previous) && previous.status!=='COMMITTED' ? '原草案已过期或已到开始时间' :
      new Date(task.time_window.start).getTime()<=now() ? '已到最早服务时间，仍未正式安排' : '当前无可确认草案';
    return {task,reason};
  });
}

function assignmentIssues() {
  const active = new Set(state.assignments.filter(a=>['COMMITTED','IN_PROGRESS','PAUSED'].includes(a.status))
    .map(a=>a.assignment_id));
  const issues = new Map();
  function add(id,reason) {
    if (active.has(id)) issues.set(id,[...(issues.get(id)||[]),reason]);
  }
  for (const person of state.personnel||[]) {
    for (const impact of person.affected_assignments||[]) {
      if (impact.availability_conflict) add(impact.assignment_id,workerLabel(person.worker_id)+'的可用时段未覆盖服务');
      if (impact.qualification_expires_before_end) add(impact.assignment_id,workerLabel(person.worker_id)+'的资格有效期不足');
    }
  }
  for (const service of state.services) {
    for (const exception of service.exceptions||[]) add(service.assignment_id,exception.facts);
  }
  return issues;
}

function workersNeedingAccounts() {
  if (!Array.isArray(state.bound_worker_ids)) return [];
  const bound=new Set(state.bound_worker_ids);
  const replies=pendingProposals().flatMap(draft=>draft.confirmation_blockers||[]);
  return [...new Set(replies.filter(reply=>reply.kind==='WORKER' && reply.reason==='MISSING' &&
    state.snapshot?.workers?.[reply.person_id] && !bound.has(reply.person_id)).map(reply=>reply.person_id))];
}

function expiredUnassignedTasks() {
  return unassignedTasks().filter(({fit_input:{task}})=>new Date(task.time_window.end).getTime()<=now());
}

function renderPendingScheduling(entries) {
  table('schedule-pending',['任务 / 老人','可安排的时间','待处理原因','操作'],entries.map(({task,reason})=>{
    const record=taskSubmission(task.task_id);
    const actions=[];
    const beforeStart=new Date(task.time_window.start).getTime()>now();
    if(beforeStart) {
      actions.push(routeLink('tasks','查看人选是否符合要求','text-link','evidence',{task:task.task_id}));
    }
    if(record?.status==='APPROVED') {
      if(beforeStart){
        const change=node('a','办理需求变更','text-link');
        change.href='/workflow/admin/coordination?'+new URLSearchParams({submission_id:record.submission_id});
        actions.push(change);
      } else {
        actions.push(routeLink('review-detail','核对原需求与联系方式','text-link',undefined,{submission:record.submission_id}));
      }
    }
    actions.push(routeLink('archive','关闭不再需要的需求','text-link','closing',{task:task.task_id}));
    return [stacked(task.task_id,elderLabel(task.task_id)),timeRange(task.time_window),reason,actionMessage('',...actions)];
  }),'暂无待安排需求');
}

function renderAdminTodos() {
  const todo = $('todo-list');
  todo.replaceChildren();
  todo.setAttribute('aria-busy', String(!connected));
  $('todo-summary').hidden = true;
  if (!connected) {
    todo.append(node('p','正在读取待办…','todo-empty'));
    return;
  }
  const automation = renderSchedulingQueues();
  const rows = [];
  function addTodo(count, symbol, title, detail, link) {
    if (count) rows.push({count, symbol, title, detail, link});
  }

  const arrival = state.assignments.filter(arrivalUnknown);
  addTodo(arrival.length,'clock','核实到场超时','联系护工确认是否已经到场，按实际情况补录或处理安排。',
    routeLink('services','',undefined,'overdue',{work:'arrival'}));
  const overdue = state.assignments.filter(completionUnknown);
  addTodo(overdue.length,'clock','核实超时服务','联系护工补录实际开始或完工。',
    routeLink('services','',undefined,'overdue',{work:'finish'}));
  const conflicts = assignmentIssues();
  addTodo(conflicts.size,'shield','复核正式安排异常','核实人员资格、可用时段及已记录的服务异常。',
    routeLink('schedule','',undefined,'assignments',{work:'issues'}));
  const completion = pendingCompletions();
  addTodo(completion.length,'check','核实完工与服务异常','核实老人侧的答复，处理异议或未全部完成的服务。',
    routeLink('services','',undefined,'completion',completion.length === 1 ? {service:completion[0].service_id} : undefined));

  const drafts = pendingProposals();
  for (const draft of drafts) {
    const blockers = draft.confirmation_blockers || [];
    const exceptions = new Set(blockers.filter(needsConfirmationIntervention).map(item=>item.task_id));
    addTodo(exceptions.size || Number(draft.auto_commit?.status === 'NEEDS_ATTENTION'),
      'calendar','处理确认或锁定异常','核对拒绝、附条件答复、过期确认或锁定失败。',
      routeLink('confirmations','',undefined,undefined,{proposal:draft.proposal_id,work:'issues'}));
    const elderReplies = blockers.filter(item=>needsElderReply(item) && !exceptions.has(item.task_id));
    if (elderReplies.length) {
      const first = elderReplies[0];
      addTodo(elderReplies.length,'message','代录老人侧排班答复',
        elderReplies.length === 1 ? elderLabel(first.task_id)+' · 核实后登记实际答复。' : '核实老人本人或有效代理的答复后登记。',
        routeLink('confirmations','',undefined,undefined,{proposal:draft.proposal_id, task:first.task_id, reply:'elder'}));
    }
  }
  const accounts=workersNeedingAccounts();
  addTodo(accounts.length,'settings','为待确认的护工开通账号','绑定人员档案，让护工用本人账号答复。',
    routeLink('settings','',undefined,'accounts',{work:'unbound'}));

  if (!state.snapshot) addTodo(1,'settings','启用站点规则','核实并启用站点规则后即可审核和排班。',
    routeLink('review','',undefined,'applications',{work:'setup'}));
  const intake = (state.intake||[]).filter(r=>r.status==='PENDING');
  addTodo(intake.length,'shield','审核护理需求与人员资料','通过已核实的申请，退回需要补充的资料。',
    intake.length===1 ? routeLink('review-detail','',undefined,undefined,{submission:intake[0].submission_id}) :
      routeLink('review','',undefined,'applications',{queue:'pending'}));
  const fees = openQuoteTasks().filter(t=>quoteNeedsAction(t.task_id));
  addTodo(fees.length,'message','落实费用答复','登记报价并核实老人本人或有效代理的答复。',
    routeLink('review','',undefined,'quotes',fees.length ? {quote:fees[0].task_id} : undefined));
  addTodo(state.pending_request_change_count,'shield','重审需求变更','核对当事人提交的变更及其依据。',changeLink());
  if (state.manual_coordination_count) {
    const manual = node('a');
    manual.href = '/workflow/admin/coordination#coord-manual-queue';
    addTodo(state.manual_coordination_count,'message','跟进人工协调个案','核实条件、联系当事人并记录处理结果。',manual);
  }
  addTodo(automation.length,'calendar','处理自动排班异常','核对未生成安排的原因，处理后重新排班。',
    automation.length===1 ? routeLink('review-detail','',undefined,undefined,{submission:automation[0].submission_id}) :
      routeLink('review','',undefined,'automation'));
  const unplanned=pendingScheduling(drafts,automation);
  renderPendingScheduling(unplanned);
  addTodo(unplanned.length,'calendar','处理待安排或重排需求','查看拒绝、草案过期或失效等原因，核实后重新排班。',
    routeLink('schedule','',undefined,'pending'));
  addTodo(expiredUnassignedTasks().length,'list','收尾过期未安排需求','核对过期需求后整理归档。',
    routeLink('archive','',undefined,'closing'));
  const receipts = pendingFeedbackReceipts();
  addTodo(receipts.length,'message','核查已收到的反馈','核实答复人身份、服务关系和答复内容。',
    routeLink('feedback','',undefined,'verification',receipts.length ? {receipt:receipts[0].id} : undefined));
  const fulfillment=pendingFulfillment();
  addTodo(fulfillment.length,'check','核实服务是否按约完成','查看已经结束、还需要核实完成情况的服务。',
    routeLink('feedback','',undefined,'fulfillment',{work:'pending'}));
  const evidence = [...(state.feedback?.evidence||[]), ...(state.feedback?.fulfillment||[])].filter(r=>!r.published).length;
  addTodo(evidence,'check','发布已核查的证据','发布后用于后续匹配。',routeLink('feedback','',undefined,'publish'));

  for (const {count, symbol, title, detail, link} of rows) {
    link.className = 'todo-item';
    const marker = node('span',undefined,'todo-icon');
    const copy = node('div',undefined,'todo-copy');
    const total = node('b',count+' 项');
    marker.append(icon(symbol));
    copy.append(node('strong',title),node('small',detail));
    link.replaceChildren(marker,copy,total,icon('arrow'));
    todo.append(link);
  }
  $('todo-count').textContent = rows.reduce((sum,row)=>sum+row.count,0);
  $('todo-summary').hidden = !rows.length;
  if (!rows.length) todo.append(node('p','当前没有需要人工处理的事项。','todo-empty'));
}

function renderTasks() {
  const available=candidateTasks();
  const query=$('task-search').value.trim().toLowerCase();
  const matching=available.filter(e=>{const t=e.fit_input.task;return [t.task_id,t.elder_id,t.elder_name||'',...(t.items||[])].join(' ').toLowerCase().includes(query);});
  $('task-count').textContent=(query?`${matching.length} / ${available.length}`:available.length)+' 项';
  table('task-list',['任务 / 服务内容','服务对象','可安排的时间','时长'],matching.map(e=>{const t=e.fit_input.task;return[stacked(t.task_id,t.items?.join('、')),stacked(elderLabel(t.task_id),t.elder_id),stacked(date(t.time_window?.start,true),date(t.time_window?.end,true)+' 截止'),t.duration_minutes+' 分钟'];}),available.length?'未找到匹配任务':'暂无可计算候选的任务',available.length?'试试其他任务编号、老人姓名或服务内容。':'受理服务窗口尚未开始的需求后，可在这里查看并计算候选。');
  const select=$('fit-task'),previous=select.value;
  select.replaceChildren(...available.map(e=>{const t=e.fit_input.task,o=node('option',[t.task_id,elderLabel(t.task_id),t.items?.join('、')].filter(Boolean).join(' · '));o.value=t.task_id;return o;}));
  if(!available.length){const o=node('option','暂无未到开始时间的任务');o.value='';select.append(o);}
  select.value=available.some(e=>e.fit_input.task.task_id===previous)?previous:available[0]?.fit_input.task.task_id||'';
  select.disabled=!available.length;
  if(select.value!==previous)empty('candidates','还没有查找人选','请选择任务，再查找可安排的护工。');
  const actions=$('task-next-actions');
  actions.replaceChildren();
  if(matching.length) {
    actions.append(routeLink('tasks','查看候选人员','btn btn-primary','evidence'));
  } else if(!available.length && connected) {
    if(state.assignments.length) actions.append(routeLink('schedule','查看已有安排及取消记录','btn btn-secondary','assignments'));
    if(archivedTasks().length) actions.append(routeLink('archive','查看任务归档','btn btn-secondary','records'));
    const assignedIds=new Set(state.assignments
      .filter(a=>!['CANCELLED','REPLACED'].includes(a.status)).map(a=>a.task_id));
    if(tasks().some(e=>!assignedIds.has(e.fit_input.task.task_id))) {
      actions.append(routeLink('archive','查看未安排需求的收尾入口','btn btn-secondary','closing'));
    }
  }
  actions.hidden=!actions.childElementCount;
  renderComparisonTaskPicker();
  updateAvailability();
  const qualifications={UNVERIFIED:'资格待核验',CURRENT:'核验有效',EXPIRING:'30 天内到期',EXPIRED:'核验到期'};
  const types={LIFE_CARE:'生活照护',COMPANIONSHIP:'陪伴',MOBILITY_ASSISTANCE:'行动协助'};
  table('worker-list',['护理人员 / 编号','资格核验与服务范围','可服务时段','关联安排与意愿','资源版本'],
    Object.entries(state.snapshot?.workers||{}).map(([id,w])=>{
      const p=(state.personnel||[]).find(item=>item.worker_id===id);
      const links=(p?.affected_assignments||[]).map(item=>personnelAssignmentText(item));
      const status=[qualifications[p?.qualification_status],p?.valid_until&&date(p.valid_until),
        p?.profile_status==='PENDING'&&'档案变更待审核'].filter(Boolean).join(' · ');
      const skills=p?.care_skills?.length?'已核实技能：'+p.care_skills.join('、'):(p?.service_types||[]).map(key=>types[key]||key).join('、');
      return [stacked(workerLabel(id),id),stacked(status,skills),
        stacked(w.availability.map(a=>timeRange(a)).join('；')||'暂无可服务时段','每日上限 '+w.daily_limit_minutes+' 分钟'),
        stacked(links.join('；')||'暂无关联正式安排',[p?.skill_exclusions?.length?'不能做或不接的服务：'+p.skill_exclusions.map(careSkillLabel).join('、'):'',p?.recorded_refusals?.length?'已记录当次拒绝：'+p.recorded_refusals.join('、'):''].filter(Boolean).join(' · ')),
        stacked(w.version,(p?.recomputations||[]).find(r=>r.reason==='PROFILE_UPDATE')?.status==='COMPLETE'?'未锁定任务已重算':'')];
    }),'尚无人员资料','导入站点资料后查看可用资源。');
}
$('task-search').oninput=renderTasks;
$('fit-task').onchange=()=>{
  empty('candidates','还没有查找人选','已切换任务，请重新查找人选。');
  $('comparison-task-picker').open=false;
  $('comparison-task').value='';
  renderComparisonTaskPicker();
  updateAvailability();
};
$('snapshot').oninput=()=>{snapshotDirty=true;$('snapshot-hint').textContent='资料已编辑，尚未保存';};
function selectionCount() {
  $('selection-count').textContent='已选择 '+selectedAssignments.size+' 项';
  const selected=state.assignments.filter(a=>selectedAssignments.has(a.assignment_id));
  $('cancel-selection').textContent=selected.length
    ? '将取消 '+selected.length+' 项安排：'+selected.map(a=>elderLabel(a.task_id)+' · '+timeRange(a)).join('；')+'。保存后请通知相关人员。'
    : '请先勾选需要取消的安排。';
  updateAvailability();
}
function renderAssignments() {
  renderHousekeeping();
  const filter=$('assignment-filter').value;
  const params=new URLSearchParams(location.search);
  const targeted=navigation.currentPage==='schedule' && navigation.currentSection==='assignments';
  const id=targeted ? params.get('assignment') : null;
  const issues=assignmentIssues(), onlyIssues=targeted && params.get('work')==='issues';
  const context=$('assignment-work-context');
  const scoped=Boolean(id||onlyIssues);
  context.hidden=!scoped;
  $('assignment-filter').disabled=scoped;
  if(scoped)context.replaceChildren(id?'当前显示选中的正式安排。 ':'当前显示待复核的正式安排。 ',
    routeLink('schedule','查看全部正式安排','text-link','assignments'));
  const rows=state.assignments.filter(a=>scoped ?
    (!id||a.assignment_id===id) && (!onlyIssues||issues.has(a.assignment_id)) :
    filter==='ALL'||a.status===filter).map(a=>{
    const c=node('input');c.type='checkbox';c.className='assignment-check';c.value=a.assignment_id;c.disabled=a.status!=='COMMITTED';c.checked=selectedAssignments.has(a.assignment_id);c.setAttribute('aria-label','选择安排 '+a.task_id);c.onchange=()=>{c.checked?selectedAssignments.add(a.assignment_id):selectedAssignments.delete(a.assignment_id);selectionCount();};
    const service=state.services.find(s=>s.assignment_id===a.assignment_id);
    const notes=[...new Set(issues.get(a.assignment_id)||[])];
    const status=stacked(completionUnknown(a)?labels.COMPLETION_UNKNOWN:arrivalUnknown(a)?'到场情况待核实':labels[assignmentStatus(a)],
      notes.join('；')||a.cancellation_reason||'');
    if (service && scoped) status.append(routeLink('services','查看这项服务的执行记录','text-link','history',{service:service.service_id}));
    return[c,stacked(a.task_id,elderLabel(a.task_id)),stacked(date(a.start),date(a.end)+' 结束'),people(a),status];
  });
  table('assignments',['选择','服务任务','人员服务时间','护理人员','状态'],rows,'暂无符合条件的正式安排',
    scoped?'该事项可能已经处理，可返回全部正式安排。':'草案经双方确认并锁定后，会出现在这里。');selectionCount();
}
// Completed-service archives are derived from saved closure records, including older records.
// This view does not rewrite demand cancellation or expiration history.
function archivedTasks(){
  const archived=[];
  for(const entry of state.snapshot?.tasks||[]){
    const task=entry.fit_input.task,base={task_id:task.task_id,elder_name:task.elder_name||task.elder_id};
    if(entry.closed){archived.push({...base,...entry.closed,service_ids:[]});continue;}
    const assignments=state.assignments.filter(a=>a.task_id===task.task_id&&!['CANCELLED','REPLACED'].includes(a.status));
    if(!assignments.length||assignments.some(a=>a.status!=='COMPLETED'))continue;
    const services=assignments.map(a=>state.services.find(s=>s.assignment_id===a.assignment_id));
    if(services.some(s=>!s||s.status!=='COMPLETED'||!['CONFIRMED','CLOSED_INCOMPLETE'].includes(s.closure_status)))continue;
    const latest=services.map(s=>({service:s,reply:s.completion_history?.at(-1)}))
      .sort((a,b)=>new Date(b.reply?.recorded_at||b.service.ended_at)-new Date(a.reply?.recorded_at||a.service.ended_at))[0];
    const status=services.some(s=>s.closure_status==='CLOSED_INCOMPLETE')?'CLOSED_INCOMPLETE':'CONFIRMED';
    archived.push({...base,status,at:latest.reply?.recorded_at||latest.service.ended_at,
      reason:[status==='CONFIRMED'?'已核实全部完成，自动归档':'已按未全部完成结案，自动归档',...services.map(s=>s.completion_history?.at(-1)?.note).filter(Boolean)].join('；'),
      service_ids:services.map(s=>s.service_id)});
  }
  return archived.sort((a,b)=>new Date(b.at)-new Date(a.at)||a.task_id.localeCompare(b.task_id));
}
function renderHousekeeping(){
  const expired=expiredUnassignedTasks();
  $('housekeeping-alert').textContent=expired.length?`有 ${expired.length} 项需求的服务窗口已结束，核实后可整理归档。`:'暂无过期未安排的需求。';
  const active=unassignedTasks();
  const select=$('close-task'),old=select.value;select.replaceChildren(new Option('选择不再需要的需求',''),...active.map(e=>new Option(elderLabel(e.fit_input.task.task_id)+' · '+e.fit_input.task.task_id,e.fit_input.task.task_id)));select.value=old;
  table('expired-unassigned',['任务 / 老人','原可安排时间','操作'],expired.map(({fit_input:{task}})=>[
    stacked(task.task_id,elderLabel(task.task_id)),timeRange(task.time_window),
    routeLink('archive','核实并填写收尾原因','text-link','closing',{task:task.task_id})
  ]),'暂无过期未安排的需求');
  table('closed-tasks',['需求编号','服务对象','归档状态','归档 / 处理时间','原因与处理依据','服务记录'],archivedTasks().map(a=>[a.task_id,a.elder_name,labels[a.status]||a.status,date(a.at),a.reason,a.service_ids.length?routeLink('services','查看服务记录 →','text-link','history'):'—']),'暂无已归档任务','已确认完成或已结案的服务自动显示在这里；已过期、已取消需求的处理历史继续保留。');
}
$('housekeeping').onclick=()=>action(async()=>{await api('/schedule/housekeeping',{request_id:uid()});await refresh();},$('housekeeping'),'已整理过期需求和草案，正式服务记录保留。');
$('close-task-form').onsubmit=e=>{e.preventDefault();if(!validateControls([$('close-task'),$('close-task-reason')]))return;action(async()=>{await api('/schedule/housekeeping',{request_id:uid(),task_id:$('close-task').value,reason:$('close-task-reason').value});$('close-task-form').reset();await refresh();},e.submitter,'需求已关闭归档，不再参与排班。');};
$('assignment-filter').onchange=()=>{
  if(!['ALL','COMMITTED'].includes($('assignment-filter').value))selectedAssignments.clear();
  renderAssignments();
};

function syncProposals() {
  const {currentPage,currentSection}=navigation;
  const linkedId=(currentPage==='confirmations'||(currentPage==='schedule'&&currentSection==='drafts'))
    ? new URLSearchParams(location.search).get('proposal') : null;
  const unavailable=linkedId&&!state.proposals.some(p=>p.proposal_id===linkedId);
  if(unavailable) selectedProposalId='';
  else if(!state.proposals.some(p=>p.proposal_id===selectedProposalId)) {
    selectedProposalId=(pendingProposals().findLast(p=>p.result.assignments.length)||state.proposals.at(-1))?.proposal_id||'';
  }
  proposal=selectedRecord()?.result||null;
  for(const id of ['proposal-select','confirm-proposal-select']){
    const select=$(id);select.replaceChildren();
    if(!selectedProposalId){
      const o=node('option',state.proposals.length?'请选择草案':'尚无草案');
      o.value='';select.append(o);
    }
    [...state.proposals].reverse().forEach((p,index)=>{const status=p.status==='PROPOSED'&&!validProposal(p)?'EXPIRED':p.status;const o=node('option',`草案 ${state.proposals.length-index} · ${date(p.result.created_at,true)} · ${status==='COMMITTED'?'已锁定':labels[status]||status}`);o.value=p.proposal_id;select.append(o);});select.value=selectedProposalId;
  }
  renderProposal();renderConfirmations();
  if(unavailable) {
    $('proposal-caption').textContent=$('confirmation-caption').textContent='链接中的草案无法查看。请选择可用草案。';
  }
}
for(const id of ['proposal-select','confirm-proposal-select'])$(id).onchange=()=>{
  collectionPages.delete('confirmations');
  const url=new URL(location.href);
  url.searchParams.set('proposal',$(id).value);
  navigate(navigation.currentPage,true,false,navigation.currentSection,url.search);
};
function renderProposal() {
  $('proposal-status').replaceChildren();
  $('proposal-status').dataset.usable=String(proposalUsable());
  const next=$('proposal-next'), unassigned=$('proposal-unassigned');
  next.replaceChildren();
  unassigned.hidden=true;
  $('position-unassigned').hidden=true;$('position-unassigned').replaceChildren();
  if(!proposal){
    empty('proposal','还没有排班草案','核实任务资料后，可生成排班建议。');
    next.append(routeLink('schedule','生成排班建议','btn btn-secondary','proposals'));
    $('validation').textContent='尚无草案';$('proposal-caption').textContent='';return;
  }
  const record=selectedRecord(),status=record.status==='PROPOSED'&&!proposalUsable()?'EXPIRED':record.status;$('proposal-status').append(badge(status,status==='COMMITTED'?'已锁定':undefined));
  $('proposal-caption').textContent=`${isAutomaticDraft(record.proposal_id)?'审核通过后自动生成 · ':''}${proposal.assignments.length} 项建议安排 · ${proposal.unassigned.length} 项未安排 · 确认有效期至 ${date(proposal.expires_at)}`;
  if(status==='COMMITTED') next.append(routeLink('schedule','查看正式安排','btn btn-secondary','assignments'));
  else if(proposalUsable() && proposal.assignments.length) next.append(routeLink('confirmations','跟进本份草案的确认','btn btn-primary',undefined,proposalParams(selectedProposalId)));
  else next.append(routeLink('schedule','生成新排班建议','btn btn-secondary','proposals'));
  if(proposalUsable() && record.confirmation_blockers?.length){
    const blockedTasks=new Set(record.confirmation_blockers.map(blocker=>blocker.task_id)).size;
    $('proposal-caption').append(` · ${blockedTasks} 项待处理，整份草案暂不能锁定 · `,routeLink('confirmations','查看待处理事项','text-link',undefined,proposalParams(selectedProposalId)));
  }
  table('proposal',['任务','建议时间','人员与适配分','带教'],proposal.assignments.map(a=>[a.task_id,stacked(date(a.start),date(a.end)+' 结束'),a.roles.map(r=>workerLabel(r.worker_id)+' · '+r.fit_total.toFixed(2)).join('；'),a.supervision.map(s=>workerLabel(s.supervisor_id)+' 监督 '+workerLabel(s.worker_id)).join('；')||'无需带教']),'本次没有可确认的安排',proposal.unassigned.length?'请按下方未安排原因处理。':'请核实现有安排及资源，再重新生成建议。');
  const positionReasons={CURRENT_LOCATION_REQUIRED:'缺少当天位置数据',POSITION_OBSERVATION_AFTER_TIME:'位置数据时间异常',TRANSIT_ARRIVAL_UPDATE_REQUIRED:'已过预计到达时间，尚无新的位置数据',CURRENT_POSITION_ROUTE_REQUIRED:'当前位置至服务地点缺少通勤资料',CURRENT_POSITION_TRAVEL:'从当前已知位置无法按时到场'};
  const reasons={
    REQUEST_CHANGE_PENDING:'需求变更尚未重审', TASK_NEEDS_CONFIRMATION:'任务资料需要核实',
    BUSINESS_REVIEW:'费用或设备条件尚待核实', NO_ADMISSION_CANDIDATE:'没有符合这项任务要求的护工',
    NO_FEASIBLE_COMBINATION_ON_GRID:'当前时间和人员条件下没有可行组合',
    SEARCH_LIMIT:'搜索达到限制，尚未找到可用安排', NOT_ASSIGNED_REASON_UNCONFIRMED:'任务未排入本次方案，原因待核实',
    ...positionReasons
  };
  if(proposal.unassigned.length) {
    unassigned.hidden=false;
    table('proposal-unassigned',['未安排任务','未安排原因','下一步'],proposal.unassigned.map(u=>{
      const actions=node('div',undefined,'toolbar');
      const task={task:u.task_id};
      if (u.reasons.includes('REQUEST_CHANGE_PENDING')) actions.append(changeLink());
      else if (u.reasons.includes('BUSINESS_REVIEW') && quoteNeedsAction(u.task_id)) {
        actions.append(routeLink('review','落实费用答复','text-link','quotes',{quote:u.task_id}));
      } else {
        const review=taskSubmission(u.task_id);
        if (u.reasons.includes('TASK_NEEDS_CONFIRMATION') && review) {
          actions.append(routeLink('review-detail','核对受理资料','text-link',undefined,{submission:review.submission_id}));
        } else {
          actions.append(routeLink('tasks','查看人选是否符合要求','text-link','evidence',task));
        }
      }
      return [stacked(u.task_id,elderLabel(u.task_id)),u.reasons.map(reason=>reasons[reason]||'请核实技术检查详情').join('；'),actions];
    }));
  }
  const blocked=proposal.unassigned.filter(u=>u.reasons.some(r=>positionReasons[r]));
  if(blocked.length){
    $('position-unassigned').hidden=false;
    table('position-unassigned',['未安排任务','当前位置检查','建议处理'],blocked.map(u=>{
      const description=node('div');
      const displayed=new Set();
      for(const c of u.position_checks||[]){const d=c.detail,key=[c.code,d.worker_id,d.origin,d.destination,d.earliest_start].join('|');if(displayed.has(key))continue;displayed.add(key);description.append(node('p',workerLabel(d.worker_id)+'：'+(positionReasons[c.code]||c.code)+(c.code==='CURRENT_POSITION_ROUTE_REQUIRED'?'（'+d.origin+' → '+d.destination+'）':'')+(d.earliest_start?'；最早可开始 '+date(d.earliest_start):'')));}
      if(!description.childElementCount)description.textContent=u.reasons.map(r=>positionReasons[r]||r).join('；');
      const missingRoute=(u.position_checks||[]).find(c=>c.code==='CURRENT_POSITION_ROUTE_REQUIRED');
      let help=u.reasons.includes('CURRENT_POSITION_TRAVEL')?'调整服务窗口或选择其他可达人员':'等待有效位置数据后重新生成建议，或选择位置已知的人员';
      if(missingRoute){help=routeLink('review','查询并补充通勤 →');help.onclick=e=>{e.preventDefault();e.stopPropagation();navigate('review');selectReviewTab('travel');document.dispatchEvent(new CustomEvent('workbench:travel',{detail:{from:missingRoute.detail.origin,to:missingRoute.detail.destination}}));};}
      return[u.task_id,description,help];
    }));
  }
  $('validation').textContent=JSON.stringify(displayPeople({算法:proposal.backend,目标值:proposal.objective_values,求解状态:proposal.solver_status,覆盖状态:proposal.coverage_status,未安排:proposal.unassigned,逐项检查:proposal.validation.checks}),null,2);
}
function formLabel(text, control) {const label=node('label',text,'field');label.append(control);return label;}
function selectOptions(options,value) {const e=node('select');options.forEach(([v,l])=>{const o=node('option',l);o.value=v;e.append(o);});e.value=value;return e;}
function latestConfirmation(task,kind,person) {
  const matches=c=>c.task_id===task&&c.kind===kind&&c.person_id===person;
  return selectedRecord()?.reused_worker_confirmations?.find(matches)||state.confirmations.findLast(c=>
    c.proposal_id===selectedProposalId&&c.proposal_version===proposal?.proposal_version&&matches(c));
}
function renderConfirmations() {
  $('confirmation-summary').replaceChildren();
  $('confirmation-scope').replaceChildren();
  const next=$('confirmation-next');
  next.replaceChildren(routeLink('schedule','查看本份草案','text-link','drafts',proposalParams(selectedProposalId)));
  if(!proposal?.assignments.length){
    empty('confirmations','暂无可确认安排','请查看草案中的未安排原因，处理后生成新建议。');
    $('confirmation-caption').textContent='选择一份包含建议安排的草案';return;
  }
  const usable=proposalUsable();
  $('confirmation-caption').textContent=usable?`本份草案共 ${proposal.assignments.length} 项安排 · 有效期至 ${date(proposal.expires_at)}`:'这份草案已锁定、失效或过期。以下仅供查阅，请选择有效草案继续操作。';
  const record=selectedRecord(), lock=record?.auto_commit;
  if(record.status==='COMMITTED') next.replaceChildren(routeLink('schedule','查看已锁定的正式安排','text-link','assignments'));
  else if(!usable) next.append(' · ',routeLink('schedule','生成新排班建议','text-link','proposals'));
  if(usable){
    const messages={QUEUED:'正在复核本次确认。',WAITING:'等待本份草案所有必要人员确认。',NEEDS_ATTENTION:'自动锁定未完成，请核对草案、确认有效期和资源情况。'};
    $('confirmation-caption').textContent+=' · '+(messages[lock?.status]||'所有必要人员确认后，系统复核并整份锁定。');
    if (lock?.status==='NEEDS_ATTENTION' && !record.confirmation_blockers?.length) {
      next.append(' · ',routeLink('schedule','重新生成排班建议','text-link','proposals'));
    }
  }
  const summary=node('div');summary.append(node('strong','本次建议'));proposal.assignments.forEach(a=>summary.append(node('span',a.task_id+' · '+timeRange(a)+' · '+people(a))));$('confirmation-summary').append(summary);
  const blockers=record?.confirmation_blockers;
  if(usable&&blockers){
    const blockedTasks=new Set(blockers.map(item=>item.task_id)).size;
    const scope=node('div');
    scope.append(node('strong',`整批锁定 · ${proposal.assignments.length} 项安排`));
    const replacements=proposal.replace_assignment_ids?.length||0;
    if(replacements)scope.append(node('p',`整批锁定时将替换 ${replacements} 项原安排。`));
    scope.append(node('p',blockedTasks?`${blockedTasks} 项需求待处理，整份草案暂不能锁定。`:
      '各项确认已齐备，锁定时仍会复核资源与服务条件。'));
    const messages={REQUEST_CHANGE_PENDING:'需求变更待重审',TASK_MISSING:'需求已失效，须重新生成草案',
      MISSING:'未确认',DECLINE:'已拒绝',CONDITIONAL:'有条件才接受，等待协调',BACKUP:'仅作备用',EXPIRED:'确认已过期',
      RESPONDENT_CHANGED:'本人或代理身份已变化，须重新确认'};
    if(blockedTasks){
      const list=node('ul');
      for(const item of blockers){
        const participant=item.kind==='WORKER'?workerLabel(item.person_id):item.kind==='ELDER'?elderLabel(item.task_id):'';
        const line=node('li',[item.task_id,participant,messages[item.reason]||'须核实'].filter(Boolean).join(' · '));
        if(item.reason==='REQUEST_CHANGE_PENDING') line.append(' · ',changeLink());
        else if(['CONDITIONAL','DECLINE','BACKUP'].includes(item.reason)) {
          const review=taskSubmission(item.task_id);
          if(review) {
            const link=node('a','核实可调整条件并办理需求变更','text-link');
            link.href='/workflow/admin/coordination?'+new URLSearchParams({submission_id:review.submission_id});
            line.append(' · ',link);
          } else line.append(' · 请核实可用人员与时间后重新生成草案。');
        } else if(item.reason==='TASK_MISSING') {
          line.append(' · ',routeLink('schedule','重新生成草案','text-link','proposals'));
        } else if(item.kind==='WORKER') line.append(' · 请提醒护工用本人账号进入“我的排班 → 待我确认”。');
        else if(item.kind==='ELDER') {
          const button=node('button','登记实际答复','btn btn-secondary');
          button.type='button';button.onclick=()=>openConfirmationRow(item.task_id,item.kind,item.person_id);
          line.append(' ',button);
        }
        list.append(line);
      }
      scope.append(list);
    }
    $('confirmation-scope').append(scope);
  }
  $('confirmations').replaceChildren();
  for(const a of proposal.assignments){
    const elder=taskOf(a.task_id)?.elder_id||'';
    const peopleList=[['ELDER',elderLabel(a.task_id)+'（本人或有效代理）',elder],...Array.from(new Set([...a.roles.map(r=>r.worker_id),...a.supervision.map(r=>r.supervisor_id)])).map(w=>['WORKER',workerLabel(w),w])];
    for(const [kind,label,person] of peopleList){
      const saved=latestConfirmation(a.task_id,kind,person),key=[selectedProposalId,a.task_id,kind,person].join('|');
      if(kind==='WORKER'){
        const row=node('div',undefined,'confirmation-row');row.append(node('strong',a.task_id+' / '+label),node('p',saved?({ACCEPT:'已接受',DECLINE:'已拒绝',CONDITIONAL:'有条件才接受，等待站点协调',BACKUP:'仅作备用',UNKNOWN:'未回复'}[saved.decision]||saved.decision):'等待护工本人答复'));
        row.append(node('p',saved?(saved.capture_method==='CAREGIVER_ONLINE'?'护工本人在线确认':'历史代录记录')+' · '+date(saved.recorded_at)
          +(saved.proposal_id!==selectedProposalId?' · 沿用原答复':'')
          +(usable&&new Date(saved.valid_until).getTime()<=now()?' · 原答复已过期':''):'护工登录个人工作台，在“待我确认”中接受或拒绝本次安排。'));
        $('confirmations').append(row);continue;
      }
      const draft=confirmationDrafts.get(key)||{person,mode:saved?.mode||'SELF',decision:saved?.decision||'UNKNOWN',source:saved?.confirmation_source||'',note:saved?.confirmation_note||'',external:saved?.external_evidence_ref||'',proxy:saved?.proxy_identity||''};
      const row=node('div',undefined,'confirmation-row'),title=node('strong',a.task_id+' / '+label);
      row.dataset.confirmationKey=key;row.tabIndex=-1;
      if(saved)title.append(badge(saved.decision));
      row.append(title);
      const contact=taskContact(a.task_id);
      if(usable&&contact)row.append(node('p','登记联系人 · '+contact,'confirmation-note helper-text'));
      const who=node('input');who.value=kind==='ELDER'?elderLabel(a.task_id):workerLabel(person);who.readOnly=true;who.title='编号：'+person;
      const mode=selectOptions([['SELF','本人确认'],['PROXY','有效代理']],draft.mode);
      const choice=selectOptions([['UNKNOWN','未回复'],['ACCEPT','接受本次'],['CONDITIONAL','有条件才接受'],['BACKUP','仅作备用'],['DECLINE','拒绝']],draft.decision);
      const source=selectOptions([['','请选择实际确认来源'],['PHONE','电话联系'],['IN_PERSON','当面沟通'],['MESSAGE','消息回复']],draft.source);source.required=true;source.dataset.field='confirmation-source';
      const note=node('input');note.value=draft.note;note.required=true;note.maxLength=1000;note.placeholder='如：已电话说明本次时间、地点和服务内容，王阿姨本人表示接受';note.dataset.field='confirmation-note';
      const proxy=node('input');proxy.value=draft.proxy;proxy.placeholder='代理身份（选择有效代理时必填）';
      const proxyBasis=node('input');proxyBasis.value=draft.proxyBasis||saved?.proxy_basis||'';proxyBasis.placeholder='说明老人无法自行表达及代理授权依据';
      const basisLabel=formLabel('代理资格依据',proxyBasis);
      const external=node('input');external.value=draft.external;external.maxLength=300;external.placeholder='已有签字单或消息存档编号时填写，可留空';external.dataset.field='external-evidence-ref';
      const proxyLabel=formLabel('代理身份（有效代理时必填）',proxy);proxyLabel.classList.add('confirmation-proxy');
      const proxyRequired=()=>{proxy.required=kind==='ELDER'&&mode.value==='PROXY';proxyLabel.hidden=!proxy.required;proxyBasis.required=proxy.required;basisLabel.hidden=!proxy.required;if(!proxy.required)clearFieldError(proxy);};proxyRequired();mode.addEventListener('change',proxyRequired);
      if(kind==='WORKER'){mode.value='SELF';mode.disabled=true;}
      const save=node('button','保存确认记录','btn btn-primary');
      for(const control of [who,mode,choice,source,note,proxy,proxyBasis,external]){control.disabled=!usable||(kind==='WORKER'&&control===mode);for(const type of ['input','change'])control.addEventListener(type,()=>confirmationDrafts.set(key,{person,mode:mode.value,decision:choice.value,source:source.value,note:note.value,external:external.value,proxy:proxy.value,proxyBasis:proxyBasis.value}));}
      save.disabled=!usable;save.onclick=()=>{if(!validateControls([source,note,proxy,proxyBasis,external]))return;return action(async()=>{
        await api('/schedule/confirm',{request_id:uid(),proposal_id:proposal.proposal_id,proposal_version:proposal.proposal_version,task_id:a.task_id,kind,person_id:person,mode:mode.value,proxy_identity:proxy.value.trim(),proxy_basis:proxyBasis.value.trim(),decision:choice.value,confirmation_source:source.value,confirmation_note:note.value.trim(),condition:choice.value==='CONDITIONAL'?note.value.trim():undefined,external_evidence_ref:external.value.trim(),valid_until:proposal.expires_at});
        confirmationDrafts.delete(key);await refresh();
      },save,()=>selectedRecord()?.status==='COMMITTED'?
        actionMessage('确认已保存，草案已正式锁定。',routeLink('schedule','查看正式安排','text-link','assignments')):
        '答复已保存。请查看上方剩余待处理事项；所有必要人员同意后才能锁定。');};
      const noteLabel=formLabel('确认情况',note);noteLabel.classList.add('confirmation-note');
      row.append(formLabel('确认对象',who),formLabel('答复人身份',mode),formLabel('对方本次意愿',choice),formLabel('实际确认来源',source),noteLabel,proxyLabel,basisLabel);
      const extras=node('details',undefined,'confirmation-extras');extras.append(node('summary','补充材料（选填）'),formLabel('已有材料编号',external));if(draft.external)extras.open=true;row.append(extras);
      const actions=node('div',undefined,'consent-actions');actions.append(save);if(saved){actions.append(node('span','已记录 · '+date(saved.recorded_at)));const receipt=node('small','记录编号：'+saved.confirmation_id+' · '+(saved.capture_method==='ADMIN_RECORDED'?'管理员代录':'历史记录'));receipt.className='confirmation-receipt';extras.append(receipt);}row.append(actions);$('confirmations').append(row);
    }
  }
  pageCollection('confirmations');
}

function openConfirmationRow(taskId,kind,person) {
  const key=[selectedProposalId,taskId,kind,person].join('|');
  const index=[...$('confirmations').querySelectorAll('.confirmation-row')].findIndex(row=>row.dataset.confirmationKey===key);
  if(index<0)return;
  collectionPages.set('confirmations',index);
  renderConfirmations();
  $('confirmations').querySelectorAll('.confirmation-row')[index].focus();
}
function populateSelect(id,rows,key,label) {
  const select=$(id),old=select.value;select.replaceChildren();
  if(!rows.length){const o=node('option','暂无可选记录');o.value='';select.append(o);}
  rows.forEach(row=>{const o=node('option',label(row));o.value=row[key];select.append(o);});
  if([...select.options].some(o=>o.value===old))select.value=old;
}
function pendingAutomation() {
  const future=new Set(candidateTasks().filter(e=>!e.pending_request_change).map(e=>e.fit_input.task.task_id));
  const planned=new Set([
    ...state.assignments.filter(a=>!['CANCELLED','REPLACED'].includes(a.status)).map(a=>a.task_id),
    ...pendingProposals().flatMap(p=>p.result.assignments.map(a=>a.task_id))
  ]);
  return (state.intake||[]).filter(r=>r.kind==='TASK' && r.status==='APPROVED' &&
    ['NEEDS_ATTENTION','NO_SUGGESTION'].includes(r.automation?.status) &&
    future.has(r.entity_id) && !planned.has(r.entity_id) && !quoteNeedsAction(r.entity_id));
}
function quoteNeedsAction(taskId) {
  return ['QUOTE_REQUIRED','REQUOTE_REQUIRED','PENDING_CONFIRMATION','DECLINED','PAYMENT_REVIEW'].includes(state.quote_readiness?.[taskId]);
}
function openQuoteTasks(){
  const locked=new Set(state.assignments.filter(a=>['COMMITTED','IN_PROGRESS','PAUSED','COMPLETED'].includes(a.status)).map(a=>a.task_id));
  return candidateTasks().map(entry=>entry.fit_input.task).filter(task=>!locked.has(task.task_id));
}
function renderQuotes(){
  populateSelect('quote-task',openQuoteTasks(),'task_id',task=>task.task_id+' · '+elderLabel(task.task_id));
  renderQuoteHistory();
}
function selectedQuotes(){
  return (state.quotes||[]).filter(q=>q.task_id===$('quote-task').value);
}
function renderQuoteHistory(){
  const quotes=selectedQuotes(),last=quotes.at(-1);
  const taskId=$('quote-task').value, task=taskOf(taskId), active=task?.payment_quote;
  const states={PENDING_CONFIRMATION:'待确认',CONFIRMED:'已确认',DECLINED:'已拒绝'};
  const prompts={REQUOTE_REQUIRED:'旧报价已失效。请为当前需求版本重新登记报价。',
    QUOTE_REQUIRED:'当前需求需要报价。登记并取得当事人确认后，才能进入排班。',
    PENDING_CONFIRMATION:'当前报价待当事人答复。取得确认后方可进入排班。',
    DECLINED:'当事人已拒绝当前报价。请重新核对收费范围和报价。',
    CONFIRMED:'当前需求版本的报价已确认。',DEMO_FREE:'当前需求为免费演示。',
    PAYMENT_REVIEWED:'当前需求的费用条件已核实。',PAYMENT_REVIEW:'当前费用条件待核实。如需收费，请登记报价并取得当事人答复。'};
  const notice=$('quote-readiness');
  notice.textContent=prompts[state.quote_readiness?.[taskId]]||'';
  notice.hidden=!notice.textContent;
  const applies=q=>Boolean(q&&active&&q.quote_version===active.quote_version&&q.plan_version===task.plan_version&&
    q.plan_version===active.plan_version&&q.status===active.status);
  table('quote-history',['报价版本','收费主体与金额','计费与答复依据'],quotes.map(q=>[
    stacked(q.quote_version+' · '+(states[q.status]||q.status),
      '需求版本 '+q.plan_version+' · '+(applies(q)?'当前报价':'历史报价')),
    q.payee+' · ¥'+(q.amount_fen/100).toFixed(2),
    stacked(q.basis,q.confirmation?.note||'')
  ]),'暂无报价记录');
  const current=applies(last)?last:null;
  $('quote-current').textContent=current?'当前报价第 '+current.quote_version+' 版 · '+current.payee+
    ' · ¥'+(current.amount_fen/100).toFixed(2)+' · '+current.basis:'';
  const newQuote=$('quote-new');
  newQuote.hidden=!taskId;
  const key=[taskId,last?.quote_version,last?.status,active?.status].join('|');
  if(newQuote.dataset.quoteKey!==key) {
    newQuote.dataset.quoteKey=key;
    newQuote.open=Boolean(taskId && (!current || current.status==='DECLINED'));
  }
  $('quote-form').querySelector('button').disabled=!taskId;
  $('quote-confirm-form').hidden=current?.status!=='PENDING_CONFIRMATION';
}
$('quote-task').onchange=()=>{
  $('quote-form').reset();
  $('quote-confirm-form').reset();
  renderQuoteHistory();
};
$('quote-form').onsubmit=e=>{
  e.preventDefault();
  action(async()=>{
    await api('/intake/quotes',{request_id:uid(),task_id:$('quote-task').value,expected_revision:state.revision,
      expected_quote_version:selectedQuotes().at(-1)?.quote_version||0,payee:$('quote-payee').value,
      amount_fen:Math.round(Number($('quote-amount').value)*100),basis:$('quote-basis').value});
    e.target.reset();await refresh();
  },e.submitter,'报价已登记，等待当事人答复。');
};
$('quote-confirm-form').onsubmit=e=>{
  e.preventDefault();
  action(async()=>{
    const quote=selectedQuotes().at(-1),time=$('quote-time').value;
    if(!quote||!time)throw Error('请选择报价并填写实际答复时间。');
    await api('/intake/quotes/confirm',{request_id:uid(),task_id:quote.task_id,expected_revision:state.revision,
      quote_version:quote.quote_version,decision:$('quote-decision').value,source:$('quote-source').value,
      channel:$('quote-channel').value,respondent:$('quote-respondent').value,verified:$('quote-verified').checked,
      occurred_at:time+(time.length===16?':00':'')+'+08:00',note:$('quote-note').value});
    const decision=$('quote-decision').value;
    e.target.reset();await refresh();
    return decision;
  },e.submitter,decision=>decision==='ACCEPT'?
    actionMessage('已保存同意报价的答复。现在可以生成排班建议。',routeLink('schedule','生成排班建议','text-link','proposals')):
    '已保存拒绝报价的答复。核实当事人接受的费用范围后，可登记新报价。');
};
function workerSelection() {
  const s=state.services.find(s=>s.service_id===$('feedback-service').value),select=$('feedback-worker'),old=select.value;
  select.replaceChildren();for(const r of s?.actual_roles||[]){const o=node('option',workerLabel(r.worker_id));o.value=r.worker_id;select.append(o);}if([...select.options].some(o=>o.value===old))select.value=old;renderEvidenceWorkspace();updateAvailability();
}
function pendingFeedbackReceipts(){
  return (state.feedback?.receipts||[]).filter(r=>r.review_state==='PENDING_REVIEW');
}
function pendingFulfillment(){
  const closed=new Map(state.services.filter(s=>s.status==='COMPLETED' &&
    ['CONFIRMED','CLOSED_INCOMPLETE'].includes(s.closure_status)).map(s=>[s.service_id,s]));
  const latest=new Map();
  for(const record of state.feedback?.fulfillment||[]){
    const key=JSON.stringify([record.service_id,record.worker_id]);
    if(!latest.has(key)||latest.get(key).version<record.version)latest.set(key,record);
  }
  return [...latest.values()].filter(record=>record.status!=='REVOKED' &&
    ['PENDING_REVIEW','NOT_DUE'].includes(record.outcome) &&
    closed.get(record.service_id)?.actual_roles?.some(role=>role.worker_id===record.worker_id));
}

function renderFulfillmentQueue(){
  const visible=navigation.currentPage==='feedback' && navigation.currentSection==='fulfillment' &&
    new URLSearchParams(location.search).get('work')==='pending';
  $('pending-fulfillment').hidden=!visible;
  if(!visible)return;
  const services=new Map(state.services.map(s=>[s.service_id,s]));
  table('pending-fulfillment-list',['服务任务','护工','操作'],pendingFulfillment().map(record=>[
    services.get(record.service_id).task_id,workerLabel(record.worker_id),
    routeLink('feedback','核实这项服务','text-link','fulfillment',
      {service:record.service_id,worker:record.worker_id})
  ]),'暂无需要核实的服务');
}
const feedbackSourceLabels={SELF:'老人本人',PROXY:'有效代理',WORKER:'护工本人'};
const feedbackAnswerLabels={YES:'愿意',NO:'不愿意',UNKNOWN:'不确定',SKIPPED:'明确跳过'};
function feedbackTime(receipt){
  return receipt.occurred_at?date(receipt.occurred_at):'登记于 '+date(receipt.recorded_at);
}
function revokeButton(kind, record){
  const button=node('button','登记撤销','btn btn-secondary');
  button.type='button';
  button.onclick=()=>action(async()=>{
    const reason=$('evidence-revocation-reason').value.trim();
    if(!reason)throw Error('请填写撤销依据。');
    await saveEvidence('/evidence/revoke',{kind,sequence:record.sequence,expected_version:record.version,reason});
    $('evidence-revocation-reason').value='';await refresh();
  },button,'已登记撤销，发布后生效。');
  return button;
}
function evidenceStatus(record, latestPublished){
  if(!record.published)return record.status==='REVOKED'?'撤销待发布':'待发布';
  if(record.version<latestPublished)return '已替代';
  if(record.status==='REVOKED')return '已撤销';
  return record.effective_on_save?'已生效':'已发布';
}
function publicationDetails(record){
  if(!record.published)return null;
  if(record.effective_on_save){
    return node('p',[date(record.published_at),record.recorded_by].filter(Boolean).join(' · '),'helper-text');
  }
  return node('p',['发布记录',record.published_at?date(record.published_at):'发布时间未登记',
    record.published_by||'发布人未登记',record.publication_reason||'发布说明未登记'].join(' · '),'helper-text');
}
function renderFeedbackInbox(){
  const {receipts=[],evidence=[]}=state.feedback||{};
  const sid=$('feedback-service').value,wid=$('feedback-worker').value;
  const relevant=items=>items.filter(r=>r.service_id===sid&&r.worker_id===wid);
  const received=relevant(receipts),versions=relevant(evidence);
  const latestElderAnswer=versions.reduce((latest,record)=>
    record.published&&record.source==='SELF'&&(!latest||record.version>latest.version)?record:latest,null);
  const currentAnswer=$('feedback-current-answer');
  currentAnswer.hidden=!latestElderAnswer||latestElderAnswer.status==='REVOKED';
  currentAnswer.textContent=currentAnswer.hidden?'':'当前生效的回答：'+feedbackAnswerLabels[latestElderAnswer.answer];
  const rows=[];
  for(const [source,label] of Object.entries(feedbackSourceLabels)){
    const raw=received.filter(r=>r.source===source),known=versions.filter(r=>r.source===source);
    if(!raw.length&&!known.length)rows.push([label,'暂无登记','—','—']);
    for(const r of raw){
      if(r.review_state==='EFFECTIVE'&&known.some(record=>record.feedback_submission_id===r.id))continue;
      const stage={PENDING_REVIEW:'待核查',REJECTED:'已驳回',VERIFIED:'已核查',EFFECTIVE:'已生效',SUPERSEDED:'已替代'}[r.review_state];
      rows.push([label,stage,feedbackAnswerLabels[r.answer],stacked(
        [r.respondent,feedbackTime(r),r.note].filter(Boolean).join(' · '),r.verification_basis)]);
    }
    const latest=known.reduce((v,r)=>r.published?Math.max(v,r.version):v,0);
    const current=known.reduce((v,r)=>Math.max(v,r.version),0);
    for(const r of known){
      const details=stacked(r.revocation_reason||r.verification_basis||(r.effective_on_save?'直接生效':'旧记录缺少核查依据'),
        r.revoked_at?date(r.revoked_at):r.reviewed_at?date(r.reviewed_at):'');
      const publication=publicationDetails(r);if(publication)details.append(publication);
      if(r.version===current&&r.status!=='REVOKED')details.append(revokeButton('feedback',r));
      rows.push([label,evidenceStatus(r,latest)+' · 版本 '+r.version,feedbackAnswerLabels[r.answer],details]);
    }
  }
  table('feedback-inbox',['来源','状态','答复','收件与核查依据'],sid&&wid?rows:[],'请选择实际服务和护工');
  const pending=received.filter(r=>r.review_state==='PENDING_REVIEW');
  const selected=$('feedback-review-id').value;
  populateSelect('feedback-review-id',pending,'id',r=>feedbackSourceLabels[r.source]+' · '+feedbackTime(r));
  if ($('feedback-review-id').value!==selected) resetFeedbackDecision();
  $('feedback-review-form').querySelector('button').disabled=!pending.length;
}
function resetFeedbackDecision(){
  for (const id of ['feedback-review-decision','feedback-revises','feedback-review-basis']) $(id).value='';
  $('feedback-verified').checked=false;
}
$('feedback-review-id').onchange=resetFeedbackDecision;
function renderFeedbackQueue(){
  const pending=pendingFeedbackReceipts();
  table('feedback-queue',['服务对象 / 任务','护工','待核查反馈','操作'],pending.map(r=>{
    const s=state.services.find(item=>item.service_id===r.service_id);
    return [s?stacked(elderLabel(s.task_id),s.task_id):r.service_id,workerLabel(r.worker_id),
      stacked(feedbackSourceLabels[r.source],feedbackTime(r)),
      routeLink('feedback','核查这条反馈','text-link','verification',{receipt:r.id})];
  }),'暂无待核查反馈');
}
function renderEvidenceWorkspace(){
  renderFeedbackInbox();
  const sid=$('feedback-service').value,wid=$('feedback-worker').value;
  const records=(state.feedback?.fulfillment||[]).filter(r=>r.service_id===sid&&r.worker_id===wid);
  const latest=records.reduce((v,r)=>r.published?Math.max(v,r.version):v,0);
  const current=records.reduce((v,r)=>Math.max(v,r.version),0);
  const outcomes={SUCCESS:'按约完成',ATTRIBUTABLE_FAILURE:'未按约完成，责任已查清',EXTERNAL_CAUSE:'外部原因',PENDING_REVIEW:'待核查',NOT_DUE:'尚未到期'};
  table('fulfillment-history',['版本与发布','结论','标准、核查与撤销依据'],records.map(r=>{
    const details=stacked(r.revocation_reason||r.reason,
      [r.standard_version,r.reviewed_at?date(r.reviewed_at):'旧记录缺少核查时间',r.reviewed_by].filter(Boolean).join(' · '));
    const publication=publicationDetails(r);if(publication)details.append(publication);
    if(r.version===current&&r.status!=='REVOKED')details.append(revokeButton('fulfillment',r));
    return [r.version+' · '+evidenceStatus(r,latest),outcomes[r.outcome],details];
  }),'暂无服务完成情况核实记录');
}
function renderServices() {
  populateSelect('feedback-service',state.services,'service_id',s=>s.task_id+' / '+(s.actual_roles||[]).map(r=>workerLabel(r.worker_id)).join('、')+' / '+(labels[s.status]||s.status)+' / '+s.service_id.slice(-6));workerSelection();
  renderFeedbackQueue();
  renderFulfillmentQueue();
  renderServiceHistory();
  renderUnreportedServices();
  renderCompletionQueue();
  const queue=[];
  for(const [key,label] of [['evidence','合作意愿反馈'],['fulfillment','服务完成情况核实']]){
    for(const record of state.feedback?.[key]||[]){
      if(record.published)continue;
      const service=state.services.find(item=>item.service_id===record.service_id);
      queue.push([service?.task_id||record.service_id,workerLabel(record.worker_id),label,
        record.version+' · '+evidenceStatus(record,0),
        record.revocation_reason||record.verification_basis||record.reason||'核查依据未登记']);
    }
  }
  $('publish-count').textContent = queue.length+" 条证据等待发布。";
  table('publication-queue',['服务任务','护工','证据类型','版本与状态','核查或撤销依据'],queue,'暂无待发布证据');
  $('publish').disabled=!queue.length;
}
function renderServiceHistory(){
  const eventLabels={START:'开始',PAUSE:'暂停',RESUME:'恢复',FINISH:'上报结束',EXCEPTION:'异常'};
  const channels={PHONE:'电话',IN_PERSON:'当面',MESSAGE:'消息'};
  const id=navigation.currentPage==='services' && navigation.currentSection==='history' ?
    new URLSearchParams(location.search).get('service') : null;
  const context=$('service-history-context');
  context.hidden=!id;
  if(id)context.replaceChildren(routeLink('services','查看全部服务记录','text-link','history'));
  const rows=state.services.filter(s=>!id||s.service_id===id).map(s=>{
    const a=state.assignments.find(item=>item.assignment_id===s.assignment_id);
    const actualNames=[...(s.actual_roles||[]).map(r=>workerLabel(r.worker_id)),
      ...(s.actual_supervision||[]).map(r=>workerLabel(r.supervisor_id)+'（带教）')].join('、');
    const plannedNames=a?[people(a),...(a.supervision||[]).map(r=>workerLabel(r.supervisor_id)+'（带教）')].join('、'):'';
    const details=node('details');details.open=Boolean(id);details.append(node('summary','查看执行与完工记录'));
    for(const event of s.execution_events||[]){
      const actor=event.actor==='local-admin'?'站点管理员':event.actor;
      details.append(node('p',[eventLabels[event.type],date(event.occurred_at),actor,event.facts,event.responsible_person].filter(Boolean).join(' · ')));
    }
    for(const reply of s.completion_history||[]){
      details.append(node('p',[date(reply.occurred_at),channels[reply.channel]||reply.channel,
        reply.respondent,reply.note,'录入人 '+(reply.recorded_by==='local-admin'?'站点管理员':reply.recorded_by),
        reply.confirmation_id].filter(Boolean).join(' · ')));
    }
    const actual=stacked(({COMPLETE:'全部完成',PARTIAL:'部分完成',NOT_COMPLETED:'未完成'}[s.completion]||'待上报'),
      [(s.items||[]).join('、'),s.completion_note].filter(Boolean).join(' · '));
    actual.append(details);
    return [s.task_id,stacked(plannedNames,a?timeRange(a):''),stacked(actualNames||'待记录',
      s.started_at?date(s.started_at)+' 至 '+(s.ended_at?date(s.ended_at):'待上报'):''),
      badge(assignmentStatus(a||s)),actual,s.version];
  });
  table('service-history',['任务','计划人员与时间','实际人员与时间','服务状态','实际项目与核查','记录版本'],rows,'尚无实际服务记录','护工在“我的排班”开始服务或提交完工后，可在此查看进展。');
}
function renderUnreportedServices(){
  const work=navigation.currentPage==='services' && navigation.currentSection==='overdue' ?
    new URLSearchParams(location.search).get('work') : null;
  const rows=state.assignments.filter(a=>(work!=='finish'&&arrivalUnknown(a))||(work!=='arrival'&&completionUnknown(a)));
  table('unreported-services',['任务 / 老人','约定时间','护理人员','状态','操作'],rows.map(a=>[
    stacked(a.task_id,elderLabel(a.task_id)),timeRange(a),people(a),
    completionUnknown(a)?badge('COMPLETION_UNKNOWN'):badge('NEEDS_REVIEW','到场情况待核实'),
    routeLink('schedule','查看这项正式安排','text-link','assignments',{assignment:a.assignment_id})
  ]),'暂无超时未反馈的安排','到约定时间还未登记到场或完工的安排会在这里显示。');
}
function pendingCompletions(){
  return state.services.filter(s=>s.status==='COMPLETED'&&!['CONFIRMED','CLOSED_INCOMPLETE'].includes(s.closure_status));
}
function renderCompletionQueue(){
  const rows=pendingCompletions(), current=$('completion-service').value;
  table('completion-queue',['任务 / 老人','待处理状态','实际完成项目','说明','操作'],rows.map(s=>[stacked(s.task_id,elderLabel(s.task_id)),badge(serviceStatus(s)),(s.items||[]).join('、')||'无',stacked(s.completion_note||'',[(s.resource_review_required?'实际服务时间或后续资源安排存在冲突，请核实。':''),...(s.exceptions||[]).map(x=>x.facts),s.completion_history?.at(-1)?.note].filter(Boolean).join('；')),
    routeLink('services','处理这条记录','text-link','completion',{service:s.service_id})]),'暂无待处理完工记录');
  populateSelect('completion-service',rows,'service_id',s=>s.task_id+' / '+elderLabel(s.task_id)+' / '+(labels[serviceStatus(s)]||'已结束待核实'));
  const service = rows.find(s=>s.service_id===$('completion-service').value);
  const version = service ? service.service_id+'|'+service.version : '';
  if ($('completion-service').value!==current || $('completion-form').dataset.version!==version) completionSelection();
}
function completionSelection(){
  const s=state.services.find(s=>s.service_id===$('completion-service').value),review=s&&(s.closure_status==='NEEDS_REVIEW'||s.completion!=='COMPLETE');
  for (const option of $('completion-decision').options) {
    option.disabled = (option.value==='CONFIRM' && Boolean(review)) ||
      (option.value==='RESOLVE_COMPLETE' && (!review || s?.completion!=='COMPLETE'));
  }
  $('completion-form').dataset.version=s ? s.service_id+'|'+s.version : '';
  $('completion-decision').value='';
  $('completion-source').value='SELF';
  $('completion-channel').value='PHONE';
  $('completion-time').value=localInput(new Date(now()).toISOString());
  $('completion-respondent').value='';$('completion-note').value='';$('completion-ref').value='';$('completion-verified').checked=false;
  $('completion-form').querySelector('button[type="submit"]').disabled=!s;
  $('completion-hint').textContent=s?'请核对实际时间、答复内容及处理依据后保存。':'';
  const contact=s?taskContact(s.task_id):'';
  $('completion-instruction').textContent=s?(review?'本条需先核实异常和实际完成项目，再选择结论。':
    '请联系老人本人或有效代理。取得实际答复后再保存；联系不上时保留待确认。')+
    (contact?' 登记联系人 · '+contact:''):'当前没有可处理的完工记录。';
  completionDecision();
}
function completionDecision(){
  const admin=$('completion-decision').value==='CLOSE_INCOMPLETE';
  $('completion-source').disabled=admin;
  $('completion-source').closest('label').hidden=admin;
  $('completion-respondent').closest('label').firstChild.textContent=admin?'核实对象或依据提供人':'确认人 / 代理身份';
}
$('completion-service').onchange=completionSelection;$('completion-decision').onchange=completionDecision;
$('completion-form').onsubmit=async e=>{
  e.preventDefault();const s=state.services.find(s=>s.service_id===$('completion-service').value);if(!s)return;
  const assignment=state.assignments.find(a=>a.assignment_id===s.assignment_id);
  const decision=$('completion-decision').value;
  await action(async()=>{await api('/services/completion',{request_id:uid(),service_id:s.service_id,expected_version:s.version,assignment_version:assignment?.assignment_version,decision:$('completion-decision').value,source:$('completion-source').value,respondent:$('completion-respondent').value,channel:$('completion-channel').value,occurred_at:$('completion-time').value+':00+08:00',note:$('completion-note').value,evidence_ref:$('completion-ref').value,verified:$('completion-verified').checked});await refresh();
    const params=new URLSearchParams();
    if(decision==='DISPUTE')params.set('service',s.service_id);
    navigate('services',true,false,'completion',params.size?'?'+params:'');
    $('completion-form').reset();
    if(decision==='DISPUTE')$('completion-service').value=s.service_id;
    completionSelection();
  },e.submitter,decision==='DISPUTE'?
    '异议已登记。服务仍待核实，取得新依据后再记录处理结论。':
    actionMessage('处理结论已保存，可查阅实际服务及处理记录。',
      routeLink('services','查看服务记录','text-link','history'),
      routeLink('feedback','前往服务反馈与核实','text-link','feedback',{service:s.service_id})));
};
$('feedback-service').onchange=workerSelection;
$('feedback-worker').onchange=renderEvidenceWorkspace;
$('feedback-review-form').onsubmit=async e=>{
  e.preventDefault();
  const receipt=(state.feedback?.receipts||[]).find(r=>r.id===$('feedback-review-id').value);
  if(!receipt)return;
  const revised=$('feedback-revises').value, decision=$('feedback-review-decision').value;
  await action(async()=>{
    await saveEvidence('/service-feedback/'+encodeURIComponent(receipt.id)+'/review',{expected_version:receipt.version,
      decision:$('feedback-review-decision').value,basis:$('feedback-review-basis').value,
      identity_verified:$('feedback-verified').checked,revises_evidence_version:revised?Number(revised):undefined});
    $('feedback-review-form').reset();await refresh();
    return decision;
  },e.submitter,decision=>decision==='VERIFY'?
    actionMessage('反馈核查已通过，等待发布。',routeLink('feedback','查看待发布证据','text-link','publish')):
    '驳回依据已保存。该反馈不会进入待发布证据。');
};
bind('global-refresh',refresh,'操作完成，工作台资料已更新。');
bind('example',async()=>{$('snapshot').value=JSON.stringify(await api('/system/example'),null,2);snapshotDirty=true;$('snapshot-editor').open=true;$('snapshot-hint').textContent='演示资料已加载，尚未保存';},'操作完成，演示资料已加载。请核实后点击“保存已核实资料”。');
bind('import',async()=>{const snapshot=JSON.parse($('snapshot').value);await api('/system/snapshot',{request_id:uid(),expected_revision:state.revision,snapshot});snapshotDirty=false;await refresh();$('snapshot-editor').open=false;empty('candidates','资料已更新','请重新计算完整候选，查看最新适配证据。');},'操作完成，资料已保存。可以查看候选或前往排班管理。');
function admissionReason(code) {
  const messages={AUTHORIZATION_UNVERIFIED:'审核资料缺失、过期或未覆盖服务窗口，请补充核实',AUTHORIZATION_NOT_PERMITTED:'该人员未获准承担此任务',WILLINGNESS_UNVERIFIED:'已有护工意愿记录需更新',WILLINGNESS_BLOCKED:'护工已拒绝该任务',ELDER_ACCEPTANCE_UNVERIFIED:'已有服务对象意愿记录需更新',ELDER_ACCEPTANCE_BLOCKED:'服务对象已拒绝该人员',PROTECTION_UNVERIFIED:'保护条件记录需补充核实',PROTECTION_BLOCKED:'存在保护性限制'};
  if(messages[code])return messages[code];
  const hard=/^HARD_PREFERENCE:(.+):(UNKNOWN|NOT_MET)$/.exec(code);
  if(hard)return '必要条件（'+({SMOKING:'吸烟习惯',GENDER:'性别',INTERACTION_STYLE:'沟通方式'}[hard[1]]||hard[1])+'）'+(hard[2]==='UNKNOWN'?'尚未核实':'不满足');
  const match=/^(CAPABILITIES|PROFESSIONAL|LANGUAGE):(.+):(UNVERIFIED|UNKNOWN|NOT_MET)$/.exec(code);
  if(match?.[2].startsWith('CARE_SKILL/')){
    const skill=match[2].slice('CARE_SKILL/'.length);
    return careSkillLabel(skill)+'（'+(match[3]==='NOT_MET'?'不能做或不接':'待核实')+'）';
  }
  if(match?.[2].startsWith('CARE_ITEM/'))return '自定义服务项目（请查看任务内容并核实能力）';
  if(match){const names={LIFE_CARE:'生活照护',COMPANIONSHIP:'陪伴服务',MOBILITY_ASSISTANCE:'行动协助'},categories={CAPABILITIES:'服务能力',PROFESSIONAL:'特殊资格',LANGUAGE:'沟通语言'};return categories[match[1]]+'（'+(names[match[2]]||match[2])+'）'+(match[3]==='NOT_MET'?'不满足要求':'缺少有效核实依据');}
  return code;
}
bind('fit',async()=>{const task_id=$('fit-task').value;if(!candidateTasks().some(e=>e.fit_input.task.task_id===task_id))throw Error('任务已到开始时间或已归档，请在排班管理或服务记录中跟进。');const d=await api('/evidence/recompute',{task_id});if(!candidateTasks().some(e=>e.fit_input.task.task_id===task_id)||$('fit-task').value!==task_id){renderTasks();return;}const rows=[];for(const r of d.result.roles)for(const [group,label] of [['independent','可独立'],['supervised','需带教'],['pending','待核实'],['blocked','不可承担']])for(const c of r[group])rows.push([r.role_id==='care'?'护理人员':r.role_id,workerLabel(c.worker_id),label,c.total_display||'—',(c.reason_codes?.length?'暂不推荐：'+c.reason_codes.map(admissionReason).join('；'):personText(c.explanation))]);table('candidates',['角色','护工','能否承担','匹配分','说明'],rows);});
let comparisonTaskId='', comparisonRuns=[];
function comparisonTaskLabel(task) {
  return [elderLabel(task.task_id),task.items?.join('、'),date(task.time_window.start),task.task_id]
    .filter(Boolean).join(' · ');
}
function renderComparisonTaskPicker() {
  const currentTaskId=$('fit-task').value;
  const archivedIds=new Set(archivedTasks().map(entry=>entry.task_id));
  const otherTasks=(state.snapshot?.tasks||[]).map(entry=>entry.fit_input.task)
    .filter(task=>task.task_id!==currentTaskId);
  const choices=otherTasks.map(task=>{
    const stage=archivedIds.has(task.task_id)?'已归档':new Date(task.time_window.start).getTime()<=now()?'服务窗口已开始':'';
    return {id:task.task_id,label:[comparisonTaskLabel(task),stage].filter(Boolean).join(' · ')};
  });
  populateSelect('comparison-task',[{id:'',label:'请选择任务'},...choices],'id',task=>task.label);
  const picker=$('comparison-task-picker');
  picker.hidden=!choices.length;
  if(picker.hidden)picker.open=false;
  syncComparisonTask();
}
function syncComparisonTask() {
  const selectedTask=($('comparison-task-picker').open&&$('comparison-task').value)||$('fit-task').value;
  const task=taskOf(selectedTask);
  $('comparison-task-label').textContent=task?comparisonTaskLabel(task):'暂无可查看的任务';
  const nextTaskId=task?.task_id||'';
  if(nextTaskId!==comparisonTaskId){
    comparisonTaskId=nextTaskId;
    clearComparison();
  }
}
function clearComparison(){
  comparisonRuns=[];
  $('comparison-options').hidden=true;
  populateSelect('comparison-before',[],'run_id');
  populateSelect('comparison-after',[],'run_id');
  for(const id of ['comparison-status','comparison-candidates','comparison-evidence'])$(id).replaceChildren();
}
$('comparison-task').onchange=()=>{
  syncComparisonTask();
  updateAvailability();
};
$('comparison-task-picker').addEventListener('toggle',()=>{
  if(!$('comparison-task-picker').open)$('comparison-task').value='';
  syncComparisonTask();
  updateAvailability();
});
bind('load-comparison-runs',async()=>{
  const taskId=comparisonTaskId;
  if(!taskId)throw Error('请先选择要对比的任务。');
  const runs=await api('/evidence/runs?task_id='+encodeURIComponent(taskId));
  if(taskId!==comparisonTaskId)return false;
  clearComparison();
  comparisonRuns=runs;
  const label=r=>date(r.as_of)+' · '+r.run_id.slice(-8)+(r.proposal_id?' · 有排班方案':'');
  populateSelect('comparison-before',comparisonRuns,'run_id',label);
  populateSelect('comparison-after',comparisonRuns,'run_id',label);
  if(comparisonRuns.length>=2){
    $('comparison-before').value=comparisonRuns[1].run_id;
    $('comparison-options').hidden=false;
  }
  const count=comparisonRuns.length;
  $('comparison-status').textContent=count>=2?'已读取 '+count+' 条历史计算':
    count===1?'只有一条历史计算，至少需要两条才能对比。':'此任务暂无已保存的历史计算。';
  return true;
},current=>current?'已读取历史计算。':'');
bind('compare-calculations',async()=>{
  const taskId=comparisonTaskId;
  const before=comparisonRuns.find(r=>r.run_id===$('comparison-before').value);
  const after=comparisonRuns.find(r=>r.run_id===$('comparison-after').value);
  if(!before||!after)throw Error('请先读取历史计算并选择两次结果。');
  if(before.run_id===after.run_id)throw Error('请选择两条不同的历史计算。');
  const data=await api('/evidence/comparisons',{request_id:uid(),before_run_id:before.run_id,after_run_id:after.run_id,
    before_proposal_id:after.proposal_id?before.proposal_id:null,after_proposal_id:before.proposal_id?after.proposal_id:null});
  if(taskId!==comparisonTaskId)return false;
  const summary=item=>{
    if(!item?.scores)return '—';
    const counts=item.sample_counts;
    const relationship=counts&&(!counts.elder||!counts.worker_pair)?
      (counts.elder||counts.worker_pair?'（关系反馈不全）':'（先验值）'):'';
    const fulfillment=counts?.L===0?'（先验值）':'';
    const score=['A','P','R','L'].map(key=>key+' '+(item.scores[key]?.toFixed(2)??'—')+
      (key==='R'?relationship:key==='L'?fulfillment:'')).join(' · ');
    return stacked(score,counts?'关系样本 '+counts.elder+' / '+counts.worker_pair+' · 履约样本 '+counts.L:'');
  };
  const admission={INDEPENDENT:'可独立',SUPERVISED:'需带教',PENDING:'待核实',BLOCKED:'不可承担'};
  const stage=item=>item?(admission[item.admission]||item.admission):'无候选记录';
  table('comparison-candidates',['人员','能否承担的变化','较早的匹配分','较新的匹配分'],data.candidates.map(c=>[
    workerLabel(c.worker_id)+' / '+c.role_id,stage(c.before)+' → '+stage(c.after),summary(c.before),summary(c.after)
  ]),'人选状态和匹配分没有变化');
  const codes={ADDED:'新增有效证据',REVISED:'证据版本更新',REVOKED:'撤销',REVISED_OUT:'修订后不再参与计算',
    OUTSIDE_HISTORY_WINDOW:'超出 90 天历史窗口',NO_LONGER_ELIGIBLE:'不再符合计算条件'};
  const refs=r=>r?r.evidence_ref+'（版本 '+r.version+'）':'—';
  const evidenceRows=data.evidence_changes.map(c=>[codes[c.code],refs(c.before),refs(c.after)]);
  evidenceRows.push(...data.certificate_expirations.map(c=>['资格到期',workerLabel(c.worker_id)+' · '+c.evidence_ref,date(c.valid_until)]));
  table('comparison-evidence',['变化原因','原依据','新依据'],evidenceRows,'参与计算的历史证据及所列资格未发生变化');
  const describe=s=>s.backend+' · '+s.status+' · '+(s.assignments.length?
    s.assignments.map(a=>people(a)+' '+timeRange(a)).join('、'):'本任务未排入');
  const schedule=data.schedule.before?'排班结果：'+describe(data.schedule.before)+' → '+describe(data.schedule.after):'本次对比只查看人选状态和匹配分。';
  $('comparison-status').textContent=[data.task_id,data.id,date(data.before.as_of)+' → '+date(data.after.as_of),
    data.before.rule_version+' → '+data.after.rule_version,schedule].join(' · ');
  return true;
},current=>current?'已保存计算对比。':'计算对比已保存。');
async function prepareScheduleTravel(replaceIds=[]){
  if(state.automatic_travel===false)return;
  const panel=$('auto-travel-progress'),message=$('auto-travel-progress-text');panel.hidden=false;message.textContent='正在检查并自动补齐通勤路线…';
  try{
    const job=await api('/maps/prepare',{request_id:uid(),expected_revision:state.revision,mode:$('schedule-travel-mode').value,replace_assignment_ids:replaceIds});
    while(true){
      const current=await api('/maps/jobs/'+job.job_id);
      message.textContent=current.progress?.message||'正在自动计算通勤…';$('status').textContent=message.textContent;
      if(current.status==='FAILED')throw Error(current.error.detail);
      if(current.status==='COMPLETE'){await refresh();break;}
      await new Promise(resolve=>setTimeout(resolve,500));
    }
  }finally{panel.hidden=true;}
}
function scheduleResultMessage(result,replan=false){
  const count=result.assignments.length,missing=result.unassigned.length;
  if(!count){
    if(result.solver_status==='UNKNOWN')return '本次搜索达到限制，尚未找到可确认安排。请查看未安排原因。'+(replan?'原正式安排继续保留。':'');
    return '本次未生成可确认安排'+(missing?'，'+missing+' 项任务未安排':'')+'。请查看下方未安排原因和处理入口。'+(replan?'原正式安排继续保留。':'');
  }
  return '操作完成，已生成 '+count+' 项待确认安排'+(missing?'，仍有 '+missing+' 项任务未安排':'')+'。'+(result.solver_status==='FEASIBLE'?'搜索达到限制，当前方案尚未证明最优。':'')+'请核对人员和时间，再跟进本份草案的确认；正式锁定后生效。'+(replan?'原正式安排在新方案锁定前保留。':'');
}
bind('solve',async()=>{await prepareScheduleTravel();const result=await api('/schedule/solve',{request_id:uid(),backend:$('backend').value,auto_travel:false});selectedProposalId=result.proposal_id;await refresh();navigate('schedule',true,true,'drafts','?'+new URLSearchParams(proposalParams(result.proposal_id)));return result;},scheduleResultMessage);
bind('replan',async()=>{const ids=[...selectedAssignments];if(!ids.length)throw Error('请先勾选需要重排的未开始安排');await prepareScheduleTravel(ids);const result=await api('/schedule/replan',{request_id:uid(),replace_assignment_ids:ids,backend:$('backend').value,auto_travel:false});selectedProposalId=result.proposal_id;await refresh();navigate('schedule',true,true,'drafts','?'+new URLSearchParams(proposalParams(result.proposal_id)));return result;},result=>scheduleResultMessage(result,true));
bind('commit',async()=>{
  if(!proposalUsable())throw Error('请选择有效的排班草案');
  const pid=proposal.proposal_id;
  try{
    await api('/schedule/commit',{commit_key:pid,proposal_id:pid,proposal_version:proposal.proposal_version});
  }catch(error){
    await refresh();
    if(!state.proposals.some(p=>p.proposal_id===pid&&p.status==='COMMITTED'))throw error;
    return;
  }
  await refresh();
},()=>actionMessage('整份建议已正式锁定。',routeLink('schedule','查看正式安排','text-link','assignments')));
bind('cancel',async()=>{
  const ids=[...selectedAssignments], reason=$('cancel-reason').value.trim();
  let cancelled=0;
  try {
    for(const id of ids) {
      await api('/schedule/cancel',{request_id:uid(),assignment_id:id,reason});
      cancelled++;
    }
  } catch(error) {
    if(cancelled)throw Error('已取消 '+cancelled+' 项。剩余安排请核对列表后继续处理。'+error.message);
    throw error;
  } finally {await refresh();}
  $('cancel-reason').value='';
  return cancelled;
},count=>`已取消 ${count} 项正式安排。请通知对应的服务对象和护工。`);
bind('feedback',async()=>{
  const service=state.services.find(s=>s.service_id===$('feedback-service').value);
  if(!service)throw Error('请选择实际服务。');
  await saveEvidence('/service-feedback/submissions',{service_id:service.service_id,
    expected_version:service.version,worker_id:$('feedback-worker').value,source:'SELF',
    answer:$('answer').value,question_version:'1'});
  $('answer').value='';await refresh();
},'老人的回答已保存并生效。');
bind('review',async()=>{
  await saveEvidence('/services/fulfillment-review',{service_id:$('feedback-service').value,
    worker_id:$('feedback-worker').value,version:Number($('evidence-version').value),
    evidence_ref:$('evidence-ref').value,outcome:$('outcome').value,
    standard_version:$('standard').value,reason:$('review-reason').value});
  await refresh();
},()=>actionMessage('服务核实结果已保存，等待发布。',routeLink('feedback','查看待发布证据','text-link','publish')));
bind('publish',async()=>{
  const expected=[];
  for(const [key,kind] of [['evidence','feedback'],['fulfillment','fulfillment']]){
    for(const record of state.feedback?.[key]||[]){
      if(!record.published)expected.push({kind,sequence:record.sequence,version:record.version});
    }
  }
  await saveEvidence('/evidence/publish',{reason:$('publication-reason').value.trim(),expected_evidence:expected});
  $('publication-reason').value='';
  await refresh();
},()=>actionMessage('证据已发布，可重新计算候选以查看更新后的匹配结果。',routeLink('tasks','查看人选及匹配原因','text-link','evidence')));

let appliedWorkTarget, assignmentWorkScope='';
function applyWorkTarget() {
  if (!connected) return;
  const {currentPage:page,currentSection:section}=navigation;
  const params=new URLSearchParams(location.search);
  const proposalId=params.get('proposal'), service=params.get('service'), quote=params.get('quote');
  const receipt=params.get('receipt'), task=params.get('task'), assignment=params.get('assignment'), worker=params.get('worker');
  const elderReply=params.get('reply')==='elder', work=params.get('work');
  const key=JSON.stringify([page,section,proposalId,service,quote,receipt,task,assignment,elderReply,work,worker]);
  if (key===appliedWorkTarget) return;
  appliedWorkTarget=key;

  function choose(id, value) {
    if ($(id).value!==value) {
      $(id).value=value;
      $(id).onchange?.();
    }
    return $(id).value===value;
  }
  function focusPanel(id) {
    if ($(id).hidden) return;
    const heading=$(id).querySelector('h2');
    heading.focus({preventScroll:true});
    $(id).scrollIntoView({block:'start'});
  }

  if (proposalId && proposalId!==selectedProposalId && ((page==='schedule'&&section==='drafts')||page==='confirmations')) {
    selectedProposalId=proposalId;
    collectionPages.delete('confirmations');
    syncProposals();
  } else if(!proposalId && !selectedProposalId && (page==='schedule'||page==='confirmations')) syncProposals();
  if (page==='confirmations' && elderReply && task && proposalUsable() && selectedProposalId===proposalId) {
    const reply=selectedRecord().confirmation_blockers?.find(item=>item.task_id===task && needsElderReply(item));
    if (reply) openConfirmationRow(task,'ELDER',reply.person_id);
  }
  if(page==='confirmations' && work==='issues' && proposalUsable() && selectedProposalId===proposalId) {
    const target=selectedRecord().confirmation_blockers?.length ? $('confirmation-scope') : $('confirmation-caption');
    target.tabIndex=-1;
    target.focus();
  }
  if(page==='review' && section==='applications' && work==='setup' && !state.snapshot) $('setup-site').focus();
  if(page==='review' && section==='quotes' && quote) {
    if(!choose('quote-task',quote)) {
      $('quote-readiness').textContent='链接中的任务已离开报价范围，请重新选择任务。';
      $('quote-readiness').hidden=false;
    }
  }
  if(page==='tasks' && section==='evidence' && task) choose('fit-task',task);
  if(page==='schedule' && section==='assignments') {
    const scope=assignment || (work==='issues'?'issues':'');
    if(scope!==assignmentWorkScope) {
      selectedAssignments.clear();
      $('assignment-filter').value='ALL';
      assignmentWorkScope=scope;
    }
    renderAssignments();
  }
  if(page==='services' && section==='overdue') renderUnreportedServices();
  if(page==='services' && section==='history') renderServiceHistory();
  if(page==='archive' && section==='closing' && task && choose('close-task',task)) $('close-task-reason').focus();
  if(page==='services' && section==='completion' && service) {
    if (!choose('completion-service',service)) $('completion-instruction').textContent='链接中的服务已处理或无法查看，请从列表选择待处理记录。';
    else $('completion-service').focus();
  }
  if(page==='my-schedule' && section==='record' && assignment) choose('care-service-assignment',assignment);
  if(page==='feedback' && section==='fulfillment') {
    renderFulfillmentQueue();
    if(service && worker && choose('feedback-service',service) && choose('feedback-worker',worker)) {
      const records=(state.feedback?.fulfillment||[]).filter(r=>r.service_id===service&&r.worker_id===worker);
      $('evidence-version').value=1+Math.max(0,...records.map(r=>r.version));
      $('outcome').focus();
    }
  }
  if(page==='feedback' && ['feedback','verification'].includes(section)) {
    const item=receipt && pendingFeedbackReceipts().find(r=>r.id===receipt);
    if(item) {
      choose('feedback-service',item.service_id);
      if(choose('feedback-worker',item.worker_id)) choose('feedback-review-id',item.id);
      focusPanel('feedback-review-panel');
    } else if(service) choose('feedback-service',service);
    else if(receipt) focusPanel('feedback-queue-panel');
  }
  updateAvailability();
}
document.addEventListener('workbench:navigate',applyWorkTarget);
document.addEventListener('workbench:state',applyWorkTarget);

$('current-date').textContent=new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',year:'numeric',month:'long',day:'numeric',weekday:'long'}).format(new Date());
document.querySelectorAll('a[data-page]').forEach(a=>{a.href=pagePaths[a.dataset.page]+(a.dataset.search||'')+(a.dataset.section?'#'+a.dataset.section:'');});
navigate(pageFromPath(),false,false);
renderTasks();renderAssignments();renderServices();renderAdminTodos();syncProposals();
empty('candidates','还没有查找人选','请选择任务，再查找可安排的护工。');updateAvailability();
action(refresh,$('global-refresh'),'');

// Advance time-dependent views without refreshing or erasing unfinished form input.
let timeViewKey='';
function updateTimedViews(){
  if(!connected||busy)return;
  const key=JSON.stringify([candidateTasks().map(e=>e.fit_input.task.task_id),pendingProposals().map(p=>p.proposal_id),
    expiredUnassignedTasks().map(e=>e.fit_input.task.task_id),
    state.assignments.map(a=>[a.assignment_id,assignmentStatus(a),new Date(a.start).getTime()<=now()]),
    (state.pending_confirmations||[]).map(c=>[new Date(c.expires_at).getTime()>now(),myReplyCurrent(c)])]);
  if(proposal?.proposal_id && String(proposalUsable()) !== $('proposal-status').dataset.usable) {
    syncProposals();updateAvailability();
  }
  if(key===timeViewKey)return;timeViewKey=key;
  if(portalOf(navigation.currentPage)==='caregiver')renderMySchedule(true);
  else if(portalOf(navigation.currentPage)==='admin'){renderTasks();renderAssignments();renderAdminTodos();renderUnreportedServices();renderServiceHistory();}
}
setInterval(updateTimedViews,1000);
