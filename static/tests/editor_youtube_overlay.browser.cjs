const {chromium}=require(process.env.FILADELFIA_PLAYWRIGHT_MODULE||'playwright-core');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.env.FILADELFIA_CHROME_PATH||undefined});
 try{
  const address=new URL(process.env.FILADELFIA_QA_URL),mobile=Boolean(process.env.FILADELFIA_QA_MOBILE);
  const context=await browser.newContext(mobile?{viewport:{width:390,height:844},isMobile:true,hasTouch:true}:{viewport:{width:1600,height:1000}});
  await context.addCookies([{name:'sessionid',value:process.env.FILADELFIA_QA_SESSION,domain:address.hostname,path:'/'}]);
  const page=await context.newPage();let job=null;
  await page.route('**/preview/music/youtube/',async route=>{
   if(route.request().method()==='POST'){
    const body=route.request().postDataJSON();
    job=body.action==='confirm'?{...job,status:'downloading'}:{id:1,status:'consulting',metadata:{}};
    await route.fulfill({json:{import:job}});
   }else await route.fulfill({json:{imports:job?[job]:[]}});
  });
  await page.goto(address.href);await page.locator('#add-timeline-music').evaluate(button=>button.click());
  await page.getByRole('tab',{name:'Importar do YouTube'}).click();
  await page.locator('#youtube-audio-url').fill('https://youtu.be/abcDEF123_-');
  await page.locator('#youtube-audio-search').click();
  const overlay=page.locator('#youtube-audio-overlay');await overlay.waitFor({state:'visible'});
  assert.equal(await page.locator('#youtube-audio-overlay-title').textContent(),'Consultando vídeo');
  job={id:1,status:'awaiting_confirmation',metadata:{title:'Vídeo de teste',channel:'Canal',duration_seconds:10,thumbnail:''}};
  await overlay.waitFor({state:'hidden',timeout:7000});
  await page.locator('#youtube-audio-authorized').check();await page.locator('#youtube-audio-confirm').click();
  await overlay.waitFor({state:'visible'});await page.waitForFunction(()=>document.getElementById('youtube-audio-overlay-status').textContent==='Baixando áudio…');
  await page.locator('#youtube-audio-overlay-dismiss').click();
  assert.equal(await page.locator('#music-select-modal').isVisible(),false);
  await page.locator('#add-timeline-music').evaluate(button=>button.click());
  await page.waitForTimeout(3000);assert.equal(await overlay.isVisible(),false);
  console.log('PASS YouTube loading overlay');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
