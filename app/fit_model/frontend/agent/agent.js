'use strict';
const agentTaskOptions=mountTaskFormOptions('draft');
(() => {
  const $ = id => document.getElementById(id);
  const staff = location.pathname === '/workflow/admin/agent';
  if(staff){$('agent-coordination-link').href='/workflow/admin/coordination';$('agent-feedback-link').href='/workflow/admin/feedback';$('agent-schedule-link').hidden=true;}
  const base = staff ? '/agent/staff' : '/agent';
  const labels = {service_type:'服务类型',items:'具体项目',start:'最早开始',latest_start:'最晚开始',end:'最晚结束',duration_minutes:'服务时长',
    location:'服务地址',contact_name:'联系人',phone:'联系电话',notes:'本次提示',worker_count:'同时服务人数',
    language_requirements:'护工必须会的沟通语言',professional_requirements:'护工必须具备的资格',preferences:'护工偏好'};
  const statuses = {DRAFT:'草稿',PROCESSING:'正在整理',SUBMITTED:'已提交审核',WITHDRAWN:'已撤回',PENDING:'待审核',RETURNED:'已退回',APPROVED:'已通过',CANCELLED:'已关闭',EXPIRED:'过期未安排'};
  let account=null,overview=null,current=null,busy=false,dirty=false,register=false;
  let reloadVisit=performance.getEntriesByType('navigation')[0]?.type==='reload';
  let historyItems=[],historyCursor=null,historyElder=null;
  const transport=CareAgentOperations({request,base,scope:()=>staff?'staff-'+(account?.id||'local-admin'):'family-'+account?.id,onChange:renderPending});
  const displayDate=value=>new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
  const visitDay=()=>new Date().toLocaleDateString('zh-CN',{timeZone:'Asia/Shanghai'});
  const sessionKey=()=> 'care-agent-session-'+(staff?'staff':account.id);
  const localValue=value=>value?new Date(new Date(value).getTime()+8*3600000).toISOString().slice(0,16):'';
  const aware=value=>value?value+':00+08:00':null;
  function node(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;}
  function notice(text,error=false){$('agent-notice').textContent=text;$('agent-notice').hidden=!text;$('agent-notice').classList.toggle('error',error);}
  async function request(url,body){
    const response=await fetch(url,{method:body?'POST':'GET',credentials:staff?'omit':'same-origin',headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});
    let data;
    try{data=await response.json();}catch(_){throw Error('暂时无法读取结果，原输入已保留，请刷新进度核对后再重试。');}
    if(!response.ok){const error=Error(window.CareMessages?CareMessages.response(data):'操作未完成，请刷新核对。');error.httpStatus=response.status;throw error;}
    return data;
  }
  async function write(path,body){
    return transport.write(path,body);
  }
  const locationHost=node('div');
  locationHost.id='draft-location-picker';
  $('draft-location').closest('label').after(locationHost);
  const locationPicker=mountServiceLocation({host:locationHost,input:$('draft-location'),showSaved:!staff,
    lookup:body=>request(base+'/service-location',body),
    onChange:()=>locationHost.dispatchEvent(new Event('input',{bubbles:true}))});
  function renderPending(count){
    $('agent-operation-panel').hidden=!count;
    $('agent-operation-status').textContent='还有'+count+'次操作的保存结果尚待核对。系统会先查询原结果，避免重复提交。';
  }
  async function refreshTracking(more=false,linkedRequest=null){
    const elder=$('agent-profile').value;
    $('agent-tracking').hidden=!elder;
    if(!elder){historyItems=[];historyCursor=null;historyElder=null;return;}
    if(!more||elder!==historyElder){historyItems=[];historyCursor=null;}
    const query='?limit=10'+(more&&historyCursor?'&before='+encodeURIComponent(historyCursor):'');
    const page=await request(base+'/profiles/'+encodeURIComponent(elder)+'/requests'+query);
    if($('agent-profile').value!==elder)return;
    historyElder=elder;historyCursor=page.next_cursor;
    historyItems=[...historyItems,...page.items.filter(item=>!historyItems.some(old=>old.submission_id===item.submission_id))];
    if(linkedRequest){
      historyItems=[linkedRequest,...historyItems.filter(item=>item.submission_id!==linkedRequest.submission_id)];
    }
    if(current?.elder_id===elder&&current.submission){
      current.progress=historyItems.find(item=>item.submission_id===current.submission.submission_id)||
        await request(base+'/requests/'+encodeURIComponent(current.submission.submission_id));
      renderSubmission(current);
    }
    CareAgentProgress({container:$('agent-request-history'),followups:$('agent-followups'),items:historyItems,date:displayDate,node,
      focusedSubmission:linkedRequest?.submission_id,
      coordinationPath:staff?'/workflow/admin/coordination':'/workflow/elder/coordination',
      onReuse:item=>task(async()=>{await saveIfDirty();const body={elder_id:elder};
        body[item.can_revise?'revise_submission_id':'reuse_submission_id']=item.submission_id;
        showSession(await write('/sessions',body));await refreshOverview();await refreshTracking();
        if(item.can_revise)location.hash='#conversation';
        notice(item.can_revise?'已打开原申请的补充草稿，请核对站点意见和本次时间。':'已复用服务内容，请填写本次日期与时间，历史同意不复用。');})});
    $('agent-history-more').hidden=!historyCursor;
  }
  function controls(){
    document.querySelectorAll('button').forEach(button=>button.disabled=busy);
    const closed=current&&['SUBMITTED','WITHDRAWN'].includes(current.status),processing=current?.processing;
    $('agent-new-session').disabled=busy||!$('agent-profile').value;
    $('agent-tracking-refresh').disabled=busy||!$('agent-profile').value;
    $('agent-operation-check').disabled=busy;
    $('agent-draft-fields').disabled=busy||closed||Boolean(processing);
    $('agent-message').disabled=busy||closed||processing;
    $('agent-send').disabled=busy||!current||closed||processing;
    $('agent-continue-conversation').hidden=!current||closed||dirty||current.readiness.ready||!current.model.configured||Boolean(current.service_type_review);
    $('agent-declaration').disabled=busy||closed||processing;
    $('agent-submit').disabled=busy||!current||closed||processing||!$('agent-declaration').checked||(!dirty&&!current?.readiness.ready);
    $('agent-stop').hidden=!processing;$('agent-stop').disabled=busy;
    $('agent-resume').hidden=!processing;$('agent-resume').disabled=busy;
    $('agent-withdraw').hidden=Boolean(closed);$('agent-withdraw').disabled=busy||!current;
  }
  async function task(fn){
    if(busy)return;
    busy=true;document.querySelectorAll('button').forEach(b=>b.disabled=true);controls();notice('');
    try{await fn();}catch(e){notice(CareMessages.local(e.message),true);}
    finally{busy=false;document.querySelectorAll('button').forEach(b=>b.disabled=false);controls();}
  }
  function authMode(){
    CareFamilyProfile.toggle('signup-',register);
    $('family-auth-title').textContent=register?'注册需求助手账号':'登录需求助手';
    $('family-confirm-label').hidden=!register;$('family-password-confirm').required=register;
    $('family-password').minLength=register?7:1;
  if(register)$('family-password').pattern='(?=.*[A-Za-z])(?=.*[0-9]).{7,128}';else $('family-password').removeAttribute('pattern');
  $('family-password').title=register?'密码须超过 6 位，且包含字母和数字':'';
  $('family-password-help').hidden=!register;$('family-password').autocomplete=register?'new-password':'current-password';
    $('family-auth-submit').textContent=register?'创建账号':'登录';
    $('family-auth-switch').textContent=register?'已有账号，去登录':'注册新账号';
  }
  $('family-auth-switch').onclick=()=>{register=!register;authMode();};
  $('family-auth-form').onsubmit=e=>{e.preventDefault();task(async()=>{
    if(register&&$('family-password').value!==$('family-password-confirm').value)throw Error('两次密码不一致。');
    const payload={username:$('family-username').value,password:$('family-password').value};
    if(register)payload.basic_profile=CareFamilyProfile.read('signup-');
    const result=await request(register?'/auth/register-family':'/auth/login',payload);
    if(result.account.role!=='FAMILY')throw Error('请使用老人或家属的需求助手账号。');
    $('family-password').value='';$('family-password-confirm').value='';await initialize();
  });};
  $('agent-logout').onclick=()=>task(async()=>{await request('/auth/logout',{});current=null;dirty=false;await initialize();});
  function renderOverview(){
    const old=$('agent-profile').value;
    $('agent-profile').replaceChildren();
    if(!overview.profiles.length){const op=node('option','请先登记服务对象');op.value='';$('agent-profile').append(op);$('profile-details').open=true;}
    for(const p of overview.profiles){const op=node('option',p.name+' · '+p.location);op.value=p.elder_id;$('agent-profile').append(op);}
    if(overview.profiles.some(p=>p.elder_id===old))$('agent-profile').value=old;
    renderSessionList();controls();
  }
  function renderSessionList(){
    $('agent-session-list').replaceChildren();
    const list=overview.sessions.filter(s=>s.elder_id===$('agent-profile').value);
    if(!list.length)$('agent-session-list').append(node('p','这位服务对象还没有需求对话。'));
    for(const s of list){const b=node('button',statuses[s.status]||'需求对话');b.type='button';b.classList.toggle('selected',current?.session_id===s.session_id);
      b.append(node('span',displayDate(s.created_at)));b.onclick=()=>task(async()=>{await saveIfDirty();showSession(await request(base+'/sessions/'+encodeURIComponent(s.session_id)));location.hash='#conversation';});$('agent-session-list').append(b);}
  }
  async function refreshOverview(){overview=await request(base+'/state');renderOverview();}
  async function initialize(){
    const restoreVisit=reloadVisit;
    reloadVisit=false;
    const session=await request('/auth/session');account=session.account;
    document.dispatchEvent(new Event('reschedule:refresh'));
    const allowed=staff?account?.role!=='FAMILY':account?.role==='FAMILY';
    $('agent-auth').hidden=allowed;$('agent-workspace').hidden=!allowed;
    $('agent-logout').hidden=!account;$('actor-label').textContent=account?.username||'';
    if(!allowed){current=null;if(staff){$('agent-auth').hidden=true;notice('当前是需求助手账号。请先退出，再进入本机站点辅助受理。',true);}return;}
    if(staff){$('agent-title').textContent='协助老人，把需求整理完整。';$('agent-description').textContent='本机站点辅助受理。选择经核对的服务对象，保留代录来源，提交后继续现有审核。';
      $('legacy-profile-label').hidden=false;$('agent-staff-grant').hidden=false;$('workbench-link').href='/workflow/admin/review';$('workbench-link').textContent='返回资料审核';$('actor-label').textContent='本机管理工作台';}
    const recovered=await transport.recover();
    await refreshOverview();
    const requested=!staff&&location.hash==='#tracking'&&new URLSearchParams(location.search).get('request');
    if(requested){
      let linked;
      try{linked=await request(base+'/requests/'+encodeURIComponent(requested));}
      catch(error){await refreshTracking();throw error;}
      $('agent-profile').value=linked.elder_id;
      renderSessionList();
      await refreshTracking(false,linked);
      controls();
      return;
    }
    if(!staff&&!overview.profiles.length){
      const defaults=(await request('/family/state')).basic_profile;
      if(defaults){for(const [id,key] of [['profile-name','elder_name'],['profile-contact','contact_name'],['profile-phone','phone'],['profile-location','location'],['profile-submitted-by','submitted_by'],['profile-relationship','relationship']])$(id).value=defaults[key]||'';
        $('profile-submitted-by').onchange();}
    }
    const remembered=sessionStorage.getItem(sessionKey())||'';
    let selected;
    if(staff){
      selected=overview.sessions.find(s=>s.session_id===recovered.lastSessionId)||
        overview.sessions.find(s=>s.session_id===remembered)||overview.sessions[0];
    }else if(restoreVisit){
      const [day, id]=remembered.split('|');
      if(day===visitDay())selected=overview.sessions.find(s=>s.session_id===id);
    }
    if((!selected||staff)&&!recovered.lastSessionId&&overview.profiles.some(profile=>profile.elder_id===recovered.lastElderId)){
      $('agent-profile').value=recovered.lastElderId;
      if(staff)selected=overview.sessions.find(item=>item.elder_id===recovered.lastElderId);
    }
    if(selected){$('agent-profile').value=selected.elder_id;showSession(await request(base+'/sessions/'+selected.session_id));}
    else clearSession();
    await refreshTracking();
    if(recovered.recovered)notice('已核对上次操作的保存结果，未重复提交。');
    else if(recovered.pending)notice('上次操作的结果暂未查到，请稍后点击“核对上次结果”；这不表示操作确定失败。',true);
    controls();
  }
  $('profile-submitted-by').onchange=()=>{$('profile-relation-label').hidden=$('profile-submitted-by').value!=='FAMILY';$('profile-relationship').required=$('profile-submitted-by').value==='FAMILY';};
  $('agent-profile-form').onsubmit=e=>{e.preventDefault();task(async()=>{
    const body={name:$('profile-name').value,submitted_by:$('profile-submitted-by').value,relationship:$('profile-relationship').value,
      contact_name:$('profile-contact').value,phone:$('profile-phone').value,location:$('profile-location').value};
    if(staff&&$('profile-legacy').value.trim())body.legacy_elder_id=$('profile-legacy').value.trim();
    const p=await write('/profiles',body);await refreshOverview();$('agent-profile').value=p.elder_id;renderSessionList();await refreshTracking();
    $('agent-profile-form').reset();$('profile-details').open=false;notice('服务对象资料已保存，可以开始本次需求对话。');
  });};
  function clearSession(){
    current=null;dirty=false;
    $('agent-session-content').hidden=true;
    delete $('agent-session-content').dataset.sessionId;
    $('agent-empty').hidden=false;
    $('agent-chat').replaceChildren();
    $('agent-message').value='';
    if(!staff)sessionStorage.removeItem(sessionKey());
    renderSessionList();
  }
  $('agent-profile').onchange=()=>task(async()=>{await saveIfDirty();clearSession();await refreshTracking();});
  $('agent-tracking-refresh').onclick=()=>task(()=>refreshTracking());
  $('agent-history-more').onclick=()=>task(()=>refreshTracking(true));
  $('agent-operation-check').onclick=()=>task(async()=>{
    const result=await transport.recover();await refreshOverview();
    const found=overview.sessions.find(item=>item.session_id===result.lastSessionId);
    if(found&&!dirty)showSession(await request(base+'/sessions/'+encodeURIComponent(found.session_id)));
    await refreshTracking();notice(result.pending?'仍有操作暂未查到结果，请稍后再核对；这不表示确定失败。':'上次操作的保存结果已核对，未重复提交。',Boolean(result.pending));
  });
  $('agent-new-session').onclick=()=>task(async()=>{
    await saveIfDirty();
    if(!staff)clearSession();
    const result=await write('/sessions',{elder_id:$('agent-profile').value});
    showSession(result);await refreshOverview();
  });
  $('agent-grant-form').onsubmit=e=>{e.preventDefault();task(async()=>{
    await write('/grant',{elder_id:$('agent-profile').value,username:$('grant-username').value,confirmed:$('grant-confirmed').checked});
    $('agent-grant-form').reset();notice('账号已绑定当前服务对象。服务安排与有效代理资格仍需独立核实。');
  });};
  function formValues(){
    const values={service_type:$('draft-service-type').value||null,items:$('draft-items').value.trim()?$('draft-items').value.split('\n').map(v=>v.trim()).filter(Boolean):null,
      start:aware($('draft-start').value),latest_start:aware($('draft-latest-start').value),end:aware($('draft-end').value),
      duration_minutes:$('draft-duration').value?Number($('draft-duration').value):null,
      location:$('draft-location').value,
      contact_name:$('draft-contact').value,phone:$('draft-phone').value,notes:$('draft-notes').value};
    if(!current.fields.end&&$('draft-end').value===localValue(current.readiness.intake_end))delete values.end;
    for(const [key,value] of Object.entries(agentTaskOptions.read())){
      const previous=current.fields[key]??(key==='worker_count'?null:[]);
      const compare=items=>JSON.stringify(key==='preferences'?items.map(p=>[p.dimension_id,p.kind,p.target]).sort():items);
      if(compare(value)!==compare(previous))values[key]=value;
    }
    return values;
  }
  $('agent-revoke').onclick=()=>task(async()=>{
    if(!$('grant-confirmed').checked)throw Error('请先核对要撤销的账号和服务对象。');
    await write('/grant',{elder_id:$('agent-profile').value,username:$('grant-username').value,confirmed:true,revoke:true});
    $('agent-grant-form').reset();notice('该账号已不能访问当前服务对象；历史记录保留。');
  });
  async function saveIfDirty(){
    if(dirty&&current&&!['SUBMITTED','WITHDRAWN'].includes(current.status))await saveDraft();
  }
  async function saveDraft(cancel=false){
    if(!$('agent-draft-form').reportValidity())throw Error('请核对草稿中提示的字段。');
    const result=await write('/draft',{session_id:current.session_id,expected_version:current.version,fields:formValues(),
      cancel_processing:cancel,location_selection:locationPicker.read()});
    dirty=false;showSession(result);return result;
  }
  $('agent-draft-form').addEventListener('input',()=>{dirty=true;$('agent-readiness').textContent='本次修改尚未保存。请先保存手动修改，再核对并提交审核。';controls();});
  $('agent-draft-form').onsubmit=e=>{e.preventDefault();task(async()=>{await saveDraft();notice('手动修改已保存，刷新后可以继续。');});};
  $('agent-stop').onclick=()=>task(async()=>{await saveDraft(true);notice('已停止本次整理，原话仍保留。您可以手动补全。');});
  async function sendAnswer(input){
    await saveIfDirty();const text=input.value;
    const result=await write('/messages',{session_id:current.session_id,expected_version:current.version,text});
    input.value='';showSession(result);await refreshOverview();
  }
  $('agent-message-form').onsubmit=e=>{e.preventDefault();task(()=>sendAnswer($('agent-message')));};
  $('agent-resume').onclick=()=>task(async()=>showSession(await write('/resume',{session_id:current.session_id})));
  $('agent-refresh').onclick=()=>task(async()=>{await saveIfDirty();showSession(await request(base+'/sessions/'+current.session_id));await refreshOverview();await refreshTracking();});
  $('agent-declaration').onchange=controls;
  $('agent-withdraw').onclick=()=>task(async()=>{
    showSession(await write('/withdraw',{session_id:current.session_id,expected_version:current.version}));
    $('agent-message').value='';
    await refreshOverview();
    location.hash='#profiles';
    notice('本次需求已撤回。请选择服务对象，点击“新建需求对话”开始下一条需求。');
  });
  $('agent-submit').onclick=()=>task(async()=>{
    const declared=$('agent-declaration').checked;
    if(!declared)throw Error('请先核对并明确确认本次提交。');
    await saveIfDirty();
    showSession(await write('/submit',{session_id:current.session_id,expected_version:current.version,declaration:declared}));
    await refreshOverview();await refreshTracking();notice('需求申请已保存，等待站点审核；还不是正式服务安排。');
  });
  function showSession(result){
    if(current?.session_id!==result.session_id)$('agent-message').value='';
    const changed=!current||current.session_id!==result.session_id||current.version!==result.version;
    current=result;dirty=false;$('agent-session-content').hidden=false;$('agent-empty').hidden=true;$('agent-session-content').dataset.sessionId=result.session_id;
    $('agent-profile').value=result.elder_id;renderSessionList();
    sessionStorage.setItem(sessionKey(),staff?result.session_id:visitDay()+'|'+result.session_id);
    $('conversation-title').textContent=result.profile.name+' · 本次需求';
    $('conversation-progress').textContent=statuses[result.status]||'需求草稿';
    $('agent-model-status').textContent=result.model.message;
    $('agent-chat').replaceChildren();
    for(const m of result.messages){const box=node('div',undefined,'chat-message'+(m.role==='USER'?' user':''));box.append(node('strong',m.role==='USER'?(staff?'工作人员代录':'您'):'需求助手'),node('div',m.text),node('time',displayDate(m.sent_at)));$('agent-chat').append(box);}
    // Restored older conversations and manual edits may have a stale last reply.
    // Show the current question in the conversation without rewriting saved history.
    const last=result.messages.at(-1);
    const currentTiming=result.readiness.default_end_summary;
    if(result.status==='DRAFT'&&currentTiming&&!last?.text.includes(currentTiming)){
      const timing=node('div',undefined,'chat-message');
      timing.append(node('strong','当前草稿时间'),node('div',currentTiming));
      $('agent-chat').append(timing);
    }
    if(result.status==='DRAFT'&&result.model.configured&&!result.service_type_review&&!result.readiness.ready&&
       !last?.text.includes(result.readiness.question)){
      const question=node('div',undefined,'chat-message');
      question.append(node('strong','需求助手 · 当前待补充'),node('div',result.readiness.question+' 请直接在下方回复。'));
      $('agent-chat').append(question);
    }
    $('agent-chat').scrollTop=$('agent-chat').scrollHeight;
    const f={...result.fields};
    if(!f.end&&result.readiness.intake_end)f.end=result.readiness.intake_end;
    if(!f.duration_minutes&&result.readiness.duration_minutes)f.duration_minutes=result.readiness.duration_minutes;
    $('draft-service-type').value=f.service_type||'';$('draft-items').value=(f.items||[]).join('\n');
    $('draft-start').value=localValue(f.start);$('draft-latest-start').value=localValue(f.latest_start);$('draft-end').value=localValue(f.end);
    for(const [id,k] of [['draft-duration','duration_minutes'],['draft-location','location'],['draft-contact','contact_name'],['draft-phone','phone'],['draft-notes','notes']])$(id).value=f[k]??'';
    locationPicker.reset(result.location_selection);
    agentTaskOptions.fill(f);
    const closed=['SUBMITTED','WITHDRAWN'].includes(result.status);
    $('agent-readiness').textContent=closed?(result.status==='SUBMITTED'?'这是已提交的需求内容，保留供核对。后续处理请切换到“需求与服务进度”。':'本次草稿已撤回，原话与修改记录保留。'):result.readiness.ready?'需求草稿已完整，请核对后提交。':result.model.configured?'需求还有信息需要确认，请回到本次对话回答助手问题。':'需求尚有缺项，请核对并保存下方内容。';
    if(!closed&&result.service_type_review)$('agent-readiness').textContent='草稿中的类别与服务项目可能不一致。请在“服务内容”选择服务类型并保存。';
    $('agent-review-link').hidden=closed||!result.readiness.ready;
    $('agent-candidates').replaceChildren();for(const r of result.requirements){const p=node('div',undefined,'candidate-item');p.append(node('span',(r.kind==='HARD'?'必要条件':r.kind==='SOFT'?'优先考虑':'需核对性质')+' · 待站点核实'),node('div',r.value),node('small','来源原话：'+r.source.excerpt));$('agent-candidates').append(p);}
    if(!result.requirements.length)$('agent-candidates').append(node('p','暂无单独提取的条件。'));
    $('agent-field-sources').replaceChildren();
    if(!result.fields.end&&!result.fields.latest_start&&result.readiness.intake_end&&!closed){
      $('agent-field-sources').append(node('p','系统按最早开始时间加两倍服务时长填写最晚结束时间。您可以在“时间安排”中调整。'));
    }else if((!result.fields.end&&result.readiness.intake_end)||(!result.fields.duration_minutes&&result.readiness.duration_minutes)){
      $('agent-field-sources').append(node('p','系统根据已填写的时间补全时长或最晚结束时间。'));
    }
    for(const [key,source] of Object.entries(result.sources)){
      const p=node('div',undefined,'source-item');
      const descriptions={
        LOCAL_ITEM_CLASSIFICATION:()=> '按原话项目建议类别，请核对：'+source.excerpt,
        LOCAL_ITEM_EXTRACTION:()=> '根据原话补全：'+source.excerpt,
        MODEL_SERVICE_REVIEW:()=> '按原话补全：'+source.item_sources.map(item=>item.excerpt).join('、'),
        MODEL_CANDIDATE:()=> '原话候选：'+source.excerpt,
        DEFAULT_END:()=> '提交时采用最早开始时间加两倍服务时长。',
        HISTORY_CONFIRMED:()=> '已在本次对话确认沿用历史时段：'+source.excerpt,
        USER_INPUT:()=> '本人或代录者提供',
        RETURNED_REQUEST:()=> '退回申请中的原字段，请结合站点意见重新核对',
        PREVIOUS_REQUEST:()=> '明确选择的历史需求，未继承同意或时间',
      };
      p.append(node('b',labels[key]||'需求字段'),node('span',descriptions[source.kind]?.()||'当前服务对象资料，尚不代表已审核'));
      $('agent-field-sources').append(p);
    }
    if(changed)$('agent-declaration').checked=false;
    $('agent-submit-panel').hidden=result.status==='SUBMITTED'||result.status==='WITHDRAWN';
    renderSubmission(result);
    controls();
    document.dispatchEvent(new Event('agent:draft-rendered'));
  }
  function renderSubmission(result){
    $('agent-submission').hidden=!result.submission;
    if(result.submission){
      const s=result.progress?{...result.submission,...result.progress.intake}:result.submission;result.submission=s;
      $('agent-submission').replaceChildren(node('h3','申请'+(statuses[s.status]||'已保存')),node('p','申请编号：'+s.entity_id));
      if(result.progress){const live=node('div');live.id='agent-submission-progress';live.append(node('h3','当前进度：'+result.progress.label),node('p',result.progress.explanation));$('agent-submission').append(live);}
      for(const review of s.reviews)$('agent-submission').append(node('p','站点意见：'+review.reason));
      if(s.status==='RETURNED'&&result.progress?.can_revise===false){$('agent-submission').append(node('p','请联系站点补充这份申请。'));controls();return;}
      const again=node('button',s.status==='RETURNED'?'补充退回的原申请':'沿用内容，新建需求');again.type='button';
      again.onclick=()=>task(async()=>{const body={elder_id:result.elder_id};
        body[s.status==='RETURNED'?'revise_submission_id':'reuse_submission_id']=s.submission_id;
        showSession(await write('/sessions',body));await refreshOverview();
        notice(s.status==='RETURNED'?'已打开原申请的补充草稿，请核对时间及站点意见后重新提交。':'已复用服务内容，请重新填写本次日期与时间；历史同意不复用。');
      });$('agent-submission').append(again);
      if(staff){const link=node('a','前往现有资料审核');link.href='/workflow/admin/review';$('agent-submission').append(link);}}
    controls();
  }
  window.addEventListener('beforeunload',event=>{if(dirty||$('agent-message').value.trim()){event.preventDefault();event.returnValue='';}});
  window.addEventListener('pageshow',event=>{if(!staff&&event.persisted)task(initialize);});
  authMode();initialize().catch(e=>notice(CareMessages.local(e.message),true));
})();

