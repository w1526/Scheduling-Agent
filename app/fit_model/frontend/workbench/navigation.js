'use strict';

// Owns page configuration, browser history and the responsive menu.
// Business state is accessed only through the injected isBusy callback.
window.CareNavigation = Object.freeze({
  create({icon, isBusy}) {
    const $ = id => document.getElementById(id);
const pages = {
  home: ['服务入口', 'CARE FOR EVERYONE', '从适合您的入口开始。'],
  'my-schedule': ['我的排班', 'MY SCHEDULE', '查看属于自己的服务安排，按时间做好照护准备。'],
  workers: ['护理人员登记', 'CARE PROFESSIONALS', '填写您的基本资料、会做的服务和可以工作的时间。'],
  'worker-records': ['人员档案', 'CAREGIVER PROFILES', '查看您的资料和审核结果，也可以修改资料。'],
  requests: ['发布护理需求', 'CARE REQUESTS', '老人或家属填写需求，由站点核实后安排服务。'],
  'request-records': ['需求记录', 'REQUEST PROGRESS', '查看已提交的护理需求，跟进审核进度与补充意见。'],
  'family-schedule': ['我的服务安排', '', '请核对护理时间、地点和人员，再回复是否接受。双方同意后，系统会核对并敲定安排。'],
  'review-detail': ['审核资料', 'INTAKE REVIEW', '核对申请资料，完成审核后返回列表继续处理。'],
  review: ['资料审核', 'INTAKE REVIEW', '核实人员与任务资料，让每一项安排有据可依。'],
  overview: ['人工待办', '', ''],
  tasks: ['任务与人选', 'TASKS & PEOPLE', '查看已受理的任务，核对候选人能否满足服务条件。'],
  schedule: ['排班管理', 'SCHEDULING', '核对草案中的时间与人员，跟进未安排原因和已锁定的服务。'],
  archive: ['任务归档', 'TASK ARCHIVE', '查看已完成、已结案及已关闭的任务，保留确认依据与处理历史。'],
  confirmations: ['确认排班', 'CONFIRMATIONS', '查看老人侧和护工的答复进度。所有相关人员接受后，系统会核对并锁定整份草案。'],
  services: ['服务记录', 'SERVICE RECORDS', '查看护工提交的记录，确认服务是否完成，并处理遇到的问题。'],
  feedback: ['服务反馈与核实', 'FEEDBACK & REVIEW', '核对服务反馈和完成情况，发布后用于下次排班。'],
  settings: ['工作台设置', 'WORKSPACE', '查看站点信息、操作结果与使用说明。'],
};
const portals = {
  home: {name:'服务入口', subtitle:'让照护更安心', caption:'CARE SCHEDULING'},
  elder: {name:'老人及家属端', subtitle:'说出需要，安心托付', caption:'FAMILY CARE'},
  caregiver: {name:'护工端', subtitle:'记录专业，安心服务', caption:'CAREGIVER SPACE'},
  admin: {name:'审核管理端', subtitle:'核实资料，统筹服务', caption:'CARE MANAGEMENT'},
};
const pagePaths = {
  'review-detail':'/workflow/admin/review-detail',
  home:'/workflow', requests:'/workflow/elder', 'request-records':'/workflow/elder/records',
  'family-schedule':'/workflow/elder/schedule',
  'my-schedule':'/workflow/caregiver', workers:'/workflow/caregiver/register', 'worker-records':'/workflow/caregiver/records', overview:'/workflow/admin',
  ...Object.fromEntries(['review','tasks','schedule','confirmations','services','feedback','archive','settings'].map(p=>[p,'/workflow/admin/'+p])),
};
// A section is a distinct task within a workspace, rather than a field in a form.
const sections = {
  requests: [['application','填写本次需求'],['profile','我的基本资料']],
  'my-schedule': [['assignments','我的服务安排'],['confirmations','待我确认'],['record','记录开始和完成']],
  review: [['applications','申请审核'],['quotes','费用告知与答复'],['automation','自动排班待处理'],['travel','通勤资料']],
  tasks: [['candidates','服务任务'],['evidence','人选及匹配原因'],['resources','人员与资源概况'],['import','资料导入']],
  schedule: [['proposals','生成排班建议'],['drafts','查看排班草案'],['assignments','正式安排'],['pending','待安排需求']],
  services: [['completion','完工确认与履约评价'],['fulfillment','补充或修订履约评价'],['overdue','超时未反馈的安排'],['history','服务记录概况']],
  feedback: [['feedback','登记合作意愿'],['verification','核查反馈与生效']],
  archive: [['records','已归档任务与处理记录'],['closing','过期记录与需求收尾']],
  settings: [['workspace','当前工作台'],['accounts','护工账号管理'],['instructions','使用说明'],['results','最近操作结果']],
};
// Keep one form per operation; legacy URLs are resolved below.
const serviceView=document.querySelector('[data-view="services"]');
const feedbackView=document.querySelector('[data-view="feedback"]');
const evidenceSelector=$('feedback-service').closest('section');
const publicationPanel=$('publication-queue').closest('section');
publicationPanel.dataset.subview='verification fulfillment';
for(const element of [...feedbackView.querySelectorAll('[data-subview="fulfillment"]')])serviceView.append(element);
const admissionPanel=$('review-admission-panel');
admissionPanel.dataset.subview='evidence';
document.querySelector('[data-view="tasks"] #candidates').closest('section').after(admissionPanel);
const sectionMemory = new Map();
const sectionFromLocation = () => location.hash.slice(1);
const pageURL = (page, section) => pagePaths[page] + (section ? '#'+section : '');
for(const [page,items] of Object.entries(sections)){
  const parent=document.querySelector('.sidebar .nav-item[data-page="'+page+'"]');
  const group=document.createElement('div'), heading=document.createElement('div'), toggle=document.createElement('button'), menu=document.createElement('div');
  group.className='nav-group';group.dataset.navGroup=page;heading.className='nav-group-heading';
  parent.before(group);heading.append(parent);group.append(heading,menu);
  // Portal visibility belongs on the group so its toggle and children follow it.
  if(parent.dataset.portal){group.dataset.portal=parent.dataset.portal;group.hidden=parent.hidden;delete parent.dataset.portal;parent.hidden=false;}
  toggle.type='button';toggle.className='nav-group-toggle';toggle.dataset.sectionToggle=page;
  toggle.setAttribute('aria-label','展开'+pages[page][0]+'子菜单');toggle.setAttribute('aria-expanded','false');
  menu.className='nav-submenu';menu.id='submenu-'+page;menu.hidden=true;toggle.setAttribute('aria-controls',menu.id);
  const chevron=document.createElement('span');chevron.className='nav-chevron';chevron.setAttribute('aria-hidden','true');toggle.append(chevron);heading.append(toggle);
  toggle.onclick=()=>setGroupExpanded(page,menu.hidden);
  for(const [section,label] of items){
    const link=document.createElement('a');link.className='nav-subitem';link.dataset.page=page;link.dataset.section=section;
    link.href=pageURL(page,section);link.textContent=label;menu.append(link);
  }
}
function setGroupExpanded(page,expanded){
  const group=document.querySelector('[data-nav-group="'+page+'"]');if(!group)return;
  group.querySelector('.nav-submenu').hidden=!expanded;
  const toggle=group.querySelector('.nav-group-toggle');toggle.setAttribute('aria-expanded',String(expanded));
  toggle.setAttribute('aria-label',(expanded?'收起':'展开')+pages[page][0]+'子菜单');
}
const portalOf = page => page==='home'?'home':['requests','request-records','family-schedule'].includes(page)?'elder':['my-schedule','workers','worker-records'].includes(page)?'caregiver':'admin';
function pageFromPath() {
  const path=location.pathname.replace(/\/+$/,'');
  // Keep saved notification URLs usable while external delivery is unavailable.
  if(path==='/workflow/notifications'||path==='/workflow/admin/notifications')return 'overview';
  const match=Object.entries(pagePaths).find(([,url])=>url===path);
  if(match)return match[0];
  if(path==='/workflow/admin/overview')return 'overview';
  const legacy=path.split('/');
  return legacy.length===3 && pages[legacy[2]] ? legacy[2] : 'home';
}
let currentPage='home', currentSection='';
function closeMenu(returnFocus = false) {
  $('sidebar').classList.remove('open'); $('nav-backdrop').hidden=true; $('menu-toggle').setAttribute('aria-expanded','false');
  $('sidebar').inert=currentPage==='home'||window.matchMedia('(max-width: 760px)').matches;
  if(returnFocus)$('menu-toggle').focus();
}
function navigate(page, push = true, focus = true, section, search) {
  if (!pages[page]) page='home';
  if(search===undefined&&pageFromPath()===page)search=location.search;
  const legacySection=section ?? (pageFromPath()===page?sectionFromLocation():'');
  if(page==='review'&&legacySection==='admission'){page='tasks';section='evidence';}
  if(page==='feedback'&&legacySection==='fulfillment'){page='services';section='fulfillment';}
  if(page==='feedback'&&legacySection==='publish')section='verification';
  const items=sections[page]||[];
  const requested=section ?? ((pageFromPath()===page?sectionFromLocation():'') || sectionMemory.get(page));
  const chosen=items.find(([id])=>id===requested)||items[0];section=chosen?.[0]||'';
  search=search ?? (page==='review-detail'||(pageFromPath()===page)?location.search:'');
  const url=pagePaths[page]+search+(section?'#'+section:'');
  if(portalOf(page)!==portalOf(currentPage)&&location.pathname!==pagePaths[page]){location.href=url;return;}
  currentPage=page;currentSection=section;if(section)sectionMemory.set(page,section);
  if(location.pathname!==pagePaths[page]||location.search!==search||location.hash!==(section?'#'+section:'')) {
    if(push)history.pushState({page,section},'',url);
    else history.replaceState({page,section},'',url);
  }
  const role=portalOf(page), portal=portals[role];
  document.body.dataset.portal=role;
  document.body.dataset.page=page;
  document.body.dataset.section=section;
  document.querySelectorAll('[data-portal]:not(body)').forEach(e=>{e.hidden=e.dataset.portal!==role;});
  $('portal-name').textContent=portal.name;$('portal-subtitle').textContent=portal.subtitle;$('brand-caption').textContent=portal.caption;
  $('breadcrumb-portal').textContent=portal.name;$('sidebar').setAttribute('aria-label',portal.name+'导航');
  const evidenceHost=page==='services'&&section==='fulfillment'?serviceView:feedbackView;
  evidenceHost.prepend(evidenceSelector);evidenceHost.append(publicationPanel);
  document.querySelectorAll('[data-view]').forEach(v => v.hidden=v.dataset.view!==page);
  document.querySelectorAll('[data-subview]').forEach(v=>{v.hidden=!v.dataset.subview.split(' ').includes(section)||v.closest('[data-view]')?.dataset.view!==page;});
  document.querySelectorAll('.sidebar [data-page]').forEach(a=>{
    const active=a.dataset.page===(page==='review-detail'?'review':page)&&(!a.dataset.section||a.dataset.section===(page==='review-detail'?'applications':section));
    a.classList.toggle('active',active);
    if(active)a.setAttribute('aria-current',a.dataset.section?'page':items.length||page==='review-detail'?'true':'page');else a.removeAttribute('aria-current');
  });
  for(const workspace of Object.keys(sections))setGroupExpanded(workspace,workspace===page||(page==='review-detail'&&workspace==='review'));
  const [title,eyebrow,description]=pages[page];
  const sectionTitle=chosen?.[1];
  $('page-title').textContent=sectionTitle||title;$('breadcrumb').textContent=title+(sectionTitle?' / '+sectionTitle:'');
  $('page-eyebrow').textContent=eyebrow;$('page-eyebrow').hidden=!eyebrow;
  $('page-description').textContent=description;$('page-description').hidden=!description;
  document.title=(sectionTitle?sectionTitle+' · ':'')+title+' · '+(role==='home'?'安护排班':portal.name);
  document.querySelector('.page-heading').hidden=page==='home';
  const pageActions={workers:['worker-records','查看人员档案'],
    'worker-records':['workers','首次登记'],requests:['request-records','查看需求记录'],'request-records':['requests','发布护理需求']};
  const target=pageActions[page], button=document.querySelector('.page-action');button.hidden=!target;
  if(target){button.href=pagePaths[target[0]];button.dataset.page=target[0];button.replaceChildren(icon(['request-records','worker-records'].includes(page)?'plus':'list'),document.createTextNode(target[1]));}
  closeMenu();
  if(!isBusy())$('status').hidden=true;
  if(focus){$(page==='home'?'portal-title':'page-title').focus({preventScroll:true});window.scrollTo(0,0);}
  document.dispatchEvent(new CustomEvent('workbench:navigate',{detail:{page,section}}));
}
document.addEventListener('click',event=>{
  const a=event.target.closest('a[data-page]');
  if(a && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey && event.button===0){event.preventDefault();navigate(a.dataset.page,true,true,a.dataset.section || undefined,a.dataset.search ?? undefined);}
});
window.addEventListener('popstate',()=>navigate(pageFromPath(),false,true,sectionFromLocation()));
window.addEventListener('hashchange',()=>{if(sectionFromLocation()!==currentSection)navigate(pageFromPath(),false,true,sectionFromLocation());});
document.querySelector('.skip-link').addEventListener('click',event=>{event.preventDefault();$('main').focus();$('main').scrollIntoView({block:'start'});});
window.addEventListener('pageshow',event=>{if(event.persisted)location.reload();});
$('menu-toggle').onclick=()=>{const open=!$('sidebar').classList.contains('open');$('sidebar').inert=!open;$('sidebar').classList.toggle('open',open);$('nav-backdrop').hidden=!open;$('menu-toggle').setAttribute('aria-expanded',String(open));if(open)$('sidebar').querySelector('[aria-current="page"]')?.focus();};
window.matchMedia('(max-width: 760px)').addEventListener('change',()=>closeMenu());
$('nav-backdrop').onclick=()=>closeMenu(true);
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeMenu(true);});


    return Object.freeze({navigate, pageFromPath, portalOf, pagePaths,
      get currentPage() { return currentPage; }, get currentSection() { return currentSection; }});
  }
});
