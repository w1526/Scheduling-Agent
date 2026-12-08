const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const bundled = path.join(process.env.USERPROFILE || '', '.cache', 'codex-runtimes',
  'codex-primary-runtime', 'dependencies', 'node', 'node_modules', 'playwright');
let modulePath;
try { modulePath = require.resolve('playwright'); } catch { modulePath = bundled; }
const { chromium } = require(modulePath);

async function run() {
  const [port, caseId, submission, task, change] = process.argv.slice(2);
  const url = 'http://127.0.0.1:' + port;
  const submit = caseId === 'V01';
  const executablePath = [process.env.BROWSER_EXECUTABLE,
    path.join(process.env['ProgramFiles(x86)'] || '', 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    path.join(process.env.ProgramFiles || '', 'Google', 'Chrome', 'Application', 'chrome.exe')
  ].find(candidate => candidate && fs.existsSync(candidate));
  const browser = await chromium.launch({ executablePath, headless: true, chromiumSandbox: true });
  try {
    const family = await browser.newPage({ timezoneId: 'Asia/Shanghai' });
    const admin = await browser.newPage({ timezoneId: 'Asia/Shanghai' });
    const errors = [];
    for (const page of [family, admin]) page.on('pageerror', error => errors.push(error.message));
    await family.goto(url + '/workflow/elder/login');
    await family.locator('#username').fill('family-demo');
    await family.locator('#password').fill('browser-demo7');
    await family.getByRole('button', { name: '登录', exact: true }).click();
    await family.waitForURL('**/workflow/elder');
    await family.goto(url + '/workflow/elder/coordination?submission_id=' + encodeURIComponent(submission));
    await admin.goto(url + '/workflow/admin/coordination');
    await admin.getByText('暂无待重审的需求变更。', { exact: true }).waitFor();
    const panel = family.locator('#coord-change-content');
    const consent = panel.getByLabel('我已核对差异并明确提交站点重审');
    const send = panel.getByRole('button', { name: '提交变更重审', exact: true });
    const route = '/request-changes/' + change + '/submit';
    let requests = 0;
    family.on('request', r => { if (r.method() === 'POST' && new URL(r.url()).pathname === route) requests++; });
    await panel.getByText('需求变更 · 草稿待提交', { exact: true }).waitFor();
    assert.match(await panel.innerText(), /服务时间[^\n]*09:00[^\n]*→ 新[^\n]*11:00/);
    if (submit) {
      await consent.check();
      const [response] = await Promise.all([
        family.waitForResponse(r => new URL(r.url()).pathname === route), send.click()
      ]);
      assert.equal(response.status(), 200);
      await panel.getByText('需求变更 · 待重审', { exact: true }).waitFor();
    } else {
      await send.click();
      assert.equal(await consent.evaluate(el => el.validity.valueMissing), true);
    }
    await family.reload();
    await panel.getByText('需求变更 · ' + (submit ? '待重审' : '草稿待提交'), { exact: true }).waitFor();
    assert.equal(requests, submit ? 1 : 0);
    await admin.reload();
    const count = submit ? '待重审 1 项' : '暂无待重审的需求变更。';
    await admin.getByText(count, { exact: true }).waitFor();
    const open = admin.getByRole('button', { name: '查看变更 · ' + task, exact: true });
    assert.equal(await open.count(), submit ? 1 : 0);
    if (submit) {
      await open.click();
      await admin.getByRole('button', { name: '保存审核决定' }).waitFor();
    }
    assert.deepEqual(errors, []);
    console.log(caseId, '提交请求数', requests, '审核员页面', count);
  } finally { await browser.close(); }
}
run().catch(error => { console.error(error); process.exitCode = 1; });

