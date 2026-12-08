'use strict';
(() => {
  const panel=document.getElementById('reschedule-notices');
  const fmt=new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'long',day:'numeric',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
  let previous, sequence=0;
  async function refresh(){
    const current=++sequence;
    if(!/^\/workflow\/elder(?:\/|$)/.test(location.pathname)){panel.hidden=true;previous=null;return;}
    try{
      const response=await fetch('/agent/reschedules',{cache:'no-store'});
      if(!response.ok){if(current===sequence&&(response.status===401||response.status===403)){panel.hidden=true;previous=null;}return;}
      const notices=await response.json();
      if(current!==sequence)return;
      const key=JSON.stringify(notices);
      if(key===previous)return;
      previous=key;
      panel.replaceChildren();
      panel.hidden=!notices.length;
      if(!notices.length)return;
      const title=document.createElement('h2');
      title.textContent='护理服务有新的改约建议';
      const list=document.createElement('ul');
      for(const notice of notices){
        const item=document.createElement('li'),link=document.createElement('a');
        link.href='/workflow/elder/reschedule?'+new URLSearchParams({offer:notice.id});
        link.textContent=(notice.elder||'您的服务')+' · '+fmt.format(new Date(notice.original.start))+' · 查看并商量改约';
        item.append(link);list.append(item);
      }
      panel.append(title,list);
    }catch{ /* A temporary connection failure can be retried on the next refresh. */ }
  }
  window.addEventListener('pageshow',refresh);
  window.addEventListener('popstate',refresh);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh();});
  document.addEventListener('workbench:state',refresh);
  document.addEventListener('reschedule:refresh',refresh);
  setInterval(()=>{if(!document.hidden)refresh();},15000);
  refresh();
})();
