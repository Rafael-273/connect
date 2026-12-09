const {chromium}=require(process.env.FILADELFIA_PLAYWRIGHT_MODULE||'playwright-core');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');

async function mutation(page, callback, path = '/preview/overlays/') {
    const response = page.waitForResponse(res=>res.request().method()==='POST'&&res.url().includes(path)&&!res.url().includes('/asset.png'));
    await callback();
    const saved = await response;
    assert.equal(saved.status(),200,await saved.text());
    return saved.json();
}

(async()=>{
    const browser=await chromium.launch({headless:true,executablePath:process.env.FILADELFIA_CHROME_PATH});
    try{
        for(const mobile of [false,true]){
            const context=await browser.newContext({viewport:mobile?{width:390,height:844}:{width:1440,height:900},isMobile:mobile,hasTouch:mobile});
            await context.addCookies([{name:'sessionid',value:process.env.FILADELFIA_QA_SESSION,domain:new URL(process.env.FILADELFIA_QA_URL).hostname,path:'/'}]);
            const page=await context.newPage(), errors=[];
            page.on('pageerror',error=>errors.push(error.message));
            await page.goto(process.env.FILADELFIA_QA_URL);
            const source=page.locator('.editor-track--video [data-clip-key]').first();
            await source.waitFor();
            const ids=[];
            for (const text of ['Culto de','Celebração','Domingo, às 19h']) {
                // The desktop tool and the mobile Add menu forward to the same action.
                const data=await mutation(page,()=>page.locator('#add-timeline-text').evaluate(btn=>btn.click()));
                const overlay=data.timeline.overlays.find(item=>item.id===data.overlay_id);
                assert.equal(overlay.content.text,'Seu texto aqui');
                const panel=page.locator('#review-panel');
                assert.equal(await panel.getAttribute('aria-hidden'),'true');
                const textShortcut=page.locator(mobile?'[data-mobile-adjustment="text"]':'[data-preview-adjustment="text"]');
                assert.equal(await textShortcut.isVisible(),true);
                assert.equal(overlay.end_ms-overlay.start_ms,Math.min(5000,data.timeline.sequence.duration_ms-overlay.start_ms));
                if(mobile){
                    await page.locator('[data-mobile-adjustment="text"]').click();
                    await mutation(page,()=>page.locator('.graphic-inspector [data-graphic-field="content"]').fill(text));
                    await page.locator('#close-review-panel').click();
                }else{
                    const transform=page.locator('#preview-transform-box');
                    await transform.waitFor({state:'visible'});
                    await transform.locator('.preview-transform-box__move').dblclick();
                    const inline=transform.getByRole('textbox',{name:'Editar texto'});
                    const geometry=await inline.evaluate(input=>{
                        const box=input.parentElement.getBoundingClientRect(),field=input.getBoundingClientRect(),style=getComputedStyle(input);
                        return {boxWidth:box.width,fieldWidth:field.width,background:style.backgroundColor,resize:style.resize};
                    });
                    assert.ok(Math.abs(geometry.boxWidth-geometry.fieldWidth)<=4);
                    assert.equal(geometry.background,'rgba(0, 0, 0, 0)');
                    assert.equal(geometry.resize,'none');
                    assert.equal(await page.locator(`.graphic-overlay[data-overlay-id="${data.overlay_id}"] > img`).evaluate(img=>getComputedStyle(img).visibility),'hidden');
                    await inline.fill(text);
                    const saved=await mutation(page,()=>inline.press('Control+Enter'));
                    assert.equal(saved.timeline.overlays.find(item=>item.id===data.overlay_id).content.text,text);
                }
                ids.push(data.overlay_id);
                await page.locator(`.graphic-overlay[data-overlay-id="${data.overlay_id}"] img`).waitFor();
            }
            const inspector=page.locator('.graphic-inspector');
            await page.locator(mobile?'[data-mobile-adjustment="text"]':'[data-preview-adjustment="text"]').click();
            assert.equal(await page.locator('#review-panel .preview-adjustments__head strong').textContent(),'Texto');
            assert.equal(await page.locator('#review-panel .adjustment-tabs').isVisible(),false);
            assert.equal(await inspector.locator('details').filter({has:inspector.getByText('Tipografia',{exact:true})}).first().getAttribute('open'),'');
            await inspector.getByText('Montserrat',{exact:false}).first().click();
            await page.locator('#graphic-library').getByRole('button',{name:'Ver amostra'}).first().click();
            await page.locator('#graphic-library').getByRole('button',{name:'Usar fonte'}).first().click();
            const text=inspector.locator('[data-graphic-field="content"]');
            await mutation(page,()=>text.fill('Domingo\nàs 19h'));
            if(mobile)await page.locator('#close-review-panel').click();
            const clips=page.locator('.editor-track--overlay .editor-track__clip');
            await clips.first().waitFor();
            if(mobile){
                await page.locator('[data-mobile-adjustment="text"]').click();
                await inspector.getByText('Ajustes avançados',{exact:true}).click();
                await inspector.getByText('Ações do texto',{exact:true}).click();
                await inspector.getByRole('button',{name:'Selecionar vários textos'}).click();
                await page.locator('#close-review-panel').click();
            }
            for(let index=0;index<3;index++){
                const clip=clips.filter({hasText:index===0?'Culto de':index===1?'Celebração':'Domingo'});
                await clip.click({modifiers:index&&!mobile?['Shift']:[]});
            }
            await page.locator(mobile?'[data-mobile-adjustment="text"]':'[data-preview-adjustment="text"]').click();
            const advanced=inspector.getByText('Ajustes avançados',{exact:true});
            if(!(await advanced.locator('..').evaluate(node=>node.open)))await advanced.click();
            const actions=inspector.getByText('Ações do texto',{exact:true});
            if(!(await actions.locator('..').evaluate(node=>node.open)))await actions.click();
            const grouped=await mutation(page,()=>inspector.getByRole('button',{name:'Agrupar textos selecionados'}).click());
            const group=grouped.overlay_id;
            assert.equal(grouped.timeline.overlays.filter(item=>item.parent_id===group).length,3);
            if(!(await advanced.locator('..').evaluate(node=>node.open)))await advanced.click();
            if(!(await actions.locator('..').evaluate(node=>node.open)))await actions.click();
            await inspector.getByRole('button',{name:'Expandir camadas'}).click();
            await page.locator('.editor-track--overlay .editor-track__clip').filter({hasText:'Celebração'}).waitFor();
            await inspector.getByText('Transformação',{exact:true}).click();
            const rotation=inspector.locator('[data-graphic-field="rotation"]').first();
            await mutation(page,async()=>{await rotation.fill('25');await rotation.press('Tab');});
            await inspector.getByText('Animações',{exact:true}).click();
            const animated=await mutation(page,()=>inspector.getByRole('button',{name:'Adicionar ou atualizar keyframe no cursor'}).click());
            if(!mobile&&process.env.FILADELFIA_QA_GRAPHIC_FRAMES){
                const dir=process.env.FILADELFIA_QA_GRAPHIC_FRAMES;
                const style=await page.addStyleTag({content:`
                    .preview-stage{background:#000!important;border-radius:0!important}
                    .preview-stage> :not(#preview-overlay-layer){visibility:hidden!important}
                `});
                const stage=page.locator('.preview-stage');
                await page.waitForFunction(()=>
                    [...document.querySelectorAll('.graphic-overlay img')].filter(img=>img.complete&&img.naturalWidth>0).length>=3);
                await stage.screenshot({path:path.join(dir,'browser.png'),animations:'disabled'});
                const {sequence,overlays}=animated.timeline;
                fs.writeFileSync(path.join(dir,'timeline.json'),JSON.stringify({
                    sequence,overlays,group,time:Number(await page.locator('#preview-range').inputValue()),
                }));
                await style.evaluate(node=>node.remove());
            }
            await inspector.getByRole('button',{name:'Salvar como preset'}).click();
            const library=page.locator('#graphic-library');
            const name=mobile?'Culto de celebração mobile':'Culto de celebração desktop';
            await library.locator('[data-graphic-field="name"]').fill(name);
            await mutation(page,()=>library.getByRole('button',{name:'Salvar',exact:true}).click(),'/media/graphics/presets/');
            const insertion=library.locator('.graphic-library-row').filter({hasText:name}).getByRole('button',{name:'Inserir no cursor'});
            await insertion.waitFor();
            const inserted=await mutation(page,()=>insertion.click());
            assert.notEqual(inserted.overlay_id,group);
            assert.equal(inserted.timeline.overlays.filter(item=>item.parent_id===inserted.overlay_id).length,3);
            const captures=await page.locator('.graphic-overlay img').evaluateAll(images=>images.filter(img=>img.complete&&img.naturalWidth>0).length);
            assert.ok(captures>0);
            if(!mobile){
                const seek=value=>page.locator('#preview-range').evaluate((input,at)=>{
                    input.value=at;
                    input.dispatchEvent(new Event('input',{bubbles:true}));
                },value);
                const assets=new Set();
                page.on('request',request=>{if(request.url().includes('/asset.png'))assets.add(request.url())});
                await seek(7000);
                await page.waitForFunction(()=>[...document.querySelectorAll('.graphic-overlay img')].filter(
                    image=>!image.closest('[hidden]')&&image.complete&&image.naturalWidth>0
                ).length===60);
                assert.equal(assets.size,2,'composições idênticas devem compartilhar as imagens rasterizadas');
                const timings=await page.locator('#preview-range').evaluate(input=>{
                    const timings=[];
                    for(let index=0;index<45;index++){
                        const start=performance.now();
                        input.value=6800+index*15;
                        input.dispatchEvent(new Event('input',{bubbles:true}));
                        timings.push(performance.now()-start);
                    }
                    return timings.sort((a,b)=>a-b);
                });
                const p95=timings[Math.floor(timings.length*.95)];
                assert.ok(p95<100,`p95 de seek com 30 composições: ${p95.toFixed(1)} ms`);
                console.log(`30 composições, 60 textos, 2 imagens compartilhadas, seek p95 ${p95.toFixed(1)} ms`);
            }
            assert.deepEqual(errors,[]);
            await context.close();
        }
        console.log('PASS criação, tipografia, agrupamento, keyframes e presets no desktop e mobile');
    }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
