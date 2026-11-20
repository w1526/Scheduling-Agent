// Navigate through the same role entry points and menus used by a person.
const paths = {
  home:'/workflow', requests:'/workflow/elder', 'request-records':'/workflow/elder/records',
  workers:'/workflow/caregiver', 'worker-records':'/workflow/caregiver/records', overview:'/workflow/admin',
  ...Object.fromEntries(['review','tasks','schedule','confirmations','services','feedback','archive','settings'].map(name=>[name,'/workflow/admin/'+name])),
};
async function goToPage(page,name,section) {
  const role=name==='home'?'home':['requests','request-records'].includes(name)?'elder':['workers','worker-records'].includes(name)?'caregiver':'admin';
  let currentRole=await page.locator('body').getAttribute('data-portal');
  if(currentRole!==role) {
    if(currentRole!=='home')await page.locator('.topbar .portal-switch').click();
    if(role!=='home')await page.locator(`.portal-card[data-page=${role==='elder'?'requests':role==='caregiver'?'workers':'overview'}]`).click();
  }
  if(!await page.locator(`.view[data-view="${name}"]`).isVisible()) {
    if(await page.locator('#menu-toggle').isVisible())await page.locator('#menu-toggle').click();
    await page.locator(`.sidebar .nav-item[data-page="${name}"]`).click();
  }
  if(section){
    if(await page.locator('#menu-toggle').isVisible()&&!await page.locator('#sidebar').evaluate(e=>e.classList.contains('open')))await page.locator('#menu-toggle').click();
    const toggle=page.locator(`[data-section-toggle="${name}"]`);if(await toggle.getAttribute('aria-expanded')!=='true')await toggle.click();
    await page.locator(`.nav-subitem[data-page="${name}"][data-section="${section}"]`).click();
  }
  if(await page.locator('.view:visible').count()!==1)throw Error('Multiple pages are visible on '+name);
  if(new URL(page.url()).pathname!==paths[name])throw Error('Wrong route for '+name+': '+page.url());
  if(role!=='home' && await page.locator('#menu-toggle').isVisible())await page.waitForFunction(()=>document.getElementById('sidebar').getBoundingClientRect().right<=0);
}
module.exports={goToPage,paths};