// Task navigation keeps profiles, conversations and progress on separate screens.
(() => {
  const byId=id=>document.getElementById(id);
  const workspace=byId('agent-workspace'),nav=document.createElement('nav');
  nav.className='agent-workspace-nav';nav.setAttribute('aria-label','需求助手工作页');
  const pages=[['profiles','服务对象'],['sessions','需求对话列表'],['conversation','本次对话'],['draft','草稿与提交'],['tracking','需求与服务进度']];
  if(location.pathname.includes('/admin/'))pages.push(['access','账号访问授权']);
  for(const [key,title] of pages){const link=document.createElement('a');link.href=key==='draft'?'#draft-content':'#'+key;link.textContent=title;link.dataset.agentPage=key;nav.append(link);}
  workspace.prepend(nav);
  const operation=byId('agent-operation-panel');workspace.before(operation);
  const draft=byId('agent-draft-fields'),draftNav=document.createElement('nav');draftNav.className='agent-draft-nav';draftNav.setAttribute('aria-label','草稿填写步骤');
  byId('agent-draft-form').before(draftNav);
  const draftGroups=[['content','服务内容',['draft-service-type','draft-location','draft-location-picker','draft-items','draft-task-options']],['time','时间安排',['draft-start','draft-latest-start','draft-end','draft-duration']],['contact','联系与补充',['draft-contact','draft-phone','draft-notes']],['confirm','核对提交',[]]];
  for(const [key,title,ids] of draftGroups){
    const link=document.createElement('a');link.href='#draft-'+key;link.textContent=title;link.dataset.draftPage=key;draftNav.append(link);
    const section=document.createElement('section');section.className='agent-draft-step';section.dataset.draftPart=key;section.setAttribute('aria-label',title);
    ids.forEach(id=>section.append(byId(id).closest('label')||byId(id)));
    draft.prepend(section);
  }
  const submitFields=byId('agent-submit-panel'),review=document.createElement('dl');review.className='agent-draft-summary';submitFields.before(review);
  const steps=document.createElement('div');steps.className='actions agent-draft-paging';
  const previous=document.createElement('a'),next=document.createElement('a');steps.append(previous,next);byId('agent-draft-form').after(steps);
  let part='content';
  function renderReview(){
    if(document.body.dataset.agentView!=='draft'||part!=='confirm')return;
    review.replaceChildren();
    for(const id of ['draft-service-type','draft-items','draft-location','draft-start','draft-end','draft-duration','draft-contact','draft-phone','draft-notes']){
      const input=byId(id),title=document.createElement('dt'),value=document.createElement('dd');
      title.textContent=[...input.closest('label').childNodes].filter(n=>n.nodeType===Node.TEXT_NODE).map(n=>n.textContent).join('').trim();
      if(id==='draft-notes'&&!input.value.trim())continue;
      value.textContent=(input.tagName==='SELECT'?input.selectedOptions[0]?.textContent:input.value)||'尚未填写';review.append(title,value);
    }
    const options=agentTaskOptions.summary();
    if(options){
      const title=document.createElement('dt'),value=document.createElement('dd');
      title.textContent='服务人数与其他要求';value.textContent=options;review.append(title,value);
    }
  }
  function show(){
    const hash=location.hash.slice(1),wanted=hash.startsWith('draft-')?'draft':hash;
    const page=pages.some(([id])=>id===wanted)?wanted:'profiles';
    part=hash.startsWith('draft-')&&draftGroups.some(([id])=>id===hash.slice(6))?hash.slice(6):part;
    document.body.dataset.agentView=page;document.body.dataset.draftStep=part;
    nav.querySelectorAll('a').forEach(link=>{if(link.dataset.agentPage===page)link.setAttribute('aria-current','page');else link.removeAttribute('aria-current');});
    draftNav.querySelectorAll('a').forEach(link=>{if(link.dataset.draftPage===part)link.setAttribute('aria-current','step');else link.removeAttribute('aria-current');});
    const index=draftGroups.findIndex(([id])=>id===part);previous.hidden=index===0;next.hidden=index===draftGroups.length-1;
    previous.href='#draft-'+(draftGroups[index-1]?.[0]||'content');previous.textContent='上一步';
    next.href='#draft-'+(draftGroups[index+1]?.[0]||'confirm');next.textContent='下一步：'+(draftGroups[index+1]?.[1]||'核对提交');
    renderReview();
  }
  document.addEventListener('agent:draft-rendered',renderReview);
  window.addEventListener('hashchange',show);
  document.addEventListener('click',event=>{const link=event.target.closest('.agent-workspace-nav a,.agent-draft-nav a,.agent-draft-paging a');if(!link||event.button||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;event.preventDefault();history.pushState(null,'',link.hash);show();window.scrollTo(0,0);});
  window.addEventListener('popstate',show);
  byId('agent-draft-form').addEventListener('invalid',event=>{const group=event.target.closest('[data-draft-part]');if(group){history.replaceState(null,'','#draft-'+group.dataset.draftPart);show();}},true);
  new MutationObserver(()=>{
    if(['profiles','sessions'].includes(document.body.dataset.agentView)&&!byId('agent-session-content').hidden&&byId('conversation-progress').textContent!=='已撤回'){history.pushState(null,'','#conversation');show();}
  }).observe(byId('agent-session-content'),{attributes:true,attributeFilter:['data-session-id']});
  function paginate(container,size){
    let page=0;
    function draw(){
      container.querySelector(':scope>.agent-page-controls')?.remove();
      const items=[...container.children];if(items.length<=size){items.forEach(item=>item.hidden=false);return;}
      const total=Math.ceil(items.length/size);page=Math.min(page,total-1);
      items.forEach((item,index)=>item.hidden=index<page*size||index>=(page+1)*size);
      const controls=document.createElement('nav');controls.className='agent-page-controls';controls.setAttribute('aria-label','记录分页');
      const text=document.createElement('span');text.textContent=`第 ${page+1} / ${total} 页 · 共 ${items.length} 条`;text.setAttribute('role','status');controls.append(text);
      for(const [label,delta] of [['上一页',-1],['下一页',1]]){const button=document.createElement('button');button.type='button';button.textContent=label;button.disabled=page+delta<0||page+delta>=total;button.onclick=()=>{page=Math.max(0,Math.min(total-1,page+delta));draw();};controls.append(button);}container.append(controls);
    }
    new MutationObserver(records=>{if(records.some(record=>[...record.addedNodes,...record.removedNodes].some(n=>n.nodeType===1&&!n.classList.contains('agent-page-controls'))))draw();}).observe(container,{childList:true});draw();
  }
  paginate(byId('agent-session-list'),4);paginate(byId('agent-request-history'),4);
  for(const input of document.querySelectorAll('input,select,textarea'))if(!input.name&&input.id)input.name=input.id;
  show();
})();
