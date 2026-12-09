const {chromium}=require(process.env.FILADELFIA_PLAYWRIGHT_MODULE||'playwright-core');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.env.FILADELFIA_CHROME_PATH||undefined});
 try{
  const address=new URL(process.env.FILADELFIA_QA_URL),mobile=Boolean(process.env.FILADELFIA_QA_MOBILE);
  const context=await browser.newContext(mobile?{viewport:{width:390,height:844},isMobile:true,hasTouch:true}:{viewport:{width:1600,height:1000}});
  await context.addCookies([{name:'sessionid',value:process.env.FILADELFIA_QA_SESSION,domain:address.hostname,path:'/'}]);
  const page=await context.newPage();
  await page.route('**/preview/music/youtube/',route=>route.fulfill({json:{imports:[]}}));
  await page.goto(address.href);
  await page.locator('#add-timeline-music').evaluate(button=>button.click());
  const modal=page.locator('#music-select-modal');
  await modal.waitFor({state:'visible'});
  assert.equal(await modal.locator('#music-panel-upload').isVisible(),true);
  await modal.getByRole('tab',{name:'Biblioteca'}).click();
  assert.equal(await modal.locator('#music-panel-library').isVisible(),true);
  assert.equal(await modal.locator('#music-panel-upload').isVisible(),false);
  await modal.getByRole('tab',{name:'Importar do YouTube'}).click();
  assert.equal(await modal.locator('#youtube-audio-url').isVisible(),true);
  assert.equal(await modal.locator('#music-panel-library').isVisible(),false);
  await modal.getByRole('tab',{name:'Importar do YouTube'}).press('Home');
  assert.equal(await modal.getByRole('tab',{name:'Enviar arquivo'}).getAttribute('aria-selected'),'true');
  assert.equal(await modal.locator('#music-panel-upload').isVisible(),true);
  console.log('PASS music tabs');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
