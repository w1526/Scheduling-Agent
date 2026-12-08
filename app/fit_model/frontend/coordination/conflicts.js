'use strict';
(() => {
  const $=id=>document.getElementById(id);
  const api='/coordination/conflicts';
  const status={QUEUED:'系统正在生成方案',REVIEW:'待审核',RETURNED:'已退回，等待重新排班',
    NO_PLAN:'需要跟进',CHANGE_NEEDED:'有可行改约，等待与老人核对',CONFIRMING:'已通过，等待排班生效'};
  const rules={LATER:'比退回方案晚开始',EARLIER:'比退回方案早开始',WINDOW:'限制可接受的服务时段',
    KEEP_OTHERS:'保留原方案里其他老人的安排',OTHER_WORKER:'避开上一版使用的护工',OTHER_PLAN:'时间或人员组合必须不同'};
  const fmt=new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'long',day:'numeric',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
  const range=a=>fmt.formatRange(new Date(a.start),new Date(a.end));
  const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text)n.textContent=text;if(cls)n.className=cls;return n;};
  const section=title=>{const n=el('section',null,'panel');n.append(el('h2',title));return n;};
  const button=(name,action,cls)=>{const b=el('button',name,cls);b.type='button';b.onclick=action;return b;};
  const line=a=>a.elder+' · '+range(a)+' · '+a.workers.join('、');
  let items=[],selected='',reading=0,busy=false,timer;
  async function json(url,options={}){
    const r=await fetch(url,{credentials:'omit',...options});const d=await r.json();
    if(!r.ok)throw Error(d.user_message||d.detail||'操作未完成，请刷新重试。');return d;
  }
  async function refresh(){
    clearTimeout(timer);
    const seq=++reading;
    try {
      const list=await json(api);if(seq!==reading)return;
      items=list;
      if(!items.some(x=>x.task_id===selected))selected=items.length===1?items[0].task_id:'';
      const picker=$('picker');
      picker.replaceChildren(new Option(items.length?'请选择需要查看的任务':'暂无冲突任务',''),
        ...items.map(x=>new Option(x.elder+' · '+range(x.window)+' · '+status[x.status],x.task_id)));
      picker.value=selected;picker.disabled=!items.length;$('empty').hidden=!!items.length;
      render();
      if(items.some(x=>x.status==='QUEUED') && (!selected||items.find(x=>x.task_id===selected)?.status==='QUEUED'))
        timer=setTimeout(refresh,2200);
    }catch(e){$('notice').textContent=e.message;}
  }
  async function act(x,action,extra={}){
    if(busy)return;busy=true;
    try{
      await json(api+'/review',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({action,task_id:x.task_id,version:x.version,request_id:crypto.randomUUID(),...extra})});
      $('notice').textContent={approve:'审核通过，已送交双方确认。',return:'方案已退回，原因和调整条件已保存。',retry:'已提交重新排班。'}[action];
      await refresh();
    }catch(e){$('notice').textContent=e.message;}finally{busy=false;}
  }
  function returnForm(x){
    const f=el('form'), reason=el('textarea');
    reason.required=true;reason.maxLength=500;
    reason.placeholder='例如：陈阿姨原来的时间不能动';
    const label=el('label','为什么退回这版方案？');label.append(reason);
    const submit=el('button','保存退回意见');submit.type='submit';f.append(label,submit);
    f.onsubmit=e=>{e.preventDefault();act(x,'return',{reason:reason.value});};return f;
  }
  async function draftChange(x,option,b){
    if(busy)return;busy=true;b.disabled=true;
    try{
      const target=x.change_target;
      await json('/request-changes',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({request_id:['conflict',x.task_id,x.version,option.kind].join('-'),
          submission_id:target.id,expected_request_version:target.version,patch:option.patch,
          source_ref:'冲突排班自动试算建议，待当事人核对：'+line(option)})});
      location.assign('/workflow/admin/coordination?'+new URLSearchParams({submission_id:target.id}));
    }catch(e){$('notice').textContent=e.message;}finally{busy=false;b.disabled=false;}
  }
  function render(){
    const root=$('detail');root.replaceChildren();const x=items.find(x=>x.task_id===selected);if(!x)return;
    const info=section('任务详情'),dl=el('dl');
    for(const [k,v] of [['任务编号',x.task_id],['服务老人',x.elder],['原服务时段',range(x.window)],
      ['涉及的护工',x.workers.join('、')||'尚未定位到具体护工'],['冲突原因',x.reasons.join('；')]])
      dl.append(el('dt',k),el('dd',v));
    info.append(dl);root.append(info);
    if(x.required_worker)info.append(el('p',x.elder+'的需求指定由'+x.required_worker+'服务，全程需要 '+x.duration+' 分钟。'));
    for(const a of x.overlapping)info.append(el('p','同一时段已确认的服务：'+line(a)));
    const plan=section('系统建议的安排');plan.append(el('span',status[x.status],'badge'));
    for(const a of x.assignments)plan.append(el('p',line(a),'plan'));
    if(x.omitted.length)plan.append(el('p','本方案生效后，系统会继续为以下老人排班：'+x.omitted.map(line).join('；'),'impact'));
    if(x.assignments.length){const basis=el('details');basis.append(el('summary','查看生成依据'),
      el('p','已按当前需求时段、人员资格、可用时间、通勤和已锁定安排校验。'+(x.history.length?'本版同时应用历次退回条件，并排除了已退回的安排。':'')));plan.append(basis);}
    if(x.note)plan.append(el('p',x.note));
    if(x.alternatives.length){
      if(x.family_response==='OPEN')plan.append(el('p','已在老人端发出改约提醒，等待答复。'));
      if(x.family_response==='DECLINED')plan.append(el('p','老人端反馈这些安排都不合适，请联系本人核对其他时间。','impact'));
      plan.append(el('p','以下安排已通过试算。选一项生成改约草稿，与老人核对后提交审核。'));
      for(const o of x.alternatives){
        const card=el('div',null,'plan');
        card.append(el('strong',o.kind==='WORKER'?'保留原服务时段，换护工':'调整服务时间'),
          el('p',range(o)+' · '+o.workers.join('、')));
        if(x.change_target){const b=button('为这个安排生成改约草稿',()=>draftChange(x,o,b));card.append(b);}
        else card.append(el('p','这条任务来自导入的排班表。请在原需求中核实并更新条件，系统会按新条件重排。'));
        plan.append(card);
      }
    }
    for(const check of x.trials)plan.append(el('p',check));
    if(x.status==='QUEUED')plan.append(el('p','可稍候在此查看结果。'));
    if(x.history.length){const log=el('details');log.append(el('summary','查看历次退回意见（'+x.history.length+'）'));
      x.history.forEach((h,i)=>log.append(el('p','第 '+(i+1)+' 次 · '+h.reason+' · '+(h.interpretation || (rules[h.rule]+(h.rule==='WINDOW'?' · '+range(h):'')))),el('small',line(h.previous))));plan.append(log);}
    if(x.status==='REVIEW'){
      const actions=el('div',null,'actions'),f=returnForm(x);f.hidden=true;
      actions.append(button('确认方案，送交双方确认',()=>act(x,'approve'),'primary'),
        button('退回方案',()=>{f.hidden=!f.hidden;if(!f.hidden)f.querySelector('textarea').focus();}));plan.append(actions,f);
    }else if(['RETURNED','NO_PLAN','CHANGE_NEEDED'].includes(x.status))plan.append(button('重新自动排班',()=>act(x,'retry')));
    else if(x.status==='CONFIRMING'){const a=el('a','查看排班确认进度');a.href='/workflow/admin/schedule#proposals';plan.append(el('p','双方确认并通过最终校验后，任务会移出冲突列表。'),a);}
    root.append(plan);
  }
  $('picker').onchange=()=>{selected=$('picker').value;$('notice').textContent='';render();};
  $('reload').onclick=refresh;refresh();
})();
