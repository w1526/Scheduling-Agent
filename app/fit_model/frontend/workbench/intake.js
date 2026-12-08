'use strict';

// Shares the local workbench router, request handling and server-owned state.
const serviceLabels={LIFE_CARE:'生活照护',COMPANIONSHIP:'陪伴服务',MOBILITY_ASSISTANCE:'行动协助'};
const careSkills=JSON.parse($('care-skill-catalog').textContent);
const groupLabels={DAILY:'常规生活技能',COMPANION:'日常陪伴'};
const careSkillLabels = {
  协助进食: '帮忙吃饭',
  协助饮水: '帮忙喝水',
  协助穿脱衣: '帮忙穿脱衣服',
  协助洗漱: '帮忙洗脸刷牙',
  聊天陪伴: '陪着聊天',
  搀扶行走: '扶着走路',
  床椅转移: '帮忙在床和椅子之间挪动（含轮椅）',
  协助起身: '帮忙起身',
  协助翻身: '帮忙翻身',
  协助如厕: '帮忙上厕所',
  助浴: '帮忙洗澡',
  陪同外出: '陪着出门',
};
function careSkillLabel(skill){return careSkillLabels[skill]||skill;}
const individualSkills=careSkills.individual.map(skill=>[skill,careSkillLabel(skill)]);
const allSkills=[...Object.values(careSkills.groups).flat().map(skill=>[skill,careSkillLabel(skill)]),...individualSkills];
function addCheckOptions(id,options){
  for(const [key,title] of options){
    const label=node('label',undefined,'check-field'),input=node('input');
    input.type='checkbox';input.value=key;
    label.append(input,node('span',title));$(id).append(label);
  }
}
function readSkillChecks(id){return [...$(id).querySelectorAll('input:checked')].map(input=>input.value);}
function setSkillChecks(id,selected){for(const input of $(id).querySelectorAll('input'))input.checked=selected.includes(input.value);}
addCheckOptions('worker-skill-exclusions',allSkills);
for(const prefix of ['review','supplement']){
  addCheckOptions(prefix+'-skill-exclusions',allSkills);
  addCheckOptions(prefix+'-individual-skills',individualSkills);
  addCheckOptions(prefix+'-skill-groups',Object.entries(careSkills.groups).map(([key,skills])=>[key,groupLabels[key]+'（'+skills.map(careSkillLabel).join('、')+'）']));
}

const languageCatalog=Object.entries(JSON.parse($('language-catalog').textContent));
const languageSearch=$('worker-languages'),otherLanguages=$('worker-language-other');
function languageKey(text){return text.normalize('NFKC').toLowerCase().replace(/\s/gu,'');}
const languageKeys=new Map(languageCatalog.map(([label,aliases])=>[label,[label,...aliases].map(languageKey)]));
const languageLabels=new Map([...languageKeys].flatMap(([label,keys])=>keys.map(key=>[key,label])));
addCheckOptions('worker-language-options',languageCatalog.map(([label])=>[label,label]));
const languageChecks=[...$('worker-language-options').querySelectorAll('input')];
function readWorkerLanguages(){
  const selected=languageChecks.filter(input=>input.checked).map(input=>input.value);
  const other=otherLanguages.value.split('\n').map(text=>text.trim()).filter(Boolean);
  return [...new Set([...selected,...other.map(text=>languageLabels.get(languageKey(text))||text)])];
}
function renderWorkerLanguages(){
  const query=languageKey(languageSearch.value);
  for(const input of languageChecks){
    input.closest('label').hidden=!languageKeys.get(input.value).some(key=>key.includes(query));
  }
  $('worker-language-no-results').hidden=languageChecks.some(input=>!input.closest('label').hidden);
  const values=readWorkerLanguages();
  $('worker-language-selection').textContent=values.length?'已填写：'+values.join('、'):'请勾选可沟通的语言，可多选。';
  languageSearch.setCustomValidity(values.length?'':'请至少选择或填写一种可沟通语言或方言。');
  let otherError='';
  if(values.length>30)otherError='最多填写 30 项语言或沟通限制。';
  if(values.some(text=>[...text].length>300))otherError='每行最多填写 300 字。';
  otherLanguages.setCustomValidity(otherError);
  if(languageSearch.validity.valid)clearFieldError(languageSearch);
  if(otherLanguages.validity.valid)clearFieldError(otherLanguages);
}
function setWorkerLanguages(values){
  const labels=values.map(text=>languageLabels.get(languageKey(text))||text);
  for(const input of languageChecks)input.checked=labels.includes(input.value);
  otherLanguages.value=labels.filter(label=>!languageKeys.has(label)).join('\n');
  renderWorkerLanguages();
}
languageSearch.addEventListener('input',renderWorkerLanguages);
otherLanguages.addEventListener('input',renderWorkerLanguages);
$('worker-language-options').addEventListener('change',renderWorkerLanguages);
languageSearch.addEventListener('keydown',event=>{
  if(event.key==='Enter'&&!event.isComposing)event.preventDefault();
});

function setReviewedSkills(prefix,skills){
  setSkillChecks(prefix+'-skill-groups',skills.groups||[]);
  setSkillChecks(prefix+'-individual-skills',skills.individual||[]);
  setSkillChecks(prefix+'-skill-exclusions',skills.reviewer_exclusions||[]);
}
function readReviewedSkills(prefix){
  return {confirmed_skill_groups:readSkillChecks(prefix+'-skill-groups'),
    confirmed_individual_skills:readSkillChecks(prefix+'-individual-skills'),
    reviewed_skill_exclusions:readSkillChecks(prefix+'-skill-exclusions')};
}
const intakeLabels={PENDING:'待审核',APPROVED:'已通过',RETURNED:'已退回',CANCELLED:'已关闭',EXPIRED:'过期未安排'};
const matchingChoices=taskPreferenceChoices;
const requestTaskOptions=mountTaskFormOptions('request',text=>languageLabels.get(languageKey(text))||text);
const requestLocation=mountServiceLocation({host:$('request-location-picker'),input:$('request-location'),showSaved:true,
  lookup:body=>api(portalOf(navigation.currentPage)==='elder'?'/family/service-location':'/maps/service-location',body)});
let reviewLocation=null;
function matchingLabel(dimension,target){return matchingChoices[dimension]?.options.find(([v])=>v===target)?.[1]||target;}
function readReviewedTraits(){return Object.fromEntries(Object.keys(matchingChoices).map(d=>[d,value('review-trait-'+d)]).filter(([,v])=>v));}
function readReviewedPreferences(){return Object.keys(matchingChoices).filter(d=>value('review-preference-'+d)).map(d=>({dimension_id:d,target:value('review-preference-'+d),kind:value('review-strength-'+d)}));}
function updateMatchingRequirements(){
  $('review-traits-verified').required=Object.keys(readReviewedTraits()).length>0;
  $('review-preferences-verified').required=false;
  for(const id of ['review-traits-verified','review-preferences-verified'])if(!$(id).required)clearFieldError($(id));
  for(const d of Object.keys(matchingChoices))$('review-strength-'+d).disabled=$('review-task-fields').disabled||!value('review-preference-'+d);
}
for(const [dimension,config] of Object.entries(matchingChoices)){
  const trait=selectOptions([['','尚未核实'],...config.options],'');trait.id='review-trait-'+dimension;
  $('review-traits').append(formLabel(config.label,trait));
  const target=selectOptions([['','未录入该项要求'],...config.options],'');target.id='review-preference-'+dimension;
  const strength=selectOptions([['SOFT','优先考虑'],['HARD','必须满足']],'SOFT');strength.id='review-strength-'+dimension;
  const row=node('div',undefined,'form-grid');row.append(formLabel(config.label+'要求',target),formLabel('要求程度',strength));$('review-preferences').append(row);
  trait.onchange=target.onchange=updateMatchingRequirements;
}
let editingWorker=null,editingRequest=null,reviewingId=null,reviewingVersion=null;
let automaticReviewPreferences=[];
let workerPhotos=[],profileId=null,requestDetailId=null;
function workerTab(tab){
  const page=tab==='register'?'workers':'worker-records';
  if(navigation.currentPage!==page)navigate(page);
  $('worker-profile-detail').hidden=true;
}
function photoGallery(target,photos,editable=false){
  $(target).replaceChildren();
  for(const p of photos){const item=node('div',undefined,'certificate-item'),link=node('a');link.href=p.url;link.target='_blank';link.rel='noopener';const img=node('img');img.src=p.url;img.alt=p.name;link.append(img,node('span',p.name));item.append(link);
    if(editable){const remove=node('button','移除','btn btn-secondary');remove.type='button';remove.onclick=()=>{workerPhotos=workerPhotos.filter(x=>x!==p);photoGallery(target,workerPhotos,true);};item.append(remove);}$(target).append(item);}
}
$('worker-photos').onchange=e=>action(async()=>{
  const files=[...e.target.files];if(files.length+workerPhotos.length>3)throw Error('最多保留 3 张证书照片。');
  for(const f of files){if(f.size>1000000||!['image/jpeg','image/png','image/webp'].includes(f.type))throw Error('仅支持 JPG、PNG、WebP，每张不超过 1 MB。');}
  for(const f of files){const content=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(',')[1]);reader.onerror=()=>reject(Error('照片读取失败'));reader.readAsDataURL(f);});workerPhotos.push(await api('/intake/certificates',{request_id:uid(),name:f.name,content}));photoGallery('worker-photo-list',workerPhotos,true);}
  e.target.value='';
},null,'证书照片已上传，请提交登记以关联档案。');
function organizationField(){$('worker-organization').required=value('worker-address-type')==='INSTITUTION';}
$('worker-address-type').onchange=organizationField;
let reviewTab=navigation.currentPage==='review'?navigation.currentSection:'applications';
function selectReviewTab(tab,fromNavigation=false){
  if(!['applications','quotes','automation','admission','travel'].includes(tab))tab='applications';
  if(!fromNavigation&&navigation.currentPage==='review'&&navigation.currentSection!==tab){navigate('review',true,true,tab);return;}
  reviewTab=tab;
  $('review-detail').hidden=navigation.currentPage!=='review-detail';
}
document.addEventListener('workbench:navigate',()=>{
  if(navigation.currentPage==='review')selectReviewTab(navigation.currentSection,true);
  if(navigation.currentPage==='review-detail')syncReviewPage();
});
const submissions=()=>state.intake||[];
const value=id=>$(id).value.trim();
const checked=id=>$(id).checked;
requireFields(['request-declaration','setup-verified','review-identity','review-details','review-qualification','review-ledger-verified','review-requirements','admission-verified','travel-verified']);
const lineValues=id=>value(id).split('\n').map(s=>s.trim()).filter(Boolean);
const aware=id=>value(id)?value(id)+(value(id).length===16?':00':'')+'+08:00':'';
function requestWindow(){
  const start=Date.parse(aware('request-start'));
  const end=Date.parse(aware('request-end'));
  const latest=Date.parse(aware('request-latest-start'));
  const minutes=Number(value('request-duration'))||(!Number.isFinite(latest)?(end-start)/60000:NaN);
  const lastEnd=Number.isFinite(latest)?latest+minutes*60000:Number.isFinite(end)?end:start+minutes*60000;
  return {start,end,latest,minutes,lastEnd:Number.isFinite(end)?Math.min(end,lastEnd):lastEnd};
}
const statusLabel=s=>node('span',intakeLabels[s]||s,'status-badge '+(s==='PENDING'?'amber':s==='RETURNED'?'red':''));

