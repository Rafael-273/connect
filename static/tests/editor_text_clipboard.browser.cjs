const {chromium}=require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);
const assert=require('node:assert/strict');

(async()=>{
    const url=process.env.FILADELFIA_QA_URL;
    const browser=await chromium.launch({headless:true,executablePath:process.env.FILADELFIA_CHROME_PATH});
    try {
        for (const mobile of [false,true]) {
            const context=await browser.newContext(mobile
                ? {viewport:{width:390,height:844},isMobile:true,hasTouch:true}
                : {viewport:{width:1600,height:1000}});
            await context.addCookies([{name:'sessionid',value:process.env.FILADELFIA_QA_SESSION,domain:new URL(url).hostname,path:'/'}]);
            const page=await context.newPage();
            await page.goto(url);
            const first=page.locator('[data-clip-key="overlay:clipboard-a"]');
            const second=page.locator('[data-clip-key="overlay:clipboard-b"]');
            await first.click();
            const menu=page.locator('#mobile-tools-modal');
            if (mobile) {
                await page.locator('#mobile-tools').click();
                await menu.locator('[data-copy-text]').click();
            } else {
                await second.click({modifiers:['Shift']});
                await page.keyboard.press('Control+c');
            }
            await page.getByText(mobile?'Texto copiado':'2 textos copiados',{exact:true}).waitFor();
            const seek=ms=>page.locator('#preview-range').evaluate((input,ms)=>{
                input.value=ms;input.dispatchEvent(new Event('input',{bubbles:true}));
            }, ms);
            const pasteReply=()=>page.waitForResponse(response=>response.url().endsWith('/overlays/new/')&&response.request().method()==='POST');
            if(!mobile){
                await seek(9800);
                const rejected=pasteReply();
                await page.keyboard.press('Control+v');
                assert.equal((await rejected).status(),400);
                await page.getByText('Mova o cursor para uma posição onde todos os textos caibam na timeline.').waitFor();
            }
            const start=mobile?7500:5000;
            await seek(start);
            const reply=pasteReply();
            if (mobile) {
                await page.locator('#mobile-tools').click();
                await menu.locator('[data-paste-text]').click();
            } else await page.keyboard.press('Control+v');
            const response=await reply;
            assert.equal(response.status(),200,await response.text());
            const {timeline,overlay_ids:ids}=await response.json();
            assert.equal(ids.length,mobile?1:2);
            assert.deepEqual(ids.map(id=>timeline.overlays.find(item=>item.id===id).start_ms),mobile?[start]:[start,start+250]);
            await page.waitForFunction(values=>values.every(id=>Array.from(document.querySelectorAll('.editor-track__clip.is-selected')).some(node=>node.dataset.clipKey===`overlay:${id}`)),ids);
            await context.close();
        }
        console.log('PASS copy/paste via desktop shortcuts and mobile tools');
    } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1});
