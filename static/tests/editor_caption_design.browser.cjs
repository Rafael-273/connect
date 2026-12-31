const {chromium} = require(process.env.FILADELFIA_PLAYWRIGHT_MODULE);
const assert = require('node:assert/strict');

(async () => {
    const url = process.env.FILADELFIA_QA_URL;
    const browser = await chromium.launch({headless: true, executablePath: process.env.FILADELFIA_CHROME_PATH});
    try {
        for (const width of [1440, 390]) {
            const context = await browser.newContext({viewport: {width, height: 900}, hasTouch: width === 390});
            await context.addCookies([{name: 'sessionid', value: process.env.FILADELFIA_QA_SESSION,
                domain: new URL(url).hostname, path: '/'}]);
            const page = await context.newPage();
            await page.goto(url);
            await page.locator('.editor-track--caption [data-clip-key]').first().click();
            const panel = page.locator('.caption-design-inspector');
            await panel.waitFor({state: 'visible'});
            await panel.locator('[name=model]').selectOption({label: 'Modelo de legenda QA'});
            const field = panel.locator('[name=font_size]');
            assert.equal(await field.inputValue(), '61');
            const fontSize = width === 1440 ? 78 : 82;
            const before = await page.locator('#preview-caption-source').evaluate(node => node.style.fontSize);
            await field.fill(String(fontSize));
            await panel.locator('[name=font]').selectOption('Montserrat');
            await panel.locator('[name=max_characters]').fill('12');
            if(width===1440)assert.equal(await panel.locator('[name=split_captions]').isChecked(),true);
            await panel.locator('[name=scope]').selectOption('all');
            await page.waitForFunction(previousSize => {
                const caption = document.querySelector('#preview-caption-source');
                return caption?.style.fontFamily.includes('Montserrat') && caption.style.fontSize !== previousSize;
            }, before);
            const saved = page.waitForResponse(response => response.url().includes('/subtitles/design/'));
            await panel.getByRole('button', {name: 'Aplicar estilo'}).click();
            const response = await saved;
            assert.equal(response.status(), 200, await response.text());
            const {caption_styles: styles, captions} = (await response.json()).timeline;
            const parts=captions.filter(cue=>cue.start_ms>=1000&&cue.end_ms<=2000);
            assert.deepEqual(parts.map(cue=>cue.text),['Um texto','simples','sobre o','coração']);
            assert.equal(parts[0].start_ms,1000);
            assert.equal(parts.at(-1).end_ms,2000);
            for (const role of ['source', 'translated']) {
                assert.equal(styles[role].font_size, fontSize);
                assert.equal(styles[role].font, 'Montserrat');
                assert.equal(styles[role].max_characters, 12);
            }
            await page.reload();
            await page.locator('.editor-track--caption [data-clip-key]').first().click();
            assert.equal(await field.inputValue(), String(fontSize));
            await panel.getByRole('button', {name:'Biblioteca de fontes'}).click();
            const fontRow=page.locator('.graphic-font-row').filter({hasText:'Montserrat'});
            await fontRow.getByRole('combobox').selectOption('montserrat-600');
            await fontRow.getByRole('button',{name:'Usar fonte'}).click();
            await page.waitForFunction(()=>[...document.fonts].some(face=>face.family==='connect-caption-montserrat-600'));
            await panel.getByText('Contorno, sombra e fundo',{exact:true}).click();
            await panel.locator('[name=outline_width]').fill('0');
            await panel.locator('[name=shadow]').fill('0');
            await panel.locator('[name=shadow_opacity]').fill('0');
            await page.waitForFunction(()=>getComputedStyle(document.getElementById('preview-caption-source')).textShadow==='none');
            await panel.getByText('Efeitos',{exact:true}).click();
            await panel.getByLabel('Brilho pulsante').check();
            await panel.locator('[name=glow_period_ms]').fill('400');
            await panel.locator('[name=glow_opacity]').fill('100');
            const caption=page.locator('#preview-caption-source');
            await page.waitForFunction(()=>document.getElementById('preview-caption-source').hasAttribute('data-caption-glow'));
            const startOpacity=await caption.evaluate(node=>Number(getComputedStyle(node,'::before').opacity));
            await page.locator('#preview-range').evaluate(node=>{
                node.value='1200';
                node.dispatchEvent(new Event('input',{bubbles:true}));
            });
            await page.waitForFunction(start=>{
                const caption=document.getElementById('preview-caption-source');
                return Math.abs(Number(getComputedStyle(caption,'::before').opacity)-start)>.2;
            },startOpacity);
            const fontSaved=page.waitForResponse(response=>response.url().includes('/subtitles/design/'));
            await panel.getByRole('button',{name:'Aplicar estilo'}).click();
            const fontResponse=await fontSaved;
            assert.equal(fontResponse.status(),200,await fontResponse.text());
            const style=(await fontResponse.json()).timeline.caption_styles.source;
            assert.equal(style.font_face.id,'montserrat-600');
            assert.equal(style.glow_enabled,true);
            assert.equal(style.glow_period_ms,400);
            await page.reload();
            await page.locator('.editor-track--caption [data-clip-key]').first().click();
            assert.equal(await panel.locator('[name=font]').inputValue(),'montserrat-600');
            assert.equal(await panel.getByLabel('Brilho pulsante').isChecked(),true);
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => {console.error(error); process.exitCode = 1});