function inputField(label,type,value=''){
  const control=node('input');control.type=type;control.value=value;control.required=true;
  return {control,label:formLabel(label,control)};
}
function addWindow(data={}){
  const row=node('div',undefined,'intake-window');
  const start=inputField('开始时间','datetime-local',localInput(data.start)),end=inputField('结束时间','datetime-local',localInput(data.end));
  start.control.className='window-start';end.control.className='window-end';
  const remove=node('button','移除','btn btn-secondary');remove.type='button';remove.onclick=()=>row.remove();
  row.append(start.label,end.label,remove);$('worker-windows').append(row);
}
function readWindows(){return[...$('worker-windows').children].map(row=>({start:row.querySelector('.window-start').value+':00+08:00',end:row.querySelector('.window-end').value+':00+08:00'}));}
function addLedger(){
  const row=node('div',undefined,'intake-ledger');const kind=selectOptions([['WORK','其他工作'],['REST','休息']],'WORK');kind.className='ledger-kind';
  row.append(formLabel('记录类型',kind));
  for(const [name,label,type] of [['start','开始时间','datetime-local'],['end','结束时间','datetime-local'],['location','地点','text']]){const f=inputField(label,type);f.control.className='ledger-'+name;row.append(f.label);}
  const remove=node('button','移除','btn btn-secondary');remove.type='button';remove.onclick=()=>row.remove();row.append(remove);$('review-ledger').append(row);
}
function readLedger(){return[...$('review-ledger').children].map(row=>({kind:row.querySelector('.ledger-kind').value,start:row.querySelector('.ledger-start').value+':00+08:00',end:row.querySelector('.ledger-end').value+':00+08:00',location:row.querySelector('.ledger-location').value.trim()}));}
function qualificationFields(){const has=Boolean(value('worker-occupation'));for(const id of ['worker-level','worker-certificate']){$(id).disabled=!has;$(id).required=has;$(id).closest('label').hidden=!has;}}
function requestIdentity(){const family=value('request-source')==='FAMILY';$('request-relationship').required=family;$('request-relationship').closest('label').hidden=!family;}
function proxyFields(){const needed=value('review-expression')==='PROXY';for(const id of ['review-proxy','review-proxy-basis']){$(id).required=needed;$(id).disabled=!needed;}}
$('worker-occupation').onchange=qualificationFields;$('request-source').onchange=requestIdentity;$('review-expression').onchange=proxyFields;
$('worker-add-window').onclick=()=>addWindow();$('review-add-ledger').onclick=addLedger;
function resetIntakeForm(id){
  $(id).reset();
  if(id==='worker-form'){editingWorker=null;workerPhotos=[];photoGallery('worker-photo-list',workerPhotos,true);$('worker-edit-hint').hidden=true;$('worker-windows').replaceChildren();qualificationFields();organizationField();$('worker-language-picker').open=false;renderWorkerLanguages();}
  if(id==='request-form'){
    editingRequest=null;$('request-edit-hint').hidden=true;requestTaskOptions.fill({});
    requestLocation.reset();
    $('request-task-options').querySelector('details').open=false;
    requestIdentity();if(typeof applyFamilyDefaults==='function')applyFamilyDefaults();
  }
}
document.querySelectorAll('.intake-reset').forEach(b=>b.onclick=()=>resetIntakeForm(b.dataset.form));

// Keep validation visible in the form instead of relying on browser popovers.
const workerForm=$('worker-form');
workerForm.noValidate=true;
const workerErrors=node('div',undefined,'form-errors');
workerErrors.id='worker-form-errors';workerErrors.hidden=true;workerErrors.tabIndex=-1;
workerErrors.setAttribute('role','alert');
workerForm.querySelector('.form-actions').before(workerErrors);
let workerValidationShown=false;
function revealWorkerField(control){
  for(let parent=control.parentElement;parent&&parent!==workerForm;parent=parent.parentElement)if(parent.tagName==='DETAILS')parent.open=true;
  document.dispatchEvent(new CustomEvent('workbench:reveal-field',{detail:{control}}));
  control.focus({preventScroll:true});control.scrollIntoView({block:'nearest',behavior:'instant'});
}
function clearWorkerErrors(){
  workerForm.querySelectorAll('.field-error').forEach(error=>error.remove());
  workerForm.querySelectorAll('[data-worker-error]').forEach(control=>{
    const ids=(control.getAttribute('aria-describedby')||'').split(' ').filter(id=>id&&id!==control.dataset.workerError);
    if(ids.length)control.setAttribute('aria-describedby',ids.join(' '));else control.removeAttribute('aria-describedby');
    control.removeAttribute('aria-invalid');delete control.dataset.workerError;
  });
  workerErrors.replaceChildren();workerErrors.hidden=true;
}
function validateWorkerForm(focus=false){
  clearWorkerErrors();
  const errors=new Map();
  for(const control of workerForm.querySelectorAll('input,select,textarea')){
    if(!control.willValidate)continue;
    const label=[...(control.closest('label')?.childNodes||[])].filter(n=>n.nodeType===Node.TEXT_NODE).map(n=>n.textContent).join('').replace(/\*/g,'').trim()||'此项';
    const v=control.validity;
    if(v.valueMissing||(control.required&&control.type!=='checkbox'&&!control.value.trim()))errors.set(control,'请填写'+label+'。');
    else if(v.patternMismatch)errors.set(control,label+'须为以 13–19 开头的 11 位大陆手机号码，例如 13800138000。');
    else if(v.rangeUnderflow||v.rangeOverflow||v.stepMismatch||v.badInput)errors.set(control,label+'请填写 '+control.min+'–'+control.max+' 范围内的整数。');
    else if(!v.valid)errors.set(control,label+'：'+control.validationMessage);
  }
  if(!checked('worker-declaration'))errors.set($('worker-declaration'),'请勾选资料真实及提交审核声明。');
  if(Boolean(value('worker-emergency-name'))!==Boolean(value('worker-emergency-phone')))errors.set($(value('worker-emergency-name')?'worker-emergency-phone':'worker-emergency-name'),'紧急联系人姓名与电话请一起填写，或同时留空。');
  if(value('worker-occupation')==='长期照护师'&&Number(value('worker-level'))<3)errors.set($('worker-level'),'长期照护师请选择三级、四级或五级。');
  const windows=[...$('worker-windows').children].map(row=>({start:row.querySelector('.window-start'),end:row.querySelector('.window-end')}));
  const complete=[];
  for(const w of windows){
    if(!w.start.value||!w.end.value)continue;
    const start=new Date(w.start.value+':00+08:00').getTime(),end=new Date(w.end.value+':00+08:00').getTime();
    if(start<now())errors.set(w.start,'可服务时段不能早于当前时间。');
    if(end<=start)errors.set(w.end,'结束时间须晚于开始时间。');
    if(complete.some(other=>start<other.end&&end>other.start))errors.set(w.start,'可服务时段不能重叠。');
    complete.push({start,end});
  }
  if(!errors.size)return true;
  workerErrors.hidden=false;workerErrors.append(node('strong','登记尚未提交，请修改以下 '+errors.size+' 项：'));
  const list=node('ul');
  let index=0;
  for(const [control,message] of errors){
    const error=node('span',message,'field-error');error.id='worker-field-error-'+index++;
    control.setAttribute('aria-invalid','true');control.dataset.workerError=error.id;
    control.setAttribute('aria-describedby',[control.getAttribute('aria-describedby'),error.id].filter(Boolean).join(' '));
    (control.closest('label')||control.parentElement).append(error);
    const item=node('li'),link=node('button',message);link.type='button';link.onclick=()=>revealWorkerField(control);item.append(link);list.append(item);
  }
  workerErrors.append(list);
  if(focus)revealWorkerField(errors.keys().next().value);
  return false;
}
for(const event of ['input','change'])workerForm.addEventListener(event,()=>{if(workerValidationShown)validateWorkerForm();});
workerForm.addEventListener('reset',()=>{clearWorkerErrors();workerValidationShown=false;});

$('worker-form').onsubmit=async e=>{e.preventDefault();if(busy)return;
  workerValidationShown=true;if(!validateWorkerForm(true))return;
  const saved=await action(async()=>{
  if(!checked('worker-declaration'))throw Error('请先确认登记资料声明。');
  const data={name:value('worker-name'),phone:value('worker-phone'),base_location:value('worker-base'),skills:Object.keys(serviceLabels).filter(k=>checked('worker-skill-'+k)),
    availability:readWindows(),qualification:value('worker-occupation')?{occupation:value('worker-occupation'),level:Number(value('worker-level')),number:value('worker-certificate')}:null,notes:value('worker-notes'),declaration:true};
  Object.assign(data,{gender:value('worker-gender'),address_type:value('worker-address-type'),organization:value('worker-organization'),experience_years:Number(value('worker-experience')),languages:readWorkerLanguages(),personality:value('worker-personality'),habits:value('worker-habits'),skill_details:value('worker-skill-details'),service_preferences:value('worker-preferences'),emergency_name:value('worker-emergency-name'),emergency_phone:value('worker-emergency-phone'),certificate_photos:workerPhotos});
  data.skill_exclusions=readSkillChecks('worker-skill-exclusions');
  const p={request_id:uid(),data};if(editingWorker)Object.assign(p,{submission_id:editingWorker.submission_id,expected_version:editingWorker.version});
  await api('/intake/workers',p);resetIntakeForm('worker-form');await refresh();workerTab('records');
},e.submitter,'操作完成，护理人员登记已提交，等待站点审核。');
  if(!saved){workerErrors.hidden=false;workerErrors.replaceChildren(node('strong','登记未完成：'+$('status').textContent));revealWorkerField(workerErrors);}
};
$('request-form').onsubmit=e=>{e.preventDefault();action(async()=>{
  if(!checked('request-declaration'))throw Error('请先确认需求提交声明。');
  const data={...requestTaskOptions.read(),elder_name:value('request-elder'),contact_name:value('request-contact'),phone:value('request-phone'),submitted_by:value('request-source'),relationship:value('request-relationship'),service_type:value('request-type'),location:value('request-location'),items:lineValues('request-items'),start:aware('request-start'),end:aware('request-end')||null,latest_start:aware('request-latest-start')||null,duration_minutes:value('request-duration')?Number(value('request-duration')):null,notes:value('request-notes'),declaration:true};
  data.skill_matching=true;
  if(requestLocation.read())data.location_selection=requestLocation.read();
  const p={request_id:uid(),data};if(editingRequest)Object.assign(p,{submission_id:editingRequest.submission_id,expected_version:editingRequest.version});
  await api(portalOf(navigation.currentPage)==='elder'?'/family/tasks':'/intake/tasks',p);resetIntakeForm('request-form');await refresh();navigate('request-records');
},e.submitter,'操作完成，护理需求已提交。审核通过后进入任务列表。');};

