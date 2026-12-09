const {chromium}=require(process.env.FILADELFIA_PLAYWRIGHT_MODULE||'playwright-core');
const assert=require('node:assert/strict');

const clips='.editor-track--caption [data-clip-key]';
const status='#editor-save-status';
const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const samples=[500,500,500,2000,2000,2000,5000,5000,5000];
const percentile=(items,ratio)=>items.slice().sort((a,b)=>a-b)[Math.ceil(ratio*items.length)-1];

async function run(){
    const url=process.env.FILADELFIA_QA_URL;
    const benchmark=process.env.FILADELFIA_SYNC_BENCHMARK==='1';
    const mobile=process.env.FILADELFIA_QA_MOBILE==='1';
    const browser=await chromium.launch({headless:true,executablePath:process.env.FILADELFIA_CHROME_PATH,
        args:benchmark?['--enable-precise-memory-info']:[]});
    try{
        const context=await browser.newContext(mobile?{viewport:{width:390,height:844},hasTouch:true,isMobile:true}:{viewport:{width:1440,height:900}});
        await context.addCookies([{name:'sessionid',value:process.env.FILADELFIA_QA_SESSION,domain:new URL(url).hostname,path:'/'}]);
        let page=await context.newPage();
        const errors=[];
        page.on('pageerror',error=>errors.push(error.message));
        const saved=()=>page.waitForFunction(selector=>document.querySelector(selector).textContent==='Salvo',status);
        await page.goto(url);
        await page.locator(clips).first().waitFor();
        await saved();
        assert.equal(await page.locator(clips).count(),2);
        const setBlade=()=>page.locator('[data-tool="blade"]:visible').click();
        const split=async index=>{
            const clip=page.locator(clips).nth(index);
            if(!mobile){await clip.click();return}
            await clip.tap();
            const point=await clip.evaluate(node=>Math.round((node._timeline.item.start+node._timeline.item.end)/2));
            await page.locator('#preview-range').evaluate((range,time)=>{
                range.value=String(time);range.dispatchEvent(new Event('input',{bubbles:true}));
            },point);
            await page.locator('#mobile-split').tap();
        };
        const count=expected=>page.waitForFunction(({clips,expected})=>document.querySelectorAll(clips).length===expected,{clips,expected});
        if(benchmark){
            let delay=0;
            const bytes=[],observations=[],persistMs=[];
            const heap=()=>page.evaluate(()=>performance.memory?.usedJSHeapSize);
            const heapBefore=await heap();
            let requests=0;
            await page.route('**/preview/subtitles/*/',async route=>{
                if(route.request().method()!=='POST')return route.continue();
                requests++;
                const start=performance.now();
                const response=await route.fetch();
                persistMs.push(performance.now()-start);
                bytes.push((await response.body()).length);
                await wait(delay);
                await route.fulfill({response});
            });
            for(const value of samples){
                delay=value;
                await setBlade();
                await page.keyboard.press('Home');
                const clip=page.locator(clips).first();
                await clip.evaluate((node,selector)=>{
                    window.cutMeasurement=new Promise(resolve=>{
                        node.addEventListener('click',()=>{
                            const start=performance.now();
                            let added=0,removed=0;
                            const observer=new MutationObserver(records=>{
                                for(const record of records){
                                    added+=record.addedNodes.length;
                                    removed+=record.removedNodes.length;
                                }
                                if(document.querySelectorAll(selector).length===3){
                                    observer.disconnect();
                                    requestAnimationFrame(()=>resolve({visualMs:performance.now()-start,added,removed}));
                                }
                            });
                            observer.observe(node.parentElement,{childList:true});
                        },{capture:true,once:true});
                    });
                },clips);
                await clip.click();
                await count(3);
                const observed=await page.evaluate(()=>Promise.race([window.cutMeasurement,new Promise((_,reject)=>
                    setTimeout(()=>reject(new Error('O observador não registrou o corte.')),8000))]));
                observations.push(observed);
                await saved();
                await page.locator('[data-history="undo"]').click();
                await count(2);
                await saved();
            }
            const visual=observations.map(value=>value.visualMs);
            const summary=values=>({p50:percentile(values,.5),p95:percentile(values,.95),p99:percentile(values,.99)});
            console.log(JSON.stringify({samples,observations,requests,bytes,visualMs:summary(visual),persistMs:summary(persistMs),
                heapBytes:{before:heapBefore,after:await heap()}}));
        }else{
            const requests=[];
            let release;
            const gate=new Promise(resolve=>{release=resolve});
            await page.route('**/preview/subtitles/*/',async route=>{
                if(route.request().method()!=='POST')return route.continue();
                requests.push({id:route.request().headers()['x-editor-operation'],url:route.request().url(),body:JSON.parse(route.request().postData())});
                if(requests.length===1){await gate;return route.abort('failed').catch(()=>{})}
                return route.continue();
            });
            if(!mobile)await setBlade();
            await split(0);
            await count(3);
            await split(1);
            await count(4);
            assert.equal(requests.length,1);
            await page.locator('[data-history="undo"]').click();
            await count(3);
            await page.locator('[data-history="redo"]').click();
            await count(4);
            const pendingId=await page.locator(clips).nth(2).evaluate(node=>node._timeline.item.id);
            if(!mobile)await page.locator('[data-tool="select"]:visible').click();
            await page.locator(clips).nth(2)[mobile?'tap':'click']();
            await page.locator('#delete-segment').click();
            await count(3);
            assert.match(pendingId,/^pending-/);
            await page.waitForFunction(async()=>{
                const scope=location.pathname.split('/')[4];
                for(let i=0;i<sessionStorage.length;i++){
                    const key=sessionStorage.key(i);
                    if(key.includes(scope)&&key.startsWith('connect.editor-stream.')){
                        const journal=new ConnectEditorJournal(key.slice('connect.editor-stream.'.length));
                        await journal.openDatabase();
                        try{
                            const stream=await journal.transaction('readonly',store=>store.get(sessionStorage.getItem(key)));
                            return stream?.operations.length===5;
                        }finally{journal.db.close()}
                    }
                }
                return false;
            });
            await page.close();
            release();
            page=await context.newPage();
            page.on('pageerror',error=>errors.push(error.message));
            await page.goto(url);
            await saved();
            await count(3);
            assert.equal(await page.locator(clips).evaluateAll(nodes=>nodes.some(node=>String(node._timeline.item.id).startsWith('pending-'))),false);
            await page.reload();
            await saved();
            await count(3);
            await context.setOffline(true);
            await page.locator(clips).first()[mobile?'tap':'click']();
            await page.locator('#delete-segment').click();
            await count(2);
            await page.waitForFunction(selector=>document.querySelector(selector).textContent==='Aguardando conexão…',status);
            await context.setOffline(false);
            await saved();
            await page.reload();
            await count(2);
            if(!mobile){
                let releaseEdit,confirmedVersion,approvalVersion,edits=0;
                const editGate=new Promise(resolve=>{releaseEdit=resolve});
                const editRoute=async route=>{
                    if(route.request().method()!=='POST')return route.continue();
                    if(++edits===1)await editGate;
                    const result=await route.fetch();
                    confirmedVersion=(await result.json()).editorial_version;
                    await route.fulfill({response:result});
                };
                await page.route('**/preview/subtitles/*/',editRoute);
                await page.route('**/preview/approve/',async route=>{
                    approvalVersion=Number(route.request().headers()['x-editor-version']);
                    await route.fulfill({status:400,json:{error:'Fim do teste de renderização.'}});
                });
                const edit=async(index,text)=>{
                    await page.locator(clips).nth(index).dblclick();
                    await page.locator('#subtitle-edit-input').fill(text);
                    await page.locator('#save-subtitle-edit').click();
                };
                await edit(0,'Primeira edição antes de renderizar');
                await page.locator('#approve-preview').click();
                await page.locator('#confirm-approve').click();
                assert.equal(await page.locator('.preview-shell').evaluate(node=>node.inert),false);
                await edit(1,'Segunda edição antes de renderizar');
                assert.equal(approvalVersion,undefined);
                releaseEdit();
                await page.waitForFunction(selector=>document.querySelector(selector).textContent.includes('Fim do teste'),status);
                assert.equal(edits,2);
                assert.equal(approvalVersion,confirmedVersion);
                await page.unroute('**/preview/subtitles/*/',editRoute);

                const secondTab=await context.newPage();
                await secondTab.goto(url);
                await secondTab.locator(clips).first().waitFor();
                await page.locator(clips).first().click();
                await page.locator('#delete-segment').click();
                await saved();
                await secondTab.locator(clips).last().click();
                await secondTab.locator('#delete-segment').click();
                await secondTab.waitForFunction(selector=>document.querySelector(selector).textContent.includes('outra sessão'),status);
                assert.equal(await secondTab.locator(clips).count(),1);
                assert.equal(await secondTab.locator('#editor-save-export').isVisible(),true);
                assert.notEqual(await page.locator(clips).first().getAttribute('data-clip-key'),await secondTab.locator(clips).first().getAttribute('data-clip-key'));
            }
            assert.deepEqual(errors,[]);
            console.log('PASS consecutive caption splits, pending undo/redo and deletion, IndexedDB recovery after closing the tab, and reconnect');
        }
    }finally{await browser.close()}
}

run().catch(error=>{console.error(error);process.exitCode=1});
