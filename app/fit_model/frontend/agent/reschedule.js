'use strict';
(() => {
  const id=new URLSearchParams(location.search).get('offer');
  const api='/agent/reschedules';
  const $=id=>document.getElementById(id);
  const status=$('reschedule-status'), form=$('reschedule-form'), input=$('reschedule-message');
  const date=new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'long',day:'numeric',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
  const range=window=>date.formatRange(new Date(window.start),new Date(window.end));
  let offer, selected, busy=false;
  const node=(tag,text)=>{const el=document.createElement(tag);if(text)el.textContent=text;return el;};
  const button=(label,fn)=>{const el=node('button',label);el.type='button';el.onclick=fn;return el;};
  async function request(url,body){
    const response=await fetch(url,{method:body?'POST':'GET',headers:{'Content-Type':'application/json'},
      body:body?JSON.stringify(body):undefined,cache:'no-store'});
    if(response.status===401){location.assign('/workflow/elder/login');throw Error('请重新登录。');}
    const result=await response.json();
    if(!response.ok)throw Object.assign(Error(result.user_message||result.detail||'暂时无法处理，请稍后重试。'),{status:response.status});
    return result;
  }
  function bubble(role,text){
    const li=node('li');li.dataset.role=role;
    li.append(node('strong',role==='user'?'您':'改约助手'),document.createTextNode(text));return li;
  }
  function render(){
    const open=offer.status==='OPEN';
    $('reschedule-opening').textContent='您原来约的是 '+range(offer.original)+'。'+offer.reason.replace(/[。]+$/,'')+
      (open?'，需要和您商量。您可以直接选下面的安排，也可以问我。':'。以下是当时给出的改约建议。');
    $('reschedule-messages').replaceChildren(
      ...offer.messages.map(m=>bubble(m.role,m.text)));
    $('reschedule-options').replaceChildren(...offer.options.map(option=>{
      const card=node('div');card.className='option';
      const details=node('div');
      details.append(node('strong','方案'+option.number+' · '+option.label),
        node('p',range(option)+(option.worker?' · '+option.worker:'')));
      card.append(details);
      if(open&&option.available){
        const choose=button('选择方案'+option.number,()=>{
          selected=option.number;
          renderConfirm();
          $('reschedule-confirm').querySelector('button').focus();
        });
        choose.dataset.option=option.number;
        card.append(choose);
      }
      if(open&&!option.available)card.append(node('p','该时段已过'));
      return card;
    }));
    form.hidden=!open;
    $('reschedule-decline').hidden=!open;
    const progress=$('reschedule-progress');
    progress.hidden=!['SUBMITTED','APPROVED','RETURNED','WITHDRAWN'].includes(offer.status);
    progress.href='/workflow/elder/coordination?'+new URLSearchParams({submission_id:offer.submission_id});
    status.textContent={OPEN:'',STALE:'这批建议已更新或过期，请回到老人服务页面查看最新消息。',
      SUBMITTED:'您的选择已提交，等待站点审核。',APPROVED:'改约已通过，系统将按新条件安排并发出确认。',
      RETURNED:'站点退回了这次改约，请查看进度。',WITHDRAWN:'这次改约已撤回。',
      DECLINED:'已记录您的意见，工作人员可查看并跟进。'}[offer.status]??'请查看当前改约进度。';
    $('reschedule-content').hidden=false;
    renderConfirm();
  }
  function renderConfirm(){
    const panel=$('reschedule-confirm');
    const option=offer.options.find(o=>o.number===selected&&o.available);
    for(const choice of $('reschedule-options').querySelectorAll('[data-option]')){
      choice.setAttribute('aria-pressed',String(Number(choice.dataset.option)===selected));
    }
    panel.replaceChildren();panel.hidden=offer.status!=='OPEN'||!option;
    if(panel.hidden)return;
    panel.append(node('p','请核对您选的安排：方案'+option.number+'，'+range(option)+(option.worker?'，'+option.worker:'')),
      button('确认这个改约方案',()=>send('decision',{action:'confirm',option:option.number})));
  }
  async function load(){
    if(!id){status.textContent='请从老人服务页面的改约提醒进入。';return;}
    offer=await request(api+'/'+encodeURIComponent(id));
    selected=offer.selected;render();
  }
  const requestIds=new Map();
  async function send(route,fields){
    if(busy)return;
    busy=true;
    input.disabled=true;
    $('reschedule-content').setAttribute('aria-busy','true');
    const key=JSON.stringify([route,offer.version,fields]);
    const request_id=requestIds.get(key)||crypto.randomUUID();
    requestIds.set(key,request_id);
    status.textContent=route==='message'?'正在准备答复…':'正在保存您的选择…';
    try{
      offer=await request(api+'/'+route,{offer_id:id,version:offer.version,request_id,...fields});
      requestIds.delete(key);
      selected=offer.selected;
      if(route==='message')input.value='';
      render();
    }catch(error){
      if(error.status===409)await load().catch(()=>{});
      status.textContent=error.message;
    }finally{
      busy=false;
      input.disabled=false;
      $('reschedule-content').removeAttribute('aria-busy');
    }
  }
  form.onsubmit=event=>{event.preventDefault();if(input.value.trim())send('message',{message:input.value.trim()});};
  $('reschedule-decline').onclick=()=>send('decision',{action:'decline'});
  load().catch(error=>{status.textContent=error.message;});
})();