function editSubmission(record){
  const d=record.data;
  if(record.kind==='WORKER'){
    resetIntakeForm('worker-form');editingWorker=record;
    for(const [id,k] of [['worker-name','name'],['worker-phone','phone'],['worker-base','base_location'],['worker-notes','notes']])$(id).value=d[k]||'';
    for(const [id,k] of [['worker-gender','gender'],['worker-address-type','address_type'],['worker-organization','organization'],['worker-experience','experience_years'],['worker-personality','personality'],['worker-habits','habits'],['worker-skill-details','skill_details'],['worker-preferences','service_preferences'],['worker-emergency-name','emergency_name'],['worker-emergency-phone','emergency_phone']])$(id).value=d[k]??'';
    setWorkerLanguages(d.languages||[]);organizationField();workerPhotos=[...(d.certificate_photos||[])];photoGallery('worker-photo-list',workerPhotos,true);
    Object.keys(serviceLabels).forEach(k=>$('worker-skill-'+k).checked=d.skills.includes(k));
    setSkillChecks('worker-skill-exclusions',d.skill_exclusions||[]);
    $('worker-occupation').value=d.qualification?.occupation||'';$('worker-level').value=d.qualification?.level||'5';$('worker-certificate').value=d.qualification?.number||'';qualificationFields();
    $('worker-windows').replaceChildren();d.availability.forEach(addWindow);$('worker-windows').closest('details').open=d.availability.length>0;$('worker-edit-hint').hidden=false;$('worker-edit-hint').textContent='正在修改档案：'+d.name+'。提交后重新审核；原已核实资料在新版本通过前保留。';navigate('workers');workerTab('register');$('worker-form').scrollIntoView({block:'start'});
  }else{
    resetIntakeForm('request-form');editingRequest=record;
    for(const [id,k] of [['request-elder','elder_name'],['request-contact','contact_name'],['request-phone','phone'],['request-source','submitted_by'],['request-relationship','relationship'],['request-type','service_type'],['request-location','location'],['request-duration','duration_minutes'],['request-notes','notes']])$(id).value=d[k]||'';
    $('request-items').value=d.items.join('\n');$('request-start').value=localInput(d.start);$('request-end').value=localInput(d.end);
    $('request-latest-start').value=d.latest_start?localInput(d.latest_start):'';requestTaskOptions.fill(d);requestLocation.reset(d.location_selection);requestIdentity();
    const reason=record.reviews.at(-1)?.reason;
    const hint=$('request-edit-hint');
    hint.textContent=`正在修改退回的需求 ${record.entity_id}。${reason?`审核员的退回意见为「${reason}」。`:''}请修改或补充后重新提交审核。`;
    hint.hidden=false;
    navigate('requests',true,true,'application');
  }
}
function recordActions(r,review=false){
  const box=node('div',undefined,'toolbar'),view=node('button',review?(r.status==='PENDING'?'查看 / 审核':'查看资料'):'查看详情','btn btn-secondary receipt-button');
  view.onclick=()=>{if(review){openReview(r.submission_id);}else openRequestDetail(r);};box.append(view);
  if(!review&&r.status==='APPROVED'){
    const change=node('a','查看或申请需求变更','btn btn-secondary receipt-button');
    change.href='/workflow/elder/coordination?'+new URLSearchParams({submission_id:r.submission_id});
    box.append(change);
  }
  if(!review && r.status==='RETURNED'){
    if(r.source==='ASSISTANT'){
      if(r.can_revise){
        const edit=node('a','到需求助手补充','btn btn-secondary receipt-button');
        edit.href='/workflow/elder/agent?'+new URLSearchParams({request:r.submission_id})+'#tracking';
        box.append(edit);
      }else box.append(node('span','请联系站点补充','muted'));
      return box;
    }
    const edit=node('button','修改后重新提交','btn btn-secondary receipt-button');
    edit.onclick=()=>editSubmission(r);
    box.append(edit);
    if(portalOf(navigation.currentPage)==='elder' && r.owner_account_id===state.account?.id && !r.last_returned_plan_version){
      const remove=node('button','删除需求','btn btn-danger-outline receipt-button');
      remove.onclick=()=>{
        if(!window.confirm(`确定删除已退回的需求 ${r.entity_id}？删除后无法恢复。`))return;
        action(async()=>{
          await api('/family/tasks/delete',{request_id:uid(),submission_id:r.submission_id,expected_version:r.version});
          if(editingRequest?.submission_id===r.submission_id)resetIntakeForm('request-form');
          await refresh();
        },remove,'需求已删除。');
      };
      box.append(remove);
    }
  }
  return box;
}
function intakeRow(r,review=false){return[stacked(r.data.name||r.data.elder_name,r.entity_id),statusLabel(r.status),date(r.updated_at),r.closure?.reason||r.reviews.at(-1)?.reason||'等待审核',recordActions(r,review)];}
function openRequestDetail(r,scroll=true){
  if(navigation.currentPage!=='request-records')navigate('request-records');
  requestDetailId=r.submission_id;const d=r.data;
  $('request-detail-title').textContent=d.elder_name+' · 护理需求';
  $('request-detail-content').replaceChildren(detailList([
    ['需求编号',r.entity_id],['审核状态',intakeLabels[r.status]],['老人姓名',d.elder_name],['联系人',d.contact_name],['联系电话',d.phone],
    ...(r.source==='ASSISTANT'?[['提交入口','需求助手']]:[]),
    ['提交人',d.submitted_by==='SELF'?'老人本人':'家属 / '+d.relationship],['服务类型',serviceLabels[d.service_type]],['服务内容',d.items.join('、')],
    ['服务地点',d.location],['服务时间',date(d.start)+' 至 '+date(d.end)],['预计时长',d.duration_minutes+' 分钟'],
    ...(describeTaskOptions(d)?[['服务人数与其他要求',describeTaskOptions(d)]]:[]), ...(d.notes?[['补充说明',d.notes]]:[]),
  ]));
  $('request-detail-history').replaceChildren();
  if(!r.reviews.length)$('request-detail-history').append(node('p','需求已提交，等待站点联系核实。','helper-text'));
  for(const h of r.reviews)$('request-detail-history').append(node('p',`${date(h.reviewed_at)} · ${h.decision==='APPROVE'?'通过':'退回'} · ${h.reason}`,'helper-text'));
  $('request-detail').hidden=false;
}
$('request-detail-close').onclick=()=>{requestDetailId=null;$('request-detail').hidden=true;};
function profilePairs(r){
  const d=r.data,skills=r.worker_evidence?.reviewed_profile?.care_skill_review;
  const confirmed=(skills?.confirmed||[]).filter(skill=>!skills.excluded?.includes(skill));
  return [['人员编号',r.entity_id],['姓名',d.name],['性别',d.gender],['电话',d.phone],
    ['地址类型',d.address_type==='HOME'?'家庭住址':d.address_type==='INSTITUTION'?'工作机构地址':'旧档案待补充'],
    ['详细地址',d.base_location],['工作机构',d.organization],
    ['紧急联系人',[d.emergency_name,d.emergency_phone].filter(Boolean).join(' / ')],
    ['从业年限（人工审核参考）',d.experience_years===undefined?'待补充':d.experience_years+' 年'],
    ['沟通语言',(d.languages||[]).join('、')],['原服务类别',(d.skills||[]).map(k=>serviceLabels[k]).join('、')],
    ['已核实技能',confirmed.map(careSkillLabel).join('、')||'待核实'],['不能做或不接的服务',skills?.excluded?.map(careSkillLabel).join('、')||'暂无'],
    ['护工自己填写的不能做或不接的服务',d.skill_exclusions?.map(careSkillLabel).join('、')||'暂无'],
    ['技能与经验（人工审核参考）',d.skill_details],['性格与沟通方式（本人自述）',d.personality],
    ['个人习惯（本人自述）',d.habits],['服务偏好（本人自述）',d.service_preferences],
    ['已核实匹配特征',Object.entries(r.worker_evidence?.traits||{}).map(([d,t])=>(matchingChoices[d]?.label||d)+'：'+(t.values||[]).map(v=>matchingLabel(d,v)).join('、')).join('；')||'未录入，不能视为已满足相关要求'],
    ['职业资质',d.qualification?`${d.qualification.occupation} / ${d.qualification.level}级 / ${d.qualification.number}`:'暂无护理职业证书'],
    ['可服务时段',d.availability.map(w=>date(w.start)+' 至 '+date(w.end)).join('\n')||'不限时段'],['补充说明',d.notes]];
}
async function openProfile(r){
  profileId=r.submission_id;workerTab('records');$('worker-profile-title').textContent=r.data.name+' · 人员档案';$('worker-profile-content').replaceChildren(detailList([['审核状态',intakeLabels[r.status]],['最近审核意见',r.reviews.at(-1)?.reason||'等待站点核实'],...profilePairs(r)]));photoGallery('worker-profile-photos',r.data.certificate_photos||[]);$('worker-profile-detail').hidden=false;$('worker-profile-history').replaceChildren(node('p','正在读取版本记录…'));
  const history=await api('/intake/history/'+encodeURIComponent(r.submission_id));if(profileId!==r.submission_id)return;
  $('worker-profile-history').replaceChildren();for(const v of history){const detail=node('details'),summary=node('summary',`第 ${v.version} 版 · ${intakeLabels[v.status]} · ${date(v.updated_at)}`);detail.append(summary,detailList(profilePairs(v)));const photos=node('div',undefined,'certificate-gallery');for(const p of v.data.certificate_photos||[]){const link=node('a',p.name);link.href=p.url;link.target='_blank';link.rel='noopener';photos.append(link);}detail.append(photos);$('worker-profile-history').append(detail);}
  $('worker-profile-detail').querySelector('h2').focus({preventScroll:true});
}
$('worker-profile-close').onclick=()=>{profileId=null;$('worker-profile-detail').hidden=true;};
function renderWorkers(){const query=value('worker-search').toLowerCase(),filter=value('worker-filter');const rows=submissions().filter(r=>r.kind==='WORKER'&&(filter==='ALL'||r.status===filter)&&[r.data.name,r.data.phone,r.entity_id].join(' ').toLowerCase().includes(query));
  table('worker-submissions',['姓名 / 编号','联系电话','审核状态','更新时间','操作'],rows.map(r=>{const actions=node('div',undefined,'toolbar');for(const [label,fn] of [['查看档案',()=>openProfile(r)],['修改资料',()=>editSubmission(r)]]){const b=node('button',label,'btn btn-secondary receipt-button');b.onclick=()=>action(fn,b);actions.append(b);}return[stacked(r.data.name,r.entity_id),r.data.phone,statusLabel(r.status),date(r.updated_at),actions];}),'暂无匹配的人员档案','首次登记提交后，档案会自动保存并显示在这里。');
}
$('worker-search').oninput=renderWorkers;$('worker-filter').onchange=renderWorkers;
function renderRequests(){
  const query=value('request-search').toLowerCase(),filter=value('request-filter');
  const rows=submissions().filter(r=>r.kind==='TASK'&&(filter==='ALL'||r.status===filter)&&[r.data.elder_name,r.data.phone,r.entity_id].join(' ').toLowerCase().includes(query));
  $('request-record-count').textContent=rows.length+' 项需求';
  table('request-submissions',['姓名 / 编号','状态','更新时间','审核意见','操作'],rows.map(r=>intakeRow(r)),'暂无匹配的需求记录','在“发布护理需求”中提交后，可在这里跟进进度。');
}
$('request-search').oninput=renderRequests;$('request-filter').onchange=renderRequests;
function renderIntake(){
  const all=submissions();const pending=all.filter(r=>r.status==='PENDING').length;
  $('nav-intake-count').textContent=pending;$('intake-count').textContent=pending+' 项待审';$('intake-setup').hidden=Boolean(state.snapshot);
  renderWorkers();renderRequests();
  for(const [id,count] of [['review-worker-pending',all.filter(r=>r.kind==='WORKER'&&r.status==='PENDING').length],['review-task-pending',all.filter(r=>r.kind==='TASK'&&r.status==='PENDING').length],['review-approved',all.filter(r=>r.status==='APPROVED').length]])$(id).textContent=count;
  if(requestDetailId && navigation.currentPage==='request-records'){const r=all.find(r=>r.submission_id===requestDetailId);if(r)openRequestDetail(r,false);else{$('request-detail').hidden=true;requestDetailId=null;}}
  const rows=all.filter(r=>(value('review-kind')==='ALL'||r.kind===value('review-kind'))&&(value('review-filter')==='ALL'||r.status===value('review-filter')));
  table('review-queue',['姓名 / 编号','状态','更新时间','审核意见','操作'],rows.map(r=>intakeRow(r,true)),'没有符合条件的申请','新提交的人员资料与护理需求会出现在这里。');
  if(reviewingId){
    const r=all.find(r=>r.submission_id===reviewingId);
    if(!r){$('review-detail').hidden=true;reviewingId=null;}
    else if(r.version!==reviewingVersion)openReview(reviewingId,false);
    else renderReviewAutomation(r);
  }
  syncReviewPage();fillAdmissionTasks();renderTravel();selectReviewTab(navigation.currentPage==='review'?navigation.currentSection:reviewTab,true);
}
// Keep the list context even when the detail page is refreshed.
try{
  const filters=JSON.parse(sessionStorage.getItem('review-list-filters')||'{}');
  for(const id of ['review-kind','review-filter'])if([...$(id).options].some(o=>o.value===filters[id]))$(id).value=filters[id];
}catch{}
for(const id of ['review-kind','review-filter'])$(id).onchange=()=>{
  try{sessionStorage.setItem('review-list-filters',JSON.stringify({'review-kind':value('review-kind'),'review-filter':value('review-filter')}));}catch{}
  renderIntake();
};
function resetPendingReviewFilter(){
  if(navigation.currentPage!=='review'||navigation.currentSection!=='applications'||
    new URLSearchParams(location.search).get('queue')!=='pending')return;
  $('review-kind').value='ALL';$('review-filter').value='PENDING';
  renderIntake();
}
document.addEventListener('workbench:navigate',resetPendingReviewFilter);
resetPendingReviewFilter();
$('review-close').onclick=()=>navigate('review',true,true,'applications','');
function syncReviewPage(){
  if(navigation.currentPage!=='review-detail')return;
  const id=new URLSearchParams(location.search).get('submission');
  const record=submissions().find(r=>r.submission_id===id);
  $('review-detail').hidden=false;
  if(record){if(reviewingId!==id||reviewingVersion!==record.version)openReview(id,false);return;}
  reviewingId=null;reviewingVersion=null;
  $('supplement-skill-form').hidden=true;
  $('review-detail-title').textContent='审核资料';
  $('review-original').replaceChildren(node('p',connected?'该资料不存在或当前无法查看，请返回列表选择资料。':'正在读取资料…','helper-text'));
  $('review-history').replaceChildren();$('review-form').hidden=true;$('review-agent-origin').hidden=true;
}
function detailFields(pairs){
  const dl=node('dl',undefined,'info-list intake-info');
  for(const [label,v] of pairs)dl.append(node('dt',label),node('dd',v||'未填写'));
  return dl;
}
function detailList(pairs){
  const box=node('div',undefined,'detail-pages');
  let page=0;const size=8,total=Math.ceil(pairs.length/size);
  function draw(){
    box.replaceChildren(detailFields(pairs.slice(page*size,(page+1)*size)));
    if(total>1){
      const pager=node('nav',undefined,'list-pagination');pager.setAttribute('aria-label','资料详情分页');
      const info=node('span',`资料 ${page+1} / ${total}`);info.setAttribute('role','status');
      const previous=node('button','上一部分','btn btn-secondary'),next=node('button','下一部分','btn btn-secondary');
      previous.type=next.type='button';previous.disabled=page===0;next.disabled=page===total-1;
      for(const [button,delta] of [[previous,-1],[next,1]])button.onclick=()=>{page+=delta;draw();box.tabIndex=-1;box.focus({preventScroll:true});};
      pager.append(info,previous,next);box.append(pager);
    }
  }
  draw();return box;
}
function openReview(id,scroll=true){
  const r=submissions().find(r=>r.submission_id===id);if(!r)return;
  if(scroll){navigate('review-detail',true,true,undefined,'?'+new URLSearchParams({submission:id}));return;}
  reviewingId=id;reviewingVersion=r.version;
  const d=r.data,isWorker=r.kind==='WORKER';$('review-detail').hidden=false;$('review-detail-title').textContent=(isWorker?'护理人员审核 · ':'护理需求审核 · ')+(d.name||d.elder_name);
  const pairs=[['资料编号',r.entity_id],['状态',intakeLabels[r.status]],['联系电话',d.phone],['补充说明',d.notes]];
  if(isWorker)pairs.push(...profilePairs(r));
  else pairs.push(['老人编号',r.elder_id],['联系人',d.contact_name],['提交人',d.submitted_by==='SELF'?'老人本人':'家属 / '+d.relationship],['服务内容',d.items.join('、')],['服务类型',serviceLabels[r.system_review?.service_type||d.service_type]],['时间窗口',date(d.start)+' 至 '+date(d.end)],['时长',d.duration_minutes+' 分钟'],['服务地点',d.location]);
  if(!isWorker){
    const role=taskOf(r.entity_id)?.roles?.[0];
    if(role){
      const describe=records=>records.map(p=>(matchingChoices[p.dimension_id]?.label||p.dimension_id)+'：'+p.targets.map(v=>matchingLabel(p.dimension_id,v)).join('、')).join('；')||'未录入';
      pairs.push(['已落实护理人数',role.count+' 人'],['必须满足的匹配条件',describe(role.hard_preferences||[])],['优先考虑的匹配条件',describe(role.preferences||[])]);
    }
  }
  $('review-original').replaceChildren(detailFields(pairs));$('review-history').replaceChildren();
  reviewLocation=null;
  if(!isWorker&&['PENDING','APPROVED'].includes(r.status)){
    const host=node('div'),address=d.location;
    $('review-original').append(host);
    const key=state.snapshot?.map_location_aliases?.[address]||address;
    const point=state.snapshot?.map_locations?.[key];
    const confirmed=point&&state.snapshot?.map_location_evidence?.[key]?.method==='MANUAL_MAP_POINT';
    if(r.status==='APPROVED'&&confirmed){
      host.append(node('p','服务入口已确认 · '+key,'helper-text'));
    }else{
      const initial=confirmed?{address,point,label:key,saved_location:key,confirmed:true}:d.location_selection;
      const picker=mountServiceLocation({host,address:()=>address,showSaved:true,lookup:body=>api('/maps/service-location',body)});
      picker.reset(initial);
      reviewLocation=picker;
      if(r.status==='APPROVED'){
        const save=node('button','保存入口供排班使用','btn btn-secondary');
        save.type='button';
        save.onclick=()=>action(async()=>{
          const selection=picker.read();
          if(!selection)throw Error('请先选择实际服务入口。');
          await api('/maps/service-location/confirm',{request_id:uid(),expected_revision:state.revision,
            submission_id:r.submission_id,expected_version:r.version,location_selection:selection});
          await refresh();
        },save,'服务入口已保存，重新生成排班时会计算通勤。');
        host.append(save);
      }
    }
  }
  if(isWorker&&r.status==='PENDING'){
    const other=(d.languages||[]).filter(text=>!languageLabels.has(languageKey(text)));
    if(other.length)$('review-original').append(node('p','请核对其他语言或沟通限制：'+other.join('、')+'。如果填写有误，请退回补充。','helper-text'));
  }
  $('review-agent-origin').hidden=!r.agent_origin;$('review-agent-content').replaceChildren();
  if(r.agent_origin){
    const names={service_type:'服务类型',items:'具体项目',start:'最早开始',latest_start:'最晚开始',end:'最晚结束',duration_minutes:'时长',location:'地址',contact_name:'联系人',phone:'电话',notes:'本次提示'};
    const origins=[...(r.agent_origin_history||[]),r.agent_origin];
    for(const [index,origin] of origins.entries()){
      $('review-agent-content').append(node('h3',index<origins.length-1?'历史受理来源（保留）':'本次提交来源'));
      for(const m of origin.messages||[])$('review-agent-content').append(node('p','原话：'+m.text,'helper-text'));
      for(const requirement of origin.requirements||[])$('review-agent-content').append(node('p',(requirement.kind==='HARD'?'必要条件':requirement.kind==='SOFT'?'优先考虑':'需核对性质')+'（待核实）：'+requirement.value+'；来源：'+requirement.source.excerpt,'helper-text'));
      for(const [key,source] of Object.entries(origin.sources||{}))$('review-agent-content').append(node('p',(names[key]||'需求字段')+'：'+(Array.isArray(origin.fields[key])?origin.fields[key].join('、'):origin.fields[key])+'；来源：'+(source.excerpt||'资料或手动填写，仍需核实'),'helper-text'));
    }
  }
  if(isWorker){const gallery=node('div',undefined,'certificate-gallery');for(const p of d.certificate_photos||[]){const link=node('a',p.name);link.href=p.url;link.target='_blank';link.rel='noopener';gallery.append(link);}$('review-original').append(gallery);}
  const affected=isWorker?(state.personnel||[]).find(p=>p.worker_id===r.entity_id)?.affected_assignments||[]:[];
  if(affected.length&&r.status==='PENDING'){
    const list=node('ul');list.append(...affected.map(item=>node('li',personnelAssignmentText(item,{showConflicts:false}))));
    $('review-original').append(node('h3','审核通过后须人工复核的安排'),list);
  }
  for(const h of isWorker ? r.reviews : []){
    $('review-history').append(node('p',`${date(h.reviewed_at)} · ${h.decision==='APPROVE'?'通过':'退回'} · ${h.reason}`,'helper-text'));
    if(h.requirements_resolution_basis)$('review-history').append(node('p','必要条件核对：'+h.requirements_resolution_basis,'helper-text'));
    if(h.item_review_basis)$('review-history').append(node('p','服务项目核对：'+h.verified_items.join('、')+' · '+h.item_review_basis,'helper-text'));
    if(h.affected_assignments?.length){
      const list=node('ul');list.append(...h.affected_assignments.map(item=>node('li',personnelAssignmentText(item))));
      $('review-history').append(node('p','本次审核转人工复核的安排','helper-text'),list);
    }
  }
  $('review-form').hidden=false;$('review-form').dataset.readOnly=String(r.status!=='PENDING');$('review-form').dataset.taskReview=String(!isWorker);$('review-return').hidden=r.status!=='PENDING';$('review-form').reset();$('review-ledger').replaceChildren();
  $('review-worker-fields').hidden=!isWorker;$('review-worker-fields').disabled=!isWorker;
  const profile=r.worker_evidence?.reviewed_profile;
  const supplement=$('supplement-skill-form');
  supplement.hidden=!(isWorker&&r.status==='APPROVED'&&profile?.valid_until&&new Date(profile.valid_until).getTime()>now());
  if(isWorker)setReviewedSkills('review',profile?.care_skill_review||{});
  if(!supplement.hidden){
    supplement.reset();
    setReviewedSkills('supplement',profile.care_skill_review||{});
    const impact=$('supplement-skill-impact');
    impact.required=affected.length>0;impact.closest('label').hidden=!impact.required;
    if(impact.required){
      const list=node('ul');
      for(const item of affected)list.append(node('li',personnelAssignmentText(item,{showConflicts:false})));
      $('review-original').append(node('h4','需要复核的正式安排'),list);
    }
  }
  const impactApproval=$('review-personnel-impact');
  impactApproval.required=isWorker&&r.status==='PENDING'&&affected.length>0;
  impactApproval.disabled=!impactApproval.required;
  impactApproval.closest('label').hidden=impactApproval.disabled;
  $('review-task-fields').hidden=true;$('review-task-fields').disabled=true;
  for(const id of ['review-ref','review-identity','review-details']){$(id).disabled=!isWorker;$(id).closest('label').hidden=!isWorker;}
  $('intake-review-reason').required=isWorker;
  $('intake-review-reason').placeholder=isWorker?'':'通过时可留空；退回时请写明原因，Agent 将据此向老人说明。';
  $('review-approve').textContent=isWorker?'审核通过并纳入资料':'通过并自动生成排班建议';
  const automatic=r.automatic_preferences||{choices:[],pending:r.agent_origin?.requirements||[]};
  if(!isWorker){
    const summary=r.system_review;
    const box=node('div');
    box.append(node('h3','系统校验'),node('p',summary?.ready?'必备信息齐全，可以决定是否受理。':(summary?.issues||['正在读取校验结果']).join('；')));
    if(summary){const fees=state.snapshot?.rules?.charge_mode==='QUOTE_REQUIRED'?'费用报价需经当事人确认。':'站点使用免费演示规则。';box.append(node('p','服务人数：'+summary.defaults.worker_count+'；普通优先级。'+fees,'helper-text'));
      if(r.status==='PENDING'&&summary.item_review){
        const items=node('textarea');items.id='review-source-items';items.required=true;
        items.value=summary.item_review.items.join('\n');
        const basis=node('textarea');basis.id='review-source-items-basis';basis.required=true;basis.maxLength=1000;
        box.append(node('p','原话：'+summary.item_review.excerpt),
          formLabel('核对后的服务项目（每行一项）',items),formLabel('服务项目核对依据',basis));
      }
      if(summary.skill_requirements?.length){
        const list=node('ul');
        for(const {item,skill,ordinary,question} of summary.skill_requirements){
          const detail=ordinary?'普通陪伴，无需逐单核实能力':question||skill||'需逐单核实服务能力';
          list.append(node('li',item===detail?item:item+'（'+detail+'）'));
        }
        box.append(node('h4','服务项目与排班要求'),list);
        if(r.status==='PENDING'&&!summary.item_review&&summary.skill_requirements.some(({skill})=>!skill)){
          const edit=node('details'),items=node('textarea'),basis=node('textarea');
          items.id='review-skill-items';items.value=d.items.join('\n');
          basis.id='review-skill-items-basis';basis.maxLength=1000;
          items.oninput=()=>{basis.required=items.value!==d.items.join('\n');};
          edit.append(node('summary','修正或拆分服务项目（选填）'),formLabel('核对后的服务项目（每行一项）',items),
            formLabel('修改依据',basis));
          box.append(edit);
        }
      }
      for(const p of summary.preferences)box.append(node('p',matchingChoices[p.dimension_id].label+'：'+matchingLabel(p.dimension_id,p.target)+'（'+(p.kind==='HARD'?'必须满足':'优先考虑')+'）'));
      for(const [label,items] of [['沟通语言',summary.language_requirements],['必要资格',summary.professional_requirements]])if(items.length)box.append(node('p',label+'：'+items.join('、')));
      if(r.status==='PENDING'&&summary.unresolved_requirements?.length){
        const basis=node('textarea');basis.id='review-unresolved-basis';basis.required=true;basis.maxLength=1000;
        const languages=node('textarea');languages.id='review-unresolved-languages';
        const qualifications=node('textarea');qualifications.id='review-unresolved-qualifications';
        const preferences=node('div');preferences.id='review-unresolved-preferences';
        for(const [dimension,config] of Object.entries(matchingChoices)){
          const select=selectOptions([['','无补录'],...config.options],'');
          select.dataset.dimension=dimension;
          preferences.append(formLabel('补录必须满足的'+config.label,select));
        }
        box.append(formLabel('补录已核实的必要语言（每行一种）',languages),
          formLabel('补录已核实的必要资格（每行一项）',qualifications),
          preferences,formLabel('必要条件核对结果及依据',basis));
      }
    }
    const pendingPreferences=automatic.pending.filter(item=>item.category==='PREFERENCE'&&item.kind==='SOFT');
    if(pendingPreferences.length){
      const hints=node('div');hints.id='review-pending-preferences';
      hints.append(node('h4',r.status==='PENDING'?'待核对的偏好':'受理时待核对的偏好'));
      for(const preference of pendingPreferences){
        hints.append(node('p',preference.source?.excerpt||preference.value,'helper-text'));
      }
      box.append(hints);
    }
    if(r.status==='PENDING'&&summary?.defaults.worker_count===1){
      const workers=Object.entries(state.snapshot?.workers||{}).map(([id,worker])=>[id,(worker.name||id)+' · '+id]);
      if(workers.length){
        const preference=selectOptions([['','无指定人员偏好'],...workers],'');preference.id='review-preferred-worker';
        const source=node('input');source.id='review-preferred-worker-source';source.maxLength=500;
        const sourceField=formLabel('已核实的偏好来源',source);sourceField.hidden=true;
        preference.onchange=()=>{source.required=Boolean(preference.value);sourceField.hidden=!source.required;};
        box.append(formLabel('优先考虑的护工',preference),sourceField);
      }
    }
    const automation=node('div');automation.id='review-automation';
    $('review-original').prepend(automation);
    $('review-original').append(box);
    renderReviewAutomation(r);
  }
  if(!isWorker){$('review-items').value=d.items.join('\n');proxyFields();}
  automaticReviewPreferences=automatic.choices.map(({dimension_id,target,kind})=>({dimension_id,target,kind}));
  $('review-matching-edit').open=false;
  $('review-matching-summary').replaceChildren();
  if(!isWorker){
    for(const p of automatic.choices){
      $('review-preference-'+p.dimension_id).value=p.target;$('review-strength-'+p.dimension_id).value=p.kind;
      $('review-matching-summary').append(node('p',matchingChoices[p.dimension_id].label+'：'+matchingLabel(p.dimension_id,p.target)+'（'+(p.kind==='HARD'?'必须满足':'优先考虑')+'）；原话：'+p.source.excerpt));
    }
    if(!automatic.choices.length&&!automatic.pending.length)$('review-matching-summary').append(node('p','暂无自动整理的匹配要求，无需填写；可按需补充。','helper-text'));
    for(const p of automatic.pending)$('review-matching-summary').append(node('p','待处理：'+p.value+'；原话：'+(p.source?.excerpt||'未提供'),'helper-text'));
  }
  automaticReviewPreferences=readReviewedPreferences();
  const needsResolution=!isWorker&&automatic.pending.some(p=>['HARD','UNSPECIFIED'].includes(p.kind));
  $('review-notes-resolution-field').hidden=!needsResolution;
  $('review-notes-resolution').required=needsResolution;
  updateMatchingRequirements();
  if(scroll)window.scrollTo(0,0);
}
function reviewTravelIssues(job, draft, unassigned, location) {
  if(job.travel_issues?.length)return job.travel_issues;
  const report=draft?.result.travel_preparation?.issues || [];
  const issues=new Map();
  for(const check of unassigned?.position_checks || []) {
    if(check.code!=='CURRENT_POSITION_ROUTE_REQUIRED')continue;
    const {origin:source,destination:target}=check.detail;
    if(!source||!target)continue;
    const issue=report.find(item=>item.location===source||item.location===target||
      (item.source===source&&item.target===target));
    const reason=issue?.reason || '这段路线缺少通勤时间';
    const route={source,target,location:issue?.location,reason};
    issues.set(JSON.stringify(issue?.location||[source,target]),route);
  }
  if(!issues.size && location) {
    for(const issue of report.filter(item=>item.location===location))issues.set(location,issue);
  }
  return [...issues.values()];
}
function renderReviewAutomation(record){
  const panel=$('review-automation');
  if(record.kind!=='TASK'||!panel)return;
  const job=record.automation;
  const noSuggestion=job?.status==='NO_SUGGESTION';
  const needsAttention=job?.status==='NEEDS_ATTENTION';
  const retryable=noSuggestion||needsAttention;
  panel.hidden=!job || (retryable && state.assignments.some(a=>a.task_id===record.entity_id &&
    !['CANCELLED','REPLACED'].includes(a.status)));
  if(panel.hidden)return;
  const draft=state.proposals.find(p=>p.proposal_id===job.proposal_id);
  const unassigned=noSuggestion ? draft?.result.unassigned?.find(item=>item.task_id===record.entity_id) : null;
  const location=taskOf(record.entity_id)?.location||record.data.location;
  const travelIssues=reviewTravelIssues(job,draft,unassigned,location);
  const entry=tasks().find(e=>e.fit_input.task.task_id===record.entity_id);
  const task=entry?.fit_input.task, time=task?.time_window;
  const timeExpired=retryable && time && Math.max(Date.parse(time.start),now())+task.duration_minutes*60000>Date.parse(time.end);
  const changePending=retryable && Boolean(entry?.pending_request_change);
  const needsFeeReply=quoteNeedsAction(record.entity_id) && openQuoteTasks().some(t=>t.task_id===record.entity_id);
  const key=JSON.stringify([record.submission_id,job.version,job.status,job.attempts,job.code,job.message,job.failure_reason,
    job.assignment_id,job.finished_at,travelIssues,draft?.proposal_id,needsFeeReply,timeExpired,changePending]);
  if(panel.dataset.automation===key)return;
  panel.dataset.automation=key;
  panel.classList.toggle('review-scheduling-notice',noSuggestion||needsAttention);
  const progress=node('div');
  progress.setAttribute('role','status');
  if(noSuggestion) {
    const reasons=(unassigned?.reasons||[]).map(code=>unassignedReasons[code]).filter(Boolean);
    progress.append(node('h3','本次自动排班未安排成功'),
      node('p',reasons.length ? reasons.join('。')+'。' : job.message));
  } else if(needsAttention) {
    progress.append(node('h3','自动排班待处理'),node('p',job.failure_reason||job.message));
  } else {
    progress.append(node('p',job.message||'正在自动计算匹配与排班。'));
  }
  panel.replaceChildren(progress);
  const actions=node('div',undefined,'toolbar');
  const primaryTravel=travelIssues.length===1 && !timeExpired && !changePending;
  if(travelIssues.length) {
    const list=node('ul');
    for(const issue of travelIssues) {
      const place=issue.location || [issue.source,issue.target].filter(Boolean).join(' → ');
      const item=node('li',place+'：'+issue.reason);
      if(!primaryTravel)item.append(' ',travelIssueLink(issue,issue.location?'校正地图位置':'补充这段通勤',undefined,record.submission_id));
      list.append(item);
    }
    progress.append(node('p',needsAttention?'同一次计算发现以下通勤问题。':'请先处理本需求的通勤问题。'),list);
  }
  panel.append(actions);
  if(changePending) {
    progress.append(node('p','这项需求已有变更待审核，请先处理这条变更。'));
    const change=node('a','处理本需求的变更','btn btn-primary');
    change.href='/workflow/admin/coordination?'+new URLSearchParams({submission_id:record.submission_id});
    actions.append(change);
  } else if(timeExpired) {
    progress.append(node('p','原服务时间剩余不足，无法排完本次服务。请先处理本需求的服务时间。'));
    actions.append(routeLink('schedule','处理本需求的服务时间','btn btn-primary','pending',{task:record.entity_id}));
  } else if(retryable) {
    if(primaryTravel) {
      const issue=travelIssues[0];
      actions.append(travelIssueLink(issue,issue.location?'前往校正地图位置':'前往补充通勤','btn btn-primary',record.submission_id));
    }
    const retry=node('button','重新自动排班','btn '+(actions.childElementCount||travelIssues.length?'btn-secondary':'btn-primary'));
    retry.type='button';
    retry.onclick=()=>action(async()=>{
      const result=await api('/intake/automation',{submission_id:record.submission_id,retry_version:job.version});
      await refresh();
      if(result.automation?.status==='PROPOSED'){
        navigate('schedule',true,true,'drafts','?'+new URLSearchParams(proposalParams(result.automation.proposal_id)));
      }
      return result.automation;
    },retry,nextJob=>{
      if(nextJob?.status==='PROPOSED')return actionMessage('已生成新排班草案，请核对时间与人员。',
        routeLink('confirmations','跟进双方确认','text-link',undefined,proposalParams(nextJob.proposal_id)));
      if(nextJob?.status==='NO_SUGGESTION')return '已按最新资料重新计算，暂未找到可用安排。';
      return nextJob?.status==='NEEDS_ATTENTION'?'自动排班仍待处理，请核对最新原因。':'自动排班状态已更新。';
    });
    actions.append(retry);
  }
  if(draft) {
    const label=noSuggestion?'查看本次未安排原因':'查看本次排班草案';
    actions.append(routeLink('schedule',label,noSuggestion?'btn btn-secondary':'text-link','drafts',proposalParams(draft.proposal_id)));
  }
  if(needsFeeReply) {
    actions.append(routeLink('review','落实本需求的费用答复','text-link','quotes',{quote:record.entity_id}));
  }
  if(!needsAttention)return;
  if(job.code==='ACTIVE_SERVICE_REVIEW_REQUIRED') {
    const blocked=state.assignments.find(a=>a.assignment_id===job.assignment_id);
    if(blocked)progress.append(node('p','待核实的服务任务 '+blocked.task_id+' · '+elderLabel(blocked.task_id)));
    actions.prepend(routeLink('services','前往核实超时服务','btn btn-secondary','overdue',
      job.assignment_id?{assignment:job.assignment_id,work:'finish'}:{work:'finish'}));
  } else if(job.code==='EXISTING_ASSIGNMENT_REVIEW_REQUIRED') {
    actions.prepend(routeLink('schedule','前往复核正式安排','btn btn-secondary','assignments'));
  } else if(job.code?.startsWith('MAP_')) {
    actions.prepend(travelIssueLink({location},'前往处理通勤资料','btn btn-secondary',record.submission_id));
  } else if(job.code==='SOLVER_UNAVAILABLE' && !timeExpired && !changePending) {
    actions.append(routeLink('schedule','前往手动生成排班建议','btn btn-secondary','proposals'));
  } else if(job.code==='AUTOMATION_FAILED') {
    progress.append(node('p','排查时请提供任务编号 '+record.entity_id+(job.finished_at?' 和失败时间 '+date(job.finished_at):'')+'。'));
    if(!travelIssues.length&&!timeExpired&&!changePending)actions.append(
      routeLink('schedule','前往生成排班建议','btn btn-secondary','proposals'));
  }
}
$('review-form').onsubmit=e=>{e.preventDefault();action(async()=>{
  const r=submissions().find(r=>r.submission_id===reviewingId);if(!r)throw Error('请选择待审核资料。');
  const p={request_id:uid(),submission_id:r.submission_id,expected_version:r.version,expected_revision:state.revision,decision:'APPROVE',reason:value('intake-review-reason'),evidence_ref:value('review-ref'),identity_verified:checked('review-identity'),details_verified:checked('review-details')};
  if(r.kind==='WORKER')Object.assign(p,{daily_limit_minutes:Number(value('review-daily')),weekly_limit_minutes:Number(value('review-weekly')),qualification_verified:checked('review-qualification'),ledger_verified:checked('review-ledger-verified'),ledger:readLedger(),verified_traits:readReviewedTraits(),traits_verified:checked('review-traits-verified'),route_affected_for_review:checked('review-personnel-impact')});
  else {
    for(const key of ['evidence_ref','identity_verified','details_verified'])delete p[key];
    p.review_mode='DECISION_ONLY';
    if(reviewLocation?.read())p.location_selection=reviewLocation.read();
    const itemBasis=$('review-source-items-basis');
    if(itemBasis)Object.assign(p,{item_review_basis:itemBasis.value,verified_items:lineValues('review-source-items')});
    if($('review-skill-items')&&$('review-skill-items').value!==r.data.items.join('\n')){
      Object.assign(p,{item_review_basis:value('review-skill-items-basis'),verified_items:lineValues('review-skill-items')});
    }
    const basis=$('review-unresolved-basis');
    if(basis){
      const preferences=new Map((r.system_review?.preferences||[]).map(({dimension_id,target,kind})=>
        [dimension_id,{dimension_id,target,kind}]));
      for(const input of $('review-unresolved-preferences').querySelectorAll('select')){
        if(input.value)preferences.set(input.dataset.dimension,{dimension_id:input.dataset.dimension,target:input.value,kind:'HARD'});
      }
      Object.assign(p,{requirements_resolution:'RESOLVED',requirements_resolution_basis:basis.value,
        language_requirements:value('review-unresolved-languages').split('\n').map(v=>v.trim()).filter(Boolean),
        professional_requirements:value('review-unresolved-qualifications').split('\n').map(v=>v.trim()).filter(Boolean),
        verified_preferences:[...preferences.values()],preferences_verified:true});
    }
    const preference=$('review-preferred-worker');
    if(preference?.value)Object.assign(p,{preferred_worker_id:preference.value,
      preferred_worker_evidence:value('review-preferred-worker-source')});
  }
  if(r.kind==='WORKER')Object.assign(p,readReviewedSkills('review'));
  const result=await api('/intake/review',p);
  await refresh();
  if(result.automation?.status==='PROPOSED'){
    navigate('schedule',true,true,'drafts','?'+new URLSearchParams(proposalParams(result.automation.proposal_id)));
  } else navigate('review',true,true,'applications','');
  return result;
},e.submitter,result=>{
  if(result.kind==='WORKER') {
    return result.reviews?.at(-1)?.affected_assignments?.length
      ? actionMessage('人员资料已通过。请复核受影响的正式安排。',routeLink('schedule','查看正式安排','text-link','assignments'))
      : '人员资料已通过，已纳入站点资源。可继续审核下一项资料。';
  }
  if(result.automation?.status==='PROPOSED') return actionMessage('需求审核通过，已自动生成排班草案。请核对时间与人员。',
    routeLink('confirmations','跟进双方确认','text-link',undefined,proposalParams(result.automation.proposal_id)));
  if(quoteNeedsAction(result.entity_id)) return actionMessage('需求已受理。请先落实当前需求的费用答复。',
    routeLink('review','处理本需求的报价','text-link','quotes',{quote:result.entity_id}));
  return actionMessage('需求已受理。请在申请详情查看自动排班进度或待处理原因。',
    routeLink('review-detail','查看本次受理结果','text-link',undefined,{submission:result.submission_id}));
});};
$('review-return').onclick=e=>action(async()=>{
  const r=submissions().find(r=>r.submission_id===reviewingId);if(!r)throw Error('请选择待审核资料。');if(!value('intake-review-reason'))throw Error('请填写明确的退回原因。');
  await api('/intake/review',{request_id:uid(),submission_id:r.submission_id,expected_version:r.version,decision:'RETURN',reason:value('intake-review-reason')});await refresh();navigate('review',true,true,'applications');
},e.currentTarget,'操作完成，申请已退回。可在提交页面补充后重新提交。');
$('setup-form').onsubmit=e=>{e.preventDefault();action(async()=>{
  await api('/intake/setup',{request_id:uid(),site_id:value('setup-site'),rules_version:value('setup-version'),grid_minutes:Number(value('setup-grid')),buffer_minutes:Number(value('setup-buffer')),rest_minutes:Number(value('setup-rest')),max_continuous_minutes:Number(value('setup-continuous')),travel_counts_as_work:value('setup-travel')==='yes',charge_mode:value('setup-charge-mode'),evidence_ref:value('setup-ref'),verified:checked('setup-verified')});await refresh();
},e.submitter,'操作完成，站点规则已启用。现在可以审核人员与护理需求。');};

