const {chromium}=require(process.env.FILADELFIA_PLAYWRIGHT_MODULE),assert=require('node:assert/strict');
(async()=>{
 const mobile=Boolean(process.env.FILADELFIA_QA_MOBILE),url=process.env.FILADELFIA_QA_URL;
 const browser=await chromium.launch({headless:true,executablePath:process.env.FILADELFIA_CHROME_PATH});
 try{
  const context=await browser.newContext(mobile?{viewport:{width:390,height:844},isMobile:true,hasTouch:true}:{viewport:{width:1600,height:1000}});
  await context.addCookies([{name:'sessionid',value:process.env.FILADELFIA_QA_SESSION,domain:new URL(url).hostname,path:'/'}]);
  const page=await context.newPage(),errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.goto(url);
  const clip=id=>page.locator(`[data-clip-key="music:music-${id}"]`),layer=id=>clip(id).evaluate(node=>Number(node.parentElement.dataset.musicLayer));
  const saved=()=>page.waitForFunction(()=>document.querySelector('#editor-save-status').textContent==='Salvo');
  const openAudio=async id=>{
   if(mobile)await clip(id).tap();else await clip(id).click();
   const button=page.locator(mobile?'[data-mobile-adjustment="audio"]':'[data-preview-adjustment="audio"]');
   if(mobile)await button.tap();else await button.click();
   await page.locator('[data-music-layer]').last().waitFor({state:'visible'});
  };
  await clip('left').waitFor();assert.equal(await layer('left'),await layer('right'));
  if(mobile){await page.locator('#mobile-tools').tap();await page.locator('#mobile-tools-modal [data-open-audio-captions]').tap()}
  else await page.locator('.editor-preview-tools [data-open-audio-captions]').click();
  await page.locator('#audio-captions-modal.is-open').waitFor();
  const musicOptions=await page.locator('#audio-captions-source option').evaluateAll(options=>options.map(option=>JSON.parse(option.value)).filter(value=>value.kind==='music'));
  assert.equal(musicOptions.length,1);
  assert.deepEqual(musicOptions[0].clip_ids,['left','right']);
  const contrast=await page.locator('#audio-captions-source').evaluate(node=>{const style=getComputedStyle(node);return [style.color,style.backgroundColor]});
  assert.deepEqual(contrast,['rgb(245, 247, 250)','rgb(37, 45, 57)']);
  assert.ok(await page.locator('#audio-captions-style option').count()>=1);
  await page.locator('#audio-captions-close').click();
  if(!mobile){
   await page.locator('[data-preview-tool="add-timeline-music"]').click();
   await page.getByRole('tab',{name:'Biblioteca'}).click();
   await page.locator('[data-music-select]').filter({hasText:'Música adicional'}).click();
   await saved();
   await page.waitForFunction(()=>document.querySelectorAll('.editor-track--music [data-clip-key]').length===3);
   assert.equal(await layer('left'),await layer('right'));
   assert.equal(await page.locator('.editor-music-transition').count(),1);
   const rows=await page.locator('.editor-track--music [data-clip-key]').evaluateAll(nodes=>nodes.map(node=>({id:node._timeline.item.clipId,layer:node._timeline.item.layer})));
   assert.notEqual(rows.find(row=>!['left','right'].includes(row.id)).layer,await layer('left'));
   const destination=page.locator('.editor-track--music .editor-track__lane[data-music-layer="2"]');
   await destination.scrollIntoViewIfNeeded();
   const sourceBox=await clip('right').boundingBox(),destinationBox=await destination.boundingBox();
   const x=sourceBox.x+sourceBox.width/2;
   await page.mouse.move(x,sourceBox.y+sourceBox.height/2);await page.mouse.down();
   await page.mouse.move(x,destinationBox.y+destinationBox.height/2,{steps:5});await page.mouse.up();
   await saved();assert.equal(await layer('right'),2);
   assert.equal(await page.locator('.editor-music-transition').count(),0);
  }
  await openAudio('right');
  const select=page.locator('select[data-music-layer]');if(mobile)await select.selectOption('1');await saved();
  assert.equal(await layer('right'),mobile?1:2);assert.equal(await layer('left'),0);
  if(!mobile)assert.equal(await page.locator('.editor-music-transition').count(),0);
  await page.reload();await clip('right').waitFor();assert.equal(await layer('right'),mobile?1:2);
  await openAudio('right');await select.selectOption('0');await saved();assert.equal(await layer('right'),0);
  if(!mobile)assert.equal(await page.locator('.editor-music-transition').count(),1);
  await page.reload();await clip('right').waitFor();assert.equal(await layer('right'),0);
  if(mobile){
   await page.locator('#mobile-tools').tap();await page.locator('#music-multi-select').tap();
   await clip('left').tap();await clip('right').tap();
  }else{
   await clip('left').click({modifiers:['Shift']});await clip('right').click({modifiers:['Shift']});
  }
  assert.equal(await page.locator('.editor-track--music .editor-track__clip.is-selected').count(),2);
  if(mobile){
   await page.locator('[data-mobile-adjustment="audio"]').tap();
   await page.locator('select[data-music-layer]').selectOption('1');
  }else{
   const lane=page.locator('.editor-track--music .editor-track__lane[data-music-layer="2"]');await lane.scrollIntoViewIfNeeded();
   const box=await clip('left').boundingBox(),dest=await lane.boundingBox(),x=box.x+box.width/2;
   await page.mouse.move(x,box.y+box.height/2);await page.mouse.down();await page.mouse.move(x,dest.y+dest.height/2,{steps:5});await page.mouse.up();
  }
  await saved();assert.equal(await layer('left'),mobile?1:2);assert.equal(await layer('right'),mobile?1:2);
  if(!mobile)assert.equal(await page.locator('.editor-music-transition').count(),1);
  await page.reload();await clip('left').waitFor();assert.equal(await layer('left'),mobile?1:2);assert.equal(await layer('right'),mobile?1:2);
  assert.deepEqual(errors,[]);console.log('PASS music layer allocation, grouped movement and transition restoration');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
