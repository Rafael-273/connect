const {chromium}=require(process.env.FILADELFIA_PLAYWRIGHT_MODULE),assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.env.FILADELFIA_CHROME_PATH});
 try{
  const context=await browser.newContext({viewport:{width:1440,height:900}}),url=process.env.FILADELFIA_QA_URL;
  await context.addCookies([{name:'sessionid',value:process.env.FILADELFIA_QA_SESSION,domain:new URL(url).hostname,path:'/'}]);
  const page=await context.newPage(),errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.goto(url);const clips=page.locator('.editor-track--video [data-clip-key]');await clips.first().waitFor();
  let release;const held=new Promise(resolve=>{release=resolve});
  await page.route('**/preview/video-splits/',async route=>{await held;await route.continue()},{times:1});
  await page.locator('[data-tool="blade"]').click();
  const target=process.env.FILADELFIA_QA_LINKED_AUDIO?page.locator('.editor-track--audio [data-clip-key]').first():clips.first();
  await target.waitFor();const box=await target.boundingBox();await target.click({position:{x:box.width*.4,y:box.height/2}});
  await page.waitForFunction(()=>document.querySelectorAll('.editor-track--video [data-clip-key]').length===2);
  if(process.env.FILADELFIA_QA_LINKED_AUDIO)assert.equal(await page.locator('.editor-track--audio [data-clip-key]').count(),2);
  release();
  await page.waitForFunction(()=>document.querySelector('#editor-save-status').textContent==='Salvo');
  await page.reload();await page.waitForFunction(()=>document.querySelectorAll('.editor-track--video [data-clip-key]').length===2);
  await page.locator('[data-tool="blade"]').click();const second=clips.last(),size=await second.boundingBox();await second.click({position:{x:size.width*.5,y:size.height/2}});
  await page.waitForFunction(()=>document.querySelectorAll('.editor-track--video [data-clip-key]').length===3);
  await page.waitForFunction(()=>document.querySelector('#editor-save-status').textContent==='Salvo');
  assert.deepEqual(errors,[]);console.log('PASS repeated video cuts and reload');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