function fillSelect(id,rows){const old=$(id).value;$(id).replaceChildren();if(!rows.length)rows=[['','暂无可选记录']];for(const [v,t] of rows){const o=node('option',t);o.value=v;$(id).append(o);}if(rows.some(([v])=>v===old))$(id).value=old;}
function fillAdmissionTasks(){fillSelect('admission-task',tasks().filter(e=>e.fit_input.task.roles.length===1&&e.fit_input.task.roles[0].role_id==='care').map(e=>{const t=e.fit_input.task;return[t.task_id,`${elderLabel(t.task_id)} / ${t.task_id} / ${t.items.join('、')}`];}));fillAdmissionWorkers();}
function fillAdmissionWorkers(){
  const entry=tasks().find(e=>e.fit_input.task.task_id===value('admission-task'));
  fillSelect('admission-worker',(entry?.fit_input.workers||[]).map(w=>[w.worker_id,workerLabel(w.worker_id)]));
  const checks=state.admission_checks?.[value('admission-task')]||{};
  $('admission-summary').textContent='人选及匹配原因见上方列表。本表只补充所选护工的任务资格，不代替双方排班确认。';
}
$('admission-task').onchange=fillAdmissionWorkers;
$('supplement-skill-form').onsubmit=e=>{e.preventDefault();action(async()=>{
  await api('/intake/review',{request_id:uid(),submission_id:reviewingId,expected_version:reviewingVersion,
    expected_revision:state.revision,review_mode:'SKILLS_ONLY',evidence_ref:value('supplement-skill-ref'),
    skills_verified:checked('supplement-skill-verified'),route_affected_for_review:checked('supplement-skill-impact'),
    ...readReviewedSkills('supplement')});
  await refresh();
},e.submitter,'已保存护工技能，以及哪些服务不能做或不接。');};
$('admission-form').onsubmit=async e=>{e.preventDefault();await action(async()=>{
  await api('/intake/admission',{request_id:uid(),expected_revision:state.revision,task_id:value('admission-task'),worker_id:value('admission-worker'),decision:value('admission-decision'),valid_until:aware('admission-until'),evidence_ref:value('admission-ref'),verified:checked('admission-verified')});$('admission-verified').checked=false;await refresh();
},e.submitter,'已保存核对结果。现在可以查找人选或生成排班建议。');if($('fit-task').value===value('admission-task')&&!$('fit').disabled)$('fit').click();};
function renderTravel(){
  const locations=new Set();Object.keys(state.snapshot?.travel||{}).forEach(l=>locations.add(l));
  for(const w of Object.values(state.snapshot?.workers||{}))for(const a of w.availability){locations.add(a.start_location);locations.add(a.end_location);}
  tasks().forEach(e=>locations.add(e.fit_input.task.location));
  submissions().forEach(r=>locations.add(r.data.base_location||r.data.location));
  $('intake-locations').replaceChildren(...[...locations].filter(Boolean).map(l=>{const o=node('option');o.value=l;return o;}));
  const rows=[];for(const [from,targets] of Object.entries(state.snapshot?.travel||{}))for(const [to,n] of Object.entries(targets))if(from!==to){
    const evidence=[...(state.snapshot.travel_evidence||[])].reverse().find(e=>e.source===from&&e.target===to||e.both&&e.source===to&&e.target===from);
    const source=['MAP_ESTIMATE','MAP_AUTO'].includes(evidence?.method)?(evidence.method==='MAP_AUTO'?'系统自动 · ':'地图校正 · ')+({walking:'步行',cycling:'骑行',driving:'驾车'}[evidence.mode]||evidence.mode):'人工核实 / 导入';
    rows.push([from,to,n+' 分钟',source]);
  }
  table('intake-travel-table',['出发地点','到达地点','通勤时间','资料来源'],rows,'尚无需要保存的通勤记录','生成排班建议时，系统会自动补齐必要的通勤路线。');
}
$('travel-form').onsubmit=e=>{e.preventDefault();action(async()=>{await api('/intake/travel',{request_id:uid(),expected_revision:state.revision,from:value('travel-from'),to:value('travel-to'),minutes:Number(value('travel-minutes')),both:checked('travel-both'),verified:checked('travel-verified'),evidence_ref:value('travel-ref')});$('travel-verified').checked=false;await refresh();},e.submitter,'操作完成，通勤时间已保存。');};
for(const id of ['travel-from','travel-to'])$(id).setAttribute('list','intake-locations');
for(const id of ['review-priority','travel-minutes','setup-buffer','setup-rest'])$(id).min='0';
document.addEventListener('workbench:state',renderIntake);
resetIntakeForm('worker-form');resetIntakeForm('request-form');renderIntake();

