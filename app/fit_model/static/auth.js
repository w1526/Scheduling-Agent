'use strict';
const $=id=>document.getElementById(id);
const family=location.pathname==='/workflow/elder/login';
let mode='login';
function render(){
  const creating=mode!=='login';
  $('auth-title').textContent=family?(creating?'注册老人及家属账号':'老人及家属登录'):(creating?'注册护工账号':'护工账号登录');
  $('auth-description').textContent=family?'登录后发布护理需求，查看自己的需求记录与审核进度。':'登录后查看自己的排班，维护个人档案。';
  document.body.dataset.portal=family?'elder':'caregiver';
  document.title=(family?'老人及家属登录':'护工账号登录')+' · 安护排班';
  $('account-help').textContent=family?'与护理需求助手共用账号，已有账号可直接登录。':'已有人员档案的护工，请联系管理员开通并绑定账号；新注册账号请补充个人资料。';
  CareFamilyProfile.toggle('signup-',family&&creating);
  $('confirm-label').hidden=!creating;$('password-confirm').required=creating;
  $('password').minLength=creating?7:1;
  if(creating)$('password').pattern='(?=.*[A-Za-z])(?=.*[0-9]).{7,128}';else $('password').removeAttribute('pattern');
  $('password').title=creating?'密码须超过 6 位，且包含字母和数字':'';
  $('password-help').hidden=!creating;$('password').autocomplete=creating?'new-password':'current-password';
  $('auth-submit').textContent=creating?'创建账号':'登录';
  $('auth-switch').textContent=creating?'已有账号，去登录':family?'注册新账号':'新护工注册';
}
$('auth-switch').onclick=()=>{mode=mode==='register'?'login':'register';$('auth-error').hidden=true;render();};
$('auth-form').onsubmit=async e=>{
  e.preventDefault();$('auth-error').hidden=true;
  if(mode!=='login'&&$('password').value!==$('password-confirm').value){$('auth-error').textContent='两次密码不一致';$('auth-error').hidden=false;return;}
  $('auth-submit').disabled=true;
  try{
    const payload={username:$('username').value,password:$('password').value};
    if(family&&mode==='register')payload.basic_profile=CareFamilyProfile.read('signup-');
    const response=await fetch('/auth/'+(family&&mode==='register'?'register-family':mode),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    const data=await response.json();if(!response.ok)throw Error(CareMessages.response(data));
    if(data.account.role!==(family?'FAMILY':'CAREGIVER'))throw Error(family?'请使用老人及家属账号登录。':'请使用护工账号登录。管理端可从服务入口直接进入。');
    location.href=family?'/workflow/elder':'/workflow/caregiver';
  }catch(error){$('auth-error').textContent=CareMessages.local(error.message);$('auth-error').hidden=false;}finally{$('auth-submit').disabled=false;}
};
render();
