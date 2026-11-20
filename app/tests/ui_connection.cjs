// Connection failures must give actionable guidance without retrying a write.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('fit_model/static/workflow.js', 'utf8');
const apiSource = source.slice(source.indexOf('async function api('), source.indexOf('async function action('));
async function main() {
  for (const body of [undefined, {request_id: 'test-only'}]) {
    const elements = {'connection-label': {}, raw: {}};
    let calls = 0;
    const context = vm.createContext({connected: true, $: id => elements[id], fetch: async () => {calls++; throw new TypeError('Failed to fetch');}});
    vm.runInContext(apiSource, context);
    await assert.rejects(context.api('/intake/workers', body), error => {
      assert.match(error.message, /无法连接本机后台服务/);
      assert.match(error.message, /启动系统.ps1/);
      assert.equal(error.message.includes('本次提交结果尚未确认'), Boolean(body));
      return true;
    });
    assert.equal(calls, 1);
    assert.equal(context.connected, false);
    assert.equal(elements['connection-label'].textContent, '后台连接中断');
  }
  const elements = {raw: {}};
  const context = vm.createContext({$: id => elements[id], fetch: async () => ({ok: true, json: async () => ({saved: true})})});
  vm.runInContext(apiSource, context);
  assert.equal((await context.api('/system/state')).saved, true);
  context.fetch = async () => ({ok: false, json: async () => ({error: 'NOT_INITIALIZED'})});
  await assert.rejects(context.api('/system/state'), /请先在资料审核页面设置站点规则/);
  console.log('Connection guidance and existing API responses passed.');
}
main().catch(error => {console.error(error); process.exitCode = 1;});
