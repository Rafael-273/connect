const {chromium}=require(process.env.FILADELFIA_PLAYWRIGHT_MODULE),assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.env.FILADELFIA_CHROME_PATH});
 try{
  const context=await browser.newContext({viewport:{width:1440,height:900}}),url=process.env.FILADELFIA_QA_URL;
  await context.addCookies([{name:'sessionid',value:process.env.FILADELFIA_QA_SESSION,domain:new URL(url).hostname,path:'/'}]);
  const page=await context.newPage(),counts={};
  await page.route('**/member/media/graphics/fonts/',async route=>{
   if(route.request().method()!=='POST')return route.continue();
   const body=route.request().postData(),name=body.includes('primeira.otf')?'primeira':'segunda';
   counts[name]=(counts[name]||0)+1;
   const fail=name==='segunda'&&counts[name]===1;
   await route.fulfill({status:fail?400:200,contentType:'application/json',body:JSON.stringify(fail?{error:'Arquivo inválido'}:{font:{id:name,family:name,weight:400,url:'/font'}})});
  });
  await page.goto(url);await page.locator('#add-timeline-text').evaluate(node=>node.click());
  await page.locator('[data-preview-adjustment="text"]').click();
  await page.locator('.graphic-inspector').getByText('Montserrat',{exact:false}).first().click();
  const dialog=page.locator('#graphic-library');await dialog.getByRole('button',{name:'Enviar fonte',exact:true}).click();
  await dialog.locator('input[type=file]').setInputFiles([{name:'primeira.otf',mimeType:'font/otf',buffer:Buffer.from('a')},{name:'segunda.otf',mimeType:'font/otf',buffer:Buffer.from('b')}]);
  assert.equal(await dialog.locator('.graphic-font-upload__file').count(),2);
  await dialog.getByRole('button',{name:'Enviar fontes'}).click();
  assert.match(await dialog.locator('[data-library-status]').textContent(),/licença/);
  await dialog.locator('input[type=checkbox]').check();await dialog.getByRole('button',{name:'Enviar fontes'}).click();
  await dialog.getByText('Erro: Arquivo inválido').waitFor();assert.deepEqual(counts,{primeira:1,segunda:1});
  await dialog.getByRole('button',{name:'Tentar novamente'}).click();
  await dialog.getByText('2 fontes adicionadas à biblioteca.').waitFor();assert.deepEqual(counts,{primeira:1,segunda:2});
  await dialog.getByRole('button',{name:'Ver biblioteca'}).click();assert.equal(await dialog.locator('h2').textContent(),'Biblioteca de fontes');
  console.log('PASS envio múltiplo e nova tentativa de falhas');
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
