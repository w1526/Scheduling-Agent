'use strict';
// Only approved plain-language messages reach user-facing alerts.
const CareMessages = (() => {
  const fallback='暂时无法完成操作，请刷新后重试。如仍无法提交，请联系站点管理员核实。';
  const codes={
    LOGIN_REQUIRED:'登录已过期，请重新登录后再操作。',
    LOGIN_FAILED:'账号或密码不正确，请核对后重新输入。',
    FORBIDDEN:'您无法操作这条记录，请刷新后选择本人的服务；如有疑问，请联系站点管理员。',
    VERSION_CONFLICT:'记录已更新，请先刷新并核对最新状态，再继续操作。',
    IDEMPOTENCY_CONFLICT:'这次提交与上次的内容不同，请刷新并核对记录后再提交。',
    STALE_PROPOSAL:'这份安排已更新，请刷新后查看并确认最新安排。',
    EXPIRED_PROPOSAL:'这份安排已过期，请联系站点管理员重新安排。',
    CONFIRMATION_REQUIRED:'还有相关人员未确认本次安排，请核对确认进度。',
    NOT_INITIALIZED:'站点资料尚未准备好，请联系站点管理员。',
  };
  function safeText(value){return typeof value==='string'&&value.trim().length>0&&value.length<=400&&/[\u3400-\u9fff]/.test(value)&&!/[A-Za-z_{}\[\]<>\r\n]/.test(value);}
  function local(value){return safeText(value)?value.trim():fallback;}
  function response(data){
    if(safeText(data?.user_message))return data.user_message.trim();
    if(safeText(data?.detail))return data.detail.trim();
    return codes[data?.error]||fallback;
  }
  return Object.freeze({response,local});
})();
if(typeof module!=='undefined')module.exports=CareMessages;
