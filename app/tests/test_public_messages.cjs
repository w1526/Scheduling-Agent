const assert=require('node:assert/strict');
const messages=require('../fit_model/static/messages.js');
for(const raw of [
 'actual service interval requires review: [{"code":"TIME_WINDOW","detail":"T-secret"}]',
 '内部校验失败：{"code":"TIME_WINDOW"}',
 'Cannot read properties of undefined',
 'SQLITE_BUSY: database is locked',
 '<img src=x onerror=alert(1)>',
 '错误记录 T-secret',
]){
 assert.equal(messages.response({error:'INVALID_INPUT',detail:raw}),messages.local(raw));
 assert.match(messages.local(raw),/联系站点管理员/);
 assert.doesNotMatch(messages.local(raw),/[A-Za-z_{}\[\]<>]/);
}
assert.match(messages.response({error:'VERSION_CONFLICT',detail:'service version changed'}),/刷新/);
assert.equal(messages.response({error:'INVALID_INPUT',detail:'请逐项勾选实际完成项目。'}),'请逐项勾选实际完成项目。');
assert.equal(messages.response({detail:'debug',user_message:'请联系站点管理员核实服务时间。'}),'请联系站点管理员核实服务时间。');
assert.match(messages.response(null),/联系站点管理员/);
console.log('Public message fallback and diagnostic filtering passed.');