// Progressive disclosure shares the existing forms, field IDs and submission handlers.
// Inactive steps stay in the DOM so going back never loses the user's input.
(() => {
  const controls = root => [...root.querySelectorAll('input,select,textarea')];
  const labelOf = id => $(id).closest('label');
  function step(id,title,legend=title){
    const fieldset=node('fieldset',undefined,'form-step');
    fieldset.dataset.formStep=id;fieldset.dataset.stepTitle=title;
    fieldset.append(node('legend',legend));return fieldset;
  }
  function grid(parent,ids){const box=node('div',undefined,'form-grid');ids.forEach(id=>box.append(labelOf(id)||$(id)));parent.append(box);return box;}

  const worker=$('worker-form'),oldFields=[...worker.querySelectorAll(':scope > .intake-fieldset')];
  const identity=step('identity','联系信息'),address=step('address','地址与联系人'),skills=step('skills','服务能力'),certificate=step('certificate','职业证书'),preferences=step('preferences','沟通与习惯'),availability=step('availability','可服务时段'),workerConfirm=step('confirm','核对提交');
  grid(identity,['worker-name','worker-gender','worker-phone']);
  grid(address,['worker-address-type','worker-base','worker-organization','worker-emergency-name','worker-emergency-phone']);
  skills.append($('worker-care-skills'));
  grid(skills,['worker-experience','worker-language-field','worker-skill-details']);
  grid(certificate,['worker-occupation','worker-level','worker-certificate','worker-photos']);certificate.append($('worker-photo-list'));
  grid(preferences,['worker-personality','worker-habits','worker-preferences']);
  oldFields[3].open=true;availability.append(oldFields[3]);grid(availability,['worker-notes']);
  workerConfirm.append(node('div'));workerConfirm.lastChild.dataset.formSummary='';workerConfirm.append(labelOf('worker-declaration'));
  const workerGuide=$('worker-register-panel').children[1];
  const help=node('details',undefined,'step-help');help.append(node('summary','登记与审核说明'),workerGuide.querySelector('.card-body'));workerConfirm.append(help);workerGuide.remove();
  const workerActions=worker.querySelector(':scope > .form-actions');
  oldFields.slice(0,3).forEach(e=>e.remove());
  for(const panel of [identity,address,skills,certificate,preferences,availability,workerConfirm])workerActions.before(panel);

  const completion=$('completion-form'),completionSelect=step('service','选择记录'),completionReply=step('reply','记录答复'),completionConfirm=step('confirm','核对保存');
  completionSelect.append($('completion-queue'));grid(completionSelect,['completion-service','completion-decision']);
  grid(completionReply,['completion-source-field','completion-respondent','completion-channel','completion-time']);
  completionReply.append($('completion-verify-proxy'));
  grid(completionConfirm,['completion-note','completion-ref']);labelOf('completion-verified').classList.add('check-field');completionConfirm.append(labelOf('completion-verified'),$('completion-hint'));
  completion.querySelector(':scope > .form-grid').remove();
  const completeActions=node('div',undefined,'form-actions'),completeSubmit=completion.querySelector('button[type="submit"]');completeActions.append(completeSubmit);completion.append(completionSelect,completionReply,completionConfirm,completeActions);
  $('completion-note').classList.add('short-textarea');

  // Keep branch fieldsets intact: the review code owns their disabled/hidden state.
  const review=$('review-form'),read=step('read','核对申请'),decision=step('decision','审核结论');
  read.append($('review-original'),$('review-agent-origin'),$('review-history'));
  decision.append($('review-shared'),labelOf('review-personnel-impact'));
  review.prepend(read);review.querySelector(':scope > .form-actions').before(decision);
  const workerBranch=$('review-worker-fields'),taskBranch=$('review-task-fields');
  const limits=step('limits','工时和休息'),traits=step('traits','证书、技能和个人情况');
  grid(limits,['review-daily','review-weekly']);limits.append($('review-ledger').closest('fieldset'),labelOf('review-ledger-verified'));
  traits.append(labelOf('review-qualification'),$('review-care-skills'),$('review-traits').closest('fieldset'));
  workerBranch.replaceChildren(limits,traits);
  const content=step('content','服务与资格'),conditions=step('conditions','条件与代理');
  grid(content,['review-items','review-languages','review-professional']);
  grid(conditions,['review-count','review-priority','review-payment','review-equipment','review-expression','review-proxy','review-proxy-basis']);
  const matchingEdit=node('details');matchingEdit.id='review-matching-edit';
  matchingEdit.append(node('summary','补充或修改匹配要求（可选）'),$('review-preferences').closest('fieldset'));
  const matchingSummary=node('div');matchingSummary.id='review-matching-summary';
  content.append(node('h3','系统整理的匹配要求'),matchingSummary,matchingEdit,$('review-notes-resolution-field'));
  conditions.append(labelOf('review-requirements'));
  taskBranch.replaceChildren(content,conditions);

  // A step is addressable by URL, but only the current step is presented.
  const wizards=[];
  for(const form of document.querySelectorAll('[data-progressive-form]')){
    const panels=[...form.querySelectorAll('[data-form-step]')];
    if(!panels.length)continue;
    form.classList.add('progressive-form');
    form.closest('.card')?.classList.add('progressive-card');
    const nav=node('nav',undefined,'form-step-nav');nav.setAttribute('aria-label','填写步骤');
    const progress=node('p',undefined,'form-step-progress');progress.setAttribute('role','status');progress.setAttribute('aria-live','polite');
    const actions=form.querySelector(':scope > .form-actions'),submit=actions.querySelector('[type="submit"]');
    const previous=node('button','上一步','btn btn-secondary'),next=node('button','下一步','btn btn-primary');previous.type=next.type='button';
    actions.prepend(previous);actions.append(next);form.prepend(nav,progress);
    let current=panels[0],dirty=false;
    const active=()=>panels.filter(panel=>!panel.parentElement.closest('fieldset[disabled]')&&(form.dataset.readOnly!=='true'||panel.dataset.formStep==='read'));
    const view=form.closest('[data-view]').dataset.view;
    const belongs=()=>navigation.currentPage===view&&form.checkVisibility();
    function summary(){
      const box=form.querySelector('[data-form-summary]');if(!box)return;
      const dl=node('dl',undefined,'form-summary');
      const ids=form.id==='request-form'?['request-elder','request-contact','request-phone','request-type','request-location','request-items','request-start','request-end','request-duration','request-notes']:['worker-name','worker-phone','worker-base','worker-experience','worker-languages','worker-personality','worker-habits'];
      const requestTime=form.id==='request-form'?requestWindow():null;
      for(const id of ids){const input=$(id);const title=id==='worker-languages'?'可沟通语言 / 方言':fieldName(input).replace(/（.*?）/g,'');let text=id==='worker-languages'?readWorkerLanguages().join('、'):input.tagName==='SELECT'?input.selectedOptions[0]?.textContent:input.value;
        if(id==='request-notes'&&!text.trim())continue;
        if(input.type==='datetime-local'&&text)text=date(text+':00+08:00');if(id==='worker-experience')text+=' 年';if(id==='request-duration')text+=' 分钟';
        if(id==='request-end'&&Number.isFinite(requestTime.lastEnd))text=date(new Date(requestTime.lastEnd).toISOString());
        if(id==='request-duration'&&Number.isFinite(requestTime.minutes))text=requestTime.minutes+' 分钟';
        dl.append(node('dt',title),node('dd',text||'未填写'));
      }
      if(form.id==='worker-form')dl.append(node('dt','不能做或不接的项目'),
        node('dd',readSkillChecks('worker-skill-exclusions').map(careSkillLabel).join('、')||'暂无'));
      if(form.id==='request-form'&&requestTaskOptions.summary())dl.append(node('dt','服务人数与其他要求'),node('dd',requestTaskOptions.summary()));
      box.replaceChildren(dl);
    }
    function show(panel,focus=false){
      const available=active(),simple=form.dataset.taskReview==='true';current=simple&&form.dataset.readOnly!=='true'?available.at(-1):(available.includes(panel)?panel:available[0]);
      form.closest('[data-view]').dataset.currentFormStep=current.dataset.formStep;
      panels.forEach(p=>p.hidden=simple?!available.includes(p):p!==current);
      const index=available.indexOf(current),last=index===available.length-1;
      nav.replaceChildren();
      available.forEach((p,i)=>{const b=node('button',`${i+1}. ${p.dataset.stepTitle}`);b.type='button';b.className=i===index?'active':'';b.setAttribute('aria-controls',form.id+'-step-'+p.dataset.formStep);p.id=form.id+'-step-'+p.dataset.formStep;
        if(i===index)b.setAttribute('aria-current','step');b.onclick=()=>go(p,i<=index);nav.append(b);});
      progress.textContent=`第 ${index+1} / ${available.length} 步 · ${current.dataset.stepTitle}`;
      previous.hidden=index===0;next.hidden=last;submit.hidden=!last||form.dataset.readOnly==='true';next.textContent='下一步：'+(available[index+1]?.dataset.stepTitle||'');
      if(simple){nav.hidden=true;progress.hidden=true;previous.hidden=true;next.hidden=true;}else{nav.hidden=false;progress.hidden=false;}
      if(last)summary();
      if(focus){current.querySelector('legend').tabIndex=-1;current.querySelector('legend').focus({preventScroll:true});window.scrollTo(0,0);}
    }
    function validate(panel){
      if(form.id==='request-form'){
        const {start,end,latest,minutes,lastEnd}=requestWindow();
        $('request-duration').setCustomValidity(minutes>=15&&minutes<=1440?'':'请提供 15 至 1440 分钟的服务时长。');
        $('request-latest-start').setCustomValidity(latest<start?'最晚开始时间不能早于最早开始时间。':'');
        $('request-end').setCustomValidity(end<=start?'最晚结束时间须晚于最早开始时间。':
          lastEnd-start<minutes*60000?'服务时长超出所填时间范围，请调整时间或时长。':'');
      }
      return validateControls(controls(panel));
    }
    function go(panel,back=false){
      const available=active(),target=available.indexOf(panel),index=available.indexOf(current);
      // A reviewer must be able to return incomplete material with a reason.
      // Approval still validates every applicable step at final submission.
      const returning=form.id==='review-form'&&panel.dataset.formStep==='decision';
      if(!back&&!returning&&target>index){for(const candidate of available.slice(0,target))if(!validate(candidate)){show(candidate);return;}}
      if(belongs()){
        const params=new URLSearchParams(location.search);params.set('step',panel.dataset.formStep);
        navigate(view,true,false,navigation.currentSection,'?'+params);
      }else show(panel);
      show(panel,true);
    }
    previous.onclick=()=>go(active()[active().indexOf(current)-1],true);
    next.onclick=()=>go(active()[active().indexOf(current)+1]);
    form.addEventListener('submit',event=>{
      const available=active();
      if(current!==available.at(-1)){event.preventDefault();event.stopImmediatePropagation();next.click();return;}
      for(const panel of available)if(!validate(panel)){event.preventDefault();event.stopImmediatePropagation();show(panel);return;}
    },true);
    form.addEventListener('input',()=>dirty=true);form.addEventListener('change',()=>dirty=true);
    form.addEventListener('reset',()=>{dirty=false;queueMicrotask(()=>{show(active()[0]);if(belongs()){const url=new URL(location.href);url.searchParams.delete('step');history.replaceState(history.state,'',url);}});});
    const wizard={form,show,belongs,panels,get dirty(){return dirty;},sync(){
      if(!belongs())return;
      const id=new URLSearchParams(location.search).get('step');
      const first=form.id==='completion-form' && !id ? panels[0] : current;
      show(panels.find(p=>p.dataset.formStep===id)||first);
    }};
    wizards.push(wizard);show(current);
  }
  document.addEventListener('workbench:navigate',()=>wizards.forEach(w=>w.sync()));
  document.addEventListener('workbench:state',()=>wizards.forEach(w=>w.sync()));
  document.addEventListener('workbench:reveal-field',event=>{
    const control=event.detail.control,w=wizards.find(w=>w.form.contains(control));
    const panel=control.closest('[data-form-step]');
    if(!w||!panel)return;
    w.show(panel);
    if(w.belongs()){
      const url=new URL(location.href);
      url.searchParams.set('step',panel.dataset.formStep);
      history.replaceState(history.state,'',url);
    }
  });
  window.addEventListener('beforeunload',event=>{if(wizards.some(w=>w.dirty)){event.preventDefault();event.returnValue='';}});
  // Move record details into their own reading surface rather than below the list.
  for(const [detailId,listId,closeId] of [['request-detail','request-submissions','request-detail-close'],['worker-profile-detail','worker-submissions','worker-profile-close']]){
    const detail=$(detailId),list=$(listId).closest('.card');
    const sync=()=>{list.hidden=!detail.hidden;if(!detail.hidden){const title=detail.querySelector('h2');title.tabIndex=-1;title.focus({preventScroll:true});window.scrollTo(0,0);}};
    new MutationObserver(sync).observe(detail,{attributes:true,attributeFilter:['hidden']});sync();
    $(closeId).addEventListener('click',()=>queueMicrotask(()=>list.querySelector('input,button')?.focus({preventScroll:true})));
  }
  for(const input of document.querySelectorAll('input,select,textarea')){
    if(!input.name&&input.id)input.name=input.id;
    if(!input.hasAttribute('autocomplete')&&!['checkbox','file','button','submit'].includes(input.type))input.autocomplete='off';
  }
  wizards.forEach(w=>w.sync());
})();
